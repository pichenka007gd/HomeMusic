"""Local index of Soulseek search hits; audio used for enrichment never enters the library."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from datetime import timedelta
from pathlib import Path

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError

from app.catalog.cache import cache_get, cache_set
from app.config import get_settings
from app.db import session_scope
from app.jobs.queue import enqueue, handler, notify
from app.library.importer import cleanup_dir, staging_dir_for
from app.library.lossless import audio_fingerprint, same_recording
from app.library.probe import ProbeError
from app.library.tagger import prepare_cover
from app.matching.normalize import fingerprint, normalize_title
from app.models import CatalogCache, Job, utcnow
from app.providers.base import Candidate, ProviderError, TrackQuery
from app.providers.soulseek import RemoteFile, SoulseekProvider
from app.services import svc

_PREFIX = "soulseek-index:"
_AUDIO = "soulseek-audio:v1:"
_TTL = 90 * 86400
_KIND = "soulseek_index"
_INTERVAL = timedelta(minutes=30)
log = logging.getLogger(__name__)


async def remember_audio(remote: RemoteFile, path: Path, *, usable: bool) -> None:
    try:
        imprint = await audio_fingerprint(path)
    except (ProbeError, TimeoutError) as e:
        log.info("Soulseek audio %s could not be fingerprinted: %s", remote.id, e)
        imprint = None
    source = {"peer": remote.peer, "filename": remote.filename, "size": remote.size, "format": remote.format}
    try:
        await cache_set(_AUDIO + remote.id, {"remote": source, "fp": imprint, "usable": usable}, _TTL)
    except SQLAlchemyError:
        log.exception("Could not index Soulseek audio %s", remote.id)


async def audio_imprint(remote: RemoteFile) -> list[int] | None:
    """The Chromaprint a completed download of this file left in the index (None if it was not fingerprinted)."""
    return ((await cache_get(_AUDIO + remote.id)) or {}).get("fp")


async def upgrade_candidates(q: TrackQuery, found: list[Candidate], imprint: list[int]) -> list[Candidate]:
    fresh = {c.provider_id: c for c in found}
    payload = CatalogCache.payload_json["v"]
    length = func.json_array_length(payload["fp"])
    rows = select(CatalogCache.key, payload).where(CatalogCache.fetched_at >= utcnow() - timedelta(seconds=_TTL))
    async with session_scope() as s:
        known = (await s.execute(rows.where(CatalogCache.key.in_([_AUDIO + id_ for id_ in fresh])))).all()
        nearby = (await s.execute(rows.where(CatalogCache.key.startswith(_AUDIO), payload["usable"].as_boolean(),
            payload["remote"]["format"].as_string() == "flac", length.between(len(imprint) * 0.96, len(imprint) / 0.96))
            .order_by(func.abs(length - len(imprint)), CatalogCache.fetched_at.desc()).limit(64))).all()

    def compare() -> list[Candidate]:
        verified = []
        for key_, row in dict([*known, *nearby]).items():
            id_ = key_.removeprefix(_AUDIO)
            if not row["usable"] or (row["fp"] and not same_recording(imprint, row["fp"])):
                fresh.pop(id_, None)
            elif row["fp"]:
                verified.append(fresh.pop(id_, None) or Candidate(provider="soulseek", provider_id=id_,
                    title=q.title, artist=q.artist, album=q.album, page_url=f"soulseek://file/{id_}", extra=row["remote"]))
        return verified + list(fresh.values())

    return await asyncio.to_thread(compare)


def key(c: Candidate) -> str:
    identity = f"{fingerprint(c.artist, c.title)}\n{normalize_title(c.album or '').text}"
    return hashlib.sha256(identity.encode()).hexdigest()[:32]


def _row(c: Candidate, tags: dict | None = None) -> dict:
    tags = tags or {}
    artist, title, album = ((tags.get(k) or getattr(c, k) or "")[:512] for k in ("artist", "title", "album"))
    search = normalize_title(f"{artist} {title} {album}")
    return {"artist": artist, "title": title, "album": album, "year": tags.get("year"),
            "duration_s": round(tags.get("duration_s") or c.duration_s or 0) or None,
            "format": c.extra.get("format"), "search": search.latin,
            **{k: tags[k] for k in ("album_artist", "genre", "track_no", "disc_no", "isrc") if tags.get(k)}}


def _remote_meta(c: Candidate) -> dict | None:
    """The peer's file the index row points at, so its folder picture can be fetched on demand later."""
    extra = c.extra or {}
    if extra.get("peer") and extra.get("filename") and extra.get("size"):
        return {k: extra.get(k) for k in ("peer", "filename", "size", "format") if extra.get(k) is not None}
    return None


async def observe(candidates: list[Candidate]) -> None:
    if not candidates or not get_settings().cfg.soulseek.index_metadata:
        return
    groups: dict[str, list[Candidate]] = {}
    for c in candidates:
        groups.setdefault(_PREFIX + key(c), []).append(c)
    now = utcnow()
    queued = False
    async with session_scope() as s:
        await s.execute(insert(CatalogCache).on_conflict_do_nothing(index_elements=[CatalogCache.key]), [
            {"key": k, "fetched_at": now, "ttl_s": _TTL,
             "payload_json": {"v": {**_row(cs[0]), **({"remote": r} if (r := _remote_meta(cs[0])) else {})}}}
            for k, cs in groups.items()
        ])
        busy = await s.scalar(select(Job.id).where(Job.kind == _KIND, or_(
            Job.status.in_(["queued", "running"]), Job.created_at > now - _INTERVAL,
        )).limit(1))
        if not busy:
            from app.jobs.downloads import soulseek_attempts

            for k, cs in groups.items():
                row = await s.get(CatalogCache, k)
                if row and row.payload_json["v"].get("hydrated"):
                    continue
                await enqueue(s, _KIND, {"candidates": [c.model_dump(mode="json") for c in soulseek_attempts(cs)]},
                              priority=-20, max_attempts=1)
                queued = True
                break
    if queued:
        notify()


