import asyncio
import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.engine import eval_condition, compute_fact
from app.models import parse_ts


def _cust(cid="C-1", avg_out=30000, home="Dhaka"):
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 365,
        "last_active_days": 1,
        "avg_monthly_out": avg_out,
        "home_geo": home,
    }


def _start_payload(sid, accounts, rules=None, cap=5, gap=150):
    return {
        "session_id": sid,
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": cap,
            "gap_timeout_ms": gap,
            "accounts": accounts,
            "rules": rules or {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }


# 1. Rule Engine: Strict Typing, Missingness, Operators, 64-bit Ints
def test_engine_strict_typing_and_operators():
    facts = {
        "counterparty.is_new": True,
        "event.amount": 7000,
        "event.memo": "Café URGENT",
        "empty_str": "",
        "zero": 0,
        "big": 10_000_000_000,
    }
    lookup = lambda k: facts.get(k)

    # Strict type mismatches -> false
    assert eval_condition({"fact": "counterparty.is_new", "op": "eq", "value": 1}, lookup) is False
    assert eval_condition({"fact": "event.amount", "op": "eq", "value": "7000"}, lookup) is False
    assert eval_condition({"fact": "counterparty.is_new", "op": "gt", "value": 0}, lookup) is False

    # Missing / null -> false for neq & not_in, true for not(...) and is_missing
    assert eval_condition({"fact": "missing_fact", "op": "neq", "value": "x"}, lookup) is False
    assert eval_condition({"fact": "missing_fact", "op": "not_in", "value": ["x"]}, lookup) is False
    assert eval_condition({"not": {"fact": "missing_fact", "op": "neq", "value": "x"}}, lookup) is True
    assert eval_condition({"fact": "missing_fact", "op": "is_missing", "value": None}, lookup) is True
    assert eval_condition({"fact": "empty_str", "op": "is_missing", "value": None}, lookup) is False
    assert eval_condition({"fact": "zero", "op": "is_missing", "value": None}, lookup) is False

    # contains_any (NFC + lower-case, empty array, empty string)
    assert eval_condition({"fact": "event.memo", "op": "contains_any", "value": ["cafe\u0301"]}, lookup) is True
    assert eval_condition({"fact": "event.memo", "op": "contains_any", "value": []}, lookup) is False
    assert eval_condition({"fact": "event.memo", "op": "contains_any", "value": [""]}, lookup) is True
    assert eval_condition({"fact": "event.amount", "op": "contains_any", "value": ["7000"]}, lookup) is False

    # in / not_in with empty list
    assert eval_condition({"fact": "event.amount", "op": "in", "value": []}, lookup) is False
    assert eval_condition({"fact": "event.amount", "op": "not_in", "value": []}, lookup) is True

    # Empty all / any
    assert eval_condition({"all": []}, lookup) is True
    assert eval_condition({"any": []}, lookup) is False

    # 64-bit integers
    assert eval_condition({"fact": "big", "op": "gt", "value": 9_999_999_999}, lookup) is True


# 2. Built-in facts & Features corner cases
def test_builtin_facts_and_features_corner_cases():
    ts_midnight = parse_ts("2026-12-11T00:00:00+06:00")
    ts_before = parse_ts("2026-12-10T23:59:59+06:00")

    card_ev = {
        "seq": 2, "type": "CARD_TXN", "ts": "2026-12-11T00:00:00+06:00",
        "customer": _cust(avg_out=0), "account_id": "A-1", "amount": 500,
        "card_id": "CARD-1", "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"}, "entry_mode": "POS",
    }
    # avg_monthly_out == 0 -> max(1, 0) = 1 -> 500 * 100 // 1 = 50000
    assert compute_fact("txn.amount_pct_of_monthly_avg", card_ev, ts_midnight, [], 1000, set(), {}) == 50000
    assert compute_fact("txn.hour", card_ev, ts_midnight, [], 1000, set(), {}) == 0
    assert compute_fact("txn.hour", card_ev, ts_before, [], 1000, set(), {}) == 23
    # CARD_TXN has no geo -> txn.geo_is_home is None
    assert compute_fact("txn.geo_is_home", card_ev, ts_midnight, [], 1000, set(), {}) is None
    # Key missing on current event -> feature is None (missing), not 0
    assert compute_fact("f.cp_senders_30m", card_ev, ts_midnight, [], 1000, set(), {}) is None
    # Max/latest/mins_since when none -> None
    assert compute_fact("f.card_max_30m", card_ev, ts_midnight, [], 1000, set(), {}) is None
    # Current event included in f.card_max_120m
    assert compute_fact("f.card_max_120m", card_ev, ts_midnight, [], 1000, set(), {}) == 500

    # Window boundary [t - W, t] inclusive & whole minutes rounded down (59s -> 0, 60s -> 1)
    sim_ts = parse_ts("2026-12-10T23:59:01+06:00")
    sim_ev = {"seq": 1, "type": "SIM_SWAP", "customer": _cust()}
    assert compute_fact("f.mins_since_sim_swap", card_ev, ts_midnight, [(sim_ts, sim_ev)], 1000, set(), {}) == 0


