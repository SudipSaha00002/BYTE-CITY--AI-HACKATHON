import time
import asyncio
import json
from pathlib import Path
import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app, manager
from app.compiler import compile_rule_text


NIGHT_0_PATH = Path("BYTECITY_AIHackathon_RUET_CSEFEST_2K27/problem_set/Night_Watch_Night_0.json")


@pytest.mark.anyio
async def test_health():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}


@pytest.mark.anyio
async def test_night_0_replay_with_ooo():
    data = json.loads(NIGHT_0_PATH.read_text(encoding="utf-8"))
    deliveries = data["deliveries"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        i = 0
        while i < len(deliveries):
            d = deliveries[i]
            if d.get("wave") == "ooo":
                # Collect contiguous OOO block
                block_id = d.get("block")
                block = []
                while i < len(deliveries) and deliveries[i].get("wave") == "ooo" and deliveries[i].get("block") == block_id:
                    block.append(deliveries[i])
                    i += 1
                # Send concurrently with slight stagger (< 100ms)
                async def send_one(item, delay):
                    await asyncio.sleep(delay)
                    return await client.post("/decide", json=item["event"])

                resps = await asyncio.gather(*(send_one(item, idx * 0.03) for idx, item in enumerate(block)))
                for item, resp in zip(block, resps):
                    assert resp.status_code == item["status"]
                    assert resp.json() == item["body"]
            else:
                resp = await client.post("/decide", json=d["event"])
                assert resp.status_code == d["status"]
                body = resp.json()
                expected = d["body"]
                for k in ("decision", "reason_codes", "matched_rules", "actions"):
                    assert body[k] == expected[k], f"Mismatch on {k} at seq {d['event']['seq']}"
                if "balance_after" in expected:
                    assert body["balance_after"] == expected["balance_after"]
                if "facts" in expected:
                    assert body["facts"] == expected["facts"]
                i += 1


@pytest.mark.anyio
async def test_validation_and_idempotency_and_stale():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Malformed JSON
        r = await client.post("/decide", content=b"{bad", headers={"content-type": "application/json"})
        assert r.status_code == 400
        assert r.json() == {"error": "MALFORMED_JSON"}

        # Unknown session
        r = await client.post("/decide", json={
            "session_id": "S-NOPE",
            "seq": 2,
            "type": "SESSION_END",
            "ts": "2026-12-10T22:30:00+06:00",
            "received_at": "2026-12-10T22:30:00+06:00",
        })
        assert r.status_code == 400
        assert r.json() == {"error": "UNKNOWN_SESSION"}

        # Start a short-timeout session
        start_ev = {
            "session_id": "S-TEST-1",
            "seq": 1,
            "type": "SESSION_START",
            "ts": "2026-12-10T22:30:00+06:00",
            "received_at": "2026-12-10T22:30:00+06:00",
            "config": {
                "night_start": "2026-12-10T22:30:00+06:00",
                "night_end": "2026-12-11T04:00:00+06:00",
                "hold_capacity_per_hour": 1,
                "gap_timeout_ms": 150,
                "accounts": [
                    {"account_id": "A-1", "customer_id": "C-1", "balance": 1000},
                    {"account_id": "A-2", "customer_id": "C-2", "balance": 500},
                ],
                "rules": {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [
                        {
                            "id": "R-1",
                            "priority": 10,
                            "enabled": True,
                            "text": "If the amount is 600 Taka or more, then hold it for the analysts as mule activity, and don't check any further rules."
                        }
                    ],
                },
            },
        }
        r = await client.post("/decide", json=start_ev)
        assert r.status_code == 200

        # Idempotent replay of seq 1
        r2 = await client.post("/decide", json=start_ev)
        assert r2.status_code == 200
        assert r2.json() == r.json()

        # Payload mismatch on seq 1
        bad_start = dict(start_ev)
        bad_start["ts"] = "2026-12-10T22:30:01+06:00"
        r3 = await client.post("/decide", json=bad_start)
        assert r3.status_code == 409
        assert r3.json() == {"error": "PAYLOAD_MISMATCH"}

        # Send seq 3 without seq 2 -> waits 150ms, gives up on seq 2, processes seq 3
        ev3 = {
            "session_id": "S-TEST-1",
            "seq": 3,
            "type": "TRANSFER",
            "ts": "2026-12-10T22:32:00+06:00",
            "received_at": "2026-12-10T22:32:00+06:00",
            "customer": {
                "id": "C-1", "segment": "GENERAL", "age_band": "26-35",
                "account_age_days": 100, "last_active_days": 1,
                "avg_monthly_out": 1000, "home_geo": "Dhaka",
            },
            "account_id": "A-1",
            "amount": 700,
            "rail": "INTERNAL",
            "device_id": "D-1",
            "geo": "Dhaka",
            "counterparty": {"account_id": "A-2", "bank": "Byte City", "name": "B", "first_seen": None},
        }
        r_seq3 = await client.post("/decide", json=ev3)
        assert r_seq3.status_code == 200
        assert r_seq3.json()["decision"] == "HOLD"
        assert r_seq3.json()["balance_after"] == 300

        # Late seq 2 -> STALE_SEQ
        r_seq2 = await client.post("/decide", json={
            "session_id": "S-TEST-1",
            "seq": 2,
            "type": "SIM_SWAP",
            "ts": "2026-12-10T22:31:00+06:00",
            "received_at": "2026-12-10T22:31:00+06:00",
            "customer": ev3["customer"],
        })
        assert r_seq2.status_code == 409
        assert r_seq2.json() == {"error": "STALE_SEQ"}

        # seq 4: ANALYST_VERDICT LEGIT on seq 3 -> credits A-2
        r_seq4 = await client.post("/decide", json={
            "session_id": "S-TEST-1",
            "seq": 4,
            "type": "ANALYST_VERDICT",
            "ts": "2026-12-10T22:33:00+06:00",
            "received_at": "2026-12-10T22:33:00+06:00",
            "ref_seq": 3,
            "verdict": "LEGIT",
        })
        assert r_seq4.status_code == 200

        # seq 5: A-2 sends 1200 (500 + 700 = 1200 available), hits hold_capacity_per_hour=1 -> APPROVE with HOLD_CAPACITY_EXCEEDED
        ev5 = {
            "session_id": "S-TEST-1",
            "seq": 5,
            "type": "BILL_PAY",
            "ts": "2026-12-10T22:34:00+06:00",
            "received_at": "2026-12-10T22:34:00+06:00",
            "customer": {
                "id": "C-2", "segment": "GENERAL", "age_band": "26-35",
                "account_age_days": 100, "last_active_days": 1,
                "avg_monthly_out": 1000, "home_geo": "Dhaka",
            },
            "account_id": "A-2",
            "amount": 1200,
            "biller_category": "ELECTRICITY",
        }
        r_seq5 = await client.post("/decide", json=ev5)
        assert r_seq5.status_code == 200
        assert r_seq5.json()["decision"] == "APPROVE"
        assert r_seq5.json()["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert r_seq5.json()["balance_after"] == 0


def test_compiler_variations():
    r1 = compile_rule_text({
        "id": "R-C1", "priority": 10, "enabled": True,
        "text": 'If it is not the case that the merchant\'s country is none of these: "BD", and the memo contains any of these, ignoring case: "gift", "urgent", then hold it for the analysts as a social engineering scam, and keep checking the rest.'
    })
    assert r1.decision == "HOLD"
    assert r1.reason == "SOCIAL_ENGINEERING_SCAM"
    assert r1.stop is False
    assert r1.when == {
        "all": [
            {"not": {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]}},
            {"fact": "event.memo", "op": "contains_any", "value": ["gift", "urgent"]},
        ]
    }


@pytest.mark.anyio
async def test_concurrency_rush_hour_no_overspend():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/decide", json={
            "session_id": "S-RUSH",
            "seq": 1,
            "type": "SESSION_START",
            "ts": "2026-12-10T22:00:00+06:00",
            "received_at": "2026-12-10T22:00:00+06:00",
            "config": {
                "night_start": "2026-12-10T22:00:00+06:00",
                "night_end": "2026-12-11T04:00:00+06:00",
                "hold_capacity_per_hour": 5,
                "gap_timeout_ms": 1500,
                "accounts": [{"account_id": "A-RUSH", "customer_id": "C-RUSH", "balance": 1000}],
                "rules": {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [],
                },
            },
        })
        assert r.status_code == 200

        cust = {
            "id": "C-RUSH", "segment": "GENERAL", "age_band": "26-35",
            "account_age_days": 100, "last_active_days": 1,
            "avg_monthly_out": 1000, "home_geo": "Dhaka",
        }
        # Send seq 2..11 (10 requests of 300 Taka each = 3000 Taka) in reverse/concurrent order
        async def send_seq(s):
            return s, await client.post("/decide", json={
                "session_id": "S-RUSH",
                "seq": s,
                "type": "BILL_PAY",
                "ts": f"2026-12-10T22:00:{s:02d}+06:00",
                "received_at": f"2026-12-10T22:00:{s:02d}+06:00",
                "customer": cust,
                "account_id": "A-RUSH",
                "amount": 300,
                "biller_category": "ELECTRICITY",
            })

        results = dict(await asyncio.gather(*(send_seq(s) for s in reversed(range(2, 12)))))
        # seq 2,3,4 should APPROVE (balance 700, 400, 100), seq 5..11 should DECLINE INSUFFICIENT_FUNDS (balance 100)
        for s in (2, 3, 4):
            assert results[s].json()["decision"] == "APPROVE"
        for s in range(5, 12):
            assert results[s].json()["decision"] == "DECLINE"
            assert results[s].json()["reason_codes"] == ["INSUFFICIENT_FUNDS"]
            assert results[s].json()["balance_after"] == 100


