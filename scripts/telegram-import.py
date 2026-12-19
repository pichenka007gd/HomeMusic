"""Adopt the Telegram FLAC archive into the library (run inside the hub container).

    docker exec -i homemusic_hub python - < scripts/telegram-import.py     # LIMIT=5 for a dry run

A file whose recording the library already has as FLAC is dropped; a file that replaces a lossy copy goes through
`replace_lossy` (same Navidrome ID, backup kept); everything else is imported as a new track with its own tags and
embedded cover. The source folder is emptied as it goes, so a rerun continues where it stopped.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

from sqlalchemy import select

from app.config import get_settings
from app.db import init_engine, session_scope
from app.jobs.downloads import enqueue_scan
from app.jobs.queue import notify
from app.library import tagger
from app.library.flac_upgrade import _LOSSY, replace_lossy
from app.library.importer import ImportSpec, import_file, staging_dir_for
from app.library.probe import probe
from app.matching.normalize import fingerprint
from app.models import Track

ROOT = Path(os.environ.get("SOURCE_DIR", "/music/telegram-flac"))
LIMIT = int(os.environ.get("LIMIT", "0"))


def manifest() -> dict[int, dict]:
    path = ROOT / "manifest.jsonl"
    rows = {}
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                row = json.loads(line)
                rows[int(row["message_id"])] = row
            except (ValueError, KeyError):
                continue
    return rows


def year_of(value: str | None) -> int | None:
    head = (value or "")[:4]
    return int(head) if head.isdigit() else None


async def main() -> None:
    init_engine()
    rows = manifest()
    files = sorted(ROOT.glob("*.flac"))
    if LIMIT:
        files = files[:LIMIT]
    seen: set[str] = set()
    stats: dict[str, int] = {}

    def count(key: str) -> None:
        stats[key] = stats.get(key, 0) + 1

    for i, path in enumerate(files, 1):
        try:
            tags = await asyncio.to_thread(tagger.read_tag_fields, path)
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the import
            count("unreadable")
            print(f"unreadable {path.name}: {type(e).__name__}: {e}", flush=True)
            continue
        try:
            message_id = int(path.name.split(" ")[0])
        except ValueError:
            message_id = 0
        fallback = rows.get(message_id, {})
        artist = (tags.get("artist") or fallback.get("performer") or "").strip()
        title = (tags.get("title") or fallback.get("title") or "").strip()
        if not artist or not title:
            count("no tags")
            continue
        fp = fingerprint(artist, title)
        if fp in seen:
            count("duplicate in archive")
            path.unlink(missing_ok=True)
            continue
        seen.add(fp)

        async with session_scope() as s:
            existing = list(await s.scalars(select(Track).where(Track.fingerprint == fp)))
        if any(t.codec == "flac" for t in existing):
            count("already flac")
            path.unlink(missing_ok=True)
            continue
        lossy = next((t for t in existing if t.codec in _LOSSY), None)
        if lossy is not None:
            staged = staging_dir_for("telegram", lossy.id) / "candidate.flac"
            await asyncio.to_thread(shutil.copyfile, path, staged)
            try:
                await replace_lossy(lossy.id, staged, delete_identical=False)
            except Exception as e:  # noqa: BLE001 - keep the file for a retry
                count("upgrade failed")
                print(f"upgrade failed {path.name}: {type(e).__name__}: {e}", flush=True)
                continue
            finally:
                staged.unlink(missing_ok=True)
            count("upgraded")
            path.unlink(missing_ok=True)
        else:
            cover = await asyncio.to_thread(tagger.read_cover, path)
            info = await probe(path)
            spec = ImportSpec(
                artist=artist, title=title, album=tags.get("album"),
                album_artist=tags.get("album_artist") or artist,
                year=year_of(tags.get("date")), track_no=tags.get("track_no"), disc_no=tags.get("disc_no"),
                genre=tags.get("genre"), isrc=tags.get("isrc"), explicit=tags.get("explicit"),
                duration_s=round(info.duration_s), codec=info.codec or "flac", bitrate_kbps=info.bitrate_kbps,
                cover=cover, source="telegram",
            )
            try:
                async with session_scope() as s:
                    await import_file(s, path, spec)
            except Exception as e:  # noqa: BLE001
                count("import failed")
                print(f"import failed {path.name}: {type(e).__name__}: {e}", flush=True)
                continue
            count("new")
        if i % 25 == 0:
            print(i, stats, flush=True)

    print("done", stats, flush=True)
    if not LIMIT:
        async with session_scope() as s:
            await enqueue_scan(s)
        notify()
        print("navidrome scan queued", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
