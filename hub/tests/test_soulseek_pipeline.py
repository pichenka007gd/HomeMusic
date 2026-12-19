from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.config import MatchingCfg, SoulseekCfg, get_settings
from app.db import dispose, init_engine, session_scope
from app.jobs.queue import PermanentError
from app.library import flac_upgrade, soulseek_pipeline
from app.matching.normalize import fingerprint
from app.models import Job, SoulseekCandidate, SoulseekTrack, Track
from app.providers.base import Candidate
from app.providers.soulseek import SoulseekProvider


async def _track(music: Path, track_id: int = 1, *, codec: str = "mp3") -> None:
    path = music / "library" / "Band" / f"{track_id}.{codec}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"audio")
    async with session_scope() as s:
        s.add(Track(id=track_id, uid=f"uid-{track_id}", path=f"Band/{track_id}.{codec}", nd_song_id=f"nd{track_id}",
                    artist="Band", title=f"Song {track_id}", album="Album", duration_s=200, codec=codec,
                    bitrate_kbps=320, fingerprint=fingerprint("Band", f"Song {track_id}")))


def _no_artist_responses(monkeypatch, provider) -> None:
    async def group(_terms, _window, *, wide, allow_s=None):
        return []

    monkeypatch.setattr(provider, "_search_group", group)


def _candidate(peer: int, track_id: int = 1) -> Candidate:
    return Candidate(provider="soulseek", provider_id=f"id{peer}", artist="Band", title=f"Song {track_id}",
                     album="Album", duration_s=200, page_url=f"soulseek://file/id{peer}",
                     extra={"peer": f"peer{peer}", "filename": rf"Music\Band\{track_id} - {peer}.flac",
                            "size": 1000 + peer, "format": "flac"})


async def test_search_saves_one_hundred_ranked_peers_and_never_repeats(hub_env, monkeypatch):
    init_engine()
    get_settings().cfg.soulseek.index_metadata = True
    await _track(hub_env)
    p = SoulseekProvider("http://slskd.test", "key", hub_env, SoulseekCfg(), MatchingCfg())
    searches: list[str] = []

    async def stages(q):
        searches.append(q.title)
        yield [_candidate(i) for i in range(120)]
        yield [_candidate(0), _candidate(200)]  # a repeat and one more, after the cap

    async def imprint(_path):
        return [1] * 120

    monkeypatch.setattr(p, "upgrade_search", stages)
    monkeypatch.setattr(soulseek_pipeline, "audio_fingerprint", imprint)
    _no_artist_responses(monkeypatch, p)
    try:
        assert await soulseek_pipeline._search_one(1, p) == "open"
        async with session_scope() as s:
            rows = list(await s.scalars(select(SoulseekCandidate).order_by(SoulseekCandidate.rank)))
            row = await s.get(SoulseekTrack, 1)
        assert searches == ["Song 1"]
        assert [r.rank for r in rows] == list(range(100))
        assert len({r.peer for r in rows}) == 100 and all(r.state == "pending" for r in rows)
        assert rows[0].peer == "peer0" and rows[0].size == 1000
        assert row.status == "open" and row.imprint == [1] * 120
        assert await soulseek_pipeline._next_unindexed(1) == []  # the finished search is not repeated
        assert await soulseek_pipeline._next_open(1) == [1]
    finally:
        await p.aclose()
        await dispose()


async def test_search_without_flac_finishes_the_track(hub_env, monkeypatch):
    init_engine()
    get_settings().cfg.soulseek.index_metadata = True
    await _track(hub_env)
    p = SoulseekProvider("http://slskd.test", "key", hub_env, SoulseekCfg(), MatchingCfg())

    async def stages(_q):
        yield []

    async def imprint(_path):
        return [2] * 120

    monkeypatch.setattr(p, "upgrade_search", stages)
    monkeypatch.setattr(soulseek_pipeline, "audio_fingerprint", imprint)
    _no_artist_responses(monkeypatch, p)
    try:
        assert await soulseek_pipeline._search_one(1, p) == "done"
        async with session_scope() as s:
            row = await s.get(SoulseekTrack, 1)
            assert row.status == "done" and row.error == "FLAC не найден"
            assert await s.scalar(select(SoulseekCandidate.id)) is None
        assert await soulseek_pipeline._next_open(1) == []
    finally:
        await p.aclose()
        await dispose()


