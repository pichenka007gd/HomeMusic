from __future__ import annotations

import asyncio
import io
import json
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from app.config import MatchingCfg, SoulseekCfg
from app.matching.select import rank_candidates
from app.matching.soulseek import identify
from app.providers.base import ProviderError, TrackQuery
from app.providers.soulseek import SoulseekProvider

QUERY = TrackQuery(artist="Кино", title="Группа крови", duration_s=240)
FILENAME = r"@@music\1988 - Kino\01_Gruppa-Krovi--Kino [FLAC 24bit 96kHz].flac"


@pytest.mark.parametrize(("filename", "artist", "title"), [
    (FILENAME, "Кино", "Группа крови"),
    (r"Music\Kino\Album\1-01 - Gruppa.Krovi.flac", "Кино", "Группа крови"),
    (r"Music/Кино—Группа_крови.MP3", "Кино", "Группа крови"),
    (r"Music/Tsoi-Pachka-Sigaret.mp3", "Цой", "Пачка сигарет"),
    (r"Music/50 Cent - In Da Club.flac", "50 Cent", "In Da Club"),
    (r"Music/2-Chainz - 06 - 4 AM [24-96].flac", "2 Chainz", "4 AM"),
    (r"Music/02 - In the End - Linkin Park.mp3", "Linkin Park", "In the End"),
])
def test_filename_identity(filename, artist, title):
    identity = identify(filename, TrackQuery(artist=artist, title=title), artist_min=0.9)
    assert identity is not None
    assert (identity.artist, identity.title, identity.confidence) == (artist, title, 1)


@pytest.mark.parametrize("filename", [
    r"Other\01 Gruppa Krovi.flac",
    r"Kino\01 Zvezda po imeni Solntse.flac",
    r"Kino\01 Gruppa Krovi (Cover).flac",
    r"Kino\01 Gruppa Krovi--Kino--Live.flac",
    r"Kino\01 Gruppa Krovi_Kino_Remix.flac",
])
def test_filename_rejects_wrong_recording(filename):
    assert identify(filename, QUERY, artist_min=0.9) is None


def test_requested_live_version_and_fuzzy_title():
    live = identify(r"Kino\01 Grupa-Krovi--Live.mp3", QUERY.model_copy(update={"version": "live"}), artist_min=0.9)
    assert live and live.title == "Grupa-Krovi (live)" and live.confidence < 1
    reversed_live = r"Music\Gruppa-Krovi-Live-Kino.mp3"
    live = identify(reversed_live, QUERY.model_copy(update={"version": "live"}), artist_min=0.9)
    assert live and live.title == "Группа крови (live)"
    assert identify(reversed_live, QUERY, artist_min=0.9) is None
    assert identify(r"Kino\01 Gruppa Krovi.mp3", QUERY.model_copy(update={"version": "live"}), artist_min=0.9) is None


def test_artist_directory_does_not_override_filename_credit():
    query = TrackQuery(artist="Kino", title="A Long Song With Several Words")
    assert identify(r"Music\Kino\Other - A Long Song With Several Words.flac", query, artist_min=0.9) is None


def test_release_folder_with_year_and_live_credit():
    path = r"Music\2021 - Noize MC - XV (Live)\12 - Питерские крыши.flac"
    q = TrackQuery(artist="Noize MC", album="XV (Live)", title="Питерские крыши (Live)")
    found = identify(path, q, artist_min=0.9)
    assert found and found.artist == "Noize MC" and found.title == "Питерские крыши (live)"
    assert identify(path, q.model_copy(update={"title": "Питерские крыши"}), artist_min=0.9) is None


