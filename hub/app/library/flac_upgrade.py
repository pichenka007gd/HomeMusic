"""Upgrade audio in place without changing HomeMusic/Navidrome identities or enqueueing embeddings."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import unicodedata
from datetime import timedelta
from pathlib import Path
from tempfile import mkdtemp

from sqlalchemy import String, cast, func, or_, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from app.catalog.cache import cache_set
from app.config import get_settings
from app.db import session_scope
from app.jobs.queue import RetryLater, enqueue, handler, notify
from app.library import tagger
from app.library.importer import cleanup_dir, library_abs, library_lock, staging_dir_for
from app.library.lossless import audio_fingerprint as _print
from app.library.lossless import audit_flac, same_recording
from app.library.navidrome import SubsonicError, admin_client
from app.library.probe import ProbeError, probe
from app.library.storage import StorageFull, require_space
from app.matching.normalize import explicit_marker, fingerprint, normalize_title, version_kind
from app.matching.select import rank_candidates
from app.models import CatalogCache, Job, Track, User, utcnow
from app.providers.base import ProviderError, ProviderUnavailable, TrackQuery
from app.providers.soulseek import SoulseekProvider
from app.services import svc

log = logging.getLogger(__name__)
_PREFIX = "soulseek-upgrade:"
_KIND = "soulseek_upgrades"
_RETRY_DAYS = 30
_LOSSY = {"mp3", "aac", "opus", "vorbis"}
_BULK_BATCH = 100
_BULK_RECONNECT_S = 5
_ISRC = re.compile(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}\Z")


class UpgradeError(Exception):
    pass


def _delete_match(isrc: str | None, old: dict, new: dict, before: list[int], after: list[int],
                  elapsed_difference: float, same_channels: bool) -> bool:
    code = (isrc or "").upper()
    if (not _ISRC.fullmatch(code) or any((t.get("isrc") or "").upper() != code for t in (old, new))
            or before != after or elapsed_difference > 0.1 or not same_channels):
        return False

    def label(tags: dict, key: str) -> str:
        return " ".join(unicodedata.normalize("NFC", tags.get(key) or "").casefold().split())

    fields = ("artist", "title", "album", "album_artist", "date")
    return (all(label(old, k) and label(old, k) == label(new, k) for k in fields)
            and bool(old.get("track_no") and old["track_no"] == new.get("track_no"))
            and (old.get("disc_no") or 1) == (new.get("disc_no") or 1)
            and old.get("explicit") == new.get("explicit"))


async def _save(track_id: int, expected_path: str, values: dict) -> None:
    async with session_scope() as s:
        result = await s.execute(update(Track).where(Track.id == track_id, Track.path == expected_path).values(**values))
        if result.rowcount != 1:
            raise UpgradeError("Трек изменился во время замены")


async def _nd_path(song_id: str, relative: str, *, flac: bool) -> None:
    from app.jobs.downloads import _same_path

    async with admin_client() as nd:
        await nd.scan_and_wait(poll_s=get_settings().nd_scan_poll_s)
        out = await nd.call("getSong", {"id": song_id})
    song = out.get("song") or {}
    if not _same_path(song.get("path"), relative) or (flac and song.get("suffix") != "flac"):
        raise UpgradeError("Navidrome не сохранил прежний ID для нового файла")


def _journal(directory: Path, entry: dict, state: str) -> None:
    pending = directory / "upgrade.part"
    pending.write_text(json.dumps({**entry, "state": state}, ensure_ascii=False))
    pending.replace(directory / "upgrade.json")


def _safe_source(source: Path, staged: Path, old: Path, new: Path) -> bool:
    return (not source.is_symlink() and source.resolve().is_relative_to(staged.resolve()) and not new.exists()
            and old.is_file() and old.resolve() == old)


async def _restore(directory: Path, entry: dict) -> None:
    old, new = (library_abs(entry[k]["path"]) for k in ("old", "new"))
    async with session_scope() as s:
        track = await s.get(Track, entry["track_id"])
    if (track is None or track.uid != directory.parent.name or track.nd_song_id != entry["nd_id"]
            or track.path not in {entry["old"]["path"], entry["new"]["path"]}
            or new != old.with_suffix(".flac") or not old.is_relative_to(get_settings().library_dir)
            or old.resolve() != old or new.resolve() != new):
        raise UpgradeError("Файлы для отката не совпадают с журналом")
    ready = directory / "candidate.flac"
    saved = directory / ("original" + old.suffix)
    if new.exists():
        if ready.exists():
            raise UpgradeError("Во время восстановления обнаружены две копии FLAC")
        os.replace(new, ready)
    if not old.exists():
        tmp = old.with_name(f".{track.uid}.restore.part")
        await asyncio.to_thread(shutil.copy2, saved, tmp)
        os.replace(tmp, old)
    if track.path == entry["new"]["path"]:
        await _save(track.id, track.path, entry["old"])
    await _nd_path(track.nd_song_id, entry["old"]["path"], flac=False)
    _journal(directory, entry, "restored")


async def recover_pending() -> bool:
    ok = True
    async with library_lock:
        for path in (get_settings().backups_dir / "flac-upgrades").glob("*/*/upgrade.json"):
            try:
                entry = json.loads(path.read_text())
                if entry.get("state") == "pending":
                    await _restore(path.parent, entry)
            except Exception:
                log.exception("Pending FLAC upgrade could not be restored: %s", path)
                ok = False
    return ok


async def replace_lossy(track_id: int, source: Path, *, audited: bool = False, delete_identical: bool = False) -> Path:
    """Back up the old audio and verify Navidrome's ID. Strictly verified originals may be removed on request."""
    async with session_scope() as s:
        t = await s.get(Track, track_id)
    if t is None or t.codec not in _LOSSY or not t.nd_song_id or not t.album:
        raise UpgradeError("Нет связанного трека с подходящими метаданными")
    cfg = get_settings()
    old = library_abs(t.path)
    new = old.with_suffix(".flac")
    if not await asyncio.to_thread(_safe_source, source, cfg.staging_dir, old, new):
        raise UpgradeError("Путь исходного файла изменился, или FLAC уже есть")
    if not audited and await audit_flac(source) is not None:
        raise UpgradeError("Подозрительный срез частот FLAC")
    candidate, original = await asyncio.gather(probe(source), probe(old))
    if candidate.codec != "flac" or abs(candidate.duration_s - original.duration_s) > 1.5:
        raise UpgradeError("FLAC другой длительности")
    tags = await asyncio.to_thread(tagger.read_tag_fields, source)
    title = tags.get("title") or ""
    explicit = tags.get("explicit")
    if explicit is None:
        explicit = explicit_marker(title)
    if (fingerprint(tags.get("artist") or "", title) != t.fingerprint
            or normalize_title(tags.get("album") or "").text != normalize_title(t.album).text
            or version_kind(normalize_title(title).version) != version_kind(normalize_title(t.title).version)
            or (explicit is not None and t.explicit is not None and explicit != t.explicit)
            or (t.isrc and tags.get("isrc") and t.isrc.casefold() != tags["isrc"].casefold())):
        raise UpgradeError("Теги FLAC не подтверждают тот же релиз")
    old_stat = await asyncio.to_thread(old.stat)
    before, after = await asyncio.gather(_print(old), _print(source))
    if not same_recording(before, after):
        raise UpgradeError("Отпечаток аудио не подтверждает ту же запись")
    kept = await asyncio.to_thread(tagger.read_tag_fields, old)
    if kept.get("track_uid") != t.uid or not kept.get("album_uid"):
        raise UpgradeError("У исходника нет стабильных тегов HomeMusic")
    if not kept.get("cover") and tags.get("cover"):
        kept["cover"] = await asyncio.to_thread(tagger.prepare_cover, tags["cover"])
    discard = delete_identical and _delete_match(t.isrc, kept, tags, before, after,
        abs(candidate.duration_s - original.duration_s), bool(original.channels and original.channels == candidate.channels))

    previous = {"path": t.path, "codec": t.codec, "bitrate_kbps": t.bitrate_kbps}
    updated = {"path": Path(t.path).with_suffix(".flac").as_posix(), "codec": "flac", "bitrate_kbps": candidate.bitrate_kbps}
    backup_root = cfg.backups_dir / "flac-upgrades" / t.uid
    require_space(old, 10 * 2**30)
    async with library_lock:
        if (await asyncio.to_thread(old.stat)).st_mtime_ns != old_stat.st_mtime_ns or new.exists():
            raise UpgradeError("Исходный файл изменился во время проверки")
        await asyncio.to_thread(backup_root.mkdir, parents=True, exist_ok=True)
        backup = Path(mkdtemp(prefix="copy-", dir=backup_root))
        entry = {"track_id": t.id, "nd_id": t.nd_song_id, "old": previous, "new": updated}
        saved = backup / ("original" + old.suffix)
        await asyncio.to_thread(shutil.copy2, old, saved)
        ready = backup / "candidate.flac"
        await asyncio.to_thread(shutil.copyfile, source, ready)
        await asyncio.to_thread(tagger.write_tags, ready, tagger.TagData(**kept))
        if discard and await audit_flac(ready) is not None:
            discard = False
        _journal(backup, entry, "pending")
        try:
            os.replace(ready, new)
            old.unlink()
            await _save(t.id, t.path, updated)
            await _nd_path(t.nd_song_id, updated["path"], flac=True)
            _journal(backup, entry, "complete")
        except (Exception, asyncio.CancelledError):
            await _restore(backup, entry)
            raise
        if discard:
            # Never delete the only rollback copy while the journal is pending or Navidrome is unverified.
            saved.unlink()
            _journal(backup, {**entry, "original_deleted": True}, "complete")
    return saved


