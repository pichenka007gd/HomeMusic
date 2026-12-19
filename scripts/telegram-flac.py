"""Download every FLAC posted in a Telegram channel through the telegram-mcp account (read-only).

    python scripts/telegram-flac.py scan   @TheBestMusicGroup
    python scripts/telegram-flac.py fetch  @TheBestMusicGroup /run/media/.../HomeMusic/telegram-flac

Credentials come from /opt/telegram-mcp/.env (the same account the MCP uses); the SOCKS proxy is required because
Telegram is blocked on this network. `fetch` resumes: a file already on disk with the right size is skipped, and a
manifest.jsonl records every message id it handled.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeFilename

ENV = Path("/opt/telegram-mcp/.env")


def env() -> dict[str, str]:
    out = {}
    for line in ENV.read_text().splitlines():
        if line.startswith("TELEGRAM_") and "=" in line:
            key, _, value = line.partition("=")
            out[key] = value.strip().strip('"').strip("'")
    return out


def filename_of(message) -> str:
    for attr in message.document.attributes:
        if isinstance(attr, DocumentAttributeFilename):
            return attr.file_name
    return f"{message.id}.bin"


def is_flac(message) -> bool:
    doc = message.document
    return bool(doc) and (doc.mime_type == "audio/flac" or filename_of(message).lower().endswith(".flac"))


def audio_tags(message) -> dict:
    for attr in message.document.attributes:
        if isinstance(attr, DocumentAttributeAudio):
            return {"title": attr.title, "performer": attr.performer, "duration_s": attr.duration}
    return {}


async def client() -> TelegramClient:
    e = env()
    # Telegram is blocked directly on this network: the MCP's SOCKS proxy (systemd unit defaults) is mandatory.
    proxy = {"proxy_type": e.get("TELEGRAM_PROXY_TYPE", "socks5"),
             "addr": e.get("TELEGRAM_PROXY_HOST", "127.0.0.1"),
             "port": int(e.get("TELEGRAM_PROXY_PORT", "10808")), "rdns": True}
    c = TelegramClient(StringSession(e["TELEGRAM_SESSION_STRING"]), int(e["TELEGRAM_API_ID"]),
                       e["TELEGRAM_API_HASH"], proxy=proxy, timeout=20, use_ipv6=False, connection_retries=2, request_retries=3)
    await c.connect()
    if not await c.is_user_authorized():
        raise SystemExit("Telegram session is not authorized")
    return c


async def scan(chat: str) -> None:
    c = await client()
    try:
        entity = await c.get_entity(chat)
        count = total = 0
        first = last = None
        async for m in c.iter_messages(entity, reverse=True):
            if not is_flac(m):
                continue
            count += 1
            total += m.document.size
            tags = audio_tags(m)
            first = first or (m.id, tags, filename_of(m))
            last = (m.id, tags, filename_of(m))
        print(json.dumps({"chat": chat, "flac_messages": count, "total_mib": round(total / 2**20, 1),
                          "first": first, "last": last}, ensure_ascii=False, indent=1))
    finally:
        await c.disconnect()


async def fetch(chat: str, target: Path, workers: int = 4) -> None:
    target.mkdir(parents=True, exist_ok=True)
    manifest = target / "manifest.jsonl"
    done: set[int] = set()
    if manifest.exists():
        for line in manifest.read_text().splitlines():
            try:
                done.add(int(json.loads(line)["message_id"]))
            except (ValueError, KeyError):
                continue
    c = await client()
    stats = {"saved": 0, "skipped": 0, "failed": 0}
    lock = asyncio.Lock()
    try:
        entity = await c.get_entity(chat)
        items = [m async for m in c.iter_messages(entity, reverse=True) if is_flac(m) and m.id not in done]
        print(f"queued {len(items)} files, already done {len(done)}", flush=True)
        sem = asyncio.Semaphore(workers)

        async def one(m) -> None:
            async with sem:
                name = filename_of(m).replace("/", "_")
                dest = target / f"{m.id} - {name}"
                if dest.exists() and dest.stat().st_size == m.document.size:
                    stats["skipped"] += 1
                else:
                    part = dest.with_suffix(dest.suffix + ".part")
                    try:
                        await c.download_media(m, file=str(part))
                        os.replace(part, dest)
                        stats["saved"] += 1
                    except Exception as e:  # noqa: BLE001 - one bad file must not stop the archive
                        part.unlink(missing_ok=True)
                        stats["failed"] += 1
                        print(f"failed {m.id}: {type(e).__name__}: {e}", flush=True)
                        return
                async with lock:
                    with manifest.open("a") as f:
                        f.write(json.dumps({"message_id": m.id, "file": dest.name, "size": m.document.size,
                                            "date": m.date.isoformat(), "caption": m.message or "",
                                            **audio_tags(m)}, ensure_ascii=False) + "\n")
                    if (stats["saved"] + stats["skipped"]) % 25 == 0:
                        print(f"saved {stats['saved']} skipped {stats['skipped']} failed {stats['failed']}",
                              flush=True)

        await asyncio.gather(*(one(m) for m in items))
    finally:
        await c.disconnect()
    print(f"done: saved {stats['saved']}, skipped {stats['skipped']}, failed {stats['failed']}", flush=True)


def main() -> None:
    if len(sys.argv) < 3 or sys.argv[1] not in ("scan", "fetch"):
        raise SystemExit("usage: telegram-flac.py scan <chat> | fetch <chat> <target_dir> [workers]")
    if sys.argv[1] == "scan":
        asyncio.run(scan(sys.argv[2]))
    else:
        asyncio.run(fetch(sys.argv[2], Path(sys.argv[3]), int(sys.argv[4]) if len(sys.argv) > 4 else 4))


if __name__ == "__main__":
    main()
