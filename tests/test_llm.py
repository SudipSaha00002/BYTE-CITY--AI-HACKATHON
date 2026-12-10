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
    llm._reset_pool()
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


def _pool_client(monkeypatch, models, handler):
    """Pool of the given model names, all served by handler(model, body) -> httpx.Response."""
    async def h(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return await handler(body["model"], body)
    monkeypatch.setattr(llm, "API_KEY", "test-key")
    monkeypatch.setattr(llm, "POOL", [llm._Backend(m) for m in models])
    monkeypatch.setattr(llm, "_client", httpx.AsyncClient(transport=httpx.MockTransport(h)))
    LLM_OVERRIDES.clear()
    llm._FAILED.clear()


def _ok():
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(LLM_RULE)}}]})


@pytest.mark.anyio
async def test_rate_limited_model_hands_rule_to_next_model(monkeypatch):
    seen = []

    async def handler(model, body):
        seen.append(model)
        if model == "m1":
            return httpx.Response(429, text='{"error":"Rate limit reached. Please try again in 16.5s."}')
        return _ok()

    _pool_client(monkeypatch, ["m1", "m2"], handler)
    assert await llm._translate_once(UNCERTAIN) == LLM_RULE
    assert seen == ["m1", "m2"]
    assert llm.POOL[0].cool_until - time.monotonic() > 15  # m1 cools for the time the API asked
    assert UNCERTAIN not in llm._FAILED
    LLM_OVERRIDES.clear()


@pytest.mark.anyio
async def test_rule_blocked_only_by_rate_limits_is_retried_later(monkeypatch):
    state = {"status": 429}

    async def handler(model, body):
        if state["status"] == 429:
            return httpx.Response(429, headers={"retry-after": "30"}, text="slow down")
        return _ok()

    _pool_client(monkeypatch, ["m1", "m2"], handler)
    monkeypatch.setattr(llm, "WAIT_S", 0.0)
    assert await llm._translate_once(UNCERTAIN) is None
    assert UNCERTAIN not in llm._FAILED  # not given up on
    state["status"] = 200
    llm._reset_pool()  # cooldown over
    assert await llm._translate_once(UNCERTAIN) == LLM_RULE
    LLM_OVERRIDES.clear()


@pytest.mark.anyio
async def test_bad_reply_is_retried_on_another_model_then_given_up(monkeypatch):
    seen = []

    async def handler(model, body):
        seen.append(model)
        content = "not json" if model != "m3" else json.dumps(LLM_RULE)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    _pool_client(monkeypatch, ["m1", "m2", "m3"], handler)
    assert await llm._translate_once(UNCERTAIN) == LLM_RULE
    assert seen == ["m1", "m2", "m3"]
    LLM_OVERRIDES.clear()

    _pool_client(monkeypatch, ["m1", "m2"], handler)
    assert await llm._translate_once(UNCERTAIN) is None
    assert UNCERTAIN in llm._FAILED  # every model tried: final
    llm._FAILED.clear()


@pytest.mark.anyio
async def test_at_most_two_requests_in_flight(monkeypatch):
    live = {"now": 0, "max": 0}

    async def handler(model, body):
        live["now"] += 1
        live["max"] = max(live["max"], live["now"])
        await asyncio.sleep(0.05)
        live["now"] -= 1
        return _ok()

    _pool_client(monkeypatch, ["m1", "m2", "m3", "m4"], handler)
    texts = [f"{UNCERTAIN} #{i}" for i in range(6)]
    await asyncio.gather(*(llm._translate_once(t) for t in texts))
    assert live["max"] == 2
    assert all(t in LLM_OVERRIDES for t in texts)
    LLM_OVERRIDES.clear()


def test_retry_after_parsing():
    assert llm._retry_after(httpx.Response(429, headers={"retry-after": "7"})) == 7.0
    assert llm._retry_after(httpx.Response(429, text="Please try again in 1m2.5s.")) == 62.5
    assert llm._retry_after(httpx.Response(429, text="Please try again in 960ms.")) == 0.96
    assert llm._retry_after(httpx.Response(429, text='[{"error": {"details": [{"retryDelay": "17s"}]}}]')) == 17.0
    assert llm._retry_after(httpx.Response(429, text="busy")) == 20.0
