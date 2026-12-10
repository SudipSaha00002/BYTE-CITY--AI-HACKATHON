from __future__ import annotations

import asyncio
from datetime import datetime
import json
import time
from typing import Any, Optional

from app.compiler import CompilationError, compile_ruleset
from app.engine import (
    DHAKA_TZ,
    CompiledRuleset,
    compute_fact,
    eval_condition,
)
from app.models import (
    MONEY_IN_TYPES,
    MONEY_OUT_TYPES,
    MONEY_TYPES,
    ValidationError,
    parse_ts,
)


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class SessionState:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.cond = asyncio.Condition()
        self.next_seq: int = 1
        self.gap_timeout_ms: int = 1500
        self.hold_capacity_per_hour: int = 0
        self.accounts: dict[str, int] = {}
        self.account_customer: dict[str, str] = {}
        self.frozen_accounts: set[str] = set()
        self.holds: dict[int, dict[str, Any]] = {}
        self.hold_counts_by_hour: dict[tuple[str, int], int] = {}
        self.confirmed_fraud_payees: set[str] = set()
        self.beneficiary_adds: dict[tuple[str, str], datetime] = {}
        self.history: list[tuple[datetime, dict[str, Any]]] = []
        self.ruleset: Optional[CompiledRuleset] = None
        self.default_decision: str = "APPROVE"
        self.default_reason: str = "NONE"
        self.responses: dict[int, tuple[int, dict[str, Any], str]] = {}
        self.given_up_seqs: set[int] = set()
        # seq -> number of requests currently waiting for that seq's turn
        self.pending: dict[int, int] = {}


