"""LLM fallback for rule texts the deterministic compiler is unsure about.

Any OpenAI-compatible chat-completions API works. Defaults target the Hugging Face
router. Configure with environment variables:

  LLM_API_KEY  (or HF_TOKEN)   - enables the fallback; without it nothing is called
  LLM_BASE_URL                 - default https://router.huggingface.co/v1
  LLM_MODEL                    - default Qwen/Qwen2.5-72B-Instruct
  LLM_MODE                     - "fallback" (default: only uncertain rules), "always", "off"
  LLM_BUDGET_S                 - max seconds spent per ruleset (default 5.0)

Results are validated against the keyword table and cached by exact rule text, so a
text is translated at most once per process and always the same way afterwards.
On any error or timeout the deterministic result is kept.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from typing import Any, Optional

import httpx

from app.compiler import LLM_OVERRIDES, compile_rule_text_regex
from app.engine import ALL_FEATURES, BUILTIN_FACTS

API_KEY = os.environ.get("LLM_API_KEY") or os.environ.get("HF_TOKEN") or ""
BASE_URL = os.environ.get("LLM_BASE_URL", "https://router.huggingface.co/v1").rstrip("/")
MODEL = os.environ.get("LLM_MODEL", "Qwen/Qwen2.5-72B-Instruct")
MODE = os.environ.get("LLM_MODE", "fallback").lower()
BUDGET_S = float(os.environ.get("LLM_BUDGET_S", "5.0"))

_FAILED: set[str] = set()  # texts the LLM could not translate (not retried)
_INFLIGHT: dict[str, asyncio.Future[Optional[dict[str, Any]]]] = {}
_client: Optional[httpx.AsyncClient] = None

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING", "DORMANT_REACTIVATION", "NONE"}

SYSTEM_PROMPT = r"""You translate one fraud rule, spoken in English by a bank risk desk, into an exact JSON rule.

OUTPUT: only one JSON object, no prose:
{"when": <condition>, "decision": "APPROVE"|"HOLD"|"DECLINE", "reason": <reason>, "freeze": true|false, "stop": true|false}
condition = {"fact": <keyword>, "op": <op>, "value": <value>} | {"all": [condition, ...]} | {"any": [condition, ...]} | {"not": condition}
reason = ACCOUNT_TAKEOVER | MULE_ACTIVITY | SOCIAL_ENGINEERING_SCAM | CARD_TESTING | DORMANT_REACTIVATION | NONE

OUTCOME WORDS: "approve it"/"hold it"/"decline it" -> decision. "as an account takeover" -> ACCOUNT_TAKEOVER, "as mule activity" -> MULE_ACTIVITY,
"as a social engineering scam" -> SOCIAL_ENGINEERING_SCAM, "as card testing" -> CARD_TESTING, "as a dormant reactivation" -> DORMANT_REACTIVATION,
"with no fraud reason" -> NONE. "freeze the account" -> freeze true (else false). "don't check any further rules" -> stop true; "keep checking the rest" -> stop false.

OPERATORS (how they are spoken):
gte: "X or more", "at least X". lte: "X or less", "no more than X". gt: "more than X". lt: "less than X".
eq: "is", "equals". neq: "is not equal to", "is something other than". not: "it is not the case that ...".
is_missing: "is missing or null" (value null). in: "is one of ...". not_in: "is none of ...". contains_any: "contains any of these, ignoring case: ..." (list of strings).
Numbers are integers. Quoted text is a string value, copied exactly. Booleans true/false. "the number 1" -> 1 (integer), "the string \"7000\"" -> "7000".
Plain-word enum values: rails NPSB/BEFTN/RTGS/INTERNAL ("sent by RTGS" -> event.rail eq "RTGS"); segments STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL
("elderly customers" -> event.customer.segment eq "ELDERLY"); age bands "18-25","26-35","36-45","46-59","60+" ("aged 60 or more" -> event.customer.age_band eq "60+");
entry modes ONLINE, POS; verdicts FRAUD, LEGIT; event types TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET,
BENEFICIARY_ADD, SALARY_CREDIT, REMITTANCE_IN, ANALYST_VERDICT ("it's a transfer" -> event.type eq "TRANSFER").
A statement of a boolean fact without a value means eq true (e.g. "a payee they have never paid before" -> counterparty.is_new eq true).
Grouping: "both A and B" -> all; "either A or B" -> any; "all of these: ..." / "three things come together: ..." -> all; "any one of these: ..." -> any.
Every part of the text is one condition; add nothing that is not said.

