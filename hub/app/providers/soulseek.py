"""Soulseek searches and queued transfers through the internal slskd v0 API (`docker-compose.yml`, profile
`soulseek`). A background source of library downloads only: a transfer waits in the peer's queue."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
from mutagen import MutagenError
from mutagen.flac import FLAC
from mutagen.mp3 import MP3

from app.catalog.cache import cache_get, cache_set
from app.config import MatchingCfg, SoulseekCfg
from app.library import tagger
from app.library.lossless import audit_flac
from app.library.probe import ProbeError
from app.library.storage import StorageFull, require_space
from app.matching.normalize import to_latin, uncensored_marker
from app.matching.soulseek import (
    album_in_path,
    fallback_search_terms,
    identify,
    matches_text,
    release_sides,
    remote_parts,
    search_terms,
    split_search_query,
)
from app.net import PrioritySemaphore, RateLimiter
from app.providers.base import Candidate, ProviderError, ProviderUnavailable, StreamSource, TrackQuery

_BATCHES = "/transfers/downloads/batches"
_POLL_S = 0.5
_HEALTH_TTL_S = 10
_IMAGE_EXTS = {"jpg", "jpeg", "png", "webp"}
_IMAGE_BYTES = 8 * 1024**2
# What a peer's audio file may be, by `soulseek.format`: "lossy" takes anything but FLAC (a peer mostly has MP3;
# the regular sources give Opus, which is why a lossless copy is not worth its 30 MB)
_WANTED = {"any": ("flac", "mp3"), "flac": ("flac",), "mp3": ("mp3",), "lossy": ("mp3",)}
_ALBUM_ART = ("cover", "folder", "album", "front", "albumart")
_ARTIST_PREFIX = "soulseek-artist:v1:"
_ARTIST_TTL = 3 * 86400
_ARTIST_WINDOW_S = 25
_ARTIST_ART = ("artist", "artistart", "artistphoto")
log = logging.getLogger(__name__)


def _positive(value: object) -> int:
    return value if type(value) is int and value > 0 else 0


@dataclass(frozen=True)
class RemoteFile:
    peer: str
    filename: str
    size: int
    format: str

    @classmethod
    def parse(cls, peer: object, filename: object, size: object, cfg: SoulseekCfg,
              *, artwork: bool = False) -> RemoteFile | None:
        if (not isinstance(peer, str) or not 0 < len(peer) <= 500 or peer in (".", "..")
                or any(ch in peer for ch in "/\\\x00")):
            return None
        if not isinstance(filename, str) or not 0 < len(filename) <= 4096 or "\x00" in filename:
            return None
        parts = remote_parts(filename)
        if any(part in (".", "..") for part in parts):
            return None
        extension = Path(parts[-1]).suffix.lower().lstrip(".")
        size = _positive(size)
        if artwork:
            if extension not in _IMAGE_EXTS or not 0 < size <= _IMAGE_BYTES:
                return None
        elif (extension not in ("flac", "mp3") or not 0 < size <= cfg.max_file_mb * 1024**2
              or extension not in _WANTED.get(cfg.format, ())):
            return None
        return cls(peer, filename, size, extension)

    @property
    def id(self) -> str:
        identity = json.dumps([self.peer, self.filename, self.size], ensure_ascii=True)
        return hashlib.sha256(identity.encode()).hexdigest()[:32]

    @property
    def route(self) -> str:
        return f"/transfers/downloads/{quote(self.peer, safe='')}"

    def matches(self, transfer: dict) -> bool:
        return transfer.get("filename") == self.filename and transfer.get("size") == self.size


def _uuid(value: object) -> str | None:
    try:
        return str(UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def _states(transfer: dict) -> set[str]:
    return {part.strip().casefold() for part in str(transfer.get("state", "")).split(",")}


class QualityRejected(ProviderError):
    """The peer's file itself is unacceptable (wrong format, too low bitrate, a transcode): retrying it is useless."""


