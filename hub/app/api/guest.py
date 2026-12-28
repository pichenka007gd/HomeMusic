"""Anonymous search and audio; never grants a Hub or Navidrome session."""

from __future__ import annotations

import asyncio
import hmac
from functools import lru_cache
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network
from time import time
from typing import Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.dialects.sqlite import insert
from starlette.background import BackgroundTask

from app import guest_profiles, listen
from app.library import cover_cache
from app.api.medialib import HOME_RADIO, HOME_ROW, album_out, artist_out, track_count
from app.api.schemas import NdAlbumOut, NdArtistOut, NdArtistPageOut, NdHomeOut
from app.api.search import search_library, search_results
from app.catalog.deezer import DeezerError
from app.config import get_settings
from app.db import session_scope
from app.library.navidrome import SubsonicError, admin_client
from app.models import GuestUsage, Track
from app.services import svc

router = APIRouter(prefix="/api/guest", tags=["guest"])
LIMITS = {"signup": (5, 30), "home": (15, 240), "search": (20, 120), "play": (90, 360), "download": (5, 40),
          "profile": (12, 240), "favorite": (25, 180), "event": (80, 500), "wave": (10, 100),
          "catalog": (45, 400), "cover": (150, 1500)}
GUEST_DAILY_LIMIT = 1000
MINUTES_PER_DAY = 24 * 60
REF = r"^(nd:[a-zA-Z0-9_-]{1,61}|dz:[0-9]{1,24})$"


class GuestTrack(BaseModel):
    ref: str = Field(pattern=REF)
    title: str = Field(max_length=512)
    artist: str = Field(max_length=512)


class GuestFavorite(GuestTrack):
    liked: bool


class GuestEvent(GuestTrack):
    kind: Literal["start", "finish", "skip"]
    position_s: float | None = Field(None, ge=0, le=86400)
    duration_s: float | None = Field(None, ge=0, le=86400)
    wave: bool = False


@lru_cache(maxsize=4)
def _edge_networks(cidrs: str) -> tuple[IPv4Network | IPv6Network, ...]:
    return tuple(ip_network(cidr.strip()) for cidr in cidrs.split(",")) if cidrs else ()


def _guest_address(request: Request, cidrs: str) -> IPv4Address | IPv6Address:
    try:
        address = ip_address(request.client.host if request.client else "")
        if request.url.scheme == "https" and any(address in network for network in _edge_networks(cidrs)):
            connecting_ip = request.headers.getlist("cf-connecting-ip")
            if len(connecting_ip) != 1:
                raise ValueError("Missing or ambiguous Cloudflare visitor address")
            address = ip_address(connecting_ip[0])
    except ValueError as exc:
        raise HTTPException(400, "Не удалось определить IP") from exc
    return (address.ipv4_mapped or address) if isinstance(address, IPv6Address) else address


async def _allow(request: Request, action: str) -> None:
    settings = get_settings()
    if action != 'signup' and not settings.public_guest_enabled:
        raise HTTPException(404, "Гостевой режим отключён")
    if not settings.hub_secret_key:
        raise HTTPException(503, "Гостевой режим не настроен")
    address = _guest_address(request, settings.guest_cloudflare_edge_cidrs)
    identity = hmac.digest(settings.hub_secret_key.encode(), b"guest:" + address.packed, "sha256").hex()
    now = int(time())
    minute = now // 60
    day_start = minute // MINUTES_PER_DAY * MINUTES_PER_DAY
    per_ip, global_limit = LIMITS[action]
    async with session_scope() as s:
        daily = (identity, 'signup_daily', day_start, 20) if action == 'signup' else (identity, 'daily', day_start, GUEST_DAILY_LIMIT)
        for key, bucket, window, limit in (daily,
                                           (identity, action, minute, per_ip), ("global", action, minute, global_limit)):
            stmt = insert(GuestUsage).values(profile=key, action=bucket, minute=window, requests=1)
            row = await s.execute(stmt.on_conflict_do_update(
                index_elements=[GuestUsage.profile, GuestUsage.action],
                set_={"minute": window, "requests": case((GuestUsage.minute == window, GuestUsage.requests + 1), else_=1)},
                where=or_(GuestUsage.minute != window, GuestUsage.requests < limit),
            ))
            if row.rowcount != 1:
                if bucket == 'signup_daily':
                    raise HTTPException(429, 'Слишком много попыток регистрации. Попробуйте завтра')
                if bucket == "daily":
                    retry = (day_start + MINUTES_PER_DAY) * 60 - now
                    raise HTTPException(429, f"Дневной лимит гостя: {GUEST_DAILY_LIMIT} запросов (сброс в 00:00 UTC)",
                                        headers={"Retry-After": str(retry)})
                raise HTTPException(429, "Слишком много запросов. Попробуйте через минуту", headers={"Retry-After": "60"})
        await s.execute(delete(GuestUsage).where(GuestUsage.minute < minute - MINUTES_PER_DAY))


