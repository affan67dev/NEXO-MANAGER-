"""NEXO Team Room API — private, owner-only meeting room of specialist agents.

Run locally:
    uvicorn team_room_api:app --host 127.0.0.1 --port 8090
then open http://127.0.0.1:8090/team and enter NEXO_TEAM_ROOM_TOKEN.
"""
from __future__ import annotations

import hmac
import os
import threading
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

ENV_FILE = Path.home() / ".nexo.env"
if ENV_FILE.exists():
    load_dotenv(ENV_FILE, override=False)

from services.team_room import team_room

PAGE = Path(__file__).resolve().parent / "web" / "team_room.html"
MIN_TOKEN_LENGTH = 16
MAX_FAILED_ATTEMPTS = 10
FAILED_WINDOW_SECONDS = 15 * 60

_failed_lock = threading.Lock()
_failed: dict[str, list[float]] = {}

app = FastAPI(title="NEXO Team Room", version="1.0", docs_url=None, redoc_url=None, openapi_url=None)


class Turn(BaseModel):
    speaker: str = Field(max_length=80)
    text: str = Field(max_length=4000)


class MeetingRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    agents: list[str] = Field(default_factory=list, max_length=20)
    history: list[Turn] = Field(default_factory=list, max_length=40)
    summarize: bool = True


def _client(request: Request | None) -> str:
    return (request.client.host if request is not None and request.client else "") or "unknown"


def _recent_failures(key: str, now: float) -> list[float]:
    hits = [t for t in _failed.get(key, []) if now - t < FAILED_WINDOW_SECONDS]
    if hits:
        _failed[key] = hits
    else:
        _failed.pop(key, None)
    return hits


def _require_owner(authorization: str | None, request: Request | None = None) -> None:
    key, now = _client(request), time.monotonic()
    with _failed_lock:
        if len(_recent_failures(key, now)) >= MAX_FAILED_ATTEMPTS:
            raise HTTPException(status_code=429, detail="too_many_failed_attempts")
    expected = os.getenv("NEXO_TEAM_ROOM_TOKEN", "").strip()
    if len(expected) < MIN_TOKEN_LENGTH:
        # Disabled unless the owner configured a strong server-side token.
        raise HTTPException(status_code=503, detail="team_room_not_configured")
    supplied = (authorization or "").removeprefix("Bearer ").strip()
    if not supplied or not hmac.compare_digest(supplied.encode(), expected.encode()):
        with _failed_lock:
            if len(_failed) > 10000:
                _failed.clear()
            _failed.setdefault(key, []).append(now)
        raise HTTPException(status_code=401, detail="unauthorized")


@app.get("/team", include_in_schema=False)
def page() -> FileResponse:
    return FileResponse(PAGE, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/api/team/agents")
def agents(request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _require_owner(authorization, request)
    return {
        "chair": {"id": "alex", "label": "ALEX (Chair)"},
        "agents": [{**a.public(), "model": team_room.model_label(a.family)} for a in team_room.agents],
    }


@app.post("/api/team/meeting")
def meeting(payload: MeetingRequest, request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _require_owner(authorization, request)
    try:
        return team_room.meeting(
            payload.message,
            agent_ids=payload.agents,
            history=[t.model_dump() for t in payload.history],
            summarize=payload.summarize,
        )
    except ValueError:
        raise HTTPException(status_code=422, detail="empty_message")
    except RuntimeError as exc:
        # e.g. llm_api_key_not_configured — surfaced honestly, never faked.
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "nexo-team-room"}