class SoulseekProvider:
    name = "soulseek"
    streams = False

    def __init__(self, url: str, api_key: str, root: Path, cfg: SoulseekCfg, matching: MatchingCfg,
                 client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.matching = matching
        self.root = root
        self.api = f"{url.rstrip('/')}/api/v0"
        self.headers = {"X-API-Key": api_key}
        self._own_client = client is None
        self.client = client or httpx.AsyncClient(timeout=8, trust_env=False)
        self.search_slots = PrioritySemaphore(4)
        self.search_requests = PrioritySemaphore(4)
        self.search_rate = RateLimiter(1)
        self.transfer_slots = PrioritySemaphore(cfg.parallel_transfers)
        self.search_start = asyncio.Lock()
        self.transfer_start = asyncio.Lock()
        self.audio_checks = asyncio.Semaphore(6)
        self.file_locks = [asyncio.Lock() for _ in range(256)]
        self.disk_space = asyncio.Condition()
        self.disk_reserved = 0
        self.health_lock = asyncio.Lock()
        self.artist_locks: dict[str, asyncio.Lock] = {}
        self.health_cache: tuple[float, str] | None = None

    async def _api(self, method: str, path: str, *, allow_missing: bool = False,
                   request_timeout: float = 8, **kwargs):
        try:
            r = await self.client.request(method, self.api + path, headers=self.headers,
                                          timeout=request_timeout, **kwargs)
        except httpx.RequestError as exc:
            raise ProviderUnavailable("slskd недоступен") from exc
        if allow_missing and r.status_code == 404:
            return None
        if not r.is_success:
            error = ProviderUnavailable if r.status_code in (401, 403, 409, 429) or r.status_code >= 500 else ProviderError
            raise error(f"slskd: HTTP {r.status_code}")
        if not r.content:
            return None
        try:
            return r.json()
        except ValueError as exc:
            raise ProviderError("slskd вернул неверный JSON") from exc

    async def _delete(self, route: str) -> None:
        try:
            await self._api("DELETE", route, allow_missing=True, request_timeout=1)
        except ProviderError:
            pass  # cancelling a transfer is best effort

    async def health(self, *, force: bool = False) -> str:
        async with self.health_lock:
            if not force and self.health_cache and monotonic() - self.health_cache[0] < _HEALTH_TTL_S:
                return self.health_cache[1]
            try:
                data = await self._api("GET", "/application", request_timeout=3)
            except ProviderError as e:
                state = "auth_error" if str(e) in ("slskd: HTTP 401", "slskd: HTTP 403") else "unreachable"
            else:
                server = data.get("server") if isinstance(data, dict) else None
                if not isinstance(server, dict) or not isinstance(server.get("isLoggedIn"), bool):
                    state = "unreachable"
                elif server["isLoggedIn"]:
                    state = "ready"
                elif server.get("isConnecting") or server.get("isLoggingIn"):
                    state = "connecting"
                else:
                    state = "disconnected"
            self.health_cache = (monotonic(), state)
            return state

    async def probe_search(self) -> int:
        responses = await self._search("librivox", window_s=min(self.cfg.search_timeout_s, 5))
        return sum(len(r["files"]) for r in responses if isinstance(r, dict) and isinstance(r.get("files"), list))

    async def _search(self, term: str, *, window_s: float | None = None, wide: bool = False,
                      allow_s: float | None = None) -> list[dict]:
        window_s = window_s if window_s is not None else self.cfg.search_timeout_s
        route = f"/searches/{uuid4()}"
        await self.search_rate.wait()
        # slskd can set Completed before saving the results. Retention cleans up after it finishes writing.
        completed = False
        requested = False
        try:
            async with self.search_start:
                requested = True  # A lost POST response can still have registered this id.
                await self._api("POST", "/searches", json={
                    "id": route.rsplit("/", 1)[-1], "searchText": term,
                    "searchTimeout": round(window_s * 1000),
                    "fileLimit": 1500 if wide else 500, "responseLimit": 150 if wide else 60,
                })
            # slskd queues searches beyond its own concurrency; `allow_s` covers that wait, not just persistence.
            deadline = asyncio.get_running_loop().time() + window_s + (
                allow_s if allow_s is not None else (60 if wide else 0.5))
            while asyncio.get_running_loop().time() < deadline:
                state = await self._api("GET", route)
                if isinstance(state, dict):
                    completed = bool(state.get("isComplete") and state.get("endedAt"))
                    if {"errored", "cancelled"} & _states(state):
                        raise ProviderUnavailable("Поиск Soulseek прервался")
                    if completed:
                        break
                await asyncio.sleep(_POLL_S)
            responses = await self._api("GET", f"{route}/responses")
            if not isinstance(responses, list):
                raise ProviderError("slskd вернул неверный список результатов")
            if not completed and not responses:
                raise ProviderUnavailable("slskd не успел сохранить результаты поиска")
            return responses
        finally:
            if requested and not completed:
                try:
                    await self._api("PUT", route, allow_missing=True, request_timeout=1)
                except ProviderError:
                    pass  # The search will finish on its own if cancellation cannot reach slskd.

    def _accept_quality(self, remote: RemoteFile, file: dict) -> bool:
        if remote.format == "mp3":
            return _positive(file.get("bitRate")) >= self.cfg.min_mp3_bitrate_kbps
        return (_positive(file.get("bitDepth")) >= self.cfg.min_flac_bit_depth
                and _positive(file.get("sampleRate")) >= self.cfg.min_flac_sample_rate_hz)

    def _candidates(self, query: TrackQuery, responses: list[dict], *, filter_text: bool = False,
                    verify_audio: bool = False) -> list[Candidate]:
        found: dict[str, tuple[tuple, Candidate]] = {}
        sides = release_sides(query.album) if verify_audio else []
        for response in responses:
            if not isinstance(response, dict) or not isinstance(response.get("files"), list):
                continue
            for file in response["files"]:
                if not isinstance(file, dict) or file.get("isLocked"):
                    continue
                remote = RemoteFile.parse(response.get("username"), file.get("filename"), file.get("size"), self.cfg)
                if remote is None or remote.id in found or not self._accept_quality(remote, file):
                    continue
                if filter_text and not matches_text(remote.filename, query.artist):
                    continue
                duration = _positive(file.get("length")) or None
                if query.duration_s and duration and abs(query.duration_s - duration) > self.matching.duration_tolerance_s:
                    continue
                identity = identify(remote.filename, query, artist_min=self.matching.artist_min_ratio)
                if identity is None and not verify_audio:
                    continue
                album_match = album_in_path(remote.filename, query.album)
                if identity is None and not (remote.format == "flac" and duration and query.duration_s
                        and (album_match or (matches_text(remote.filename, query.artist)
                             and any(matches_text(remote.filename, side) for side in sides)))):
                    continue
                bit_rate = _positive(file.get("bitRate")) or None
                free_slot = response.get("hasFreeUploadSlot") is True
                queue = response.get("queueLength")
                order = (remote.format != "flac", identity is None, -(identity.confidence if identity else 0),
                         not album_match, not free_slot,
                         queue if type(queue) is int and queue >= 0 else 10**6,
                         -_positive(response.get("uploadSpeed")))
                found[remote.id] = (order, Candidate(
                    provider=self.name, provider_id=remote.id, artist=identity.artist if identity else query.artist,
                    title=identity.title if identity else query.title, album=query.album if album_match else None,
                    duration_s=duration, bitrate_kbps=bit_rate, explicit=identity.explicit if identity else None, enriched=True,
                    page_url=f"soulseek://file/{remote.id}",
                    extra={"peer": remote.peer, "filename": remote.filename, "size": remote.size,
                           "format": remote.format, "bit_depth": _positive(file.get("bitDepth")) or None,
                           "sample_rate_hz": _positive(file.get("sampleRate")) or None,
                           **({"audio_probe": True} if identity is None else {}),
                           "uncensored": uncensored_marker(remote_parts(remote.filename)[-1])},
                ))
        return [candidate for _, candidate in sorted(found.values(), key=lambda pair: pair[0])]

    async def _search_group(self, terms: list[str], window: float, *, wide: bool,
                            allow_s: float | None = None) -> list[dict]:
        if not terms:
            return []

        async def one(term: str) -> list[dict]:
            async with self.search_requests:
                return await self._search(term, window_s=window, wide=wide, allow_s=allow_s)

        results = await asyncio.gather(*(one(term) for term in terms), return_exceptions=True)
        ok = [r for r in results if isinstance(r, list)]
        if not ok and isinstance(results[0], BaseException):
            raise results[0]
        return [r for responses in ok for r in responses]

    async def search(self, q: TrackQuery, limit: int = 10, *, quick: bool = False, deep: bool = False,
                     verify_audio: bool = False) -> list[Candidate]:
        q = split_search_query(q)
        terms = search_terms(q)
        fallback = fallback_search_terms(q, include_release_sides=verify_audio)
        async with self.search_slots:
            if quick:
                # The UI keeps its deadline. Don't spend most of it on a compound query before trying the short one.
                queries = [*terms[:1], *(fallback[:1] or terms[1:2])]
                responses = await self._search_group(queries, min(self.cfg.search_timeout_s, 2.35), wide=False)
                return self._candidates(q, responses, filter_text=not q.title)[:limit]
            if deep:
                window = max(self.cfg.search_timeout_s, 10)
                responses = await self._search_group(terms[:2], window, wide=True)
                candidates = self._candidates(q, responses, verify_audio=verify_audio)
                if len({c.extra["peer"] for c in candidates if not verify_audio or c.extra["format"] == "flac"}) < 2:
                    responses += await self._search_group(fallback[:4] if verify_audio else fallback[:3], window, wide=True)
                    candidates = self._candidates(q, responses, verify_audio=verify_audio)
                if not candidates and await self.health(force=True) != "ready":
                    raise ProviderUnavailable("Soulseek отключился во время поиска")
                return candidates[:limit]
            for term in terms:
                if candidates := self._candidates(q, await self._search(term)):
                    return candidates[:limit]
        return []

    async def artist_candidates(self, q: TrackQuery) -> list[Candidate]:
        """Match one track against a wide search for its whole artist, cached: an artist with many tracks in the
        library costs one search, not one per track. Falls back to `upgrade_search` at the caller."""
        artist = q.artist.strip()
        key = _ARTIST_PREFIX + artist.casefold()
        lock = self.artist_locks.setdefault(key, asyncio.Lock())
        async with lock:
            responses = await cache_get(key)
            if not isinstance(responses, list):
                # One term at a time: slskd runs four searches in total and queues the rest past our deadline.
                variants: dict[str, str] = {}
                for term in (artist, to_latin(artist)):
                    if term:
                        variants.setdefault(term.casefold(), term)
                responses = []
                for term in variants.values():
                    async with self.search_slots:
                        responses = await self._search_group([term], _ARTIST_WINDOW_S, wide=True, allow_s=180)
                    if responses:
                        break
                await cache_set(key, responses, _ARTIST_TTL)
        return self._candidates(q, responses, verify_audio=True)

    async def upgrade_search(self, q: TrackQuery) -> AsyncIterator[list[Candidate]]:
        terms = search_terms(q)
        fallback = fallback_search_terms(q, include_release_sides=True)
        seen: set[str] = set()
        failed = None
        for variants, window in ((terms[:2], 10), (fallback[:3], 18),
                                 ([*terms[2:], *fallback[3:], *release_sides(q.album)], 25)):
            fresh = [term for term in dict.fromkeys(variants) if term not in seen]
            if not fresh:
                continue
            seen.update(fresh)
            try:
                async with self.search_slots:
                    responses = await self._search_group(fresh, window, wide=True)
            except ProviderError as e:
                if await self.health(force=True) != "ready":
                    raise
                failed = e
                continue
            yield self._candidates(q, responses, verify_audio=True)
        if failed is not None:
            raise failed

    async def enrich(self, c: Candidate) -> Candidate:
        return c

    async def stream(self, c: Candidate) -> StreamSource:
        raise ProviderError("Soulseek передаёт файл целиком")

    def _completed(self, remote: RemoteFile, batch: str) -> Path | None:
        root = self.root.resolve()
        directory = root / "homemusic" / batch
        if not directory.is_dir() or directory.resolve() != directory:
            return None
        # slskd sanitizes the basename and may rename it. Each batch contains exactly one requested file.
        files = [p for p in directory.iterdir() if not p.is_symlink() and p.is_file()
                 and p.suffix.lower() == f".{remote.format}" and p.stat().st_size == remote.size]
        return files[0] if len(files) == 1 else None

    async def _previous(self, remote: RemoteFile) -> tuple[str, str | Path] | None:
        history = await self._api("GET", remote.route, allow_missing=True)
        if history is None:
            return None
        if not isinstance(history, dict) or not isinstance(history.get("directories"), list):
            raise ProviderError("slskd вернул неверный список загрузок")
        for directory in history["directories"]:
            if not isinstance(directory, dict) or not isinstance(directory.get("files"), list):
                continue
            for transfer in directory["files"]:
                if not isinstance(transfer, dict) or not remote.matches(transfer):
                    continue
                batch, transfer_id = _uuid(transfer.get("batchId")), _uuid(transfer.get("id"))
                if not batch or not transfer_id:
                    continue
                state = _states(transfer)
                if "succeeded" in state:
                    if path := await asyncio.to_thread(self._completed, remote, batch):
                        return batch, path
                elif "completed" not in state or transfer.get("nextAttemptAt"):
                    return batch, transfer_id
        return None

    async def _enqueue(self, remote: RemoteFile) -> tuple[str, str]:
        batch = str(uuid4())
        async with self.transfer_start:
            try:
                response = await self._api("POST", _BATCHES, json={
                    "id": batch, "username": remote.peer,
                    "files": [{"filename": remote.filename, "size": remote.size}],
                    "options": {"destination": f"homemusic/{batch}"},
                })
            except ProviderUnavailable:
                # A lost POST response can still have created the batch. Recover by the supplied ID.
                response = {"batch": await self._api("GET", f"{_BATCHES}/{batch}", allow_missing=True)}
        record = response.get("batch") if isinstance(response, dict) else None
        transfers = record.get("transfers") if isinstance(record, dict) else None
        for transfer in transfers if isinstance(transfers, list) else []:
            if isinstance(transfer, dict) and remote.matches(transfer) and (transfer_id := _uuid(transfer.get("id"))):
                return batch, transfer_id
        raise ProviderError("slskd не поставил файл в очередь")

    async def _wait(self, remote: RemoteFile, batch: str, transfer_id: str,
                    on_progress: Callable[[float], None] | None, *, inactivity_only: bool = False) -> Path:
        route = f"{remote.route}/{transfer_id}"
        high_water, last_progress = 0, monotonic()
        try:
            async with asyncio.timeout(self.cfg.transfer_timeout_s) as deadline:
                while True:
                    transfer = await self._api("GET", route)
                    if not isinstance(transfer, dict) or not remote.matches(transfer):
                        raise ProviderError("slskd вернул другую загрузку")
                    state = _states(transfer)
                    if "succeeded" in state:
                        # slskd records success before moving the file into the completed directory.
                        if path := await asyncio.to_thread(self._completed, remote, batch):
                            return path
                    elif "completed" in state and not transfer.get("nextAttemptAt"):
                        raise ProviderError("Загрузка Soulseek завершилась ошибкой")
                    received = _positive(transfer.get("bytesTransferred"))
                    if received > high_water:
                        high_water, last_progress = received, monotonic()
                        if inactivity_only:
                            deadline.reschedule(asyncio.get_running_loop().time() + self.cfg.transfer_timeout_s)
                    elif self.cfg.stall_timeout_s and monotonic() - last_progress >= self.cfg.stall_timeout_s:
                        raise TimeoutError
                    if on_progress:
                        on_progress(min(0.99, received / remote.size))
                    await asyncio.sleep(_POLL_S)
        except TimeoutError as exc:
            await self._delete(route)
            raise ProviderError("Истекло время ожидания загрузки Soulseek") from exc
        except asyncio.CancelledError:
            await self._delete(route)
            raise

    def _check_quality(self, source: Path, format: str) -> None:
        try:
            if format == "mp3":
                ok = round(MP3(source).info.bitrate / 1000) >= self.cfg.min_mp3_bitrate_kbps
            else:
                info = FLAC(source).info
                ok = (info.bits_per_sample >= self.cfg.min_flac_bit_depth
                      and info.sample_rate >= self.cfg.min_flac_sample_rate_hz)
        except MutagenError as exc:
            raise QualityRejected("Файл Soulseek не соответствует формату") from exc
        if not ok:
            raise QualityRejected("Файл Soulseek не соответствует настройкам качества")

    def _remote(self, c: Candidate) -> RemoteFile:
        remote = RemoteFile.parse(c.extra.get("peer"), c.extra.get("filename"), c.extra.get("size"), self.cfg)
        if remote is None or remote.id != c.provider_id:
            raise ProviderError("Некорректный файл Soulseek")
        return remote

    async def _receive(self, remote: RemoteFile, dest_dir: Path,
                       on_progress: Callable[[float], None] | None = None, *, inactivity_only: bool = False) -> Path:
        lock = self.file_locks[int(remote.id[:2], 16) % len(self.file_locks)]
        async with lock, self.transfer_slots:
            previous = await self._previous(remote)
            reserve = remote.size if previous is None or not isinstance(previous[1], Path) else 0
            if reserve:
                async with self.disk_space:
                    while True:
                        try:
                            require_space(self.root, self.disk_reserved + reserve)
                        except StorageFull:
                            if not self.disk_reserved:
                                raise
                            await self.disk_space.wait()
                        else:
                            self.disk_reserved += reserve
                            break
            try:
                batch, result = previous or await self._enqueue(remote)
                source = result if isinstance(result, Path) else await self._wait(
                    remote, batch, result, on_progress, inactivity_only=inactivity_only)
                dest = dest_dir / f"soulseek_{remote.id}.{remote.format}"
                await asyncio.to_thread(shutil.copyfile, source, dest)
                # The batch folder held only this file: slskd doesn't keep a second copy of the library.
                await asyncio.to_thread(shutil.rmtree, source.parent, True)
            finally:
                if reserve:
                    async with self.disk_space:
                        self.disk_reserved -= reserve
                        self.disk_space.notify_all()
        return dest

    async def fetch(self, c: Candidate, dest_dir: Path, on_progress: Callable[[float], None] | None = None,
                    *, inactivity_only: bool = False) -> Path:
        remote = self._remote(c)
        dest = await self._receive(remote, dest_dir, on_progress, inactivity_only=inactivity_only)
        try:
            error = None
            async with self.audio_checks:
                try:
                    await asyncio.to_thread(self._check_quality, dest, remote.format)
                    if remote.format == "flac" and (hz := await audit_flac(dest)):
                        raise QualityRejected(f"Подозрение на перекодированный FLAC: резкий срез около {hz / 1000:g} кГц")
                except ProviderError as e:
                    error = e
                except (ProbeError, TimeoutError) as e:
                    error = ProviderError(f"Проверка FLAC не прошла: {str(e) or 'превышено время ожидания'}")
                if self.cfg.index_metadata:
                    from app.catalog.soulseek_index import remember_audio

                    await remember_audio(remote, dest, usable=error is None)
            if error is not None:
                raise error
        except (ProviderError, asyncio.CancelledError):
            dest.unlink(missing_ok=True)
            raise
        if on_progress:
            on_progress(1)
        return dest

    async def artwork(self, c: Candidate, kind: str, dest_dir: Path) -> bytes | None:
        """The peer's own folder picture for this file (cover.jpg / folder … or artist.jpg) — asked on demand."""
        remote = self._remote(c)
        sep = "\\" if "\\" in remote.filename else "/"
        parts = remote_parts(remote.filename)
        directory = sep.join(parts[:-1])
        names = _ALBUM_ART if kind == "cover" else _ARTIST_ART
        data = await self._directory_art(remote, directory, names, dest_dir)
        if data is None and kind == "artist" and len(parts) >= 4:
            data = await self._directory_art(remote, sep.join(parts[:-2]), names, dest_dir)
        return data

    async def _directory_art(self, remote: RemoteFile, directory: str, names: tuple[str, ...],
                             dest_dir: Path) -> bytes | None:
        if not directory:
            return None
        sep = "\\" if "\\" in remote.filename else "/"
        try:
            async with asyncio.timeout(9):
                data = await self._api("POST", f"/users/{quote(remote.peer, safe='')}/directory",
                                       json={"directory": directory}, request_timeout=5)
                files = data.get("files") if isinstance(data, dict) else None
                if not isinstance(files, list):
                    return None
                found = []
                for file in files:
                    if not isinstance(file, dict) or not isinstance(name := file.get("filename"), str):
                        continue
                    if len(remote_parts(name)) != 1 or Path(name).stem.casefold() not in names:
                        continue
                    if art := RemoteFile.parse(remote.peer, f"{directory}{sep}{name}", file.get("size"),
                                               self.cfg, artwork=True):
                        found.append((names.index(Path(name).stem.casefold()), art))
                if not found:
                    return None
                _, chosen = min(found, key=lambda x: (x[0], x[1].size))
                path = await self._receive(chosen, dest_dir)
                try:
                    return await asyncio.to_thread(tagger.prepare_cover, path.read_bytes())
                finally:
                    path.unlink(missing_ok=True)
        except (ProviderError, OSError, TimeoutError, ValueError) as e:
            log.debug("Soulseek artwork unavailable: %s", type(e).__name__)
            return None

    async def metadata(self, c: Candidate, audio: Path, *, artist_art: bool = False) -> tuple[dict, bytes | None, bytes | None]:
        remote = self._remote(c)
        sep = "\\" if "\\" in remote.filename else "/"
        parts = remote_parts(remote.filename)
        directory = sep.join(parts[:-1])
        tags = await asyncio.to_thread(tagger.read_tags, audio)
        cover = await asyncio.to_thread(tagger.read_cover, audio) if tags["has_cover"] else None
        if cover and len(cover) <= _IMAGE_BYTES:
            try:
                cover = await asyncio.to_thread(tagger.prepare_cover, cover)
            except ValueError:
                cover = None
        else:
            cover = None
        if cover is None:
            cover = await self._directory_art(remote, directory, _ALBUM_ART, audio.parent)
        artist = await self._directory_art(remote, directory, _ARTIST_ART, audio.parent) if artist_art else None
        if artist_art and artist is None and len(parts) >= 4:
            artist = await self._directory_art(remote, sep.join(parts[:-2]), _ARTIST_ART, audio.parent)
        return tags, cover, artist

    async def aclose(self) -> None:
        if self._own_client:
            await self.client.aclose()
