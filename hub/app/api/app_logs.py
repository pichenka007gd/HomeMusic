"""Application logs sent by the phone (Settings → «Отправлять логи на сервер»).

The app keeps its log in a file for a week and uploads the new tail once a day over Wi-Fi, right after an error,
and on demand: the admin asks for a user's log (`POST /api/app-logs/{user_id}/request`), the Hub pushes an SSE
event to the phone, and the phone sends its tail at once. The Hub appends each entry as one JSONL line under
`/data/app-logs/<user id>.jsonl`, keeping two generations of at most 20 MiB.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import admin_user, current_user
from app.config import get_settings
from app.db import get_session
from app.events import bus
from app.models import User

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/app-logs", tags=["app-logs"])

MAX_ENTRIES = 2000
MAX_ENTRY_BYTES = 16 * 1024
MAX_FILE_BYTES = 20 * 1024 * 1024


class AppLogIn(BaseModel):
    """One upload: the app's name and version, the new log lines and the admin request it answers."""

    device: str | None = Field(default=None, max_length=120)
    version: str | None = Field(default=None, max_length=64)
    entries: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_ENTRIES)
    request: str | None = Field(default=None, max_length=64)


def _dir() -> Path:
    path = get_settings().data_dir / "app-logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _request_path(user_id: int) -> Path:
    path = _dir() / "requests"
    path.mkdir(parents=True, exist_ok=True)
    return path / f"{user_id}.json"


def _append(path: Path, lines: list[str]) -> None:
    """Appends to the user's file, rolling the previous generation over at the size cap."""
    data = "".join(line + "\n" for line in lines).encode()
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    if size + len(data) > MAX_FILE_BYTES:
        os.replace(path, path.with_suffix(".1.jsonl"))
        size = 0
    with path.open("ab") as f:
        f.write(data)


def _answered(user_id: int, request: str | None) -> bool:
    """Clears the admin's request the upload answers; false when it answers nothing."""
    if not request:
        return False
    path = _request_path(user_id)
    try:
        pending = json.loads(path.read_text(encoding="utf-8")).get("id")
    except (OSError, ValueError):
        return False
    if pending != request:
        return False
    path.unlink(missing_ok=True)
    return True


@router.post("")
async def upload(body: AppLogIn, user: User = Depends(current_user)) -> dict[str, Any]:
    answered = await asyncio.to_thread(_answered, user.id, body.request)
    if not body.entries:
        return {"accepted": 0, "answered": answered}
    now = datetime.now(UTC).isoformat()
    lines: list[str] = []
    for entry in body.entries:
        record = {**entry, "user_id": user.id, "received_at": now}
        if body.device:
            record.setdefault("device", body.device)
        if body.version:
            record.setdefault("version", body.version)
        line = json.dumps(record, ensure_ascii=False)
        if len(line.encode()) > MAX_ENTRY_BYTES:
            line = line[:MAX_ENTRY_BYTES]
        lines.append(line)
    path = _dir() / f"{user.id}.jsonl"
    await asyncio.to_thread(_append, path, lines)
    log.info("app logs: %s entries from %s (user %s)", len(lines), body.device or "?", user.nd_username)
    return {"accepted": len(lines), "answered": answered}


@router.get("/request")
async def pending_request(user: User = Depends(current_user)) -> dict[str, Any]:
    """Whether the admin asked for this user's log; the app adds the id to its upload."""
    path = _request_path(user.id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"pending": False}
    return {"pending": True, "id": data.get("id"), "requested_at": data.get("requested_at")}


@router.post("/{user_id}/request")
async def request_logs(user_id: int, admin: User = Depends(admin_user),
                       s: AsyncSession = Depends(get_session, scope="function")) -> dict[str, Any]:
    """Asks a phone for its log right now: an SSE event when it is open, the next poll otherwise."""
    target = await s.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    request_id = uuid.uuid4().hex
    payload = {"id": request_id, "requested_at": datetime.now(UTC).isoformat(), "by": admin.id}
    await asyncio.to_thread(_request_path(user_id).write_text, json.dumps(payload), "utf-8")
    bus.publish(user_id, "app-logs", {"request": request_id})
    online = bus.online(user_id)
    log.info("app logs requested from user %s by %s (online: %s)", user_id, admin.nd_username, online)
    return {"requested": request_id, "user_id": user_id, "online": online}


@router.get("/{user_id}")
async def read(user_id: int, tail: int = Query(500, ge=1, le=5000), _: User = Depends(admin_user)) -> dict[str, Any]:
    """The last `tail` entries of a user's log; the admin page reads them for troubleshooting."""
    path = _dir() / f"{user_id}.jsonl"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Логов нет")
    lines = (await asyncio.to_thread(path.read_text, encoding="utf-8", errors="replace")).splitlines()[-tail:]
    entries = []
    for line in lines:
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            entries.append({"raw": line})
    return {"user_id": user_id, "entries": entries}
