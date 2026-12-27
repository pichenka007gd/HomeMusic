"""The Navidrome library for the PWA in a browser (app/api/medialib.py, playlist pages): artists, albums,
«Понравившиеся», «Главная», covers.

Navidrome is a mock: artists «Кино» (♥, 2 albums) and «Кто-то» (1 album); album "alK" holds «Группа крови» (song
"ndK", known to the Hub as Deezer dz:100) and «Звезда» ("ndZ", only Navidrome knows it). Playlist "pl1" holds both.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
import respx

from tests.support import app_client

OK = {"status": "ok", "version": "1.16.1"}
SONGS = [
    {"id": "ndK", "title": "Группа крови", "artist": "Кино", "artistId": "arK", "album": "Группа крови",
     "albumId": "alK", "coverArt": "al-alK", "duration": 245, "track": 1, "starred": "2026-10-01T10:00:00Z"},
    {"id": "ndZ", "title": "Звезда", "artist": "Кино", "artistId": "arK", "album": "Группа крови",
     "albumId": "alK", "coverArt": "al-alK", "duration": 220, "track": 2, "starred": "2026-10-20T10:00:00Z"},
]
ALBUMS = [
    {"id": "alK", "name": "Группа крови", "artist": "Кино", "artistId": "arK", "year": 1988, "songCount": 2,
     "duration": 465, "coverArt": "al-alK", "starred": "2026-10-02T00:00:00Z"},
    {"id": "alK2", "name": "Звезда по имени Солнце", "artist": "Кино", "artistId": "arK", "year": 1989, "songCount": 10},
]
ARTISTS = [
    {"id": "arX", "name": "Кто-то", "albumCount": 1},
    {"id": "arK", "name": "Кино", "albumCount": 2, "coverArt": "ar-arK", "starred": "2026-10-01T00:00:00Z"},
]


@pytest.fixture
async def env(hub_env):
    from app.main import create_app

    # a test sets state["down"] to make Navidrome unreachable, state["fail"][<method>] = <Subsonic error code>
    state: dict = {"calls": [], "fail": {}, "down": False}

    def nd(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        p = request.url.params
        state["calls"].append((name, dict(p)))
        if state["down"]:
            raise httpx.ConnectError("connection refused", request=request)
        if name in state["fail"]:
            error = {"code": state["fail"][name], "message": "failed"}
            return httpx.Response(200, json={"subsonic-response": {"status": "failed", "error": error}})
        body: dict = {}
        if name == "getUser":
            body = {"user": {"adminRole": True}}
        elif name == "getScanStatus":
            body = {"scanStatus": {"count": 4123}}
        elif name == "getArtists":
            body = {"artists": {"index": [{"name": "К", "artist": ARTISTS}]}}
        elif name == "getAlbumList2":
            body = {"albumList2": {"album": ALBUMS[:1] if p["type"] == "starred" else ALBUMS}}
        elif name == "getAlbum":
            if p["id"] != "alK":
                return httpx.Response(200, json={"subsonic-response": {"status": "failed", "error": {"code": 70, "message": "not found"}}})
            body = {"album": {**ALBUMS[0], "song": SONGS}}
        elif name == "getArtist":
            body = {"artist": {**ARTISTS[1], "album": state.get("artist_albums", ALBUMS)}}
        elif name == "getStarred2":
            body = {"starred2": {"song": state.get('starred', SONGS), "album": ALBUMS[:1], "artist": ARTISTS[1:]}}
        elif name == "getSong":
            body = {"song": next((x for x in SONGS if x['id'] == p['id']), {})}
        elif name == "getPlaylist":
            body = {"playlist": {"id": "pl1", "name": "Дорога", "songCount": 2, "duration": 465, "entry": SONGS}}
        elif name == "getCoverArt":
            return httpx.Response(200, content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg"})
        return httpx.Response(200, json={"subsonic-response": {**OK, **body}})

    app = create_app()
    async with app.router.lifespan_context(app):
        with respx.mock(assert_all_called=False) as mock:
            mock.route(host="navidrome.test").mock(side_effect=nd)
            async with app_client(app) as client:
                await add_track("Кино", "Группа крови", "ndK", deezer_track_id="100")
                yield {"client": client, "state": state}


async def add_track(artist: str, title: str, nd_song_id: str, **kw) -> int:
    from app.db import session_scope
    from app.matching.normalize import fingerprint
    from app.models import Track

    async with session_scope() as s:
        t = Track(uid=str(uuid.uuid4()), path=f"{artist}/{title}.mp3", nd_song_id=nd_song_id, artist=artist,
                  title=title, duration_s=245, fingerprint=fingerprint(artist, title), **kw)
        s.add(t)
        await s.flush()
        return t.id


async def test_shared_song_and_domains(env):
    c = env['client']
    assert (await c.get('/api/nd/songs/ndK')).json()['nd_song_id'] == 'ndK'
    assert (await c.get('/api/nd/songs/no')).status_code == 404
    assert (await c.get('/t/ndK', follow_redirects=False)).headers['location'] == '/#/lib/song/ndK'
    assert (await c.get('/.well-known/assetlinks.json', headers={'host': 'other.test'})).json() == []
    assert (await c.get('/.well-known/assetlinks.json', headers={'host': 'music.pichenka007gd.ru'})).json()[0]['target']['package_name'] == 'com.pichenka007gd.homemusic'
    assert (await c.post('/api/nd/resolve-link', json={'url': 'https://example.test/track/1'})).status_code == 422


async def test_flac_requires_current_like_even_after_discovery(env):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Track
    from sqlalchemy import select
    c = env['client']
    async with session_scope() as s:
        song = await s.scalar(select(Track).where(Track.nd_song_id == 'ndK'))
        song.path, song.codec = 'track.flac', 'flac'
    path = get_settings().library_dir / 'track.flac'
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(b'fLaC' + bytes(100))
    async def files():
        return (await c.post('/api/nd/flac', json={'ids': ['ndK', 'missing']})).json()
    assert 'ndK' in await files()
    env['state']['starred'] = []
    assert await files() == {}
    assert (await c.post('/api/star', json={'song_ids': ['ndK']})).status_code == 200
    version = (await files())['ndK']
    url = f'/api/nd/flac/ndK?version={version}'
    assert (await c.get(url, headers={'range':'bytes=0-3'})).content == b'fLaC'
    assert (await c.post('/api/star', json={'song_ids': ['ndK'], 'unstar': True})).status_code == 200
    env['state']['starred'] = SONGS
    assert (await c.get(url)).status_code == 404


async def test_connected_masters_are_only_requested_on_like(env, monkeypatch):
    from app.config import get_settings
    from app.library import flac_upgrade
    from app.db import session_scope
    from app.models import Track
    from sqlalchemy import select
    async with session_scope() as s:
        t = await s.scalar(select(Track).where(Track.nd_song_id == 'ndK'))
        t.codec = 'mp3'
        uid, tid = t.uid, t.id
    source = get_settings().music_root / '.flac-source'
    source.mkdir()
    (source / f'{uid}.flac').write_bytes(b'fLaC')
    calls = []
    async def replace(track_id, path):
        calls.append((track_id, path.read_bytes()))
    monkeypatch.setattr(flac_upgrade, 'replace_lossy', replace)
    monkeypatch.setattr(flac_upgrade, 'require_space', lambda *args: None)
    env['state']['starred'] = []
    await flac_upgrade.import_liked_masters()
    assert not calls
    await env['client'].post('/api/star', json={'song_ids': ['ndK']})
    await flac_upgrade.import_liked_masters()
    assert calls == [(tid, b'fLaC')]
    await env['client'].post('/api/star', json={'song_ids': ['ndK'], 'unstar': True})
    await flac_upgrade.import_liked_masters()
    assert len(calls) == 1


async def test_album_songs_are_owned_tracks_with_the_hubs_refs(env):
    r = await env["client"].get("/api/nd/albums/alK")
    assert r.status_code == 200, r.text
    a = r.json()
    assert (a["title"], a["year"], a["cover_url"]) == ("Группа крови", 1988, "/api/nd/cover/al-alK?size=300")
    k, z = a["tracks"]
    # the Hub's record gives the Deezer ref; a song only Navidrome knows plays by nd:<song>
    assert (k["ref"], k["nd_song_id"], k["owned"], k["library_track_id"] is not None) == ("dz:100", "ndK", True, True)
    assert (z["ref"], z["source"], z["nd_song_id"], z["library_track_id"]) == ("nd:ndZ", "nd", "ndZ", None)
    assert (z["nd_album_id"], z["nd_artist_id"], z["cover_url"]) == ("alK", "arK", "/api/nd/cover/al-alK?size=1000")

    assert (await env["client"].get("/api/nd/albums/nope")).status_code == 404


async def test_liked_lists_the_newest_like_first(env):
    r = await env["client"].get("/api/nd/liked")
    assert r.status_code == 200, r.text
    d = r.json()
    assert [t["nd_song_id"] for t in d["songs"]] == ["ndZ", "ndK"]
    assert [a["id"] for a in d["albums"]] == ["alK"] and [a["name"] for a in d["artists"]] == ["Кино"]


async def test_catalog_like_is_listed_before_download_and_unlike_removes_it(env):
    from sqlalchemy import select

    from app.db import session_scope
    from app.events import bus
    from app.models import DownloadItem, User

    c = env["client"]
    async with session_scope() as s:
        uid = (await s.execute(select(User.id).where(User.nd_username == "admin"))).scalar_one()
    queue = bus.subscribe(uid)
    try:
        target = {"ref": "dz:999", "target_data": {"title": "WHAT TO DO?", "artist": "Jackboys",
                  "duration_s": 250, "cover_url": "/cover.jpg"}}
        r = await c.post("/api/star", json={"targets": [target], "event_id": "catalog-like"})
        assert r.status_code == 200, r.text
        assert '"event": "library"' in queue.get_nowait()
        liked = (await c.get("/api/nd/liked")).json()["songs"]
        assert liked[0]["ref"] == "dz:999"
        assert (liked[0]["title"], liked[0]["artist"], liked[0]["cover_url"]) == ("WHAT TO DO?", "Jackboys", "/cover.jpg")
        assert not liked[0]["owned"] and liked[0]["nd_song_id"] is None
        async with session_scope() as s:
            assert not (await s.execute(select(DownloadItem))).first()
        r = await c.post("/api/star", json={"targets": [target], "unstar": True, "event_id": "catalog-unlike"})
        assert r.status_code == 200, r.text
        assert "dz:999" not in [t["ref"] for t in (await c.get("/api/nd/liked")).json()["songs"]]
    finally:
        bus.unsubscribe(uid, queue)


@pytest.mark.parametrize("cache_key", ["listen:dz:999", "mix:track:dz:999", "dz:track:999", None])
async def test_old_catalog_like_uses_stored_metadata_without_network(env, cache_key):
    from app.catalog.cache import cache_set
    if cache_key:
        await cache_set(cache_key, {"title": "WHAT TO DO?", "artist": "Jackboys", "duration_s": 250}, 3600)
    c = env["client"]
    assert (await c.post("/api/star", json={"targets": [{"ref": "dz:999"}]})).status_code == 200
    song = (await c.get("/api/nd/liked")).json()["songs"][0]
    assert song["ref"] == "dz:999"
    assert (song["title"], song["artist"]) == (("WHAT TO DO?", "Jackboys") if cache_key else ("dz:999", ""))


async def test_own_likes_deduplicate_library_aliases_and_override_stale_nd_unlikes(env):
    c = env["client"]
    target = {"ref": "dz:100"}
    assert (await c.post("/api/star", json={"targets": [target]})).status_code == 200
    songs = (await c.get("/api/nd/liked")).json()["songs"]
    assert [t["ref"] for t in songs] == ["dz:100", "nd:ndZ"]
    assert (await c.post("/api/star", json={"targets": [target], "unstar": True})).status_code == 200
    # This fake ND still returns ndK: the explicit decision must win immediately.
    assert [t["ref"] for t in (await c.get("/api/nd/liked")).json()["songs"]] == ["nd:ndZ"]


async def test_pending_import_likes_are_visible_only_to_their_user_and_own_unlike_wins(env):
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Import, ImportCollection, ImportItem, User

    async with session_scope() as s:
        uid = (await s.execute(select(User.id).where(User.nd_username == "admin"))).scalar_one()
        other = User(nd_username="other", nd_password_enc="unused")
        s.add(other)
        await s.flush()
        for user_id, ref in ((uid, "dz:998"), (other.id, "dz:997")):
            imp = Import(user_id=user_id, source="yandex", method="profile", status="done")
            s.add(imp)
            await s.flush()
            coll = ImportCollection(import_id=imp.id, kind="likes", external_id="likes", title="Likes")
            s.add(coll)
            await s.flush()
            s.add(ImportItem(import_id=imp.id, collection_id=coll.id, external_id=ref, ref=ref, status="waiting",
                             raw_json={"title": "Imported song", "artist": "Artist"}))
    c = env["client"]
    songs = (await c.get("/api/nd/liked")).json()["songs"]
    assert "dz:998" in [t["ref"] for t in songs] and "dz:997" not in [t["ref"] for t in songs]
    assert (await c.post("/api/star", json={"targets": [{"ref": "dz:998"}], "unstar": True})).status_code == 200
    assert "dz:998" not in [t["ref"] for t in (await c.get("/api/nd/liked")).json()["songs"]]


async def test_home_rows_and_radio_with_liked_artists_first(env):
    r = await env["client"].get("/api/nd/home")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["track_count"] == 4123
    assert [a["id"] for a in d["recent"]] == ["alK", "alK2"] and [a["id"] for a in d["starred"]] == ["alK"]
    assert [(a["name"], a["starred"]) for a in d["radio"]] == [("Кино", True), ("Кто-то", False)]
    types = sorted(p["type"] for name, p in env["state"]["calls"] if name == "getAlbumList2")
    assert types == ["frequent", "newest", "recent", "starred"]


async def test_guest_access_is_limited_to_public_media(env, monkeypatch):
    from sqlalchemy import select

    from app import listen
    from app.api import guest
    from app.config import get_settings
    from app.db import session_scope
    from app.models import GuestUsage
    from app.services import svc
    from tests.support import FakeDeezer

    c = env["client"]
    c.cookies.clear()
    assert (await c.get("/api/guest/home")).status_code == 404
    get_settings().public_guest_enabled = True
    monkeypatch.setattr(svc, "deezer", FakeDeezer())
    monkeypatch.setitem(guest.LIMITS, "search", (1, 10))
    monkeypatch.setattr(guest, "time", lambda: 60_000)
    assert (await c.get("/api/guest/home")).json() == {"track_count": 4123}
    assert (await c.get("/api/auth/me")).status_code == 401
    assert (await c.post("/api/downloads", json={"track_refs": ["dz:100"]})).status_code == 401
    assert (await c.get("/api/imports")).status_code == 401
    assert (await c.get("/api/guest/wave")).status_code == 409
    assert (await c.post("/api/guest/profile")).status_code == 200
    wave = await c.get("/api/guest/wave")
    assert wave.status_code == 200 and wave.json()[0]["ref"] == "nd:ndK"
    tracks = (await c.get("/api/guest/search", params={"q": "Кино"})).json()
    assert tracks[0] == {"ref": "nd:ndK", "artist": "Кино", "title": "Группа крови"}
    assert any(track["ref"] == "dz:100" for track in tracks)
    limited = await c.get("/api/guest/search", params={"q": "Кино"}, headers={"X-Forwarded-For": "192.0.2.1"})
    assert limited.status_code == 429 and limited.headers["Retry-After"] == "60"
    async with session_scope() as s:
        profiles = set(await s.scalars(select(GuestUsage.profile).where(GuestUsage.profile != "global")))
        assert len(profiles) == 1 and len(profiles.pop()) == 64

    path = get_settings().library_dir / "track.mp3"
    path.write_bytes(b"music")

    async def open_media(ref, rng, *, full_only, ahead=False, quality=None):
        assert ref == "nd:ndK" and full_only == (rng is None) and not ahead and quality == 'standard'
        return listen.Media(listen.Choice(ref, "library", "Кино", "Группа крови"), path=path)

    monkeypatch.setattr(listen, "open_media", open_media)
    play = await c.get("/api/guest/audio", params={"ref": "nd:ndK"}, headers={"Range": "bytes=1-2"})
    assert play.status_code == 206 and play.content == b"us"
    downloaded = await c.get("/api/guest/audio", params={"ref": "nd:ndK", "download": True})
    assert downloaded.content == b"music" and downloaded.headers["Content-Disposition"].startswith("attachment;")


async def test_guest_catalog_home_and_details_are_public_but_have_no_admin_data(env):
    from app.config import get_settings

    c = env["client"]
    c.cookies.clear()
    get_settings().public_guest_enabled = True
    home = (await c.get("/api/guest/library/home")).json()
    assert home["track_count"] == 4123
    assert home["recent"] == home["frequent"] == home["starred"] == []
    assert [a["id"] for a in home["newest"]] == ["alK", "alK2"]
    assert [a["id"] for a in home["radio"]] == ["arK", "arX"]
    for item in [*home["newest"], *home["radio"]]:
        assert not item["starred"]
    cover_url = home["newest"][0]["cover_url"]
    response = await c.get(cover_url)
    assert cover_url.startswith("/api/guest/cover/") and response.headers["Content-Type"] == "image/jpeg"
    assert (await c.get("/api/guest/library/albums")).status_code == 200
    assert (await c.get("/api/guest/library/artists")).status_code == 200
    assert (await c.get("/api/guest/library/artist/arK")).json()["artist"]["name"] == "Кино"
    album = (await c.get("/api/guest/library/album/alK")).json()
    assert [t["ref"] for t in album["tracks"]] == ["nd:ndK", "nd:ndZ"]
    assert (await c.get("/api/nd/home")).status_code == 401


async def test_guest_daily_quota_is_shared_across_endpoints_and_resets(env, monkeypatch):
    from app.api import guest
    from app.config import get_settings

    now = 1000 * 86400 + 12
    monkeypatch.setattr(guest, "time", lambda: now)
    monkeypatch.setattr(guest, "GUEST_DAILY_LIMIT", 2)
    get_settings().public_guest_enabled = True
    c = env["client"]
    c.cookies.clear()
    assert (await c.get("/api/guest/home")).status_code == 200
    assert (await c.post("/api/guest/profile")).status_code == 200
    c.cookies.clear()
    r = await c.get("/api/guest/library/home")
    assert r.status_code == 429 and r.headers["Retry-After"] == str(86400 - 12)
    now += 120
    assert (await c.get("/api/guest/home")).status_code == 429
    now += 86400
    assert (await c.get("/api/guest/library/home")).status_code == 200


async def test_artists_artist_page_and_album_lists(env):
    c = env["client"]
    assert [a["id"] for a in (await c.get("/api/nd/artists")).json()] == ["arX", "arK"]
    page = (await c.get("/api/nd/artists/arK")).json()
    assert page["artist"]["name"] == "Кино" and [a["year"] for a in page["albums"]] == [1989, 1988]
    r = await c.get("/api/nd/albums", params={"type": "newest", "offset": 50, "size": 25})
    assert r.status_code == 200 and len(r.json()) == 2
    assert ("getAlbumList2", {"type": "newest", "size": "25", "offset": "50"}) in [
        (n, {k: p[k] for k in ("type", "size", "offset")}) for n, p in env["state"]["calls"] if n == "getAlbumList2"]
    assert (await c.get("/api/nd/albums", params={"type": "bogus"})).status_code == 422


async def test_artist_albums_newest_year_first_then_without_a_year(env):
    env["state"]["artist_albums"] = [
        {"id": "a1", "name": "Без года"}, {"id": "a2", "name": "Б", "year": 1988}, {"id": "a3", "name": "а", "year": 1988},
        {"id": "a4", "name": "Новый", "year": 1990}, {"id": "a5", "name": "Ещё без года", "year": 0},
    ]
    page = (await env["client"].get("/api/nd/artists/arK")).json()
    assert [a["id"] for a in page["albums"]] == ["a4", "a3", "a2", "a1", "a5"]


async def test_playlist_page_remove_and_delete(env):
    c = env["client"]
    r = await c.get("/api/playlists/pl1")
    assert r.status_code == 200, r.text
    p = r.json()
    assert (p["name"], p["song_count"]) == ("Дорога", 2) and [t["ref"] for t in p["tracks"]] == ["dz:100", "nd:ndZ"]

    assert (await c.post("/api/playlists/pl1/remove", json={"indexes": [1, 1]})).json() == {"ok": True}
    upd = [p for n, p in env["state"]["calls"] if n == "updatePlaylist"]
    assert upd[-1]["playlistId"] == "pl1" and upd[-1]["songIndexToRemove"] == "1"
    assert (await c.post("/api/playlists/pl1/remove", json={"indexes": []})).status_code == 422

    assert (await c.delete("/api/playlists/pl1")).json() == {"ok": True}
    assert ("deletePlaylist", "pl1") in [(n, p.get("id")) for n, p in env["state"]["calls"]]


async def test_playlist_errors_map_navidromes_codes(env):
    c, fail = env["client"], env["state"]["fail"]
    fail["getPlaylist"] = 70
    assert (await c.get("/api/playlists/gone")).status_code == 404
    fail["updatePlaylist"] = 50  # not the owner
    assert (await c.post("/api/playlists/pl1/remove", json={"indexes": [0]})).status_code == 403
    fail["deletePlaylist"] = 0  # anything else Navidrome says
    r = await c.delete("/api/playlists/pl1")
    assert r.status_code == 502 and r.json()["detail"].startswith("Navidrome")


async def test_navidrome_unreachable_is_502(env):
    env["state"]["down"] = True
    c = env["client"]
    assert (await c.get("/api/nd/home")).status_code == 502
    assert (await c.get("/api/nd/cover/al-alK")).status_code == 502
    assert (await c.get("/api/playlists/pl1")).status_code == 502


async def test_cover_is_proxied_as_the_user(env):
    r = await env["client"].get("/api/nd/cover/al-alK", params={"size": 300})
    assert r.status_code == 200 and r.content == b"\xff\xd8jpeg" and r.headers["content-type"] == "image/jpeg"
    p = [p for n, p in env["state"]["calls"] if n == "getCoverArt"][-1]
    assert (p["id"], p["size"], p["u"]) == ("al-alK", "300", "admin")


async def test_library_needs_a_session(hub_env):
    from app.main import create_app

    app = create_app()
    async with app.router.lifespan_context(app):
        async with app_client(app, login=None) as client:
            assert (await client.get("/api/nd/home")).status_code == 401