@router.get("/home")
async def home(request: Request):
    await _allow(request, "home")
    nd = admin_client()
    try:
        return {"track_count": await track_count(nd)}
    finally:
        await nd.aclose()


@router.post("/profile")
async def profile(request: Request, response: Response):
    origin = request.headers.get("origin")
    if origin is not None and origin != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "Гостевой профиль доступен только с адреса сайта")
    await _allow(request, "profile")
    response.headers["Cache-Control"] = "no-store"
    async with session_scope() as s:
        row = await guest_profiles.open_profile(s, request, response)
        return {"favorites": list(row.favorites.values())}


@router.put("/favorite")
async def favorite(request: Request, body: GuestFavorite):
    await _allow(request, "favorite")
    async with session_scope() as s:
        row = await guest_profiles.locked(s, request)
        if not row:
            raise HTTPException(409, "Гостевая сессия истекла. Обновите страницу")
        tracks = dict(row.favorites)
        if body.liked:
            if body.ref not in tracks and len(tracks) >= 250:
                raise HTTPException(429, "Гостю доступно до 250 треков в избранном")
            tracks[body.ref] = body.model_dump(exclude={"liked"})
        else:
            tracks.pop(body.ref, None)
        row.favorites = tracks
        return {"favorites": list(tracks.values())}


@router.post("/events")
async def event(request: Request, body: GuestEvent):
    await _allow(request, "event")
    async with session_scope() as s:
        row = await guest_profiles.locked(s, request)
        if not row:
            raise HTTPException(409, "Гостевая сессия истекла. Обновите страницу")
        track = body.model_dump(include={"ref", "artist", "title"})
        guest_profiles.append(row, track, body.kind, position=body.position_s, duration=body.duration_s,
                              context="guest:wave" if body.wave else "guest:player")
    return {"ok": True}


@router.get("/wave", response_model=list[GuestTrack])
async def guest_wave(request: Request, artist: str | None = Query(None, max_length=512)):
    await _allow(request, "wave")
    async with session_scope() as s:
        row = await guest_profiles.lookup(s, request)
        if not row:
            raise HTTPException(409, "Гостевая сессия истекла. Обновите страницу")
        artists = {track["artist"] for track in row.favorites.values()}
        recent = [e for e in row.events[-100:] if e["kind"] in ("finish", "skip")]
        artists.update(e["artist"] for e in recent if e["kind"] == "finish")
        excluded = {e["ref"].removeprefix("nd:") for e in recent[-25:] if e["ref"].startswith("nd:")}
        base = select(Track.id, Track.nd_song_id, Track.title, Track.artist).where(
            Track.nd_song_id.is_not(None), Track.nd_song_id.not_in(excluded))
        if artist:
            artists = {artist}
        preferred = (await s.execute(base.where(Track.artist.in_(artists)).order_by(func.random()).limit(6))).all()
        rest = (await s.execute(base.where(Track.id.not_in([t.id for t in preferred]))
                                .order_by(func.random()).limit(12 - len(preferred)))).all()
        return [GuestTrack(ref=f"nd:{t.nd_song_id}", title=t.title, artist=t.artist) for t in [*preferred, *rest]]


async def _catalog_call(request: Request, fn, action: str = "catalog"):
    await _allow(request, action)
    nd = admin_client()
    try:
        return await fn(nd)
    except SubsonicError as e:
        raise HTTPException(404 if e.code == 70 else 502, "Данные библиотеки недоступны") from e
    except httpx.HTTPError as e:
        raise HTTPException(502, "Navidrome не отвечает") from e
    finally:
        await nd.aclose()


def _public_item(item):
    if item.cover_url:
        item.cover_url = item.cover_url.replace("/api/nd/cover/", "/api/guest/cover/", 1)
    item.starred = False
    return item


@router.get("/library/home", response_model=NdHomeOut)
async def library_home(request: Request):
    async def load(nd):
        return await asyncio.gather(nd.get_album_list2("newest", size=HOME_ROW), nd.get_artists(), track_count(nd))

    albums, artists, count = await _catalog_call(request, load)
    artists = sorted(artists, key=lambda a: -(a.get("albumCount") or 0))[:HOME_RADIO]
    return NdHomeOut(track_count=count, newest=[_public_item(album_out(a)) for a in albums],
                     radio=[_public_item(artist_out(a)) for a in artists])


@router.get("/library/albums", response_model=list[NdAlbumOut])
async def library_albums(request: Request, offset: int = Query(0, ge=0, le=10000)):
    albums = await _catalog_call(request, lambda nd: nd.get_album_list2("alphabeticalByName", offset=offset, size=60))
    return [_public_item(album_out(a)) for a in albums]


@router.get("/library/song/{song_id}")
async def library_song(request: Request, song_id: str):
    song = await _catalog_call(request, lambda nd: nd.get_song(song_id))
    if song.get("id") != song_id:
        raise HTTPException(404, "Трек не найден")
    return GuestTrack(ref=f"nd:{song_id}", title=song.get("title") or "", artist=song.get("artist") or "")