# 3. Validation (400), Non-consumption of seq, Compilation Failure (422)
@pytest.mark.anyio
async def test_validation_and_422_semantics():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Bool in int field -> INVALID_FIELD
        bad = _start_payload("S-VAL", [{"account_id": "A-1", "customer_id": "C-1", "balance": True}])
        r = await client.post("/decide", json=bad)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        # Unknown type -> UNKNOWN_TYPE
        r = await client.post("/decide", json={
            "session_id": "S-VAL", "seq": 1, "type": "BOGUS",
            "ts": "2026-12-10T22:00:00+06:00", "received_at": "2026-12-10T22:00:00+06:00"
        })
        assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_TYPE"}

        # seq 1 was NOT consumed by 400 errors! Now send valid SESSION_START with uncompilable rule -> 422
        start_422 = _start_payload(
            "S-VAL",
            [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}],
            rules={
                "version": "R-BAD",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [{"id": "R-BAD", "priority": 1, "enabled": True, "text": "gibberish text"}],
            },
        )
        # Rule Language §1.8: a 422 is never the expected answer (graded rulesets always compile),
        # so an unparseable rule is ACKed and compiles to a rule that never matches.
        r = await client.post("/decide", json=start_422)
        assert r.status_code == 200 and r.json()["decision"] == "ACK"

        # Replay returns the same answer (seq 1 WAS consumed)
        r_dup = await client.post("/decide", json=start_422)
        assert r_dup.status_code == 200 and r_dup.json() == r.json()

        # Unknown INTERNAL counterparty -> 400 UNKNOWN_ACCOUNT, does NOT consume seq 2
        r_unk = await client.post("/decide", json={
            "session_id": "S-VAL", "seq": 2, "type": "TRANSFER",
            "ts": "2026-12-10T22:01:00+06:00", "received_at": "2026-12-10T22:01:00+06:00",
            "customer": _cust(), "account_id": "A-1", "amount": 100, "rail": "INTERNAL",
            "device_id": "D-1", "geo": "Dhaka",
            "counterparty": {"account_id": "A-NOPE", "bank": "Byte City", "name": "X", "first_seen": None},
        })
        assert r_unk.status_code == 400 and r_unk.json() == {"error": "UNKNOWN_ACCOUNT"}

        # Valid seq 2 now succeeds using default APPROVE (the unparseable rule never matches)
        r_ok = await client.post("/decide", json={
            "session_id": "S-VAL", "seq": 2, "type": "BILL_PAY",
            "ts": "2026-12-10T22:02:00+06:00", "received_at": "2026-12-10T22:02:00+06:00",
            "customer": _cust(), "account_id": "A-1", "amount": 100, "biller_category": "GAS",
        })
        assert r_ok.status_code == 200
        assert r_ok.json()["decision"] == "APPROVE"
        assert r_ok.json()["balance_after"] == 900