async def test_deep_search_uses_short_artist_query_when_combined_query_is_empty(tmp_path, monkeypatch):
    p = SoulseekProvider("http://slskd.test", "key", tmp_path, SoulseekCfg(), MatchingCfg())
    q = TrackQuery(artist="Noize MC", title="Фарыфуры", album="Hard Reboot 3.0", duration_s=223)
    calls = []

    async def search(term, *, window_s, wide, allow_s=None):
        calls.append((term, window_s, wide))
        if term == "noize":
            return [{"username": "peer", "files": [
                {"filename": r"Music\2016 - Noize MC - Hard Reboot 3.0 [FLAC]\01 - Фарыфуры.flac",
                 "size": 20_000_000, "length": 223},
                {"filename": r"Music\Quiet Riot\Metal Health\02 - Cum On Feel the Noize.flac",
                 "size": 20_000_000, "length": 223},
            ]}]
        return []

    monkeypatch.setattr(p, "_search", search)
    try:
        candidates = await p.search(q, deep=True)
        assert [(c.artist, c.title, c.album) for c in candidates] == [(q.artist, q.title, q.album)]
        assert ("noize mc фарыфуры", 10, True) in calls and ("noize", 10, True) in calls
        hits = await p.search(TrackQuery(artist="Noize MC", title=""), quick=True)
        assert len(hits) == 1 and "Фарыфуры" in hits[0].title
        assert ("noize", 2.35, False) in calls
    finally:
        await p.aclose()


async def test_deep_empty_search_does_not_count_a_disconnected_daemon_as_a_missing_file(tmp_path, monkeypatch):
    p = SoulseekProvider("http://slskd.test", "key", tmp_path, SoulseekCfg(), MatchingCfg())

    async def empty(*args, **kwargs):
        return []

    async def disconnected(*, force=False):
        return "disconnected"

    monkeypatch.setattr(p, "_search", empty)
    monkeypatch.setattr(p, "health", disconnected)
    try:
        with pytest.raises(ProviderError, match="отключился"):
            await p.search(QUERY, deep=True)
    finally:
        await p.aclose()


async def test_only_flac_upgrade_can_try_a_romanized_release_side(tmp_path, monkeypatch):
    p = SoulseekProvider("http://slskd.test", "key", tmp_path, SoulseekCfg(), MatchingCfg())
    q = TrackQuery(artist="Hanae", title="カミサマハジメマシタ", album="Kamisama Hajimemashita / Kamisama Onegai", duration_s=204)
    file = {"filename": r"Music\Hanae\01 Kamisama Hajimemashita.flac", "size": 20_000_000, "length": 204}
    renamed = {**file, "filename": r"Music\Hanae\Kamisama Hajimemashita\track01.flac"}

    async def search(term, **kwargs):
        short = {**renamed, "filename": renamed["filename"].replace("track01", "track02"), "length": 90}
        return [{"username": "peer", "files": [file, renamed, short]}] if term == "kamisama hajimemashita" else []

    async def ready(**kwargs):
        return "ready"

    monkeypatch.setattr(p, "_search", search)
    monkeypatch.setattr(p, "health", ready)
    try:
        assert await p.search(q, deep=True) == []
        candidates = await p.search(q, deep=True, verify_audio=True)
        assert [c.extra["filename"] for c in candidates] == [file["filename"], renamed["filename"]]
        assert candidates[1].extra["audio_probe"] is True
    finally:
        await p.aclose()


