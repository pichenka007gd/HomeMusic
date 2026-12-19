from __future__ import annotations

import asyncio
import io
import random
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlalchemy import select

from app.catalog import soulseek_index
from app.config import MatchingCfg, SoulseekCfg, get_settings
from app.db import dispose, init_engine, session_scope
from app.library import flac_upgrade
from app.library.lossless import audit_flac
from app.library.probe import _run, ffmpeg_bin
from app.matching.normalize import fingerprint
from app.models import Job, Track
from app.providers.base import Candidate, ProviderError, TrackQuery
from app.providers.soulseek import RemoteFile, SoulseekProvider


async def test_flac_audit_distinguishes_mp3_transcode(tmp_path):
    original, mp3, upscaled = (str(tmp_path / name) for name in ("original.flac", "low.mp3", "upscaled.flac"))
    for args in (
        ("-f", "lavfi", "-i", "anoisesrc=seed=42:sample_rate=44100:amplitude=0.25:d=8", original),
        ("-i", original, "-c:a", "libmp3lame", "-b:a", "128k", "-cutoff", "16000", mp3),
        ("-i", mp3, upscaled),
    ):
        code, _, error = await _run(ffmpeg_bin(), "-v", "error", *args, timeout=30)
        assert not code, error
    from pathlib import Path

    clean, suspect = await asyncio.gather(audit_flac(Path(original)), audit_flac(Path(upscaled)))
    assert clean is None
    assert suspect is not None


async def test_index_keeps_metadata_and_art_with_only_one_background_job(hub_env):
    init_engine()
    get_settings().cfg.soulseek.index_metadata = True
    c = Candidate(provider="soulseek", provider_id="a", artist="Кино", title="Группа крови", album="Группа крови",
                  page_url="soulseek://file/a", extra={"peer": "do not publish", "format": "flac"})
    c2 = c.model_copy(update={"provider_id": "b", "title": "Спокойная ночь", "album": "Другой альбом"})
    try:
        await soulseek_index.observe([c, c2])
        await soulseek_index.observe([c])
        async with session_scope() as s:
            jobs = (await s.scalars(select(Job))).all()
            assert len(jobs) == 1 and jobs[0].priority < 0 and jobs[0].max_attempts == 1
        out = await soulseek_index.matching("Кино Группа крови")
        assert [x.title for x in out] == [c.title] and not out[0].page_url and "peer" not in out[0].extra
        image = io.BytesIO()
        Image.new("RGB", (6, 8), "blue").save(image, "PNG")
        await soulseek_index.remember(c, {"title": c.title, "artist": c.artist}, image.getvalue(), image.getvalue())
        hit = (await soulseek_index.decorate([c]))[0]
        assert hit.cover_url and hit.cover_url.endswith("/art/cover")
        assert (await soulseek_index.artwork(soulseek_index.key(c), "artist")).startswith(b"\xff\xd8")
    finally:
        await dispose()


def test_chromaprint_needs_a_full_recording_match():
    rand = random.Random(42)
    full = [rand.getrandbits(32) for _ in range(120)]
    assert flac_upgrade.same_recording(full, [0, 0, *[x ^ (1 if i % 4 == 0 else 0) for i, x in enumerate(full)]])
    assert not flac_upgrade.same_recording(full, [*full[:80], *reversed(full[80:])])
    assert not flac_upgrade.same_recording([0] * 100, [0] * 100)


async def test_completed_downloads_index_audio_and_reuse_only_matches(hub_env, monkeypatch):
    init_engine()
    hub_env.mkdir()
    p = SoulseekProvider("http://slskd.test", "key", hub_env, SoulseekCfg(index_metadata=True), MatchingCfg())
    rand = random.Random(42)
    imprint = [rand.getrandbits(32) for _ in range(120)]
    q = TrackQuery(artist="Band", title="Song")

    def candidate(peer):
        remote = RemoteFile(peer, "Song.flac", 100, "flac")
        return Candidate(provider="soulseek", provider_id=remote.id, artist=q.artist, title=q.title, page_url="",
                         extra={"peer": peer, "filename": remote.filename, "size": remote.size, "format": "flac"})

    async def receive(remote, dest, on_progress, *, inactivity_only):
        assert not inactivity_only
        path = dest / remote.peer
        path.write_bytes(b"mock received audio")
        return path

    def check_quality(path, fmt):
        if path.name == "invalid":
            raise ProviderError("corrupt")

    async def audit(path):
        return None

    async def print_(path):
        assert path.is_file()
        return list(reversed(imprint)) if path.name == "different" else imprint

    monkeypatch.setattr(p, "_receive", receive)
    monkeypatch.setattr(p, "_check_quality", check_quality)
    monkeypatch.setattr("app.providers.soulseek.audit_flac", audit)
    monkeypatch.setattr(soulseek_index, "audio_fingerprint", print_)
    try:
        for peer in ("different", "matching"):
            (await p.fetch(candidate(peer), hub_env)).unlink()
        with pytest.raises(ProviderError, match="corrupt"):
            await p.fetch(candidate("invalid"), hub_env)
        assert not list(hub_env.iterdir())
        hits = await soulseek_index.upgrade_candidates(q, [candidate(peer) for peer in ("different", "invalid", "new")], imprint)
        assert [c.extra["peer"] for c in hits] == ["matching", "new"]
    finally:
        await p.aclose()
        await dispose()