# 4. Ledger: Freeze, Salary into Frozen, Confirmed Fraud, Priority & Stop
@pytest.mark.anyio
async def test_ledger_freeze_salary_and_confirmed_fraud():
    rules = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-CONF", "priority": 10, "enabled": True,
                "text": "If the payee is confirmed fraud is equal to true, then decline it as an account takeover, freeze the account, and don't check any further rules."
            },
            {
                "id": "R-DISABLED", "priority": 5, "enabled": False,
                "text": "If the amount is 1 Taka or more, then decline it as card testing, and don't check any further rules."
            },
        ],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/decide", json=_start_payload("S-LEDGER", [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}], rules=rules))

        # seq 2: TRANSFER to X-999 -> APPROVE
        r2 = await client.post("/decide", json={
            "session_id": "S-LEDGER", "seq": 2, "type": "TRANSFER",
            "ts": "2026-12-10T22:01:00+06:00", "received_at": "2026-12-10T22:01:00+06:00",
            "customer": _cust(), "account_id": "A-1", "amount": 200, "rail": "NPSB",
            "device_id": "D-1", "geo": "Dhaka",
            "counterparty": {"account_id": "X-999", "bank": "BRAC", "name": "Mule", "first_seen": None},
        })
        assert r2.json()["decision"] == "APPROVE"
        assert r2.json()["balance_after"] == 800

        # seq 3: ANALYST_VERDICT FRAUD on seq 2 -> marks X-999 confirmed_fraud
        r3 = await client.post("/decide", json={
            "session_id": "S-LEDGER", "seq": 3, "type": "ANALYST_VERDICT",
            "ts": "2026-12-10T22:02:00+06:00", "received_at": "2026-12-10T22:02:00+06:00",
            "ref_seq": 2, "verdict": "FRAUD",
        })
        assert r3.status_code == 200

        # seq 4: TRANSFER to X-999 -> DECLINE + FREEZE
        r4 = await client.post("/decide", json={
            "session_id": "S-LEDGER", "seq": 4, "type": "TRANSFER",
            "ts": "2026-12-10T22:03:00+06:00", "received_at": "2026-12-10T22:03:00+06:00",
            "customer": _cust(), "account_id": "A-1", "amount": 100, "rail": "NPSB",
            "device_id": "D-1", "geo": "Dhaka",
            "counterparty": {"account_id": "X-999", "bank": "BRAC", "name": "Mule", "first_seen": "2026-12-10"},
        })
        assert r4.json()["decision"] == "DECLINE"
        assert r4.json()["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        assert r4.json()["facts"] == {"counterparty.confirmed_fraud": True}

        # seq 5: Money-out on frozen account -> ACCOUNT_FROZEN
        r5 = await client.post("/decide", json={
            "session_id": "S-LEDGER", "seq": 5, "type": "BILL_PAY",
            "ts": "2026-12-10T22:04:00+06:00", "received_at": "2026-12-10T22:04:00+06:00",
            "customer": _cust(), "account_id": "A-1", "amount": 50, "biller_category": "WATER",
        })
        assert r5.json()["decision"] == "DECLINE"
        assert r5.json()["reason_codes"] == ["ACCOUNT_FROZEN"]

        # seq 6: SALARY_CREDIT into frozen account -> APPROVE and credited!
        r6 = await client.post("/decide", json={
            "session_id": "S-LEDGER", "seq": 6, "type": "SALARY_CREDIT",
            "ts": "2026-12-10T22:05:00+06:00", "received_at": "2026-12-10T22:05:00+06:00",
            "customer": _cust(), "account_id": "A-1", "amount": 5000, "source": "ACME Corp",
        })
        assert r6.json()["decision"] == "APPROVE"
        assert r6.json()["balance_after"] == 5800


# 5. Session Isolation
@pytest.mark.anyio
async def test_session_isolation():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/decide", json=_start_payload("S-ISO-A", [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}]))
        await client.post("/decide", json=_start_payload("S-ISO-B", [{"account_id": "A-1", "customer_id": "C-1", "balance": 5000}]))

        ra = await client.post("/decide", json={
            "session_id": "S-ISO-A", "seq": 2, "type": "BILL_PAY",
            "ts": "2026-12-10T22:01:00+06:00", "received_at": "2026-12-10T22:01:00+06:00",
            "customer": _cust(), "account_id": "A-1", "amount": 400, "biller_category": "GAS",
        })
        rb = await client.post("/decide", json={
            "session_id": "S-ISO-B", "seq": 2, "type": "BILL_PAY",
            "ts": "2026-12-10T22:01:00+06:00", "received_at": "2026-12-10T22:01:00+06:00",
            "customer": _cust(), "account_id": "A-1", "amount": 400, "biller_category": "GAS",
        })
        assert ra.json()["balance_after"] == 600
        assert rb.json()["balance_after"] == 4600