async def test_search_waits_for_saved_results_and_leaves_cleanup_to_slskd(tmp_path, monkeypatch):
    monkeypatch.setattr("app.providers.soulseek._POLL_S", 0)
    requests = []
    polls = 0
    valid = {"filename": FILENAME, "size": 50_000, "bitDepth": 24, "sampleRate": 96_000, "length": 240}

    def handler(request):
        nonlocal polls
        assert request.headers["x-api-key"] == "test-key"
        route = request.url.path.removeprefix("/api/v0/")
        if request.method == "POST":
            body = json.loads(request.content)
            requests.append((body["id"], body["searchText"]))
            polls = 0
            return httpx.Response(200, json={"id": body["id"], "isComplete": False})
        assert request.method == "GET"
        assert route.split("/")[1] == requests[-1][0]
        if route.endswith("/responses"):
            assert polls == 2
            files = [valid, valid, {**valid, "filename": "other/" + FILENAME, "length": 300},
                     {**valid, "filename": "another/" + FILENAME, "bitDepth": 16},
                     {**valid, "filename": FILENAME.replace(".flac", ".mp3"), "bitRate": 320},
                     {**valid, "filename": "../" + FILENAME}]
            return httpx.Response(200, json=[{"username": "peer", "files": files}] if len(requests) > 1 else [])
        polls += 1
        return httpx.Response(200, json={"isComplete": True, "endedAt": "2026-12-17T20:00:00Z" if polls > 1 else None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        matching = MatchingCfg()
        cfg = SoulseekCfg(format="flac", min_flac_bit_depth=24, min_flac_sample_rate_hz=96_000)
        provider = SoulseekProvider("http://slskd.test", "test-key", tmp_path, cfg, matching, client)
        found = await provider.search(QUERY)
        assert len(found) == 1 and found[0].extra["filename"] == FILENAME
        assert rank_candidates(QUERY, found, matching)[0].score == 1
        assert [term for _, term in requests] == ["кино группа крови", "kino gruppa krovi"]


async def test_unfinished_empty_search_is_not_a_miss(tmp_path, monkeypatch):
    monkeypatch.setattr("app.providers.soulseek._POLL_S", 0.01)
    stopped = []

    def handler(request):
        assert request.method != "DELETE"
        if request.method == "PUT":
            stopped.append(request.url.path)
            return httpx.Response(200)
        if request.url.path.endswith("/responses"):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"isComplete": True, "endedAt": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = SoulseekProvider("http://slskd.test", "key", tmp_path, SoulseekCfg(), MatchingCfg(), client)
        with pytest.raises(ProviderError, match="не успел сохранить"):
            await p._search("song", window_s=0.01)
    assert len(stopped) == 1 and stopped[0].startswith("/api/v0/searches/")


async def test_deep_upgrade_uses_longer_searches_only_as_iterated(tmp_path, monkeypatch):
    p = SoulseekProvider("http://slskd.test", "key", tmp_path, SoulseekCfg(), MatchingCfg())
    q = TrackQuery(artist="Hanae", title="カミサマハジメマシタ", album="Kamisama Hajimemashita / Kamisama Onegai")
    windows = []
    all_terms = set()

    async def group(terms, window, *, wide, allow_s=None):
        assert wide and not (set(terms) & all_terms)
        all_terms.update(terms)
        windows.append(window)
        return []

    monkeypatch.setattr(p, "_search_group", group)
    try:
        groups = p.upgrade_search(q)
        assert await anext(groups) == [] and windows == [10]
        assert [x async for x in groups] == [[], []]
        assert windows == [10, 18, 25] and "kamisama onegai" in all_terms
    finally:
        await p.aclose()


async def test_reuses_existing_transfer_and_rejects_forged_quality(tmp_path, monkeypatch):
    from app.providers import soulseek

    monkeypatch.setattr(soulseek, "_POLL_S", 0)
    batch, transfer_id = str(uuid4()), str(uuid4())
    transfer = {"id": transfer_id, "batchId": batch, "filename": FILENAME, "size": 4, "state": "InProgress"}
    calls = []
    directory = tmp_path / "homemusic" / batch
    directory.mkdir(parents=True)
    (directory / "peer's sanitized name.flac").write_bytes(b"test")

    def handler(request):
        assert request.method == "GET"
        calls.append(request.url.path)
        if request.url.path.endswith("/peer"):
            return httpx.Response(200, json={"directories": [{"files": [transfer]}]})
        assert request.url.path.endswith(f"/peer/{transfer_id}")
        return httpx.Response(200, json={**transfer, "state": "Completed, Succeeded"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = SoulseekProvider("http://slskd.test", "key", tmp_path, SoulseekCfg(), MatchingCfg(), client)
        found = provider._candidates(QUERY, [{"username": "peer", "files": [{"filename": FILENAME, "size": 4}]}])
        with pytest.raises(ProviderError, match="не соответствует формату"):
            await provider.fetch(found[0], tmp_path)
    assert len(calls) == 2 and not list(tmp_path.glob("soulseek_*.flac"))


async def test_stalled_peer_transfer_is_cancelled(tmp_path, monkeypatch):
    from app.providers import soulseek

    now = [0.0]
    monkeypatch.setattr(soulseek, "monotonic", lambda: now[0])
    monkeypatch.setattr(soulseek, "_POLL_S", 0)
    cfg = SoulseekCfg(stall_timeout_s=2)
    remote = soulseek.RemoteFile.parse("peer", FILENAME, 10_000, cfg)
    assert remote
    methods = []

    def handler(request):
        methods.append(request.method)
        now[0] += 1
        return (httpx.Response(204) if request.method == "DELETE" else httpx.Response(200, json={
            "filename": FILENAME, "size": 10_000, "state": "InProgress", "bytesTransferred": 100,
        }))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = SoulseekProvider("http://slskd.test", "key", tmp_path, cfg, MatchingCfg(), client)
        with pytest.raises(ProviderError, match="Истекло время"):
            await p._wait(remote, str(uuid4()), str(uuid4()), None)
    assert methods == ["GET", "GET", "GET", "DELETE"]


async def test_peer_queue_can_wait_longer_than_old_25_second_limit(tmp_path, monkeypatch):
    from app.providers import soulseek

    now = [0]
    monkeypatch.setattr(soulseek, "monotonic", lambda: float(now[0]))
    monkeypatch.setattr(soulseek, "_POLL_S", 0)
    cfg = SoulseekCfg()
    assert cfg.transfer_timeout_s == 900 and cfg.stall_timeout_s == 0
    remote = soulseek.RemoteFile.parse("peer", FILENAME, 10_000, cfg)
    assert remote
    result = tmp_path / "complete.flac"
    monkeypatch.setattr(SoulseekProvider, "_completed", lambda *a: result)

    def handler(request):
        assert request.method == "GET"
        now[0] += 150
        return httpx.Response(200, json={"filename": FILENAME, "size": 10_000, "bytesTransferred": 0,
                                         "state": "Completed, Succeeded" if now[0] >= 600 else "Queued"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = SoulseekProvider("http://slskd.test", "key", tmp_path, cfg, MatchingCfg(), client)
        assert await p._wait(remote, str(uuid4()), str(uuid4()), None) == result
    assert now[0] == 600


async def test_bulk_transfer_does_not_time_out_when_bytes_keep_arriving(tmp_path, monkeypatch):
    monkeypatch.setattr("app.providers.soulseek._POLL_S", 0)
    cfg = SoulseekCfg().model_copy(update={"transfer_timeout_s": 0.2})
    from app.providers.soulseek import RemoteFile

    remote = RemoteFile("peer", FILENAME, 10_000, "flac")
    calls = 0
    done = tmp_path / "complete.flac"
    monkeypatch.setattr(SoulseekProvider, "_completed", lambda *a: done)

    async def handler(request):
        nonlocal calls
        assert request.method == "GET"
        await asyncio.sleep(0.07)
        calls += 1
        return httpx.Response(200, json={"filename": FILENAME, "size": 10_000, "bytesTransferred": 2500 * calls,
                                         "state": "Completed, Succeeded" if calls == 4 else "InProgress"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = SoulseekProvider("http://slskd.test", "key", tmp_path, cfg, MatchingCfg(), client)
        assert await p._wait(remote, str(uuid4()), str(uuid4()), None, inactivity_only=True) == done
    assert calls == 4


async def test_parallel_transfers_wait_for_shared_disk_space(tmp_path, monkeypatch):
    from app.library.storage import StorageFull
    from app.providers.soulseek import RemoteFile

    p = SoulseekProvider("http://slskd.test", "key", tmp_path, SoulseekCfg(parallel_transfers=51), MatchingCfg())
    first_started, blocked, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    started = []
    dest = tmp_path / "stage"
    dest.mkdir()

    def require(path, reserved):
        if reserved > 100:
            blocked.set()
            raise StorageFull("capacity")

    async def previous(remote):
        return None

    async def enqueue(remote):
        started.append(remote.peer)
        if remote.peer == "first":
            first_started.set()
            await release.wait()
        folder = tmp_path / remote.peer
        folder.mkdir()
        source = folder / "song.flac"
        source.write_bytes(b"mock")
        return remote.peer, source

    monkeypatch.setattr("app.providers.soulseek.require_space", require)
    monkeypatch.setattr(p, "_previous", previous)
    monkeypatch.setattr(p, "_enqueue", enqueue)
    try:
        async with asyncio.TaskGroup() as work:
            work.create_task(p._receive(RemoteFile("first", FILENAME, 75, "flac"), dest))
            await asyncio.wait_for(first_started.wait(), 2)
            work.create_task(p._receive(RemoteFile("other", FILENAME, 75, "flac"), dest))
            await asyncio.wait_for(blocked.wait(), 2)
            assert started == ["first"]
            release.set()
        assert started == ["first", "other"] and p.disk_reserved == 0
    finally:
        await p.aclose()


def test_second_attempt_prefers_another_peer():
    from app.jobs.downloads import soulseek_attempts
    from app.providers.base import Candidate

    def candidate(id_, peer, fmt="flac"):
        return Candidate(provider="soulseek", provider_id=id_, title="Song", artist="Band", page_url="",
                         extra={"peer": peer, "format": fmt})

    mp3 = candidate("lossy", "a", "mp3")
    first, same, other = (candidate("flac-a", "a"), candidate("flac-a2", "a"), candidate("flac-b", "b"))
    assert soulseek_attempts([mp3, first, same, other]) == [first, other]
    assert soulseek_attempts([first, same]) == [first, same]


async def test_album_sidecar_is_downloaded_and_normalized(tmp_path):
    from app.providers.soulseek import RemoteFile

    cfg = SoulseekCfg()
    root = tmp_path / "downloads"
    root.mkdir()
    remote = RemoteFile.parse("peer", FILENAME, 10_000, cfg)
    assert remote
    image = io.BytesIO()
    Image.new("RGB", (6, 8), "blue").save(image, "PNG")
    data = image.getvalue()
    directory = FILENAME.rsplit("\\", 1)[0]
    transfer_id = str(uuid4())
    row = {"id": transfer_id, "filename": directory + r"\cover.png", "size": len(data), "state": "Completed, Succeeded"}

    def handler(request):
        path = request.url.path
        if path.endswith("/directory"):
            assert json.loads(request.content) == {"directory": directory}
            return httpx.Response(200, json={"files": [{"filename": "../cover.jpg", "size": 1},
                                                      {"filename": "cover.png", "size": len(data)}]})
        if path.endswith("/downloads/peer"):
            return httpx.Response(404)
        if path.endswith("/batches"):
            req = json.loads(request.content)
            assert req["files"] == [{"filename": row["filename"], "size": len(data)}]
            target = root / req["options"]["destination"]
            target.mkdir(parents=True)
            (target / "cover.png").write_bytes(data)
            return httpx.Response(201, json={"batch": {"transfers": [row]}})
        assert path.endswith(transfer_id)
        return httpx.Response(200, json=row)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = SoulseekProvider("http://slskd.test", "key", root, cfg, MatchingCfg(), client)
        cover = await p._directory_art(remote, directory, ("cover", "album"), tmp_path)
        assert cover and cover.startswith(b"\xff\xd8")
    assert not list(tmp_path.glob("soulseek_*.png")) and not list((root / "homemusic").iterdir())
