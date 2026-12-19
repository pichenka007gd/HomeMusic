"""Application logs sent by the phone (Settings → «Отправлять логи на сервер»).

The app keeps its log in a file for a week and uploads the new tail once a day over Wi-Fi; the Hub appends each
entry as one JSONL line under `/data/app-logs/<user id>.jsonl`, keeping two generations of at most 20 MiB.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.auth import admin_user, current_user
from app.config import get_settings
from app.models import User

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/app-logs", tags=["app-logs"])

MAX_ENTRIES = 2000
MAX_ENTRY_BYTES = 16 * 1024
MAX_FILE_BYTES = 20 * 1024 * 1024


class AppLogIn(BaseModel):
    """One upload: the app's name and version, then the new log lines."""

    device: str | None = Field(default=None, max_length=120)
    version: str | None = Field(default=None, max_length=64)
    entries: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_ENTRIES)


def _dir() -> Path:
    path = get_settings().data_dir / "app-logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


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


@router.post("")
async def upload(body: AppLogIn, user: User = Depends(current_user)) -> dict[str, Any]:
    if not body.entries:
        return {"accepted": 0}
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
    return {"accepted": len(lines)}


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
