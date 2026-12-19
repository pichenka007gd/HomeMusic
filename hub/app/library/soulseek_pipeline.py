"""Split FLAC upgrade: a search worker saves the Soulseek candidate list once per track, a download worker
only downloads and verifies those saved candidates. Both run as separate containers of the Hub image.

    python -m app.library.soulseek_pipeline search     # one track at a time, all search variants, saved once
    python -m app.library.soulseek_pipeline download   # up to 50 peers at once, never searches

Replacement itself stays in the Hub process (`soulseek_replace` job), so the library has a single writer.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from time import monotonic

from sqlalchemy import delete, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.catalog.soulseek_index import audio_imprint, upgrade_candidates
from app.config import get_settings
from app.db import init_engine, session_scope
from app.jobs.queue import PermanentError, RetryLater, enqueue, handler, on_final_failure
from app.library.flac_upgrade import _LOSSY, UpgradeError, replace_lossy
from app.library.importer import cleanup_dir, library_abs, staging_dir_for
from app.library.lossless import audio_fingerprint, same_recording
from app.library.probe import ProbeError
from app.library.storage import StorageFull
from app.logging_setup import setup_logging
from app.matching.select import rank_candidates
from app.models import Job, SoulseekCandidate, SoulseekTrack, Track, utcnow
from app.providers.base import Candidate, ProviderError, ProviderUnavailable, TrackQuery
from app.providers.soulseek import QualityRejected, RemoteFile, SoulseekProvider

log = logging.getLogger(__name__)
_REPLACE = "soulseek_replace"
_MAX_PEERS = 100  # saved per track, best relevance first
_PEER_TRIES = 3  # an unreachable peer is retried on later passes, not treated as a mismatch
_SEARCH_TRIES = 10
_SEARCH_TRACKS = 2  # the Soulseek server throttles searches: more tracks only queue and time out
_DOWNLOAD_TRACKS = 16  # open lists worked on at once, sharing the 50 peer slots
_RECONNECT_S = 5
_IDLE_S = 60
_UNKNOWN = {"неизвестный исполнитель", "unknown artist", "unknown", "неизвестен"}


class _Matched(Exception):
    """A verified download was handed to the Hub; stop the rest of this track."""


class _Offline(Exception):
    """slskd lost its Soulseek login: keep candidate states untouched and retry the pass."""


def _provider() -> SoulseekProvider:
    s = get_settings()
    return SoulseekProvider(s.slskd_url, s.slskd_api_key, s.slskd_download_dir, s.cfg.soulseek, s.cfg.matching)


async def _status(s: AsyncSession, track_id: int, status: str | None = None, error: str | None = None,
                  **values) -> None:
    row = await s.get(SoulseekTrack, track_id)
    if row is None:
        row = SoulseekTrack(track_id=track_id)
        s.add(row)
    if status is not None:
        row.status = status
    row.error = error
    for key, value in values.items():
        setattr(row, key, value)


async def _set(track_id: int, status: str | None = None, error: str | None = None, **values) -> None:
    async with session_scope() as s:
        await _status(s, track_id, status, error, **values)


async def _candidate(s: AsyncSession, id_: int, state: str, verdict: str) -> None:
    row = await s.get(SoulseekCandidate, id_)
    if row is None:
        return
    row.state, row.verdict = state, verdict[:512]
    if state != "tried":
        row.attempts += 1


async def _next_unindexed(limit: int = 1) -> list[int]:
    async with session_scope() as s:
        return list(await s.scalars(
            select(Track.id)
            .outerjoin(SoulseekTrack, SoulseekTrack.track_id == Track.id)
            .where(Track.codec.in_(_LOSSY), Track.nd_song_id.is_not(None), Track.album.is_not(None),
                   or_(SoulseekTrack.track_id.is_(None), SoulseekTrack.status.in_(("new", "searching"))))
            .order_by((Track.codec != "opus"), Track.id).limit(limit)
        ))


async def _search_one(track_id: int, p: SoulseekProvider) -> str:
    """Run every search variant for one track and save its candidate list once."""
    async with session_scope() as s:
        t = await s.get(Track, track_id)
        if t is None or t.codec not in _LOSSY or not t.nd_song_id or not t.album:
            await _status(s, track_id, "done", "трек больше не подходит")
            return "skipped"
        if t.artist.strip().casefold() in _UNKNOWN:
            await _status(s, track_id, "done", "нет исполнителя для поиска")
            return "skipped"
        q = TrackQuery(artist=t.artist, title=t.title, album=t.album, duration_s=t.duration_s,
                       explicit=t.explicit, isrc=t.isrc)
        path = library_abs(t.path)
        row = await s.get(SoulseekTrack, track_id)
        if row is None:
            row = SoulseekTrack(track_id=track_id, attempts=0)
            s.add(row)
        imprint, attempts = row.imprint, row.attempts + 1
        row.status, row.attempts, row.error = "searching", attempts, None

    if not await asyncio.to_thread(path.is_file):
        await _set(track_id, "done", "исходный файл не найден")
        return "skipped"
    if not imprint:
        try:
            async with p.audio_checks:
                imprint = await audio_fingerprint(path)
        except (ProbeError, TimeoutError) as e:
            await _set(track_id, "done", f"отпечаток не получен: {e}")
            return "not_verified"
        await _set(track_id, imprint=imprint)

    found: dict[str, Candidate] = {}
    peers_found: set[str] = set()
    try:
        try:
            artist_found = await p.artist_candidates(q)
        except ProviderError as e:
            if isinstance(e, ProviderUnavailable) and await p.health(force=True) != "ready":
                raise
            log.info("track %s: artist search failed: %s", track_id, e)
            artist_found = []
        for c in artist_found:
            if c.extra.get("format") == "flac":
                found.setdefault(c.provider_id, c)
                peers_found.add(c.extra["peer"])
        by_artist = bool(found)
        if not found:  # the artist-wide responses do not cover this track: search the track itself
            async for group in p.upgrade_search(q):
                for c in group:
                    if c.extra.get("format") == "flac":
                        found.setdefault(c.provider_id, c)
                        peers_found.add(c.extra["peer"])
                if len(peers_found) >= _MAX_PEERS // 2:
                    break  # enough for the cap; the deeper stages cost 40 more seconds
    except ProviderError as e:
        if isinstance(e, ProviderUnavailable) and await p.health(force=True) != "ready":
            await _set(track_id, "new", str(e))
            raise RetryLater(_RECONNECT_S, "Soulseek временно недоступен") from e
        if attempts >= _SEARCH_TRIES:
            await _set(track_id, "done", f"поиск не удался {attempts} раз: {e}")
            return "unavailable"
        await _set(track_id, "new", str(e))
        return "unavailable"

    flacs = list(found.values())
    ranked = rank_candidates(q, [c for c in flacs if not c.extra.get("audio_probe")], p.matching)
    ranked.extend(c for c in flacs if c.extra.get("audio_probe"))
    ranked = await upgrade_candidates(q, ranked, imprint)
    peers: set[str] = set()
    picked = []
    for c in ranked:
        peer = c.extra["peer"]
        if peer not in peers:
            peers.add(peer)
            picked.append(c)
            if len(picked) >= _MAX_PEERS:
                break

    status = "open" if picked else "done"
    async with session_scope() as s:
        await s.execute(text("BEGIN IMMEDIATE"))
        await s.execute(delete(SoulseekCandidate).where(SoulseekCandidate.track_id == track_id))
        s.add_all([SoulseekCandidate(track_id=track_id, rank=i, peer=c.extra["peer"], filename=c.extra["filename"],
                                     size=int(c.extra["size"])) for i, c in enumerate(picked)])
        await _status(s, track_id, status, None if picked else "FLAC не найден",
                      imprint=imprint, searched_at=utcnow())
    log.info("track %s indexed: %s peers (%s)", track_id, len(picked), "artist" if by_artist else "track")
    return status


async def _next_open(limit: int = 1) -> list[int]:
    async with session_scope() as s:
        return list(await s.scalars(select(SoulseekTrack.track_id).where(SoulseekTrack.status == "open")
                                    .order_by(SoulseekTrack.track_id).limit(limit)))


async def _imprint(path: Path, remote: RemoteFile, p: SoulseekProvider) -> list[int]:
    if p.cfg.index_metadata and (saved := await audio_imprint(remote)):
        return saved  # `fetch` just fingerprinted this file for the index
    async with p.audio_checks:
        return await audio_fingerprint(path)


async def _download_one(track_id: int, p: SoulseekProvider, slots: asyncio.Semaphore) -> str:
    """Download every saved candidate of one track; `slots` is shared by all tracks in flight."""
    async with session_scope() as s:
        t = await s.get(Track, track_id)
        row = await s.get(SoulseekTrack, track_id)
        cands = list(await s.scalars(select(SoulseekCandidate).where(SoulseekCandidate.track_id == track_id)
                                     .order_by(SoulseekCandidate.rank)))
    if row is None or not row.imprint:
        await _set(track_id, "done", "нет отпечатка оригинала")
        return "skipped"
    if t is None or t.codec not in _LOSSY:
        await _set(track_id, "done", "уже FLAC")
        return "done"
    pending = [c for c in cands if c.state == "pending"
               or (c.state == "unavailable" and c.attempts < _PEER_TRIES)]
    if not pending:
        await _set(track_id, "done", "кандидаты исчерпаны")
        return "done"

    stage = staging_dir_for("soulseek-download", track_id)
    imprint, matched = row.imprint, False

    async def work(c: SoulseekCandidate) -> None:
        nonlocal matched
        remote = RemoteFile.parse(c.peer, c.filename, c.size, p.cfg)
        if remote is None or remote.format != "flac":
            async with session_scope() as s:
                await _candidate(s, c.id, "mismatch", "адрес файла больше не подходит")
            return
        candidate = Candidate(provider="soulseek", provider_id=remote.id, artist=t.artist, title=t.title,
                              page_url=f"soulseek://file/{remote.id}",
                              extra={"peer": remote.peer, "filename": remote.filename, "size": remote.size,
                                     "format": remote.format})
        async with slots:
            if matched:
                return
            path = None
            try:
                path = await p.fetch(candidate, stage, inactivity_only=True)
                if not same_recording(imprint, await _imprint(path, remote, p)):
                    raise UpgradeError("Отпечаток аудио не совпал с оригиналом")
            except (UpgradeError, QualityRejected) as e:
                async with session_scope() as s:
                    await _candidate(s, c.id, "mismatch", str(e))
            except ProviderUnavailable as e:
                if await p.health(force=True) != "ready":
                    raise _Offline(str(e)) from e
                async with session_scope() as s:
                    await _candidate(s, c.id, "unavailable", str(e))
            except (ProviderError, ProbeError, TimeoutError) as e:
                async with session_scope() as s:
                    await _candidate(s, c.id, "unavailable", str(e))
            else:
                async with session_scope() as s:
                    await enqueue(s, _REPLACE, {"track_id": track_id, "candidate_id": c.id, "path": str(path)})
                    await _candidate(s, c.id, "tried", "совпадение")
                    await _status(s, track_id, "replacing")
                matched = True
                path = None  # the Hub's replacement job owns the file now
                raise _Matched
            finally:
                if path is not None:
                    path.unlink(missing_ok=True)

    try:
        async with asyncio.TaskGroup() as group:
            for c in pending:
                group.create_task(work(c))
    except* _Matched:
        pass
    except* _Offline as e:
        raise RetryLater(_RECONNECT_S, "Soulseek временно недоступен") from e
    except* StorageFull as e:
        raise RetryLater(6 * 3600, str(e)) from e
    finally:
        if not matched:
            await asyncio.to_thread(cleanup_dir, stage)
    if matched:
        return "replacing"

    async with session_scope() as s:
        rows = list(await s.scalars(select(SoulseekCandidate).where(SoulseekCandidate.track_id == track_id)))
        left = [c for c in rows if c.state == "pending"
                or (c.state == "unavailable" and c.attempts < _PEER_TRIES)]
        if not left:
            await _status(s, track_id, "done", "кандидаты исчерпаны")
            return "done"
    return "open"


@handler(_REPLACE)
async def replace_staged(job: Job) -> None:
    """Verify a downloaded file as the same recording and swap it in without changing IDs."""
    payload = job.payload_json
    path = Path(payload["path"])
    if not await asyncio.to_thread(lambda: path.resolve().is_relative_to(get_settings().staging_dir.resolve())):
        raise PermanentError("Файл замены вне staging")
    try:
        await replace_lossy(int(payload["track_id"]), path, audited=True)
    except UpgradeError as e:
        await asyncio.to_thread(path.unlink, missing_ok=True)
        async with session_scope() as s:
            await _candidate(s, int(payload["candidate_id"]), "mismatch", str(e))
            await _status(s, int(payload["track_id"]), "open", str(e))
        raise PermanentError(f"FLAC отклонён: {e}") from e
    except StorageFull as e:
        raise RetryLater(3600, str(e)) from e
    await asyncio.to_thread(path.unlink, missing_ok=True)
    await _set(int(payload["track_id"]), "upgraded")
    log.info("track %s replaced with FLAC", payload["track_id"])


@on_final_failure(_REPLACE)
async def _replace_gave_up(job: Job, error: Exception) -> None:
    await _set(int(job.payload_json["track_id"]), "open", str(error)[:500])


async def _batch(step, ids: list[int]) -> None:
    """Run one step per id; a pause raised by any of them is honoured once for the whole batch."""
    outcomes = await asyncio.gather(*(step(i) for i in ids), return_exceptions=True)
    pause = next((e for e in outcomes if isinstance(e, RetryLater)), None)
    for e in outcomes:
        if isinstance(e, Exception) and not isinstance(e, RetryLater):
            log.error("pipeline step failed: %r", e)
    if pause is not None:
        await asyncio.sleep(pause.delay_s)


async def search_loop() -> None:
    p = _provider()
    try:
        while True:
            try:
                ids = await _next_unindexed(_SEARCH_TRACKS)
                if not ids:
                    log.info("every lossy track is indexed; waiting for new ones")
                    await asyncio.sleep(_IDLE_S)
                    continue
                await _batch(lambda i: _search_one(i, p), ids)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("search worker failed")
                await asyncio.sleep(_IDLE_S)
    finally:
        await p.aclose()


async def download_loop() -> None:
    """Keep up to `_DOWNLOAD_TRACKS` lists in flight: one queued peer must not hold the others back."""
    p = _provider()
    slots = asyncio.Semaphore(max(1, p.transfer_slots.value - p.transfer_slots.reserve))
    tasks: dict[asyncio.Task, int] = {}
    pause_until = 0.0
    try:
        while True:
            try:
                for task in [t for t in tasks if t.done()]:
                    track_id = tasks.pop(task)
                    error = None if task.cancelled() else task.exception()
                    if isinstance(error, RetryLater):
                        pause_until = max(pause_until, monotonic() + error.delay_s)
                    elif error is not None:
                        log.error("track %s failed: %r", track_id, error)
                free = _DOWNLOAD_TRACKS - len(tasks)
                if free > 0 and monotonic() >= pause_until:
                    busy = set(tasks.values())
                    for track_id in await _next_open(free + len(busy)):
                        if track_id in busy or free <= 0:
                            continue
                        tasks[asyncio.create_task(_download_one(track_id, p, slots))] = track_id
                        busy.add(track_id)
                        free -= 1
                if not tasks:
                    log.info("no saved candidate lists left; waiting")
                    await asyncio.sleep(_IDLE_S)
                else:
                    await asyncio.sleep(1)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("download worker failed")
                await asyncio.sleep(_IDLE_S)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await p.aclose()


def main() -> None:
    role = sys.argv[1] if len(sys.argv) > 1 else ""
    loops = {"search": search_loop, "download": download_loop}
    if role not in loops:
        raise SystemExit("usage: python -m app.library.soulseek_pipeline search|download")
    setup_logging(get_settings().log_level)
    init_engine()
    asyncio.run(loops[role]())


if __name__ == "__main__":
    main()
