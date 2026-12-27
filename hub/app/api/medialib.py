"""The Navidrome library as the user's player sees it: artists, albums, «Понравившиеся», covers. The Android app
has these as native screens (Tempus); the PWA in a plain browser shows them from here (`web/src/pages/Home.tsx`,
`MediaLibrary.tsx`). Everything is asked of Navidrome as the user, so their stars and play counts are the ones shown.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from urllib.parse import quote, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import NdAlbumOut, NdArtistOut, NdArtistPageOut, NdHomeOut, NdLikedOut, NdSongOut
from app.auth import current_user, user_navidrome
from app.db import get_session
from app.config import get_settings
from app.library import cover_cache
from app.library.flac_upgrade import liked_tracks
from app.library.navidrome import NavidromeClient, SubsonicError
from app.mixes.resolve import library_track
from app.models import CatalogCache, ImportItem, Track, User

router = APIRouter(prefix="/api/nd", tags=["medialib"])

ALBUM_LISTS = ("recent", "frequent", "newest", "starred", "alphabeticalByName", "alphabeticalByArtist", "random")
HOME_ROW = 15
HOME_RADIO = 30
SMALL_COVER = 300
BIG_COVER = 1000


def cover_url(cover_id: str | None, size: int = SMALL_COVER) -> str | None:
    return f"/api/nd/cover/{quote(cover_id, safe='')}?size={size}" if cover_id else None


def album_out(a: dict) -> NdAlbumOut:
    return NdAlbumOut(id=a["id"], title=a.get("name") or a.get("title") or "", artist=a.get("artist") or "",
                      artist_id=a.get("artistId"), year=a.get("year") or None, song_count=a.get("songCount") or 0,
                      duration_s=a.get("duration") or 0, cover_url=cover_url(a.get("coverArt")),
                      starred=bool(a.get("starred")))


def artist_out(a: dict) -> NdArtistOut:
    return NdArtistOut(id=a["id"], name=a.get("name") or "", album_count=a.get("albumCount") or 0,
                       cover_url=cover_url(a.get("coverArt")), starred=bool(a.get("starred")))


async def songs_out(s: AsyncSession, songs: list[dict]) -> list[NdSongOut]:
    """Navidrome songs as tracks: the Hub's own record of the file gives the Deezer ref (mixes, «Моя волна» and
    listening data know the song by it), the rest are `nd:<song>`."""
    ids = [x["id"] for x in songs if x.get("id")]
    rows: dict[str, Track] = {}
    for i in range(0, len(ids), 500):
        q = select(Track).where(Track.nd_song_id.in_(ids[i:i + 500]))
        rows.update((t.nd_song_id, t) for t in (await s.execute(q)).scalars())
    out = []
    for x in songs:
        sid = x.get("id")
        if not sid:
            continue
        t = rows.get(sid)
        ref = library_track(t).ref if t is not None else f"nd:{sid}"
        artist = x.get("artist") or ""
        names = [a["name"] for a in x.get("artists") or [] if a.get("name")] or ([artist] if artist else [])
        out.append(NdSongOut(
            ref=ref, source="dz" if ref.startswith("dz:") else "nd", id=ref.split(":", 1)[1], title=x.get("title") or "",
            artist=artist, artists=names, album_title=x.get("album"), album_artist=x.get("displayAlbumArtist"),
            duration_s=x.get("duration"), track_no=x.get("track"), disc_no=x.get("discNumber"),
            isrc=(x.get("isrc") or [None])[0] if isinstance(x.get("isrc"), list) else x.get("isrc"),
            explicit=t.explicit if t is not None else None,
            cover_url=cover_url(x.get("coverArt"), BIG_COVER), cover_small_url=cover_url(x.get("coverArt")),
            owned=True, library_track_id=t.id if t is not None else None, nd_song_id=sid,
            nd_album_id=x.get("albumId"), nd_artist_id=x.get("artistId"),
        ))
    return out


async def nd_call(user: User, fn, not_found: str = "Не найдено в библиотеке"):
    """Runs `fn(nd)` as the user and turns Navidrome failures into HTTP errors: «not found» (70) → 404,
    «not authorized» (50, e.g. not the playlist's owner) → 403, any other Subsonic error or no answer → 502."""
    nd = user_navidrome(user)
    try:
        return await fn(nd)
    except SubsonicError as e:
        if e.code == 70:  # not found
            raise HTTPException(404, not_found) from e
        if e.code == 50:  # not authorized
            raise HTTPException(403, "Нет прав на это в библиотеке") from e
        raise HTTPException(502, f"Navidrome: {e.message}") from e
    except httpx.HTTPError as e:
        raise HTTPException(502, "Navidrome не отвечает") from e
    finally:
        await nd.aclose()


def _radio(artists: list[dict]) -> list[NdArtistOut]:
    """«Радиостанции»: every artist, the liked ones first, then those with more albums."""
    ranked = sorted(artists, key=lambda a: (not a.get("starred"), -(a.get("albumCount") or 0), (a.get("name") or "").casefold()))
    return [artist_out(a) for a in ranked]


async def track_count(nd: NavidromeClient) -> int | None:
    try:
        return (await nd.get_scan_status()).get("count")
    except (SubsonicError, httpx.HTTPError):
        return None


@router.get("/home", response_model=NdHomeOut)
async def home(user: User = Depends(current_user)):
    async def load(nd: NavidromeClient):
        return await asyncio.gather(*(nd.get_album_list2(t, size=HOME_ROW) for t in ("recent", "frequent", "newest", "starred")),
                                    nd.get_artists(), track_count(nd))

    recent, frequent, newest, starred, artists, count = await nd_call(user, load)
    return NdHomeOut(track_count=count, recent=[album_out(a) for a in recent], frequent=[album_out(a) for a in frequent],
                     newest=[album_out(a) for a in newest], starred=[album_out(a) for a in starred],
                     radio=_radio(artists)[:HOME_RADIO])


@router.get("/albums", response_model=list[NdAlbumOut])
async def albums(type: str = "alphabeticalByName", offset: int = Query(0, ge=0), size: int = Query(50, ge=1, le=500),
                 user: User = Depends(current_user)):
    if type not in ALBUM_LISTS:
        raise HTTPException(422, f"type: one of {', '.join(ALBUM_LISTS)}")
    return [album_out(a) for a in await nd_call(user, lambda nd: nd.get_album_list2(type, size=size, offset=offset))]


@router.get("/albums/{album_id}", response_model=NdAlbumOut)
async def album(album_id: str, user: User = Depends(current_user), s: AsyncSession = Depends(get_session, scope="function")):
    a = await nd_call(user, lambda nd: nd.get_album(album_id))
    if not a.get("id"):
        raise HTTPException(404, "Альбом не найден")
    out = album_out(a)
    out.tracks = await songs_out(s, a.get("song") or [])
    return out


@router.get("/artists", response_model=list[NdArtistOut])
async def artists(user: User = Depends(current_user)):
    return [artist_out(a) for a in await nd_call(user, lambda nd: nd.get_artists())]


@router.get("/artists/{artist_id}", response_model=NdArtistPageOut)
async def artist(artist_id: str, user: User = Depends(current_user)):
    a = await nd_call(user, lambda nd: nd.get_artist(artist_id))
    if not a.get("id"):
        raise HTTPException(404, "Исполнитель не найден")
    # newest year first, albums without a year last, ties by title
    albums_ = sorted(a.get("album") or [], key=lambda x: (not x.get("year"), -(x.get("year") or 0),
                                                          (x.get("name") or x.get("title") or "").casefold(), x.get("id") or ""))
    return NdArtistPageOut(artist=artist_out(a), albums=[album_out(x) for x in albums_])


@router.get("/songs/{song_id}", response_model=NdSongOut)
async def shared_track(song_id: str, user: User = Depends(current_user), s: AsyncSession = Depends(get_session, scope="function")):
    song = await nd_call(user, lambda nd: nd.get_song(song_id))
    if song.get("id") != song_id:
        raise HTTPException(404, "Трек не найден")
    return (await songs_out(s, [song]))[0]


class SharedLink(BaseModel):
    url: str = Field(max_length=2048)


@router.post("/resolve-link")
async def resolve_link(body: SharedLink, user: User = Depends(current_user), s: AsyncSession = Depends(get_session, scope="function")):
    from app.ai.links import UnsupportedLink, extract_from_link
    from app.matching.normalize import fingerprint

    try:
        p = urlsplit(body.url)
        if p.scheme not in {"http", "https"} or p.username or p.password or p.port not in {None, 80, 443}:
            raise UnsupportedLink()
        if p.hostname == "hub.pichenka007gd.ru" and re.fullmatch(r"/share/[A-Za-z0-9_-]{1,64}", p.path):
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(get_settings().navidrome_url.rstrip('/') + p.path)
                response.raise_for_status()
            raw = response.text.partition('window.__SHARE_INFO__ = ')[2]
            tracks = json.loads(json.JSONDecoder().raw_decode(raw)[0])["tracks"]
            if len(tracks) == 1:
                return {"id": tracks[0]["id"]}
            raise UnsupportedLink("Ссылка содержит несколько треков")
        if p.hostname in {"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com", "on.soundcloud.com"}:
            if not re.fullmatch(r"/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+){0,2}/?", p.path):
                raise UnsupportedLink()
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get("https://soundcloud.com/oembed", params={"format": "json", "url": body.url})
                response.raise_for_status()
            title, _, artist = response.json()["title"].rpartition(" by ")
            if not title:
                title, artist = artist, ""
        else:
            result = await extract_from_link(body.url)
            if not result.items:
                raise UnsupportedLink()
            if len(result.items) > 1:
                return {"query": result.items[0].album_raw or result.items[0].artist_raw or result.items[0].title_raw}
            artist, title = result.items[0].artist_raw, result.items[0].title_raw
    except (UnsupportedLink, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(422, "Не удалось прочитать музыкальную ссылку") from exc
    ids = list(await s.scalars(select(Track.nd_song_id).where(Track.fingerprint == fingerprint(artist, title),
                                                          Track.nd_song_id.is_not(None)).limit(2)))
    return {"id": ids[0]} if len(ids) == 1 else {"query": f"{artist} {title}".strip()[:120]}


class OfflineSongs(BaseModel):
    ids: list[str] = Field(max_length=500)


def _flac_source(t):
    from app.library.importer import library_abs

    if t.codec == 'flac':
        path = library_abs(t.path)
        if path.is_file() and path.suffix.lower() == '.flac' and path.resolve().is_relative_to(get_settings().library_dir.resolve()):
            return path
    return None


def _versions(tracks):
    result = {}
    for t in tracks:
        if path := _flac_source(t):
            stat = path.stat()
            result[t.nd_song_id] = f'{stat.st_size}-{stat.st_mtime_ns}'
    return result


@router.post('/flac')
async def flac_updates(body: OfflineSongs, user: User = Depends(current_user), s: AsyncSession = Depends(get_session, scope='function')):
    return await asyncio.to_thread(_versions, await liked_tracks(s, user.id, body.ids))


@router.get('/flac/{song_id}')
async def flac_file(song_id: str, version: str, user: User = Depends(current_user), s: AsyncSession = Depends(get_session, scope='function')):
    tracks = await liked_tracks(s, user.id, [song_id])
    path = await asyncio.to_thread(_flac_source, tracks[0]) if tracks else None
    if not path:
        raise HTTPException(404, 'Нет FLAC для этого лайка')
    stat = path.stat()
    if version != f'{stat.st_size}-{stat.st_mtime_ns}':
        raise HTTPException(409, 'Файл обновился')
    return FileResponse(path, media_type='audio/flac', headers={'Cache-Control': 'private, no-store'})


@router.get("/liked", response_model=NdLikedOut)
async def liked(user: User = Depends(current_user), s: AsyncSession = Depends(get_session, scope="function")):
    from app.favorites import parse_time, snapshot
    from app.imports.apply import _user_likes

    body = await nd_call(user, lambda nd: nd.get_starred2())
    states = await snapshot(s, user.id)
    decisions = {(st.target_type, alias): st for st in states.values() for alias in st.aliases}

    def state(typ, *, ref=None, nd_id=None):
        return decisions.get((typ, f"ref:{ref}")) or decisions.get((typ, f"nd:{nd_id}"))

    # The same own decisions as /api/starred override delayed ND/import snapshots.
    ranked = []
    seen = set()
    songs = body.get("song") or []
    for obj, song in zip([x for x in songs if x.get("id")], await songs_out(s, songs), strict=True):
        st = state("track", ref=song.ref, nd_id=song.nd_song_id)
        if st is not None and not st.liked:
            continue
        seen.update([f"ref:{song.ref}", f"nd:{song.nd_song_id}", *(st.aliases if st else [])])
        ranked.append((st.since if st else parse_time(obj.get("starred")), song))

    pending = {}
    for item in (await s.execute(_user_likes(user.id).where(ImportItem.status.in_(("waiting", "queued"))))).scalars():
        st = state("track", ref=item.ref)
        if st is None:
            pending.setdefault(item.ref, (item.raw_json or {}, None, None, []))
    for st in states.values():
        if st.target_type == "track" and st.liked:
            ref = st.ref or (f"nd:{st.nd_id}" if st.nd_id else None)
            if ref:
                pending[ref] = (st.data or {}, st.since, st.nd_id, st.aliases)

    # Read stored metadata in batches. Listing likes must never depend on a catalog
    # request or start a download; old likes can recover names from playback caches.
    cache_keys = {key for ref in pending for key in (f"listen:{ref}", f"mix:track:{ref}",
                  f"dz:track:{ref[3:]}" if ref.startswith("dz:") else "") if key}
    cached = {}
    keys = sorted(cache_keys)
    for start in range(0, len(keys), 500):
        for row in (await s.execute(select(CatalogCache).where(CatalogCache.key.in_(keys[start:start + 500])))).scalars():
            cached[row.key] = row.payload_json.get("v") or {}
    for ref, (data, since, nd_id, links) in pending.items():
        aliases = {f"ref:{ref}", *links, *([f"nd:{nd_id}"] if nd_id else [])}
        if seen.intersection(aliases):
            continue
        meta = {**cached.get(f"listen:{ref}", {}), **cached.get(f"mix:track:{ref}", {}),
                **cached.get(f"dz:track:{ref[3:]}", {}), **data}
        src, _, ident = ref.partition(":")
        if src not in ("dz", "hm", "mb", "nd", "file") or not ident:
            continue
        song = NdSongOut(ref=ref, source=src, id=ident, title=meta.get("title") or ref,
                         artist=meta.get("artist") or "", duration_s=meta.get("duration_s") or meta.get("duration"),
                         album_title=meta.get("album_title"), artist_ref=meta.get("artist_ref"),
                         album_ref=meta.get("album_ref"), cover_url=meta.get("cover_url"),
                         cover_small_url=meta.get("cover_small_url"), nd_song_id=nd_id, owned=bool(nd_id))
        ranked.append((since or parse_time(meta.get("liked_at")), song))
        seen.update(aliases)

    def visible(typ, obj):
        st = state(typ, nd_id=obj.get("id"))
        return st is None or st.liked

    ranked.sort(key=lambda pair: pair[0] or datetime.min, reverse=True)
    return NdLikedOut(songs=[song for _, song in ranked],
                      albums=[album_out(a) for a in sorted(body.get("album") or [], key=lambda x: x.get("starred") or "", reverse=True)
                              if visible("album", a)],
                      artists=[artist_out(a) for a in body.get("artist") or [] if visible("artist", a)])


@router.get("/cover/{cover_id}")
async def cover(cover_id: str, size: int | None = Query(None, ge=32, le=1500), user: User = Depends(current_user)):
    """A Navidrome cover (getCoverArt), so the page needs no Navidrome credentials; kept in an on-disk cache."""
    if hit := await asyncio.to_thread(cover_cache.read, cover_id, size):
        data, kind = hit
        return Response(data, media_type=kind, headers={"Cache-Control": "private, max-age=86400"})
    nd = user_navidrome(user)
    try:
        url, params = nd.cover_art_url_params(cover_id, size)
        r = await nd.http.get(url, params=params)
    except httpx.HTTPError as e:
        raise HTTPException(502, "Navidrome не отвечает") from e
    finally:
        await nd.aclose()
    kind = r.headers.get("content-type", "")
    if r.status_code != 200 or not kind.startswith("image/"):
        raise HTTPException(404, "Нет обложки")
    await asyncio.to_thread(cover_cache.write, cover_id, size, r.content)
    return Response(r.content, media_type=kind, headers={"Cache-Control": "private, max-age=86400"})