FACT KEYWORDS (use exactly these; anything the text mentions that is not defined here -> fact "__unknown__"):
Event fields of the current event: event.type, event.amount, event.account_id, event.customer.id, event.customer.segment, event.customer.age_band,
event.customer.account_age_days (days since the account was opened), event.customer.last_active_days (days since last active before tonight),
event.customer.avg_monthly_out, event.customer.home_geo, event.geo (city/district where the event was made), event.device_id, event.rail, event.memo,
event.counterparty.account_id, event.counterparty.bank, event.counterparty.name, event.counterparty.first_seen, event.agent_id, event.card_id,
event.merchant.id, event.merchant.category, event.merchant.country, event.entry_mode, event.biller_category, event.source (who paid the salary),
event.source_country (where the remittance came from), event.success (login worked), event.old_device_id, event.new_device_id,
event.method (how the password was reset), event.beneficiary.account_id, event.beneficiary.bank, event.beneficiary.name, event.ref_seq, event.verdict.
Built-in facts:
account.balance (what the customer could still spend just before this event), txn.hour (hour on a Dhaka clock 0-23),
txn.geo_is_home (geo is exactly the customer's home_geo), txn.amount_pct_of_monthly_avg (floor(amount*100/max(1,avg_monthly_out))),
counterparty.is_new (payee never paid before: first_seen is null), counterparty.first_seen_days (days ago the customer first paid this payee),
counterparty.confirmed_fraud (analysts confirmed this payee as a fraudster), counterparty.mins_since_beneficiary_add (minutes since this payee was added as a beneficiary).
Features ("outgoing payments" = transfers, MFS cash-outs, card payments or bill payments; windows are "in the N minutes before this event";
"current event counts" means the text says this one is included/counted):
f.agents_90m: different agent_ids among MFS cash-outs of the same account, 90 min, current counts.
f.bills_20m: count of bill payments of the same account, 20 min.
f.card_30m / f.card_cnt_5m / f.card_count_10m / f.card_txn_15m: count of card payments of the same card in 30 / 5 / 10 / 15 min.
f.card_max_120m: largest amount of card payments of the same card, 120 min, current counts. f.card_max_30m: same, 30 min, current not counted.
f.cash_count_60m: count of MFS cash-outs of the same customer, 60 min. f.cash_max_45m: largest MFS cash-out amount, same account, 45 min.
f.cashouts_10m: count of MFS cash-outs of the same account, 10 min.
f.cp_senders_30m: different sending accounts among transfers to the same payee account, 30 min, current counts.
f.cust_amt_60m: sum of amounts over transfers or logins of the same customer, 60 min.
f.dev_big_60m: count of transfers or MFS cash-outs from the same device with amount at least 10000, 60 min.
f.dev_fail_30m: count of failed logins on the same device, 30 min.
f.dev_people_60m: different customers among logins or transfers on the same device, 60 min.
f.devices_60m: different devices among logins of the same customer, 60 min.
f.failed_25m, f.failed_logins_20m, f.failed_logins_30m, f.failed_logins_45m, f.failed_logins_60m: count of failed logins of the same customer in 25/20/30/45/60 min.
f.last_memo: memo of the latest earlier transfer of the same account. f.last_out_memo: memo of the latest earlier transfer or MFS cash-out of the same account.
f.last_reset_method: method of the latest earlier password reset of the customer. f.new_device: new_device_id of the latest earlier device change of the customer.
f.mins_since_device_change, f.mins_since_reset, f.mins_since_sim_swap: minutes since the customer's latest device change / password reset / SIM swap.
f.mins_since_fail / f.mins_since_login: minutes since the customer's latest failed / successful login.
f.mins_since_out: minutes since the latest earlier outgoing payment of the same account.
f.out_cnt_60m: count of outgoing payments of the same account, 60 min. f.out_count_10m/15m/20m/25m/30m: same in 10/15/20/25/30 min.
f.out_new_sum_90m: sum of amounts of transfers of the same account to payees never paid before (first_seen null), 90 min.
f.out_sum_30m_inc: sum of outgoing payments of the same account, 30 min, current counts. f.out_sum_15m/30m/60m/90m: same, current not counted.
f.payers_60m: different sending accounts among transfers to the same payee account, 60 min, current not counted.
f.senders_15m: same, 15 min, current counts. f.senders_to_cp_60m: same, 60 min, current counts.
f.small_card_10m: count of card payments of the same card with amount at most 100, 10 min.
f.tr_max_60m: largest transfer amount of the same account, 60 min.
A count/sum/window not listed (e.g. card payments in 45 minutes) is "__unknown__".

EXAMPLE
Text: Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules.
JSON: {"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true,"stop":true}
"""


def enabled() -> bool:
    return bool(API_KEY) and MODE in ("fallback", "always")


def _log(msg: str) -> None:
    print("LLM " + msg, file=sys.stdout, flush=True)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _valid_fact(f: Any) -> bool:
    if not isinstance(f, str):
        return False
    if f in BUILTIN_FACTS or f in ALL_FEATURES or f == "__unknown__":
        return True
    return bool(re.fullmatch(r"event\.[a-z_]+(?:\.[a-z_]+)*", f))


def _norm_condition(c: Any, depth: int = 0) -> dict[str, Any]:
    if depth > 8 or not isinstance(c, dict):
        raise ValueError("bad condition")
    for k in ("all", "any"):
        if k in c:
            if not isinstance(c[k], list):
                raise ValueError("bad group")
            return {k: [_norm_condition(x, depth + 1) for x in c[k]]}
    if "not" in c:
        return {"not": _norm_condition(c["not"], depth + 1)}
    fact, op = c.get("fact"), c.get("op")
    if op not in OPS:
        raise ValueError(f"bad op {op!r}")
    if not _valid_fact(fact):
        fact = "__unknown__"
    v = c.get("value")
    if op == "is_missing":
        v = None
    elif op in ("gt", "gte", "lt", "lte"):
        if isinstance(v, bool) or not isinstance(v, int):
            if isinstance(v, float) and v.is_integer():
                v = int(v)
            else:
                raise ValueError("numeric op needs an integer")
    elif op in ("in", "not_in", "contains_any"):
        if not isinstance(v, list):
            raise ValueError("list op needs a list")
        if op == "contains_any" and not all(isinstance(x, str) for x in v):
            raise ValueError("contains_any needs strings")
    return {"fact": fact, "op": op, "value": v}


def validate(obj: Any) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise ValueError("not an object")
    decision = str(obj.get("decision", "")).upper()
    reason = str(obj.get("reason", "")).upper()
    if decision not in DECISIONS or reason not in REASONS:
        raise ValueError("bad outcome")
    freeze = bool(obj.get("freeze", False)) and decision == "DECLINE"
    stop = obj.get("stop")
    if not isinstance(stop, bool):
        raise ValueError("stop must be boolean")
    return {"when": _norm_condition(obj.get("when")), "decision": decision, "reason": reason, "freeze": freeze, "stop": stop}


def _extract_json(content: str) -> Any:
    content = content.strip()
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content)
    try:
        return json.loads(content)
    except Exception:
        pass
    start = content.find("{")
    if start < 0:
        raise ValueError("no JSON")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(content)):
        ch = content[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(content[start : i + 1])
    raise ValueError("unterminated JSON")


# ---------------------------------------------------------------------------
# Calls
# ---------------------------------------------------------------------------

def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(BUDGET_S + 2, connect=3.0))
    return _client


async def translate(text: str) -> Optional[dict[str, Any]]:
    """Ask the LLM for one rule. Returns a validated rule dict or None."""
    t0 = time.perf_counter()
    try:
        resp = await _get_client().post(
            f"{BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"},
            json={
                "model": MODEL,
                "temperature": 0,
                "max_tokens": 900,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": "Text: " + text + "\nJSON:"},
                ],
            },
        )
        if resp.status_code != 200:
            _log(f"http {resp.status_code} after {time.perf_counter() - t0:.2f}s: {resp.text[:300]}")
            return None
        content = resp.json()["choices"][0]["message"]["content"]
        rule = validate(_extract_json(content))
        _log(f"ok {time.perf_counter() - t0:.2f}s {json.dumps({'text': text, 'rule': rule}, ensure_ascii=False)}")
        return rule
    except Exception as e:  # network, timeout, bad JSON, validation
        _log(f"fail {time.perf_counter() - t0:.2f}s {type(e).__name__}: {str(e)[:200]}")
        return None


async def _translate_once(text: str) -> Optional[dict[str, Any]]:
    if text in LLM_OVERRIDES:
        return LLM_OVERRIDES[text]
    if text in _FAILED:
        return None
    fut = _INFLIGHT.get(text)
    if fut is None:
        fut = asyncio.ensure_future(translate(text))
        _INFLIGHT[text] = fut

        def _done(f: asyncio.Future[Optional[dict[str, Any]]]) -> None:
            _INFLIGHT.pop(text, None)
            res = None if f.cancelled() or f.exception() else f.result()
            if res is not None:
                LLM_OVERRIDES[text] = res
            else:
                _FAILED.add(text)

        fut.add_done_callback(_done)
    return await asyncio.shield(fut)


async def prepare_ruleset(rules_obj: Any) -> None:
    """Translate, within the time budget, the rules the deterministic compiler is unsure about.

    Must be called before the ruleset is compiled; compile_ruleset then picks up the results.
    """
    if not enabled() or not isinstance(rules_obj, dict):
        return
    texts: list[str] = []
    for r in rules_obj.get("rules") or []:
        if not isinstance(r, dict) or not isinstance(r.get("text"), str):
            continue
        text = r["text"]
        if text in LLM_OVERRIDES or text in _FAILED:
            continue
        if MODE == "fallback":
            try:
                if not compile_rule_text_regex(r).uncertain:
                    continue
            except Exception:
                pass
        texts.append(text)
    if not texts:
        return
    try:
        await asyncio.wait_for(asyncio.gather(*(_translate_once(t) for t in texts)), timeout=BUDGET_S)
    except asyncio.TimeoutError:
        _log(f"budget {BUDGET_S}s exceeded for {len(texts)} rule(s); unfinished ones use the deterministic compiler")
    except Exception as e:
        _log(f"prepare error {type(e).__name__}: {e}")