async def remember(c: Candidate, tags: dict, cover: bytes | None, artist: bytes | None = None) -> None:
    if not get_settings().cfg.soulseek.index_metadata:
        return
    k = _PREFIX + key(c)
    row = {**(await cache_get(k) or {}), **_row(c, tags), "hydrated": True}
    for kind, data in (("cover", cover), ("artist_art", artist)):
        if data:
            resized = await asyncio.to_thread(prepare_cover, data, 500)
            row[kind] = base64.b64encode(resized).decode("ascii")
    await cache_set(k, row, _TTL)


@handler(_KIND)
async def hydrate(job: Job) -> None:
    p = svc.providers.get("soulseek")
    if not isinstance(p, SoulseekProvider) or not get_settings().cfg.soulseek.index_metadata:
        return
    candidates = job.payload_json.get("candidates") or [job.payload_json["candidate"]]
    staged = staging_dir_for("soulseek-index", job.id)
    try:
        problem = None
        for data in candidates:
            c = Candidate(**data)
            try:
                path = await asyncio.wait_for(p.fetch(c, staged), 30)
            except (ProviderError, TimeoutError) as e:
                problem = e
                continue
            tags, cover, artist = await p.metadata(c, path, artist_art=True)
            await remember(c, tags, cover, artist)
            return
        if problem:
            raise problem
    finally:
        await asyncio.to_thread(cleanup_dir, staged)


async def matching(query: str, limit: int = 12) -> list[Candidate]:
    words = normalize_title(query).latin.split()
    if not words or not get_settings().cfg.soulseek.index_metadata:
        return []
    v = CatalogCache.payload_json["v"]
    async with session_scope() as s:
        rows = (await s.execute(select(
            CatalogCache.key, v["artist"].as_string(), v["title"].as_string(), v["album"].as_string(),
            v["year"].as_integer(), v["duration_s"].as_integer(), v["format"].as_string(),
            v["cover"].as_string().is_not(None), v["artist_art"].as_string().is_not(None),
        ).where(CatalogCache.key.startswith(_PREFIX), CatalogCache.fetched_at >= utcnow() - timedelta(seconds=_TTL),
                *(v["search"].as_string().contains(word, autoescape=True) for word in words))
         .order_by(CatalogCache.fetched_at.desc()).limit(limit))).all()
    return [Candidate(provider="soulseek", provider_id=k.removeprefix(_PREFIX), artist=artist, title=title,
                      album=album, year=year, duration_s=duration, page_url="", extra={"format": codec,
                          "artist_art": _url(k, "artist") if portrait else None},
                      cover_url=_url(k, "cover"))
            for k, artist, title, album, year, duration, codec, cover, portrait in rows]


def _url(cache_key: str, kind: str) -> str:
    return f"/api/search/soulseek/{cache_key.removeprefix(_PREFIX)}/art/{kind}"


async def decorate(candidates: list[Candidate]) -> list[Candidate]:
    if not candidates or not get_settings().cfg.soulseek.index_metadata:
        return candidates
    keys = [_PREFIX + key(c) for c in candidates]
    async with session_scope() as s:
        v = CatalogCache.payload_json["v"]
        details = {k: (album, year, cover, art) for k, album, year, cover, art in (await s.execute(select(
            CatalogCache.key, v["album"].as_string(), v["year"].as_integer(),
            v["cover"].as_string().is_not(None), v["artist_art"].as_string().is_not(None),
        ).where(CatalogCache.key.in_(keys), CatalogCache.fetched_at >= utcnow() - timedelta(seconds=_TTL)))).all()}
    out = []
    for c, k in zip(candidates, keys, strict=True):
        album, year, cover, art = details.get(k, (None, None, False, False))
        out.append(c.model_copy(update={"album": album or c.album, "year": year or c.year,
                                       "cover_url": _url(k, "cover"),
                                       "extra": {**c.extra, **({"artist_art": _url(k, "artist")} if art else {})}}))
    return out


async def artwork(id_: str, kind: str) -> bytes | None:
    key_ = "artist_art" if kind == "artist" else "cover"
    k = _PREFIX + id_
    row = await cache_get(k) or {}
    if data := row.get(key_):
        return base64.b64decode(data)
    # Not hydrated yet: ask the peer's folder for its own picture (cover.jpg, folder… / artist.jpg) right now and keep
    # it in the index, so the next request is instant.
    remote = row.get("remote")
    p = svc.providers.get("soulseek")
    if not isinstance(remote, dict) or not isinstance(p, SoulseekProvider):
        return None
    parsed = RemoteFile.parse(remote.get("peer"), remote.get("filename"), remote.get("size"), p.cfg)
    if parsed is None:
        return None
    c = Candidate(provider="soulseek", provider_id=parsed.id, artist=row.get("artist") or "",
                  title=row.get("title") or "", page_url="", extra={**remote, "format": parsed.format})
    staged = staging_dir_for("soulseek-art", id_)
    try:
        data = await p.artwork(c, kind, staged)
    except (ProviderError, TimeoutError, OSError):
        data = None
    finally:
        await asyncio.to_thread(cleanup_dir, staged)
    if not data:
        return None
    resized = await asyncio.to_thread(prepare_cover, data, 500)
    row[key_] = base64.b64encode(resized).decode("ascii")
    await cache_set(k, row, _TTL)
    return resized