def _ooo_event(session_id, seq, typ, **kw):
    ts = f"2026-12-10T22:{30 + seq:02d}:00+06:00"
    return {"session_id": session_id, "seq": seq, "type": typ, "ts": ts, "received_at": ts, **kw}


_OOO_CUST = {
    "id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
    "last_active_days": 1, "avg_monthly_out": 100, "home_geo": "Dhaka",
}


async def _start_ooo_session(client, session_id, gap_ms=300):
    cfg = {
        "night_start": "2026-12-10T22:30:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
        "hold_capacity_per_hour": 1, "gap_timeout_ms": gap_ms,
        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}],
        "rules": {"version": "R", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
    }
    r = await client.post("/decide", json=_ooo_event(session_id, 1, "SESSION_START", config=cfg))
    assert r.status_code == 200


@pytest.mark.anyio
async def test_ooo_lost_seq_does_not_drop_waiting_lower_seq():
    """seq 3 lost; 5 arrives before 4. Both must be answered, 4 before 5; 3 becomes stale."""
    sid = "S-OOO-LOST"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _start_ooo_session(client, sid)
        assert (await client.post("/decide", json=_ooo_event(sid, 2, "SIM_SWAP", customer=_OOO_CUST))).status_code == 200

        async def send(seq, delay):
            await asyncio.sleep(delay)
            return await client.post("/decide", json=_ooo_event(sid, seq, "BILL_PAY", customer=_OOO_CUST,
                                                                 account_id="A-1", amount=100 * seq,
                                                                 biller_category="GAS"))

        r5, r4 = await asyncio.gather(send(5, 0), send(4, 0.05))
        assert r4.status_code == 200 and r5.status_code == 200
        # 4 must be applied before 5: 1000 - 400 = 600, then 600 - 500 = 100
        assert r4.json()["balance_after"] == 600
        assert r5.json()["balance_after"] == 100

        late = await client.post("/decide", json=_ooo_event(sid, 3, "SIM_SWAP", customer=_OOO_CUST))
        assert late.status_code == 409 and late.json() == {"error": "STALE_SEQ"}