async def test_upgrade_samples_at_most_ten_distinct_peers_and_stops_on_match(hub_env, monkeypatch):
    p = SoulseekProvider("http://slskd.test", "key", hub_env, SoulseekCfg(), MatchingCfg())
    tried = []
    track = SimpleNamespace(artist="Band", title="Song", album="Album", duration_s=60, explicit=None, isrc=None, id=1)
    hub_env.mkdir()

    async def search(q, **kwargs):
        assert kwargs["verify_audio"]
        return [Candidate(provider="soulseek", provider_id=str(i), title=q.title, artist=q.artist, page_url="",
                          extra={"peer": str(max(0, i - 1)), "format": "flac"}) for i in range(12)]

    async def fetch(c, stage, *, inactivity_only):
        assert not inactivity_only
        tried.append(int(c.extra["peer"]))
        path = stage / f"{c.provider_id}.flac"
        path.touch()
        return path

    async def replace(track_id, path, **kwargs):
        if len(tried) == 3 and good:
            return hub_env
        raise flac_upgrade.UpgradeError("not a match")

    monkeypatch.setattr(p, "search", search)
    monkeypatch.setattr(p, "fetch", fetch)
    monkeypatch.setattr(flac_upgrade, "replace_lossy", replace)
    try:
        good = False
        assert await flac_upgrade._upgrade_one(track, p, hub_env, bulk=False, max_peers=20) == "not_verified"
        assert tried == list(range(10)) and not list(hub_env.iterdir())
        tried.clear()
        good = True
        assert await flac_upgrade._upgrade_one(track, p, hub_env, bulk=False, max_peers=10) == "upgraded"
        assert tried == [0, 1, 2] and not list(hub_env.iterdir())
    finally:
        await p.aclose()


async def test_bulk_keeps_trying_new_peers_in_deeper_search(hub_env, monkeypatch):
    p = SoulseekProvider("http://slskd.test", "key", hub_env, SoulseekCfg(), MatchingCfg())
    track = SimpleNamespace(artist="Band", title="Song", album="Album", duration_s=60, explicit=None, isrc=None, id=1)
    hub_env.mkdir()
    tried = []

    def candidate(peer):
        return Candidate(provider="soulseek", provider_id=str(peer), title=track.title, artist=track.artist,
                         page_url="", extra={"peer": str(peer), "format": "flac"})

    async def stages(q):
        yield [candidate(i) for i in range(11)]
        yield [candidate(0), candidate(11)]

    async def fetch(c, stage, *, inactivity_only):
        assert inactivity_only
        tried.append(int(c.extra["peer"]))
        path = stage / f"{c.provider_id}.flac"
        path.touch()
        return path

    async def replace(track_id, path, **kwargs):
        if path.stem == "11":
            return hub_env
        raise flac_upgrade.UpgradeError("not a match")

    monkeypatch.setattr(p, "upgrade_search", stages)
    monkeypatch.setattr(p, "fetch", fetch)
    monkeypatch.setattr(flac_upgrade, "replace_lossy", replace)
    try:
        assert await flac_upgrade._upgrade_one(track, p, hub_env, bulk=True) == "upgraded"
        assert tried == list(range(12)) and not list(hub_env.iterdir())
    finally:
        await p.aclose()


