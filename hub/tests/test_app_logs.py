"""App logs from the phone: the daily upload appends to the user's file, the admin reads it back."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from tests.support import app_client


def nd_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/auth/login"):
        return httpx.Response(200, json={"token": "jwt", "id": "nd-admin", "username": "admin"})
    if request.url.path.endswith("getUser"):
        return httpx.Response(200, json={"subsonic-response": {
            "status": "ok", "version": "1.16.1", "user": {"username": "admin", "adminRole": True}}})
    return httpx.Response(200, json={"subsonic-response": {"status": "ok", "version": "1.16.1"}})


@pytest.fixture
async def client(hub_env):
    from app.main import create_app

    app = create_app()
    async with app.router.lifespan_context(app):
        with respx.mock(assert_all_called=False) as mock:
            mock.route(host="navidrome.test").mock(side_effect=nd_handler)
            async with app_client(app) as c:
                yield c


def log_file(user_id: int):
    from app.config import get_settings

    return get_settings().data_dir / "app-logs" / f"{user_id}.jsonl"


async def test_upload_appends_entries_with_the_user(client):
    me = (await client.get("/api/auth/me")).json()
    entry = {"ts": "2026-12-19T10:00:00.000Z", "level": "E", "tag": "HubClient", "msg": "timeout", "stack": "at x"}
    r = await client.post("/api/app-logs", json={"device": "Pixel 7", "version": "1.1.0", "entries": [entry]})
    assert r.status_code == 200, r.text
    assert r.json() == {"accepted": 1, "answered": False}
    lines = [json.loads(line) for line in log_file(me["id"]).read_text().splitlines()]
    assert lines[0]["msg"] == "timeout" and lines[0]["user_id"] == me["id"]
    assert lines[0]["device"] == "Pixel 7" and lines[0]["version"] == "1.1.0"
    assert lines[0]["received_at"]


async def test_upload_without_a_session_is_rejected(hub_env):
    from app.main import create_app

    app = create_app()
    async with app.router.lifespan_context(app):
        async with app_client(app, login=None) as c:
            r = await c.post("/api/app-logs", json={"entries": [{"msg": "x"}]})
    assert r.status_code == 401


async def test_empty_upload_is_a_no_op(client):
    me = (await client.get("/api/auth/me")).json()
    r = await client.post("/api/app-logs", json={"entries": []})
    assert r.status_code == 200 and r.json() == {"accepted": 0, "answered": False}
    assert not log_file(me["id"]).exists()


async def test_admin_reads_the_last_entries(client):
    me = (await client.get("/api/auth/me")).json()
    entries = [{"msg": f"line {i}"} for i in range(5)]
    assert (await client.post("/api/app-logs", json={"entries": entries})).status_code == 200
    r = await client.get(f"/api/app-logs/{me['id']}", params={"tail": 3})
    assert r.status_code == 200, r.text
    assert [e["msg"] for e in r.json()["entries"]] == ["line 2", "line 3", "line 4"]


async def test_read_of_a_missing_log_is_404(client):
    r = await client.get("/api/app-logs/999999")
    assert r.status_code == 404


async def test_admin_request_is_answered_by_the_upload(client):
    me = (await client.get("/api/auth/me")).json()
    r = await client.post(f"/api/app-logs/{me['id']}/request")
    assert r.status_code == 200, r.text
    request_id = r.json()["requested"]
    assert r.json()["online"] is False  # no event stream in the test
    pending = (await client.get("/api/app-logs/request")).json()
    assert pending["pending"] is True and pending["id"] == request_id

    # an upload without the id does not answer the ask
    r = await client.post("/api/app-logs", json={"entries": [{"msg": "x"}]})
    assert r.json()["answered"] is False
    assert (await client.get("/api/app-logs/request")).json()["pending"] is True

    # with the id it does, and the ask is gone
    r = await client.post("/api/app-logs", json={"entries": [{"msg": "y"}], "request": request_id})
    assert r.json()["answered"] is True and r.json()["accepted"] == 1
    assert (await client.get("/api/app-logs/request")).json() == {"pending": False}


async def test_empty_upload_answers_the_request(client):
    me = (await client.get("/api/auth/me")).json()
    request_id = (await client.post(f"/api/app-logs/{me['id']}/request")).json()["requested"]
    r = await client.post("/api/app-logs", json={"entries": [], "request": request_id})
    assert r.json() == {"accepted": 0, "answered": True}
    assert (await client.get("/api/app-logs/request")).json()["pending"] is False


async def test_request_for_a_missing_user_is_404(client):
    r = await client.post("/api/app-logs/999999/request")
    assert r.status_code == 404
