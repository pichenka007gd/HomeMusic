from datetime import timedelta
from uuid import uuid4

from fastapi import Request, Response
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import favorites, plays
from app.api.schemas import FavoriteTarget
from app.models import GuestProfile, User, utcnow
from app.security import hash_token, new_token

COOKIE = "hm_guest"
LIFETIME = timedelta(days=30)


def _key(request: Request) -> str | None:
    token = request.cookies.get(COOKIE)
    return hash_token(token) if token and len(token) == 43 and token.isascii() else None


async def lookup(s: AsyncSession, request: Request) -> GuestProfile | None:
    key = _key(request)
    row = await s.get(GuestProfile, key) if key else None
    return row if row and row.expires_at > utcnow() else None


async def open_profile(s: AsyncSession, request: Request, response: Response) -> GuestProfile:
    if row := await lookup(s, request):
        return row
    token, key = new_token()
    now = utcnow()
    await s.execute(delete(GuestProfile).where(GuestProfile.expires_at <= now))
    row = GuestProfile(token_hash=key, expires_at=now + LIFETIME, favorites={}, events=[])
    s.add(row)
    response.set_cookie(COOKIE, token, max_age=int(LIFETIME.total_seconds()), path="/", httponly=True,
                        secure=request.url.scheme == "https", samesite="lax")
    return row


async def locked(s: AsyncSession, request: Request) -> GuestProfile | None:
    key = _key(request)
    if not key:
        return None
    return (await s.scalars(update(GuestProfile).where(
        GuestProfile.token_hash == key, GuestProfile.expires_at > utcnow(),
    ).values(expires_at=GuestProfile.expires_at).returning(GuestProfile))).one_or_none()


def append(row: GuestProfile, track: dict, kind: str, *, position: float | None = None,
           duration: float | None = None, context: str | None = None) -> None:
    event = {**track, "kind": kind, "event_id": uuid4().hex, "ts": utcnow().isoformat(),
             "client": "pwa-guest", "position_s": position, "duration_s": duration, "context": context}
    row.events = [*row.events[-999:], event]


async def transfer(s: AsyncSession, request: Request, response: Response, user: User) -> None:
    key = _key(request)
    if not key:
        return
    row = (await s.scalars(delete(GuestProfile).where(
        GuestProfile.token_hash == key, GuestProfile.expires_at > utcnow(),
    ).returning(GuestProfile))).one_or_none()
    if row:
        await plays.record_events(s, user.id, [
            {**event, "track_metadata": {"title": event["title"], "artist_credit": event["artist"]}}
            if event["kind"] != "download" else event for event in row.events
        ])
        for ref, track in row.favorites.items():
            event = await favorites.record(s, user.id, FavoriteTarget(ref=ref), True, client="pwa-guest",
                                           context="guest:transfer", mirror_pending=True)
            event.target_data = {"title": track["title"], "artist": track["artist"]}
    response.delete_cookie(COOKIE, path="/", httponly=True, secure=request.url.scheme == "https", samesite="lax")
