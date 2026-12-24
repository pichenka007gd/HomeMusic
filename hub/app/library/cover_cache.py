"""On-disk cache of Navidrome covers: every list and every player open asks for the same album picture, and Navidrome
is slow when its library disk is busy (and the same cover may be asked for by several clients at once)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from app.config import get_settings

MAX_FILES = 4000  # prune the oldest quarter when the folder grows past this


def _path(cover_id: str, size: int | None) -> Path:
    digest = hashlib.sha1(f"{cover_id}|{'' if size is None else size}".encode()).hexdigest()
    return get_settings().data_dir / "covers" / f"{digest}.img"


def kind_of(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"GIF8":
        return "image/gif"
    if data[4:8] == b"ftyp" and b"avif" in data[8:16]:
        return "image/avif"
    return None


def read(cover_id: str, size: int | None) -> tuple[bytes, str] | None:
    p = _path(cover_id, size)
    try:
        if not p.is_file():
            return None
        data = p.read_bytes()
    except OSError:
        return None
    kind = kind_of(data)
    if not kind:
        return None
    try:
        os.utime(p)  # in use: not the first to be pruned
    except OSError:
        pass
    return data, kind


def write(cover_id: str, size: int | None, data: bytes) -> None:
    p = _path(cover_id, size)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(p)
        _prune(p.parent)
    except OSError:
        pass


def _prune(folder: Path) -> None:
    try:
        files = sorted(folder.iterdir(), key=lambda f: f.stat().st_mtime)
    except OSError:
        return
    if len(files) <= MAX_FILES:
        return
    for f in files[: len(files) - MAX_FILES * 3 // 4]:
        try:
            f.unlink()
        except OSError:
            pass
