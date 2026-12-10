from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse

from app import llm
from app.models import ValidationError, validate_event
from app.session import SessionManager

# ---------------------------------------------------------------------------
# Keep-awake: free hosting (Render free tier) sleeps after ~15 min without inbound
# traffic and a cold start can exceed the grader's 8 s per-request limit. While the
# service is up, ping our own public /health so it never goes idle.
#   KEEPALIVE_URL        - base URL to ping (default: RENDER_EXTERNAL_URL, set by Render)
#   KEEPALIVE_INTERVAL_S - seconds between pings (default 600); 0 disables
# ---------------------------------------------------------------------------
KEEPALIVE_URL = (os.environ.get("KEEPALIVE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
KEEPALIVE_INTERVAL_S = float(os.environ.get("KEEPALIVE_INTERVAL_S", "600"))
_keepalive_state: dict[str, Any] = {"running": False, "last_ping": None, "last_status": None, "pings": 0}


async def _keepalive_loop(url: str, interval: float) -> None:
    import httpx

    async with httpx.AsyncClient(timeout=20) as client:
        while True:
            await asyncio.sleep(interval)
            try:
                r = await client.get(f"{url}/health")
                _keepalive_state.update(last_ping=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                        last_status=r.status_code, pings=_keepalive_state["pings"] + 1)
                print(f"KEEPALIVE {r.status_code}", flush=True)
            except Exception as e:  # never let the pinger die
                print(f"KEEPALIVE error {type(e).__name__}: {e}", flush=True)


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    task = None
    if KEEPALIVE_URL and KEEPALIVE_INTERVAL_S > 0:
        task = asyncio.create_task(_keepalive_loop(KEEPALIVE_URL, KEEPALIVE_INTERVAL_S))
        _keepalive_state["running"] = True
        print(f"KEEPALIVE every {KEEPALIVE_INTERVAL_S:.0f}s -> {KEEPALIVE_URL}/health", flush=True)
    try:
        yield
    finally:
        if task is not None:
            task.cancel()


app = FastAPI(title="Night Watch Rule Engine", lifespan=lifespan)
manager = SessionManager()

# ---------------------------------------------------------------------------
# Traffic log: one JSON line per /decide call (request, response, status, latency).
#   * stdout  -> visible in the hosting provider's log stream
#   * file    -> TRAFFIC_LOG_PATH (default /tmp/nightwatch_traffic.jsonl), readable
#                through GET /logs and GET /logs/download when LOG_TOKEN is set.
# The file lives on the instance disk: it is reset when the service restarts/redeploys.
# ---------------------------------------------------------------------------
LOG_PATH = os.environ.get("TRAFFIC_LOG_PATH", "/tmp/nightwatch_traffic.jsonl")
LOG_TOKEN = os.environ.get("LOG_TOKEN", "")
LOG_STDOUT = os.environ.get("LOG_STDOUT", "1") != "0"
_MAX_RAW = 20000


def _log_traffic(record: dict[str, Any]) -> None:
    try:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return
    if LOG_STDOUT:
        try:
            print("TRAFFIC " + line, file=sys.stdout, flush=True)
        except Exception:
            pass
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _authorised(request: Request) -> bool:
    if not LOG_TOKEN:
        return False
    supplied = request.query_params.get("token") or request.headers.get("x-log-token", "")
    return supplied == LOG_TOKEN


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse(status_code=200, content={"status": "ok"})


@app.get("/keepalive")
async def keepalive_status() -> JSONResponse:
    return JSONResponse(content={"interval_s": KEEPALIVE_INTERVAL_S, **_keepalive_state})


@app.get("/llm/status")
async def llm_status(request: Request) -> JSONResponse:
    """LLM fallback configuration and cache (no secrets). Needs ?token=<LOG_TOKEN>."""
    if not _authorised(request):
        return JSONResponse(status_code=404, content={"error": "NOT_FOUND"})
    from app.compiler import LLM_OVERRIDES
    return JSONResponse(content={
        "enabled": llm.enabled(), "mode": llm.MODE, "pool": llm.pool_status(), "concurrency": llm.CONCURRENCY,
        "budget_s": llm.BUDGET_S, "translated": len(LLM_OVERRIDES), "failed": len(llm._FAILED),
        "rules": [{"text": t, "rule": r} for t, r in LLM_OVERRIDES.items()],
    })


@app.post("/decide")
async def decide(request: Request) -> JSONResponse:
    t0 = time.perf_counter()
    arrived = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    raw = b""
    event: Any = None
    status = 500
    body: dict[str, Any] = {}
    try:
        try:
            raw = await request.body()
            event = json.loads(raw)
        except Exception:
            status, body = 400, {"error": "MALFORMED_JSON"}
            return JSONResponse(status_code=status, content=body)

        try:
            validate_event(event)
        except ValidationError as ve:
            status, body = ve.status, {"error": ve.code}
            return JSONResponse(status_code=status, content=body)

        # LLM fallback for rule texts the deterministic compiler is unsure about. Runs before the
        # event waits for its turn, so it overlaps with out-of-order waiting. Bounded by LLM_BUDGET_S.
        if event.get("type") in ("SESSION_START", "RULES_UPDATE") and llm.enabled():
            rules_obj = event["config"].get("rules") if event["type"] == "SESSION_START" else event.get("rules")
            await llm.prepare_ruleset(rules_obj)

        status, body = await manager.handle_event(event)
        return JSONResponse(status_code=status, content=body)
    finally:
        record: dict[str, Any] = {
            "arrived": arrived,
            "ms": round((time.perf_counter() - t0) * 1000, 1),
            "status": status,
            "response": body,
        }
        if isinstance(event, dict):
            record["session_id"] = event.get("session_id")
            record["seq"] = event.get("seq")
            record["type"] = event.get("type")
            record["request"] = event
        else:
            record["raw"] = raw[:_MAX_RAW].decode("utf-8", errors="replace")
        _log_traffic(record)


@app.get("/logs")
async def logs(request: Request, session_id: Optional[str] = None, limit: int = 500, offset: int = 0) -> JSONResponse:
    """Recent traffic, newest last. Filter by session_id. Needs ?token=<LOG_TOKEN>."""
    if not _authorised(request):
        return JSONResponse(status_code=404, content={"error": "NOT_FOUND"})
    entries: list[Any] = []
    try:
        with open(LOG_PATH, encoding="utf-8") as fh:
            for line in fh:
                if session_id is not None and f'"session_id":{json.dumps(session_id, ensure_ascii=False)}' not in line:
                    continue
                entries.append(line)
    except FileNotFoundError:
        pass
    total = len(entries)
    limit = max(1, min(limit, 5000))
    end = total - max(0, offset)
    chosen = entries[max(0, end - limit):max(0, end)]
    sessions: dict[str, int] = {}
    out = []
    for line in chosen:
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    if session_id is None:
        try:
            with open(LOG_PATH, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        sid = json.loads(line).get("session_id")
                    except Exception:
                        continue
                    if sid is not None:
                        sessions[sid] = sessions.get(sid, 0) + 1
        except FileNotFoundError:
            pass
    return JSONResponse(content={"total": total, "returned": len(out), "sessions": sessions, "entries": out})


@app.get("/logs/download")
async def logs_download(request: Request):
    """The whole traffic log as JSON lines. Needs ?token=<LOG_TOKEN>."""
    if not _authorised(request) or not os.path.exists(LOG_PATH):
        return JSONResponse(status_code=404, content={"error": "NOT_FOUND"})
    return FileResponse(LOG_PATH, media_type="application/x-ndjson", filename="nightwatch_traffic.jsonl")