async def test_downloader_never_searches_and_hands_the_match_to_the_hub(hub_env, monkeypatch):
    init_engine()
    get_settings().cfg.soulseek.index_metadata = True
    await _track(hub_env)
    p = SoulseekProvider("http://slskd.test", "key", hub_env, SoulseekCfg(index_metadata=True), MatchingCfg())
    imprint = list(range(120))
    async with session_scope() as s:
        s.add(SoulseekTrack(track_id=1, status="open", imprint=imprint))
        s.add_all([SoulseekCandidate(track_id=1, rank=i, peer=f"peer{i}",
                                     filename=rf"Music\Band\1 - {i}.flac", size=1000 + i) for i in range(3)])

    async def fetch(c, stage, *, inactivity_only):
        assert inactivity_only
        path = stage / f"{c.extra['peer']}.flac"
        path.write_bytes(b"audio")
        return path

    async def audio_imprint(remote):
        return imprint if remote.peer == "peer1" else list(range(500, 620))

    async def no_search(_q):
        raise AssertionError("the download worker must not search")
        yield []

    monkeypatch.setattr(p, "fetch", fetch)
    monkeypatch.setattr(p, "upgrade_search", no_search)
    monkeypatch.setattr(soulseek_pipeline, "audio_imprint", audio_imprint)
    try:
        assert await soulseek_pipeline._download_one(1, p, asyncio.Semaphore(2)) == "replacing"
        async with session_scope() as s:
            rows = list(await s.scalars(select(SoulseekCandidate).order_by(SoulseekCandidate.rank)))
            row = await s.get(SoulseekTrack, 1)
            job = await s.scalar(select(Job).where(Job.kind == "soulseek_replace"))
        assert rows[1].state == "tried" and rows[1].verdict == "совпадение"
        assert rows[0].state in {"mismatch", "pending"}
        assert row.status == "replacing"
        assert job.payload_json["track_id"] == 1 and job.payload_json["candidate_id"] == rows[1].id
        assert await asyncio.to_thread(Path(job.payload_json["path"]).is_file)
    finally:
        await p.aclose()
        await dispose()


@pytest.mark.parametrize(("rejected", "status", "candidate_state"), [
    (True, "open", "mismatch"),
    (False, "upgraded", "tried"),
])
async def test_replace_job_keeps_the_track_in_the_pipeline_or_finishes_it(hub_env, monkeypatch, rejected,
                                                                         status, candidate_state):
    init_engine()
    await _track(hub_env)
    staged = hub_env / "staging" / "soulseek-download" / "1" / "candidate.flac"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"audio")
    async with session_scope() as s:
        s.add(SoulseekTrack(track_id=1, status="replacing", imprint=[1] * 120))
        s.add(SoulseekCandidate(id=5, track_id=1, rank=0, peer="peer0", filename=r"Music\Band\1.flac", size=1000,
                                state="tried"))

    async def replace_lossy(_track_id, _path, **_kwargs):
        if rejected:
            raise flac_upgrade.UpgradeError("Теги FLAC не подтверждают тот же релиз")
        return staged

    monkeypatch.setattr(soulseek_pipeline, "replace_lossy", replace_lossy)
    job = Job(id=9, kind="soulseek_replace", payload_json={"track_id": 1, "candidate_id": 5, "path": str(staged)},
              status="running", attempts=1, max_attempts=5)
    try:
        if rejected:
            with pytest.raises(PermanentError):
                await soulseek_pipeline.replace_staged(job)
        else:
            await soulseek_pipeline.replace_staged(job)
        async with session_scope() as s:
            row = await s.get(SoulseekTrack, 1)
            candidate = await s.get(SoulseekCandidate, 5)
        assert (row.status, candidate.state) == (status, candidate_state)
        assert not staged.exists()
    finally:
        await dispose()


async def test_exhausted_and_unreachable_candidates(hub_env, monkeypatch):
    init_engine()
    get_settings().cfg.soulseek.index_metadata = True
    await _track(hub_env)
    p = SoulseekProvider("http://slskd.test", "key", hub_env, SoulseekCfg(), MatchingCfg())
    async with session_scope() as s:
        s.add(SoulseekTrack(track_id=1, status="open", imprint=[3] * 120))
        s.add_all([SoulseekCandidate(track_id=1, rank=0, peer="gone", filename=r"Music\Band\a.flac", size=1000,
                                     state="unavailable", attempts=3),
                   SoulseekCandidate(track_id=1, rank=1, peer="wrong", filename=r"Music\Band\b.flac", size=1001,
                                     state="mismatch", attempts=1)])

    async def fetch(_c, _stage, *, inactivity_only):
        raise AssertionError("no candidate should be tried")

    monkeypatch.setattr(p, "fetch", fetch)
    try:
        assert await soulseek_pipeline._download_one(1, p, asyncio.Semaphore(2)) == "done"
        async with session_scope() as s:
            assert (await s.get(SoulseekTrack, 1)).status == "done"
    finally:
        await p.aclose()
        await dispose()