async def liked_tracks(s, user_id, ids=None):
    from app.auth import user_navidrome
    from app.favorites import snapshot

    states = await snapshot(s, user_id)
    decisions = {alias: st.liked for st in states.values() if st.target_type == 'track'
                 for alias in [*st.aliases, f'nd:{st.nd_id}', f'ref:{st.ref}']}
    query = select(Track).where(Track.nd_song_id.is_not(None))
    query = query.where(Track.nd_song_id.in_(ids)) if ids is not None else query.where(Track.codec.in_(_LOSSY))
    liked, unknown = [], []
    for t in await s.scalars(query):
        keys = [f'nd:{t.nd_song_id}', f'ref:nd:{t.nd_song_id}']
        if t.deezer_track_id:
            keys.append(f'ref:dz:{t.deezer_track_id}')
        choice = next((decisions[k] for k in keys if k in decisions), None)
        if choice:
            liked.append(t)
        elif choice is None:
            unknown.append(t)
    if unknown:
        async with user_navidrome(await s.get(User, user_id)) as nd:
            starred = {song['id'] for song in (await nd.get_starred2()).get('song', []) if song.get('id')}
        liked.extend(t for t in unknown if t.nd_song_id in starred)
    return liked


async def import_liked_masters() -> None:
    """An optional mounted personal collection; only fetch a master for an effective track like."""
    root = get_settings().music_root / '.flac-source'
    if not root.is_dir():
        return
    async with session_scope() as s:
        users = list(await s.scalars(select(User.id)))
    seen = set()
    for user in users:
        async with session_scope() as s:
            tracks = await liked_tracks(s, user)
        for t in tracks:
            if t.id in seen:
                continue
            seen.add(t.id)
            files = [root / (key + '.flac') for key in (t.uid, t.isrc) if key and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', key)]
            source = next((p for p in files if p.is_file() and not p.is_symlink()), None)
            if not source:
                continue
            stage = staging_dir_for('liked-master', t.id)
            try:
                require_space(stage, source.stat().st_size)
                copy = stage / 'candidate.flac'
                await asyncio.to_thread(shutil.copyfile, source, copy)
                async with session_scope() as s:
                    if not await liked_tracks(s, user, [t.nd_song_id]):
                        continue
                await replace_lossy(t.id, copy)
            except Exception:
                log.exception('Could not verify or install local FLAC for track %s', t.id)
            finally:
                cleanup_dir(stage)


async def liked_master_loop() -> None:
    while True:
        try:
            await import_liked_masters()
        except Exception:
            log.exception('Liked FLAC sync failed')
        await asyncio.sleep(300)


async def schedule() -> None:
    cfg = get_settings().cfg.soulseek
    if not cfg.flac_upgrades_per_day or "soulseek" not in svc.providers:
        return
    async with session_scope() as s:
        if await s.scalar(select(Job.id).where(Job.kind == _KIND, or_(
            Job.status.in_(["queued", "running"]), Job.created_at > utcnow() - timedelta(hours=20),
        )).limit(1)):
            return
        await enqueue(s, _KIND, priority=-20, max_attempts=1)
    notify()


async def schedule_bulk(*, delete_identical: bool = False) -> Job:
    """Snapshot the existing lossy tracks once, with Opus first. Do not fork one job per track."""
    if not isinstance(svc.providers.get("soulseek"), SoulseekProvider):
        raise UpgradeError("Soulseek отключён")
    active_bulk = select(Job).where(Job.kind == _KIND, Job.status.in_(["queued", "running"]),
                                    func.json_type(Job.payload_json, "$.bulk_ids") == "array").limit(1)
    async with session_scope() as s:
        if active := await s.scalar(active_bulk):
            return active
        rows = (await s.execute(select(Track.id, Track.path, Track.codec).where(
            Track.codec.in_(_LOSSY), Track.nd_song_id.is_not(None), Track.album.is_not(None),
        ).order_by((Track.codec != "opus"), Track.bitrate_kbps.asc().nulls_last(), Track.id))).all()
    present = await asyncio.to_thread(lambda: [t for t in rows if library_abs(t.path).is_file()])
    if not present:
        raise UpgradeError("Нет исходных файлов, пригодных для замены")
    async with session_scope() as s:
        await s.execute(text("BEGIN IMMEDIATE"))
        if active := await s.scalar(active_bulk):
            return active
        job = await enqueue(s, _KIND, {"bulk_ids": [t.id for t in present], "opus": sum(t.codec == "opus" for t in present),
                                      "cursor": 0, "results": {}, "delete_identical": delete_identical},
                            priority=-20, max_attempts=1)
    notify()
    return job


async def _upgrade_one(track: Track, p: SoulseekProvider, stage: Path, *, bulk: bool,
                       delete_identical: bool = False, max_peers: int = 2) -> str:
    from app.catalog.soulseek_index import upgrade_candidates

    require_space(stage, 10 * 2**30)
    q = TrackQuery(artist=track.artist, title=track.title, album=track.album, duration_s=track.duration_s,
                   explicit=track.explicit, isrc=track.isrc)
    imprint = None
    if p.cfg.index_metadata:
        try:
            async with p.audio_checks:
                imprint = await _print(library_abs(track.path))
        except (ProbeError, TimeoutError) as e:
            log.info("FLAC upgrade track %s could not fingerprint original: %s", track.id, e)
            return "not_verified"

    async def stages():
        if bulk:
            if imprint is not None:
                yield []  # Try the fingerprint index before opening new searches.
            async for group in p.upgrade_search(q):
                yield group
        else:
            yield await p.search(q, limit=30, deep=True, verify_audio=True)

    peers = set()
    saw_flac = False
    try:
        async for found in stages():
            flacs = [c for c in found if c.extra["format"] == "flac"]
            candidates = rank_candidates(q, [c for c in flacs if not c.extra.get("audio_probe")], p.matching)
            candidates.extend(c for c in flacs if c.extra.get("audio_probe"))
            if imprint is not None:
                candidates = await upgrade_candidates(q, candidates, imprint)
            saw_flac = saw_flac or bool(flacs or candidates)
            for c in candidates:
                if not bulk and len(peers) >= min(max_peers, 10):
                    break
                if c.extra["peer"] in peers:
                    continue
                peers.add(c.extra["peer"])
                path = None
                try:
                    path = await p.fetch(c, stage, inactivity_only=bulk)
                    saved = await replace_lossy(track.id, path, audited=True, delete_identical=delete_identical)
                except StorageFull:
                    raise
                except (ProviderError, UpgradeError, ProbeError, TimeoutError) as e:
                    if bulk and isinstance(e, ProviderUnavailable) and await p.health(force=True) != "ready":
                        raise
                    log.info("FLAC upgrade track %s skipped: %s", track.id, e)
                else:
                    log.info("FLAC upgrade track %s complete (same Navidrome ID)", track.id)
                    return "upgraded" if saved.exists() else "upgraded_original_deleted"
                finally:
                    if path:
                        path.unlink(missing_ok=True)
    except StorageFull:
        raise
    except ProviderError as e:
        log.info("FLAC upgrade track %s unavailable: %s", track.id, e)
        if bulk and await p.health(force=True) != "ready":
            raise RetryLater(_BULK_RECONNECT_S, "Soulseek временно недоступен") from e
        return "unavailable"
    return "not_verified" if saw_flac else "not_found"


async def _bulk_chunk(job: Job, p: SoulseekProvider, stage: Path) -> None:
    payload = job.payload_json
    ids, cursor = payload["bulk_ids"], payload["cursor"]
    results = dict(payload["results"])
    completed = dict(payload.get("completed", {}))
    batch = [id_ for id_ in ids[cursor:cursor + _BULK_BATCH] if str(id_) not in completed]
    if not batch:
        return
    async with session_scope() as s:
        rows = {t.id: t for t in (await s.scalars(select(Track).where(Track.id.in_(batch)))).all()}
    slots = asyncio.Semaphore(p.transfer_slots.value - p.transfer_slots.reserve)
    checkpoint = asyncio.Lock()
    pause: RetryLater | None = None

    async def work(track_id: int) -> None:
        nonlocal cursor, pause
        async with slots:
            if pause is not None:
                return
            track = rows.get(track_id)
            outcome = "skipped"
            try:
                if track and track.codec in _LOSSY and track.nd_song_id and track.album and library_abs(track.path).is_file():
                    folder = stage / str(track_id)
                    folder.mkdir(exist_ok=True)
                    outcome = await _upgrade_one(track, p, folder, bulk=True,
                                                 delete_identical=bool(payload.get("delete_identical")))
            except RetryLater as e:
                pause = pause or e
                return
            except StorageFull as e:
                pause = RetryLater(6 * 3600, str(e))
                return
            except (OSError, SubsonicError, SQLAlchemyError):
                log.exception("Bulk FLAC upgrade paused at track %s", track_id)
                if pause is None or pause.delay_s < 600:
                    pause = RetryLater(600, "Не удалось безопасно заменить трек; повторим после проверки")
                return

            async with checkpoint, session_scope() as s:
                await s.execute(text("BEGIN IMMEDIATE"))
                row = await s.get(Job, job.id)
                if row is None:
                    return
                completed[str(track_id)] = outcome
                # Persist out-of-order results without moving past an unfinished track.
                while cursor < len(ids) and (done := completed.pop(str(ids[cursor]), None)) is not None:
                    results[done] = results.get(done, 0) + 1
                    cursor += 1
                row.payload_json = {**payload, "cursor": cursor, "results": results, "completed": completed}
            if outcome != "unavailable":
                await cache_set(_PREFIX + str(track_id), True, _RETRY_DAYS * 86400)

    async with asyncio.TaskGroup() as group:
        for track_id in batch:
            group.create_task(work(track_id))
    if pause is not None:
        raise pause
    if cursor < len(ids):
        raise RetryLater(0, f"Обработано {cursor}/{len(ids)}")
    log.info("Bulk FLAC finished: %s tracks, results=%s", cursor, results)


@handler(_KIND)
async def backfill(job: Job) -> None:
    p = svc.providers.get("soulseek")
    bulk = bool(job.payload_json.get("bulk_ids"))
    limit = get_settings().cfg.soulseek.flac_upgrades_per_day
    if not bulk and not limit:
        return
    if not isinstance(p, SoulseekProvider) or await p.health(force=bulk) != "ready":
        if bulk:
            raise RetryLater(_BULK_RECONNECT_S, "Soulseek пока недоступен")
        return
    if not await recover_pending():
        if bulk:
            raise RetryLater(1800, "Сначала нужно закончить восстановление предыдущей замены")
        raise UpgradeError("Сначала нужно закончить восстановление предыдущей замены")
    if bulk:
        stage = staging_dir_for("soulseek-upgrade", job.id)
        try:
            await _bulk_chunk(job, p, stage)
        finally:
            await asyncio.to_thread(cleanup_dir, stage)
        return
    async with session_scope() as s:
        rows = (await s.scalars(select(Track).outerjoin(CatalogCache, CatalogCache.key == _PREFIX + cast(Track.id, String))
            .where(Track.codec.in_(_LOSSY), Track.nd_song_id.is_not(None), Track.album.is_not(None),
                   Track.duration_s.between(10, 900), Track.source != "upload",
                   or_(CatalogCache.key.is_(None), CatalogCache.fetched_at < utcnow() - timedelta(days=_RETRY_DAYS)))
            .order_by(Track.bitrate_kbps.asc().nulls_last(), Track.id).limit(limit))).all()
    stage = staging_dir_for("soulseek-upgrade", job.id)
    try:
        for track in rows:
            if await _upgrade_one(track, p, stage, bulk=False) != "unavailable":
                await cache_set(_PREFIX + str(track.id), True, _RETRY_DAYS * 86400)
    finally:
        await asyncio.to_thread(cleanup_dir, stage)
