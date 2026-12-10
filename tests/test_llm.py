import asyncio
import json
import time

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

import app.llm as llm
from app.compiler import LLM_OVERRIDES
from app.main import app

UNCERTAIN = "If the customer's risk score is at least 80, decline it as mule activity, and keep checking the rest."
CERTAIN = "If the amount is 600 Taka or more, then hold it for the analysts as mule activity, and don't check any further rules."
LLM_RULE = {"when": {"fact": "event.amount", "op": "gte", "value": 80}, "decision": "DECLINE",
            "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}


@pytest.fixture
def fake_llm(monkeypatch):
    calls = []
    state = {"reply": json.dumps(LLM_RULE), "delay": 0.0, "status": 200}

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body["messages"][-1]["content"])
        if state["delay"]:
            await asyncio.sleep(state["delay"])
        return httpx.Response(state["status"], json={"choices": [{"message": {"content": state["reply"]}}]})

    monkeypatch.setattr(llm, "API_KEY", "test-key")
    monkeypatch.setattr(llm, "MODE", "fallback")
    monkeypatch.setattr(llm, "BUDGET_S", 1.0)
    monkeypatch.setattr(llm, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    LLM_OVERRIDES.clear()
    llm._FAILED.clear()
    yield calls, state
    LLM_OVERRIDES.clear()
    llm._FAILED.clear()


def _start(sid, texts):
    return {
        "session_id": sid, "seq": 1, "type": "SESSION_START",
        "ts": "2026-12-10T22:30:00+06:00", "received_at": "2026-12-10T22:30:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:30:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5, "gap_timeout_ms": 1500,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}],
            "rules": {"version": "R", "default": {"decision": "APPROVE", "reason": "NONE"},
                      "rules": [{"id": f"R-{i}", "priority": i, "enabled": True, "text": t} for i, t in enumerate(texts)]},
        },
    }


def _bill(sid, seq, amount):
    ts = f"2026-12-10T22:{30 + seq:02d}:00+06:00"
    return {"session_id": sid, "seq": seq, "type": "BILL_PAY", "ts": ts, "received_at": ts,
            "customer": {"id": "C-1", "segment": "GENERAL", "age_band": "26-35", "account_age_days": 100,
                         "last_active_days": 1, "avg_monthly_out": 1000, "home_geo": "Dhaka"},
            "account_id": "A-1", "amount": amount, "biller_category": "GAS"}


@pytest.mark.anyio
async def test_only_uncertain_rules_go_to_llm_and_result_is_used(fake_llm):
    calls, _ = fake_llm
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/decide", json=_start("S-LLM-1", [UNCERTAIN, CERTAIN]))
        assert r.status_code == 200
        assert len(calls) == 1 and UNCERTAIN in calls[0]
        r = await c.post("/decide", json=_bill("S-LLM-1", 2, 100))
        body = r.json()
        assert body["decision"] == "DECLINE" and body["matched_rules"] == ["R-0"]
        # cached: a second night with the same text makes no new call
        await c.post("/decide", json=_start("S-LLM-2", [UNCERTAIN]))
        assert len(calls) == 1


@pytest.mark.anyio
async def test_bad_llm_output_keeps_deterministic_rule(fake_llm):
    calls, state = fake_llm
    state["reply"] = '{"when": {"fact": "event.amount", "op": "approximately", "value": 80}, "decision": "DECLINE"}'
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.post("/decide", json=_start("S-LLM-3", [UNCERTAIN]))
        body = (await c.post("/decide", json=_bill("S-LLM-3", 2, 100))).json()
        assert body["decision"] == "APPROVE" and body["matched_rules"] == []  # unknown fact never matches
    assert UNCERTAIN not in LLM_OVERRIDES


@pytest.mark.anyio
async def test_slow_llm_is_cut_off_by_budget(fake_llm):
    _, state = fake_llm
    state["delay"] = 3.0
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        t0 = time.perf_counter()
        r = await c.post("/decide", json=_start("S-LLM-4", [UNCERTAIN]))
        assert r.status_code == 200 and time.perf_counter() - t0 < 2.0


def test_validation_maps_undefined_names_to_missing():
    rule = llm.validate({"when": {"all": [{"fact": "f.card_count_45m", "op": "gte", "value": 3},
                                          {"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"}]},
                         "decision": "hold", "reason": "card_testing", "freeze": True, "stop": False})
    assert rule["when"]["all"][0]["fact"] == "__unknown__"
    assert rule["decision"] == "HOLD" and rule["freeze"] is False  # freeze only on DECLINE
    with pytest.raises(ValueError):
        llm.validate({"when": {"fact": "event.amount", "op": "gte", "value": "80"}, "decision": "DECLINE",
                      "reason": "NONE", "freeze": False, "stop": True})


def test_extract_json_from_fenced_reply():
    assert llm._extract_json('Here:\n```json\n{"a": {"b": "}"}}\n```') == {"a": {"b": "}"}}
