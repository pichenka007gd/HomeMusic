"""One low-priority FLAC job after a signed-in listener starts a track."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert

from app.catalog.models import split_ref
from app.config import get_settings
from app.db import session_scope
from app.jobs.downloads import (
    DownloadCancelled,
    meta_from_catalog,
    query_from_track,
    soulseek_attempts,
    soulseek_candidates,
    try_candidates,
    update_item,
)
from app.jobs.queue import enqueue, handler, notify
from app.library.importer import cleanup_dir, staging_dir_for
from app.library.owned import find_existing
from app.matching.select import needs_uncensored, trusted_original
from app.models import CatalogCache, DownloadBatch, DownloadItem, Job, Track, utcnow
from app.providers.base import Candidate, TrackQuery
from app.providers.soulseek import SoulseekProvider
from app.services import svc

KIND = "playback_flac"
DAY = 86400


async def request(user_id: int, ref: str) -> None:
    if not get_settings().cfg.soulseek.flac_after_play or "soulseek" not in svc.providers:
        return
    try:
        src, id_ = split_ref(ref)
    except ValueError:
        return
    candidate = None
    if src == "file" and id_.startswith("soulseek:"):
        from app.listen import file_candidate

        candidate = await file_candidate(ref)
        if not candidate:
            return
    elif src != "dz" or not (id_.isascii() and id_.isdigit() and 1 <= len(id_) <= 24):
        return
    now = utcnow()
    async with session_scope() as s:
        if src == "dz" and await s.scalar(select(Track.id).where(Track.deezer_track_id == id_).limit(1)):
            return  # do not swap a library file while it is being played
    key = f"play-flac:{ref}"
    async with session_scope() as s:
        claimed = await s.execute(insert(CatalogCache).values(
            key=key, payload_json={"v": True}, fetched_at=now, ttl_s=DAY,
        ).on_conflict_do_update(index_elements=[CatalogCache.key], set_={"fetched_at": now},
                                where=CatalogCache.fetched_at <= now - timedelta(seconds=DAY)))
        if not claimed.rowcount:
            return
        pending = await s.scalar(select(func.count(Job.id)).where(Job.kind == KIND, Job.status.in_(["queued", "running"])))
        if pending >= 8:
            await s.execute(delete(CatalogCache).where(CatalogCache.key == key))
            return
        await enqueue(s, KIND, {"user": user_id, "ref": ref,
                                "candidate": candidate.model_dump(mode="json") if candidate else None},
                      priority=-15, max_attempts=1)
    notify()


@handler(KIND)
async def download_after_play(job: Job) -> None:
    p = svc.providers.get("soulseek")
    if not get_settings().cfg.soulseek.flac_after_play or not isinstance(p, SoulseekProvider):
        return
    payload = job.payload_json
    ref = payload["ref"]
    async with session_scope() as s:
        old = await s.get(DownloadItem, payload["item"]) if payload.get("item") else None
    if old and old.status in ("done", "cancelled", "importing"):
        return
    c = Candidate(**payload["candidate"]) if payload.get("candidate") else None
    meta = {"_flac_after_play": True}
    if c:
        q = TrackQuery(artist=c.artist, title=c.title, album=c.album, duration_s=c.duration_s, explicit=c.explicit)
    elif svc.deezer is not None and ref.startswith("dz:"):
        song = await svc.deezer.get_track(ref.split(":", 1)[1])
        q = query_from_track(song)
        meta.update(meta_from_catalog(song))
    else:
        return

    async def owned() -> bool:
        if not (q.artist and q.title):
            return False
        async with session_scope() as s:
            return (await find_existing(s, artist=q.artist, title=q.title, duration_s=q.duration_s, isrc=q.isrc,
                                        deezer_track_id=meta.get("deezer_track_id"))) is not None

    if await owned():
        return
    cfg = get_settings().cfg.matching
    found = await soulseek_candidates(q, 0) if q.artist and q.title else []
    found = [x for x in found if x.extra.get("format") == "flac" and x.score >= cfg.auto_threshold
             and (not needs_uncensored(q) or trusted_original(x, cfg))]
    first = c if c and c.extra.get("format") == "flac" else None
    candidates = soulseek_attempts(([first] if first else []) + found, first=first)
    if not candidates or await owned():
        return

    stage = staging_dir_for("playback-flac", job.id)
    try:
        if old is not None:
            item_id = old.id
        else:
            async with session_scope() as s:
                batch = DownloadBatch(user_id=payload["user"], origin="playback-flac", title=q.title)
                s.add(batch)
                await s.flush()
                item = DownloadItem(batch_id=batch.id, user_id=batch.user_id, status="searching",
                                    query_json={"query": q.model_dump(), "meta": meta})
                s.add(item)
                await s.flush()
                item_id = item.id
                if running := await s.get(Job, job.id):
                    running.payload_json = {**payload, "item": item_id}
        try:
            ok, reason = await try_candidates(item_id, payload["user"], q, meta, candidates, stage, False)
        except DownloadCancelled:
            return
        except Exception as e:
            await update_item(item_id, status="failed", error=str(e)[:400])
            raise
        if not ok:
            await update_item(item_id, status="needs_review", error=reason or "FLAC сейчас недоступен")
    finally:
        cleanup_dir(stage)