@pytest.mark.anyio
async def test_ooo_reordered_wave_without_loss():
    sid = "S-OOO-WAVE"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _start_ooo_session(client, sid, gap_ms=1500)

        async def send(seq, delay):
            await asyncio.sleep(delay)
            return seq, await client.post("/decide", json=_ooo_event(sid, seq, "BILL_PAY", customer=_OOO_CUST,
                                                                     account_id="A-1", amount=100,
                                                                     biller_category="GAS"))

        res = dict(await asyncio.gather(*(send(s, i * 0.03) for i, s in enumerate([5, 3, 4, 2]))))
        assert [res[s].json()["balance_after"] for s in (2, 3, 4, 5)] == [900, 800, 700, 600]


def test_unparseable_rule_never_fails_the_ruleset():
    from app.compiler import compile_ruleset
    rs = compile_ruleset({
        "version": "R-X", "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {"id": "R-1", "priority": 1, "enabled": True, "text": "Something nobody can parse at all."},
            {"id": "R-2", "priority": 2, "enabled": True,
             "text": "If the customer's risk score is at least 80, decline it as mule activity, and keep checking the rest."},
        ],
    })
    assert [r.id for r in rs.rules] == ["R-1", "R-2"]
    assert rs.rules[1].when == {"fact": "__unknown__", "op": "gte", "value": 80}