@pytest.mark.parametrize(("nd_fails", "delete_identical", "exact"), [
    (False, False, True), (True, False, True), (False, True, True), (False, True, False), (True, True, True),
])
async def test_upgrade_preserves_ids_and_recovers_old_file(hub_env, monkeypatch, nd_fails, delete_identical, exact):
    init_engine()
    old_rel = "Artist/Album/Track.opus"
    old = hub_env / "library" / old_rel
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old opus")
    source = hub_env / "staging" / "incoming.flac"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"new flac")
    seen = []

    async def probe(p):
        return SimpleNamespace(codec=p.suffix[1:], duration_s=60, bitrate_kbps=800, channels=2)

    async def print_(p):
        return [*range(99), 98 if p == source and not exact else 99]

    async def audit(p):
        assert p.name == "candidate.flac"
        return None

    def tags(p):
        out = {"artist": "Artist", "title": "Track", "album": "Album", "album_artist": "Artist",
               "date": "2020", "isrc": "RUA1D2000001", "track_no": 3, "disc_no": 1}
        if p == old:
            out.update(track_uid="stable", album_uid="album-stable")
        return out

    async def nd_path(song_id, rel, *, flac):
        assert song_id == "same-nd"
        assert (hub_env / "library" / rel).is_file()
        seen.append(flac)
        if nd_fails and flac:
            raise flac_upgrade.UpgradeError("lost ID")

    monkeypatch.setattr(flac_upgrade, "probe", probe)
    monkeypatch.setattr(flac_upgrade, "_print", print_)
    monkeypatch.setattr(flac_upgrade, "audit_flac", audit)
    monkeypatch.setattr(flac_upgrade, "_nd_path", nd_path)
    monkeypatch.setattr(flac_upgrade.tagger, "read_tag_fields", tags)
    monkeypatch.setattr(flac_upgrade.tagger, "write_tags", lambda *a: None)
    try:
        async with session_scope() as s:
            s.add(Track(id=17, uid="stable", nd_song_id="same-nd", artist="Artist", title="Track", album="Album",
                        path=old_rel, codec="opus", isrc="RUA1D2000001", fingerprint=fingerprint("Artist", "Track")))
        if nd_fails:
            with pytest.raises(flac_upgrade.UpgradeError, match="lost ID"):
                await flac_upgrade.replace_lossy(17, source, audited=True, delete_identical=delete_identical)
            assert old.read_bytes() == b"old opus" and seen == [True, False]
            saved = next((hub_env / ".backups" / "flac-upgrades").rglob("original.opus"))
            assert saved.read_bytes() == b"old opus"
        else:
            saved = await flac_upgrade.replace_lossy(17, source, audited=True, delete_identical=delete_identical)
            assert not old.exists() and seen == [True]
            if delete_identical and exact:
                assert not saved.exists()
            else:
                assert saved.read_bytes() == b"old opus"
        async with session_scope() as s:
            t = await s.get(Track, 17)
            assert t.uid == "stable" and t.nd_song_id == "same-nd"
            assert t.codec == ("opus" if nd_fails else "flac")
            assert not (await s.scalars(select(Job))).all()
    finally:
        await dispose()


async def test_bulk_snapshot_opus_first_persists_cursor_and_resumes_after_low_space(hub_env, monkeypatch):
    from app.config import MatchingCfg, SoulseekCfg
    from app.jobs import queue
    from app.library.storage import StorageFull
    from app.models import utcnow
    from app.providers.soulseek import SoulseekProvider
    from app.services import svc

    init_engine()
    p = SoulseekProvider("http://slskd.test", "key", hub_env, SoulseekCfg(), MatchingCfg())
    monkeypatch.setitem(svc.providers, "soulseek", p)
    attempts = []
    online = False

    async def ready(*, force=False):
        assert force
        return "ready" if online else "disconnected"

    async def upgrade(track, provider, stage, *, bulk, delete_identical):
        assert provider is p and bulk and delete_identical
        attempts.append(track.id)
        if track.id == 1 and attempts.count(1) == 1:
            raise StorageFull("not enough room")
        return "upgraded" if track.id == 2 else "not_found"

    monkeypatch.setattr(p, "health", ready)
    monkeypatch.setattr(flac_upgrade, "_upgrade_one", upgrade)
    monkeypatch.setattr(flac_upgrade, "_BULK_BATCH", 1)
    try:
        lib = hub_env / "library"
        lib.mkdir(parents=True)
        async with session_scope() as s:
            for id_, codec in ((1, "mp3"), (2, "opus"), (3, "flac")):
                name = f"t{id_}.{codec}"
                (lib / name).write_bytes(b"audio")
                s.add(Track(id=id_, uid=str(id_), path=name, codec=codec, nd_song_id=f"nd{id_}", artist="A",
                            title="T", album="B", fingerprint=fingerprint("A", "T")))
        job = await flac_upgrade.schedule_bulk(delete_identical=True)
        assert job.payload_json["bulk_ids"] == [2, 1]
        assert (await flac_upgrade.schedule_bulk(delete_identical=True)).id == job.id
        await queue.run_job(await queue._claim("test"))
        async with session_scope() as s:
            row = await s.get(Job, job.id)
            assert row.status == "queued" and row.payload_json["cursor"] == 0
            assert row.last_error == "Soulseek пока недоступен"
            assert 4 < (row.run_after - row.updated_at).total_seconds() <= 5
            row.run_after = utcnow()
        online = True
        await queue.run_job(await queue._claim("test"))
        async with session_scope() as s:
            row = await s.get(Job, job.id)
            assert row.status == "queued" and row.payload_json["cursor"] == 1
            assert row.run_after <= row.updated_at and row.last_error == "Обработано 1/2"
        await queue.run_job(await queue._claim("test"))
        async with session_scope() as s:
            row = await s.get(Job, job.id)
            assert row.status == "queued" and row.payload_json["cursor"] == 1
            assert row.payload_json["results"] == {"upgraded": 1} and row.last_error == "not enough room"
            row.run_after = utcnow()
        await queue.run_job(await queue._claim("test"))
        async with session_scope() as s:
            row = await s.get(Job, job.id)
            assert row.status == "done" and row.payload_json["cursor"] == 2
            assert row.payload_json["results"] == {"upgraded": 1, "not_found": 1}
        assert attempts == [2, 1, 1]
    finally:
        await p.aclose()
        await dispose()