async def test_search_stops_at_half_the_cap_and_otherwise_tries_every_variant(hub_env, monkeypatch):
    init_engine()
    await _track(hub_env, 1)
    await _track(hub_env, 2)
    p = SoulseekProvider("http://slskd.test", "key", hub_env, SoulseekCfg(), MatchingCfg())
    groups = {"Song 1": 0, "Song 2": 0}

    async def stages(q):
        track_id = 1 if q.title == "Song 1" else 2
        for group in ([_candidate(i, track_id) for i in range(60 if track_id == 1 else 3)],
                      [_candidate(100 + i, track_id) for i in range(2)],
                      [_candidate(200 + i, track_id) for i in range(2)]):
            groups[q.title] += 1
            yield group

    async def imprint(_path):
        return [4] * 120

    monkeypatch.setattr(p, "upgrade_search", stages)
    monkeypatch.setattr(soulseek_pipeline, "audio_fingerprint", imprint)
    _no_artist_responses(monkeypatch, p)
    try:
        await soulseek_pipeline._search_one(1, p)
        await soulseek_pipeline._search_one(2, p)
        async with session_scope() as s:
            counts = {t: len(list(await s.scalars(select(SoulseekCandidate).where(
                SoulseekCandidate.track_id == t)))) for t in (1, 2)}
        assert groups == {"Song 1": 1, "Song 2": 3}
        assert counts == {1: 60, 2: 7}
    finally:
        await p.aclose()
        await dispose()


async def test_download_loop_keeps_taking_new_lists(hub_env, monkeypatch):
    init_engine()
    picked: list[int] = []

    async def next_open(limit):
        return [] if picked else [1]

    async def one(track_id, _p, _slots):
        picked.append(track_id)

    class FakeProvider:
        transfer_slots = SimpleNamespace(value=3, reserve=1)

        async def aclose(self):
            pass

    monkeypatch.setattr(soulseek_pipeline, "_next_open", next_open)
    monkeypatch.setattr(soulseek_pipeline, "_download_one", one)
    monkeypatch.setattr(soulseek_pipeline, "_provider", lambda: FakeProvider())
    monkeypatch.setattr(soulseek_pipeline, "_IDLE_S", 0.01)
    task = asyncio.create_task(soulseek_pipeline.download_loop())
    try:
        await asyncio.sleep(0.1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await dispose()
    assert picked == [1]


async def test_one_artist_search_indexes_all_his_tracks(hub_env, monkeypatch):
    init_engine()
    await _track(hub_env, 1)
    await _track(hub_env, 2)
    p = SoulseekProvider("http://slskd.test", "key", hub_env, SoulseekCfg(), MatchingCfg())
    calls: list[tuple] = []

    async def group(terms, window, *, wide, allow_s=None):
        calls.append((list(terms), window, wide))
        return [{"username": f"peer{i}", "files": [
            {"filename": rf"Music\Band\Song {n}.flac", "size": 1000 + n, "length": 200,
             "bitDepth": 16, "sampleRate": 44100} for n in (1, 2)]} for i in range(3)]

    async def no_upgrade(_q):
        raise AssertionError("a per-track search is not expected")
        yield []

    async def imprint(_path):
        return [6] * 120

    monkeypatch.setattr(p, "_search_group", group)
    monkeypatch.setattr(p, "upgrade_search", no_upgrade)
    monkeypatch.setattr(soulseek_pipeline, "audio_fingerprint", imprint)
    try:
        assert await soulseek_pipeline._search_one(1, p) == "open"
        assert await soulseek_pipeline._search_one(2, p) == "open"
        assert len(calls) == 1 and calls[0][2] is True  # one wide search for the artist, then cached
        async with session_scope() as s:
            rows = {t: list(await s.scalars(select(SoulseekCandidate).where(SoulseekCandidate.track_id == t)))
                    for t in (1, 2)}
        assert {r.filename for r in rows[1]} == {r"Music\Band\Song 1.flac"} and len(rows[1]) == 3
        assert {r.filename for r in rows[2]} == {r"Music\Band\Song 2.flac"} and len(rows[2]) == 3
    finally:
        await p.aclose()
        await dispose()


async def test_artist_search_falls_back_to_the_track(hub_env, monkeypatch):
    init_engine()
    await _track(hub_env, 1)
    p = SoulseekProvider("http://slskd.test", "key", hub_env, SoulseekCfg(), MatchingCfg())
    calls = []

    async def group(terms, _window, *, wide, allow_s=None):
        calls.append(list(terms))
        return []

    async def stages(_q):
        yield [_candidate(0)]

    async def imprint(_path):
        return [7] * 120

    monkeypatch.setattr(p, "_search_group", group)
    monkeypatch.setattr(p, "upgrade_search", stages)
    monkeypatch.setattr(soulseek_pipeline, "audio_fingerprint", imprint)
    try:
        assert await soulseek_pipeline._search_one(1, p) == "open"
        assert len(calls) == 1
        async with session_scope() as s:
            rows = list(await s.scalars(select(SoulseekCandidate).where(SoulseekCandidate.track_id == 1)))
        assert [r.peer for r in rows] == ["peer0"]
    finally:
        await p.aclose()
        await dispose()
