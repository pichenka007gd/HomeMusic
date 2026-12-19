"""Unified search: library + catalog (Deezer, fallback hitmoz), and raw provider search."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app import listen
from app.api.library import track_out
from app.api.schemas import ProviderSearchOut, SearchHistoryIn, SearchHistoryOut, SearchOut, SearchTracksOut
from app.auth import current_user
from app.catalog import soulseek_index
from app.catalog.models import CatalogTrack, SearchResults
from app.config import get_settings
from app.db import get_session
from app.events import bus
from app.library.owned import annotate_albums, annotate_tracks
from app.matching.normalize import has_cyrillic, normalize_title
from app.matching.select import rank_candidates
from app.models import SearchHistory, Track, User, utcnow
from app.providers.base import TrackQuery
from app.providers.soulseek import SoulseekProvider
from app.services import svc

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/search", tags=["search"])

ROW_LIMIT = 12  # artists and albums: one horizontal row each
TRACK_PAGE = 25  # tracks: the first page, then more as the list is scrolled (GET /api/search/tracks)
HISTORY_LIMIT = 30
SEARCH_BUDGET_S = 4.0  # leave headroom for typeahead debounce and transport


def _discard_search(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


async def search_results(*calls: Coroutine, budget_s: float | None = None) -> list[Any]:
    """Keep finished results at the deadline; cancellation/peer cleanup must not delay the response."""
    if not calls:
        return []
    tasks = [asyncio.create_task(call) for call in calls]
    try:
        done, _ = await asyncio.wait(tasks, timeout=SEARCH_BUDGET_S if budget_s is None else budget_s)
        out = []
        for task in tasks:
            if task not in done or task.cancelled():
                out.append(TimeoutError())
            elif error := task.exception():
                out.append(error)
            else:
                out.append(task.result())
        return out
    finally:
        for task in tasks:
            task.cancel()
            task.add_done_callback(_discard_search)


def _recent_queries(user_id: int):
    return select(SearchHistory).where(SearchHistory.user_id == user_id).order_by(
        SearchHistory.searched_at.desc(), SearchHistory.query_key
    ).limit(HISTORY_LIMIT)


@router.get("/history", response_model=SearchHistoryOut)
async def search_history(response: Response, user: User = Depends(current_user),
                         s: AsyncSession = Depends(get_session, scope="function")):
    response.headers["Cache-Control"] = "no-store"
    rows = (await s.execute(_recent_queries(user.id))).scalars()
    return SearchHistoryOut(queries=[row.query for row in rows])


@router.post("/history", response_model=dict[str, bool])
async def remember_search(body: SearchHistoryIn, user: User = Depends(current_user),
                          s: AsyncSession = Depends(get_session, scope="function")):
    # Start with a write: concurrent devices serialize their upsert and pruning in SQLite.
    stmt = insert(SearchHistory).values(
        user_id=user.id, query_key=body.query.casefold(), query=body.query, searched_at=utcnow()
    )
    await s.execute(stmt.on_conflict_do_update(
        index_elements=[SearchHistory.user_id, SearchHistory.query_key],
        set_={"query": stmt.excluded.query, "searched_at": stmt.excluded.searched_at},
    ))
    keep = _recent_queries(user.id).with_only_columns(SearchHistory.query_key)
    await s.execute(delete(SearchHistory).where(
        SearchHistory.user_id == user.id, SearchHistory.query_key.not_in(keep)
    ))
    await s.commit()
    bus.publish(user.id, "search_history", {})
    return {"ok": True}


@router.delete("/history", response_model=dict[str, bool])
async def clear_search_history(user: User = Depends(current_user),
                               s: AsyncSession = Depends(get_session, scope="function")):
    await s.execute(delete(SearchHistory).where(SearchHistory.user_id == user.id))
    await s.commit()
    bus.publish(user.id, "search_history", {})
    return {"ok": True}


async def search_library(s: AsyncSession, q: str, limit: int = 20) -> list[Track]:
    like = f"%{q}%"
    rows = (
        await s.execute(
            select(Track)
            .where(or_(Track.title.ilike(like), Track.artist.ilike(like), Track.album.ilike(like)))
            .limit(limit)
        )
    ).scalars().all()
    if rows:
        return list(rows)
    # SQLite LIKE is case-insensitive only for ASCII: fall back to normalized matching in Python
    nq = normalize_title(q).text
    if not nq:
        return []
    out = []
    for t in (await s.execute(select(Track))).scalars():
        hay = normalize_title(f"{t.artist} {t.title} {t.album or ''}").text
        if all(w in hay for w in nq.split()):
            out.append(t)
            if len(out) >= limit:
                break
    return out


@router.get("", response_model=SearchOut)
async def search(q: str = Query(min_length=1), user: User = Depends(current_user),
                 s: AsyncSession = Depends(get_session, scope="function")):
    q = q.strip()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SEARCH_BUDGET_S
    out = SearchOut(library=[track_out(t) for t in await search_library(s, q)])
    res = SearchResults()
    if svc.deezer is not None:
        catalog, tracks = await search_results(svc.deezer.search(q, kinds=("artist", "album"), limit=ROW_LIMIT),
                                               svc.deezer.search_track_page(q, 0, TRACK_PAGE),
                                               budget_s=max(0, deadline - loop.time()))
        if not isinstance(catalog, Exception):
            res = catalog
        if not isinstance(tracks, Exception):
            res.tracks, out.tracks_next = tracks
        if isinstance(catalog, Exception) or isinstance(tracks, Exception):
            out.errors.append("Deezer не успел вернуть все результаты" if isinstance(catalog, TimeoutError)
                              or isinstance(tracks, TimeoutError) else "Каталог Deezer недоступен")
    left = deadline - loop.time()
    if left > 0 and not (res.artists or res.tracks) and has_cyrillic(q) and svc.hitmoz_catalog is not None:
        [artists] = await search_results(svc.hitmoz_catalog.search_artists(q), budget_s=left)
        if isinstance(artists, Exception):
            out.errors.append("Каталог hitmoz недоступен")
        else:
            res.artists = artists
    out.artists = res.artists
    out.albums = await annotate_albums(s, res.albums, user.id)
    out.tracks = await annotate_tracks(s, _unique(res.tracks), user.id)
    return out


def _unique(tracks: list[CatalogTrack]) -> list[CatalogTrack]:
    """Deezer may list a track twice; the PWA keys rows by ref."""
    seen: set[str] = set()
    return [t for t in tracks if not (t.ref in seen or seen.add(t.ref))]


@router.get("/tracks", response_model=SearchTracksOut)
async def search_tracks(q: str = Query(min_length=1), offset: int = Query(0, ge=0),
                        limit: int = Query(TRACK_PAGE, ge=1, le=100), user: User = Depends(current_user),
                        s: AsyncSession = Depends(get_session, scope="function")):
    """More catalog tracks for `/api/search` (Deezer only: the hitmoz fallback has no pages)."""
    if svc.deezer is None:
        return SearchTracksOut()
    try:
        async with asyncio.timeout(SEARCH_BUDGET_S):
            tracks, nxt = await svc.deezer.search_track_page(q.strip(), offset, limit)
    except Exception as e:
        log.warning("deezer search page failed: %r", e)
        raise HTTPException(502, "Каталог Deezer недоступен") from e
    return SearchTracksOut(tracks=await annotate_tracks(s, _unique(tracks), user.id), next_offset=nxt)


@router.get("/providers", response_model=ProviderSearchOut)
async def search_providers(q: str = Query(min_length=1, max_length=200), provider: str | None = None,
                           group: Literal["sources", "reuploads"] | None = None,
                           user: User = Depends(current_user)):
    """Raw downloadable files. "Artist - Title" is split for ranking; otherwise results keep provider order.
    `group`: only the regular sources, or only re-uploads by small channels (slower: SoundCloud takes seconds).
    Soulseek files must be downloaded before they can be played; the other sources keep their usual preview."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SEARCH_BUDGET_S + 0.3
    artist, _, title = q.partition(" - ")
    tq = TrackQuery(artist=artist.strip() if title else q.strip(), title=title.strip() if title else "")
    reuploads = {p.name for p in svc.reupload_providers()}
    names = [provider] if provider else [n for n in svc.providers
                                         if group is None or (n in reuploads) == (group == "reuploads")]
    names.sort(key=lambda name: name != "soulseek")
    out = ProviderSearchOut()

    async def one(name: str):
        p = svc.providers.get(name)
        if p is None:
            return []
        try:
            if isinstance(p, SoulseekProvider):
                if len(q.strip()) < 3:
                    return []
                if await p.health() != "ready":
                    out.errors.append("Soulseek: нет подключения к сети")
                    return []
                raw = await p.search(tq, limit=15, quick=True)
            else:
                raw = await p.search(tq, limit=15)
        except TimeoutError:
            out.errors.append(f"{name}: превышено время поиска")
            return []
        except Exception as e:
            out.errors.append(f"{name}: {e}")
            return []
        if title:
            ranked = rank_candidates(tq, raw, get_settings().cfg.matching)
            return ranked or raw
        return raw

    for name, result in zip(names, await search_results(*(one(n) for n in names)), strict=True):
        if isinstance(result, TimeoutError):
            out.errors.append(f"{name}: превышено время поиска")
        elif isinstance(result, Exception):
            raise result
        else:
            out.candidates.extend(result)
    [remembered] = await search_results(listen.remember_files(out.candidates), budget_s=max(0.05, deadline - loop.time()))
    if isinstance(remembered, Exception) and not isinstance(remembered, TimeoutError):
        raise remembered
    soulseek = [c for c in out.candidates if c.provider == "soulseek"]
    if soulseek:
        if get_settings().cfg.soulseek.index_metadata:
            listen._spawn(soulseek_index.observe(soulseek), background=True)
        if (left := deadline - loop.time()) > 0:
            [decorated] = await search_results(soulseek_index.decorate(soulseek), budget_s=left)
            if not isinstance(decorated, Exception):
                live = iter(decorated)
                out.candidates = [next(live) if c.provider == "soulseek" else c for c in out.candidates]
    elif provider == "soulseek" and len(q.strip()) >= 3:
        if (left := deadline - loop.time()) > 0:
            [cached] = await search_results(soulseek_index.matching(q), budget_s=left)
            if not isinstance(cached, Exception):
                out.indexed = cached
    play_fast = get_settings().cfg.soulseek.flac_after_play
    out.candidates = [c.model_copy(update={"extra": {**{k: v for k, v in c.extra.items() if k not in {"peer", "filename"}},
                                                    "play_fast": play_fast}})
                      if c.provider == "soulseek" else c for c in out.candidates]
    return out


@router.get("/soulseek/{item_id}/art/{kind}")
async def soulseek_art(kind: Literal["cover", "artist"], item_id: str = Path(pattern=r"^[0-9a-f]{32}$"),
                       user: User = Depends(current_user)):
    if data := await soulseek_index.artwork(item_id, kind):
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})
    raise HTTPException(404, "Нет обложки")
