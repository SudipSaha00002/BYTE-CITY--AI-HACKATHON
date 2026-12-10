from __future__ import annotations

import json
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.models import ValidationError, validate_event
from app.session import SessionManager

app = FastAPI(title="Night Watch Rule Engine")
manager = SessionManager()


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse(status_code=200, content={"status": "ok"})


@app.post("/decide")
async def decide(request: Request) -> JSONResponse:
    try:
        raw = await request.body()
        event = json.loads(raw)
    except Exception:
        return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})

    try:
        validate_event(event)
    except ValidationError as ve:
        return JSONResponse(status_code=ve.status, content={"error": ve.code})

    status, body = await manager.handle_event(event)
    return JSONResponse(status_code=status, content=body)