class SessionManager:
    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}
        self._lock = asyncio.Lock()

    async def handle_event(self, event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        session_id = event["session_id"]
        seq = event["seq"]
        etype = event["type"]
        payload_key = canonical_json({k: v for k, v in event.items() if k != "received_at"})

        async with self._lock:
            if session_id not in self._sessions:
                if etype != "SESSION_START":
                    return 400, {"error": "UNKNOWN_SESSION"}
                self._sessions[session_id] = SessionState(session_id)
            session = self._sessions[session_id]

        async with session.cond:
            # 1. Idempotency check
            if seq in session.responses:
                status, body, stored_payload = session.responses[seq]
                if stored_payload != payload_key:
                    return 409, {"error": "PAYLOAD_MISMATCH"}
                return status, body

            # 2. Stale check
            if seq < session.next_seq or seq in session.given_up_seqs:
                return 409, {"error": "STALE_SEQ"}

            # 3. Wait for turn if out of order
            if seq > session.next_seq:
                timeout_sec = session.gap_timeout_ms / 1000.0
                deadline = time.monotonic() + timeout_sec
                session.pending[seq] = session.pending.get(seq, 0) + 1
                try:
                    while session.next_seq < seq and seq not in session.responses and seq not in session.given_up_seqs:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            # Give up only on seqs that never arrived. A lower seq that is
                            # itself waiting here is not lost: let it take its turn first.
                            advanced = False
                            while session.next_seq < seq and session.pending.get(session.next_seq, 0) == 0:
                                session.given_up_seqs.add(session.next_seq)
                                session.next_seq += 1
                                advanced = True
                            if advanced:
                                session.cond.notify_all()
                            if session.next_seq >= seq:
                                break
                            # Blocked by a lower seq that is waiting/processing: wait for it.
                            await session.cond.wait()
                            continue
                        try:
                            await asyncio.wait_for(session.cond.wait(), timeout=remaining)
                        except asyncio.TimeoutError:
                            continue
                finally:
                    left = session.pending.get(seq, 0) - 1
                    if left <= 0:
                        session.pending.pop(seq, None)
                    else:
                        session.pending[seq] = left
                    session.cond.notify_all()

                # Re-check after waiting
                if seq in session.responses:
                    status, body, stored_payload = session.responses[seq]
                    if stored_payload != payload_key:
                        return 409, {"error": "PAYLOAD_MISMATCH"}
                    return status, body
                if seq < session.next_seq or seq in session.given_up_seqs:
                    return 409, {"error": "STALE_SEQ"}

            # 4. Now it is seq's turn (session.next_seq == seq)
            try:
                status, body = self._process_in_order(session, event)
            except ValidationError as ve:
                # 400 errors do not take seq's turn, change no state, and are not stored
                return ve.status, {"error": ve.code}

            session.responses[seq] = (status, body, payload_key)
            session.next_seq = seq + 1
            session.cond.notify_all()
            return status, body

    def _process_in_order(self, session: SessionState, event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        etype = event["type"]
        event_ts = parse_ts(event["ts"])

        if etype == "SESSION_START":
            cfg = event["config"]
            session.gap_timeout_ms = cfg["gap_timeout_ms"]
            session.hold_capacity_per_hour = cfg["hold_capacity_per_hour"]
            for acc in cfg["accounts"]:
                session.accounts[acc["account_id"]] = acc["balance"]
                session.account_customer[acc["account_id"]] = acc["customer_id"]
            rules_obj = cfg["rules"]
            session.default_decision = rules_obj["default"]["decision"]
            session.default_reason = rules_obj["default"]["reason"]
            try:
                session.ruleset = compile_ruleset(rules_obj)
            except CompilationError:
                session.ruleset = None
                session.history.append((event_ts, event))
                return 422, {"error": "COMPILATION_FAILED"}
            session.history.append((event_ts, event))
            return 200, self._ack_body()

        if etype == "RULES_UPDATE":
            rules_obj = event["rules"]
            try:
                new_rs = compile_ruleset(rules_obj)
                session.ruleset = new_rs
                session.default_decision = new_rs.default_decision
                session.default_reason = new_rs.default_reason
            except CompilationError:
                session.history.append((event_ts, event))
                return 422, {"error": "COMPILATION_FAILED"}
            session.history.append((event_ts, event))
            return 200, self._ack_body()

        if etype in MONEY_TYPES:
            acc_id = event["account_id"]
            if acc_id not in session.accounts:
                raise ValidationError(400, "UNKNOWN_ACCOUNT")
            if etype == "TRANSFER" and event["rail"] == "INTERNAL":
                cp_acc = event["counterparty"]["account_id"]
                if cp_acc not in session.accounts:
                    raise ValidationError(400, "UNKNOWN_ACCOUNT")

            if etype in MONEY_IN_TYPES:
                session.accounts[acc_id] += event["amount"]
                bal_after = session.accounts[acc_id]
                session.history.append((event_ts, event))
                return 200, {
                    "decision": "APPROVE",
                    "reason_codes": ["NONE"],
                    "matched_rules": [],
                    "actions": [],
                    "balance_after": bal_after,
                    "explanation": "Money coming in credited.",
                }

            # Money-out pipeline (Problem Statement §10.2)
            amount = event["amount"]
            if acc_id in session.frozen_accounts:
                bal_after = session.accounts[acc_id]
                session.history.append((event_ts, event))
                return 200, {
                    "decision": "DECLINE",
                    "reason_codes": ["ACCOUNT_FROZEN"],
                    "matched_rules": [],
                    "actions": [],
                    "balance_after": bal_after,
                    "explanation": "Account is frozen.",
                }

            if session.accounts[acc_id] < amount:
                bal_after = session.accounts[acc_id]
                session.history.append((event_ts, event))
                return 200, {
                    "decision": "DECLINE",
                    "reason_codes": ["INSUFFICIENT_FUNDS"],
                    "matched_rules": [],
                    "actions": [],
                    "balance_after": bal_after,
                    "explanation": "Insufficient available balance.",
                }

            # Step 4: Rule engine
            bal_before = session.accounts[acc_id]
            computed_facts: dict[str, Any] = {}

            def lookup_fact(name: str) -> Any:
                if name in computed_facts:
                    return computed_facts[name]
                val = compute_fact(
                    name,
                    event,
                    event_ts,
                    session.history,
                    bal_before,
                    session.confirmed_fraud_payees,
                    session.beneficiary_adds,
                )
                if not name.startswith("event."):
                    computed_facts[name] = val
                return val

            # Precompute all live facts referenced by enabled rules
            matched_rules: list[str] = []
            matched_outcomes: list[tuple[str, str]] = []
            matched_decisions: list[str] = []
            freeze_requested = False

            if session.ruleset is not None:
                for fname in sorted(session.ruleset.live_facts):
                    lookup_fact(fname)

                for rule in session.ruleset.rules:
                    if not rule.enabled:
                        continue
                    if eval_condition(rule.when, lookup_fact):
                        matched_rules.append(rule.id)
                        matched_decisions.append(rule.decision)
                        matched_outcomes.append((rule.decision, rule.reason))
                        if rule.decision == "DECLINE" and rule.freeze:
                            freeze_requested = True
                        if rule.stop:
                            break

            if not matched_rules:
                decision = session.default_decision
                reason_codes = [session.default_reason]
            else:
                if "DECLINE" in matched_decisions:
                    decision = "DECLINE"
                elif "HOLD" in matched_decisions:
                    decision = "HOLD"
                else:
                    decision = "APPROVE"
                winning_reasons: list[str] = []
                for r_dec, r_reason in matched_outcomes:
                    if r_dec == decision and r_reason != "NONE" and r_reason not in winning_reasons:
                        winning_reasons.append(r_reason)
                reason_codes = winning_reasons if winning_reasons else ["NONE"]

            # Step 5: Hold capacity
            if decision == "HOLD":
                dhaka_dt = event_ts.astimezone(DHAKA_TZ)
                hr_key = (dhaka_dt.date().isoformat(), dhaka_dt.hour)
                used = session.hold_counts_by_hour.get(hr_key, 0)
                if used >= session.hold_capacity_per_hour:
                    decision = "APPROVE"
                    reason_codes = ["HOLD_CAPACITY_EXCEEDED"]
                else:
                    session.hold_counts_by_hour[hr_key] = used + 1

            # Step 6: Freeze
            actions: list[dict[str, str]] = []
            if decision == "DECLINE" and freeze_requested:
                actions = [{"type": "FREEZE", "account_id": acc_id}]
                session.frozen_accounts.add(acc_id)

            # Step 7: Apply and store
            if decision == "APPROVE":
                session.accounts[acc_id] -= amount
                if etype == "TRANSFER" and event["rail"] == "INTERNAL":
                    session.accounts[event["counterparty"]["account_id"]] += amount
            elif decision == "HOLD":
                session.accounts[acc_id] -= amount
                recv = event["counterparty"]["account_id"] if (etype == "TRANSFER" and event["rail"] == "INTERNAL") else None
                session.holds[event["seq"]] = {
                    "account_id": acc_id,
                    "amount": amount,
                    "receiver_account_id": recv,
                    "open": True,
                }

            bal_after = session.accounts[acc_id]
            session.history.append((event_ts, event))

            # Filter computed_facts to only live_facts (and exclude __unknown__)
            out_facts: dict[str, Any] = {}
            if session.ruleset is not None:
                for k in session.ruleset.live_facts:
                    out_facts[k] = computed_facts.get(k)

            facts_str = ", ".join(
                f"{k}={'null' if v is None else str(v).lower() if isinstance(v, bool) else v}"
                for k, v in out_facts.items()
            )
            rule_str = matched_rules[0] if matched_rules else "default"
            explanation = f"{decision} by {rule_str} ({','.join(reason_codes)}); facts: {facts_str}."

            return 200, {
                "decision": decision,
                "reason_codes": reason_codes,
                "matched_rules": matched_rules,
                "actions": actions,
                "balance_after": bal_after,
                "facts": out_facts,
                "explanation": explanation,
            }

        # Non-money events
        if etype == "BENEFICIARY_ADD":
            cid = event["customer"]["id"]
            b_acc = event["beneficiary"]["account_id"]
            session.beneficiary_adds[(cid, b_acc)] = event_ts

        elif etype == "ANALYST_VERDICT":
            ref_seq = event["ref_seq"]
            verdict = event["verdict"]
            hold = session.holds.get(ref_seq)
            if hold is not None and hold["open"]:
                hold["open"] = False
                if verdict == "FRAUD":
                    session.accounts[hold["account_id"]] += hold["amount"]
                elif verdict == "LEGIT" and hold["receiver_account_id"] is not None:
                    session.accounts[hold["receiver_account_id"]] += hold["amount"]
            if verdict == "FRAUD":
                # Check if ref_seq was a TRANSFER in history
                for _, past_ev in session.history:
                    if past_ev["seq"] == ref_seq and past_ev["type"] == "TRANSFER":
                        session.confirmed_fraud_payees.add(past_ev["counterparty"]["account_id"])
                        break

        session.history.append((event_ts, event))
        return 200, self._ack_body()

    @staticmethod
    def _ack_body() -> dict[str, Any]:
        return {
            "decision": "ACK",
            "reason_codes": ["NONE"],
            "matched_rules": [],
            "actions": [],
        }