@pytest.mark.parametrize("slots", [5, 50])
async def test_bulk_slots_preserve_out_of_order_results_on_retry(hub_env, monkeypatch, slots):
    from app.library.storage import StorageFull
    from app.services import svc

    init_engine()
    p = SoulseekProvider("http://slskd.test", "key", hub_env, SoulseekCfg(parallel_transfers=slots + 1), MatchingCfg())
    monkeypatch.setitem(svc.providers, "soulseek", p)
    filled, next_track, release_others, stop_first = (asyncio.Event() for _ in range(4))
    last = slots + 1
    attempted = []
    active = peak = 0

    async def upgrade(track, provider, stage, **kwargs):
        nonlocal active, peak
        assert stage.is_dir() and stage.name == str(track.id)
        attempted.append(track.id)
        active += 1
        peak = max(peak, active)
        try:
            if active == slots:
                filled.set()
            if track.id == 1 and attempted.count(1) == 1:
                await stop_first.wait()
                raise StorageFull("reserve")
            if track.id == last:
                next_track.set()
            await release_others.wait()
            return "upgraded" if track.id == last else "not_found"
        finally:
            active -= 1

    monkeypatch.setattr(flac_upgrade, "_upgrade_one", upgrade)
    try:
        lib = hub_env / "library"
        lib.mkdir(parents=True)
        stage = hub_env / "staging"
        stage.mkdir()
        async with session_scope() as s:
            for id_ in range(1, last + 1):
                name = f"t{id_}.opus"
                (lib / name).write_bytes(b"audio")
                s.add(Track(id=id_, uid=str(id_), path=name, codec="opus", nd_song_id=f"nd{id_}", artist="A",
                            title="T", album="B", fingerprint=fingerprint("A", "T")))
        job = await flac_upgrade.schedule_bulk()
        task = asyncio.create_task(flac_upgrade._bulk_chunk(job, p, stage))
        try:
            await asyncio.wait_for(filled.wait(), 3)
            assert attempted == list(range(1, last))
            release_others.set()
            await asyncio.wait_for(next_track.wait(), 3)
            stop_first.set()
            with pytest.raises(flac_upgrade.RetryLater, match="reserve"):
                await asyncio.wait_for(task, 5)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert peak == slots and attempted == list(range(1, last + 1))
        async with session_scope() as s:
            job = await s.get(Job, job.id)
            assert job.payload_json["cursor"] == 0 and not job.payload_json["results"]
            assert job.payload_json["completed"] == {**dict.fromkeys(map(str, range(2, last)), "not_found"),
                                                      str(last): "upgraded"}
        await flac_upgrade._bulk_chunk(job, p, stage)
        async with session_scope() as s:
            row = await s.get(Job, job.id)
            assert row.payload_json["cursor"] == last and not row.payload_json["completed"]
            assert row.payload_json["results"] == {"upgraded": 1, "not_found": slots}
        assert attempted == [*range(1, last + 1), 1]
    finally:
        await p.aclose()
        await dispose()