@router.get("/library/album/{album_id}")
async def library_album(request: Request, album_id: str):
    album = await _catalog_call(request, lambda nd: nd.get_album(album_id))
    if not album.get("id"):
        raise HTTPException(404, "Альбом не найден")
    tracks = [GuestTrack(ref=f"nd:{t['id']}", title=t.get("title") or "", artist=t.get("artist") or "")
              for t in album.get("song", []) if t.get("id")]
    return {"album": _public_item(album_out(album)), "tracks": tracks}


@router.get("/library/artists", response_model=list[NdArtistOut])
async def library_artists(request: Request):
    artists = await _catalog_call(request, lambda nd: nd.get_artists())
    return [_public_item(artist_out(a)) for a in artists]


@router.get("/library/artist/{artist_id}", response_model=NdArtistPageOut)
async def library_artist(request: Request, artist_id: str):
    artist = await _catalog_call(request, lambda nd: nd.get_artist(artist_id))
    if not artist.get("id"):
        raise HTTPException(404, "Исполнитель не найден")
    return NdArtistPageOut(artist=_public_item(artist_out(artist)),
                           albums=[_public_item(album_out(a)) for a in artist.get("album", [])])


@router.get("/cover/{cover_id}")
async def cover(request: Request, cover_id: str, size: int = Query(300, ge=32, le=500)):
    if hit := await asyncio.to_thread(cover_cache.read, cover_id, size):
        data, kind = hit
        return Response(data, media_type=kind, headers={"Cache-Control": "public, max-age=86400"})

    async def fetch(nd):
        url, params = nd.cover_art_url_params(cover_id, size)
        return await nd.http.get(url, params=params)

    result = await _catalog_call(request, fetch, "cover")
    kind = result.headers.get("content-type", "").split(";", 1)[0]
    if result.status_code != 200 or kind not in {"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"}:
        raise HTTPException(404, "Нет обложки")
    await asyncio.to_thread(cover_cache.write, cover_id, size, result.content)
    return Response(result.content, media_type=kind, headers={"Cache-Control": "public, max-age=86400"})


async def _library(q: str) -> list[GuestTrack]:
    async with session_scope() as s:
        return [GuestTrack(ref=f"nd:{t.nd_song_id}", artist=t.artist, title=t.title)
                for t in await search_library(s, q) if t.nd_song_id]


async def _catalog(q: str) -> list[GuestTrack]:
    if svc.deezer is None:
        return []
    tracks, _ = await svc.deezer.search_track_page(q, 0, 20)
    return [GuestTrack(ref=t.ref, artist=t.artist, title=t.title) for t in tracks if t.ref.startswith("dz:")]


@router.get("/search", response_model=list[GuestTrack])
async def search(request: Request, q: str = Query(min_length=2, max_length=120)):
    if len(q := q.strip()) < 2:
        raise HTTPException(422, "Введите не менее двух символов")
    await _allow(request, "search")
    results = await search_results(_library(q), _catalog(q))
    if all(isinstance(result, Exception) for result in results):
        raise HTTPException(502, "Источники поиска недоступны")
    for result in results:
        if isinstance(result, Exception) and not isinstance(result, (SubsonicError, httpx.HTTPError, DeezerError, TimeoutError)):
            raise result
    return list({t.ref: t for result in results if isinstance(result, list) for t in result}.values())


@router.get("/audio")
async def audio(request: Request, ref: str = Query(pattern=REF), download: bool = False):
    await _allow(request, "download" if download else "play")
    try:
        media = await listen.playback_media(ref, request.headers.get("range"), quality="standard", full_only=download)
    except listen.ListenError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    headers = {"cache-control": "no-store"}
    if download:
        name = f"{media.choice.artist} - {media.choice.title}"
        suffix = media.path.suffix if media.path and media.path.suffix else {
            "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/ogg": ".ogg",
            "audio/flac": ".flac", "audio/webm": ".webm",
        }.get((media.media_type or "").split(";", 1)[0], "")
        headers["content-disposition"] = f"attachment; filename*=UTF-8''{quote(name + suffix, safe='')}"
        if media.status in (200, 206) and request.headers.get("range", "bytes=0-").startswith("bytes=0-"):
            async with session_scope() as s:
                if row := await guest_profiles.locked(s, request):
                    guest_profiles.append(row, {"ref": ref, "artist": media.choice.artist[:512],
                                                "title": media.choice.title[:512]}, "download", context="guest:download")
    if media.path is not None:
        path = media.path.resolve()
        if media.choice.kind == "library" and not path.is_relative_to(get_settings().library_dir.resolve()):
            raise HTTPException(404, "Трек не найден")
        return FileResponse(path, media_type=media.media_type, headers=headers)
    headers = {**media.headers, **headers}
    if media.body is None:
        return Response(status_code=media.status, headers=headers)
    return StreamingResponse(media.body, status_code=media.status, headers=headers, media_type=media.media_type,
                             background=BackgroundTask(media.close) if media.close else None)