@pytest.mark.anyio
async def test_traffic_log_endpoint(tmp_path, monkeypatch):
    import app.main as main_mod
    monkeypatch.setattr(main_mod, "LOG_PATH", str(tmp_path / "traffic.jsonl"))
    monkeypatch.setattr(main_mod, "LOG_STDOUT", False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        monkeypatch.setattr(main_mod, "LOG_TOKEN", "")
        assert (await client.get("/logs")).status_code == 404  # disabled without a token
        monkeypatch.setattr(main_mod, "LOG_TOKEN", "secret")
        await client.post("/decide", content=b"{bad", headers={"content-type": "application/json"})
        await _start_ooo_session(client, "S-LOG")
        assert (await client.get("/logs?token=wrong")).status_code == 404
        r = await client.get("/logs?token=secret&session_id=S-LOG")
        assert r.status_code == 200
        data = r.json()
        assert data["total"] == 1 and data["entries"][0]["type"] == "SESSION_START"
        assert data["entries"][0]["status"] == 200 and data["entries"][0]["response"]["decision"] == "ACK"
        all_entries = (await client.get("/logs", headers={"x-log-token": "secret"})).json()
        assert all_entries["total"] == 2 and all_entries["entries"][0]["raw"] == "{bad"
        dl = await client.get("/logs/download?token=secret")
        assert dl.status_code == 200 and len(dl.text.strip().splitlines()) == 2


def _norm_cond(c):
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        kids = []
        for x in c[k]:
            n = _norm_cond(x)
            kids += n[k] if k in n else [n]
        if len(kids) == 1:
            return kids[0]
        return {k: sorted(kids, key=lambda z: json.dumps(z, sort_keys=True))}
    if "not" in c:
        return {"not": _norm_cond(c["not"])}
    return {"fact": c["fact"], "op": c["op"], "value": None if c["op"] == "is_missing" else c.get("value")}


@pytest.mark.parametrize("case", json.loads(Path("tests/data/rule_phrasings.json").read_text(encoding="utf-8")))
def test_rule_phrasings(case):
    """Spec-style rule texts (Rule Language §1.7) written independently of the compiler."""
    r = compile_rule_text({"id": "X", "priority": 1, "enabled": True, "text": case["text"]})
    e = case["expected"]
    assert (r.decision, r.reason, r.freeze, r.stop) == (e["decision"], e["reason"], bool(e.get("freeze", False)), e["stop"])
    assert _norm_cond(r.when) == _norm_cond(e["when"])


def _ooo_bill(sid, seq, amount, account_id="A-1"):
    return _ooo_event(sid, seq, "BILL_PAY", customer=_OOO_CUST, account_id=account_id,
                      amount=amount, biller_category="GAS")


@pytest.mark.anyio
async def test_duplicate_arrives_while_original_is_still_waiting():
    """seq 3 sent twice while seq 2 is late: both copies get the same answer, money moves once."""
    sid = "S-DUP-WAIT"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _start_ooo_session(client, sid, gap_ms=1500)

        async def send(seq, amount, delay):
            await asyncio.sleep(delay)
            return await client.post("/decide", json=_ooo_bill(sid, seq, amount))

        a, b, two = await asyncio.gather(send(3, 300, 0), send(3, 300, 0.03), send(2, 100, 0.08))
        assert two.status_code == 200 and two.json()["balance_after"] == 900
        assert a.status_code == b.status_code == 200
        assert a.json() == b.json() and a.json()["balance_after"] == 600


@pytest.mark.anyio
async def test_waiting_lower_seq_that_is_invalid_does_not_block_higher():
    """seq 2 lost; 4 (valid) then 3 (unknown account) arrive. 3 gets 400 and does not take its turn;
    4 is still answered, well inside the 8 s limit."""
    sid = "S-INVALID-WAIT"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _start_ooo_session(client, sid, gap_ms=300)

        async def send(ev, delay):
            await asyncio.sleep(delay)
            t0 = time.perf_counter()
            r = await client.post("/decide", json=ev)
            return r, time.perf_counter() - t0

        (r4, dt4), (r3, _) = await asyncio.gather(
            send(_ooo_bill(sid, 4, 100), 0), send(_ooo_bill(sid, 3, 100, account_id="A-NOPE"), 0.05))
        assert r3.status_code == 400 and r3.json() == {"error": "UNKNOWN_ACCOUNT"}
        assert r4.status_code == 200 and r4.json()["balance_after"] == 900
        assert dt4 < 2.0


@pytest.mark.anyio
async def test_two_gaps_in_a_row():
    """seq 2 and 4 lost; 5 then 3 arrive. 3 runs after 2 is given up, then 5 after 4 is given up."""
    sid = "S-TWO-GAPS"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _start_ooo_session(client, sid, gap_ms=300)

        async def send(seq, delay):
            await asyncio.sleep(delay)
            t0 = time.perf_counter()
            r = await client.post("/decide", json=_ooo_bill(sid, seq, 100 * seq))
            return r, time.perf_counter() - t0

        (r5, dt5), (r3, _) = await asyncio.gather(send(5, 0), send(3, 0.05))
        assert r3.status_code == 200 and r3.json()["balance_after"] == 700   # 1000 - 300
        assert r5.status_code == 200 and r5.json()["balance_after"] == 200   # 700 - 500
        assert dt5 < 1.5
        for lost in (2, 4):
            late = await client.post("/decide", json=_ooo_bill(sid, lost, 100))
            assert late.status_code == 409 and late.json() == {"error": "STALE_SEQ"}


def _bill_event(session_id, seq, amount, received_at=None):
    ev = _ooo_event(session_id, seq, "BILL_PAY", customer=_OOO_CUST, account_id="A-1",
                    amount=amount, biller_category="GAS")
    if received_at:
        ev["received_at"] = received_at
    return ev


async def _start_with_rules(client, session_id, texts, balance=100000):
    cfg = {
        "night_start": "2026-12-10T22:30:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
        "hold_capacity_per_hour": 10, "gap_timeout_ms": 300,
        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": balance}],
        "rules": {"version": "R", "default": {"decision": "APPROVE", "reason": "NONE"},
                  "rules": [{"id": f"R-{i}", "priority": i, "enabled": True, "text": t} for i, t in enumerate(texts, 1)]},
    }
    r = await client.post("/decide", json=_ooo_event(session_id, 1, "SESSION_START", config=cfg))
    assert r.status_code == 200 and r.json()["decision"] == "ACK"


@pytest.mark.anyio
async def test_reason_codes_only_from_rules_with_the_winning_decision():
    texts = [
        "If the amount is 100 Taka or more, then hold it for the analysts as mule activity, and keep checking the rest.",
        "If the amount is 100 Taka or more, then decline it as an account takeover, and keep checking the rest.",
        "If the amount is 100 Taka or more, then approve it as a social engineering scam, and keep checking the rest.",
        "If the amount is 100 Taka or more, then decline it as card testing, and keep checking the rest.",
        "If the amount is 100 Taka or more, then decline it with no fraud reason, and keep checking the rest.",
        "If the amount is 100 Taka or more, then decline it as an account takeover, and keep checking the rest.",
    ]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _start_with_rules(client, "S-REASONS-1", texts)
        body = (await client.post("/decide", json=_bill_event("S-REASONS-1", 2, 500))).json()
        assert body["decision"] == "DECLINE"
        assert body["matched_rules"] == ["R-1", "R-2", "R-3", "R-4", "R-5", "R-6"]  # every match, in order
        assert body["reason_codes"] == ["ACCOUNT_TAKEOVER", "CARD_TESTING"]  # DECLINE rules only, deduplicated

        # HOLD beats APPROVE: the APPROVE rule's reason is left out
        await _start_with_rules(client, "S-REASONS-2", [texts[2], texts[0]])
        body = (await client.post("/decide", json=_bill_event("S-REASONS-2", 2, 500))).json()
        assert body["decision"] == "HOLD" and body["reason_codes"] == ["MULE_ACTIVITY"]

        # Winning rules have only NONE: ["NONE"], even though a losing rule had a reason
        await _start_with_rules(client, "S-REASONS-3", [texts[0], texts[4]])
        body = (await client.post("/decide", json=_bill_event("S-REASONS-3", 2, 500))).json()
        assert body["decision"] == "DECLINE" and body["reason_codes"] == ["NONE"]


@pytest.mark.anyio
async def test_duplicate_may_differ_only_in_received_at():
    rule = "If the amount is 100 Taka or more, then hold it for the analysts as mule activity, and keep checking the rest."
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _start_with_rules(client, "S-DUP-1", [rule], balance=1000)
        first = await client.post("/decide", json=_bill_event("S-DUP-1", 2, 500))
        assert first.status_code == 200 and first.json()["decision"] == "HOLD"

        # Same event, delivered again later: exactly the first answer, no second debit
        again = await client.post("/decide", json=_bill_event("S-DUP-1", 2, 500, received_at="2026-12-10T22:32:09+06:00"))
        assert again.status_code == 200 and again.json() == first.json()

        # The ruleset changes; a duplicate still gets the original answer
        upd = _ooo_event("S-DUP-1", 3, "RULES_UPDATE", rules={
            "version": "R2", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []})
        assert (await client.post("/decide", json=upd)).status_code == 200
        late = await client.post("/decide", json=_bill_event("S-DUP-1", 2, 500, received_at="2026-12-10T22:40:00+06:00"))
        assert late.status_code == 200 and late.json() == first.json()

        # Anything else different is not a duplicate
        other = await client.post("/decide", json=_bill_event("S-DUP-1", 2, 501))
        assert other.status_code == 409 and other.json() == {"error": "PAYLOAD_MISMATCH"}

        # The ledger saw the event once: 1000 - 500 held = 500 left
        nxt = await client.post("/decide", json=_bill_event("S-DUP-1", 4, 1))
        assert nxt.json()["balance_after"] == 499
