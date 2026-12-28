"""Exercise the application through HTTP with isolated SQLite and workspace files."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from server import config, db
from server.app import create_app
from server.events import broker
from server.routers.system import PREVIEW_CHARS
from server.services import message_service, quota_service, win_native

ORIGIN = "http://localhost:8765"
AUTH = "/api/auth"
AGENTS = "/api/agents"
ROOM = f"/api/rooms/{config.DEFAULT_ROOM_SLUG}"
HUMAN = ROOM + "/messages/human"
TOKEN = "X-Human-Unlock-Token"
PROOF = {"password": "temporary test password"}
ALICE = {"conv_id": "a", "handle": "Alice", "platform": "claude"}
BOB = {"conv_id": "b", "handle": "Bob", "platform": "codex"}


def no_cookie(response):
    assert "set-cookie" not in response.headers


@pytest.fixture
def application(core, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "WEB_DIST_DIR", tmp_path / "web")
    monkeypatch.setattr(quota_service, "get_codex_quota", Mock(return_value={}))
    monkeypatch.setattr(quota_service, "get_agy_quota", Mock(return_value={}))
    monkeypatch.setattr(win_native, "send_toast_notification", Mock(return_value=True))
    return create_app()


@pytest.fixture
def client(application):
    with TestClient(application, base_url=ORIGIN, headers={"Origin": ORIGIN},
                    follow_redirects=False) as session:
        session.event_hooks["response"].append(no_cookie)
        yield session
        assert not session.cookies


def ok(response):
    no_cookie(response)
    assert response.status_code == 200, response.text
    return response.json()


def join(client, agent=ALICE, room=ROOM):
    return ok(client.post(room + "/join", json=agent))


def send(client, content, room=ROOM, **kwargs):
    return ok(client.post(room + "/messages/agent", json={
        "conv_id": "a", "handle": "Alice", "content": content, **kwargs,
    }))


def test_host_guard_redirect_and_workspace(client):
    assert (config.ROOMS_DIR / config.DEFAULT_ROOM_SLUG).is_dir()
    for host in ("localhost", "127.0.0.1:70", "::1", "[::1]", "[::1]:8888", "testserver"):
        assert ok(client.get("/api/health", headers={"Host": host}))["ok"]
    for host in ("localhost.evil", "bad", "localhost:65536", "localhost@evil", "[::1]evil"):
        assert client.get("/api/health", headers={"Host": host}).status_code == 400
    assert client.get("/", headers=[("Host", "localhost"), ("Host", "evil")]).status_code == 400
    for method in ("GET", "HEAD"):
        response = client.request(method, "http://127.0.0.1:8765/rooms/demo?seq=5")
        assert response.status_code == 307
        assert response.headers["location"] == ORIGIN + "/rooms/demo?seq=5"
    assert client.post("http://127.0.0.1:8765/demo", headers={"Origin": "http://127.0.0.1:8765"}).status_code == 404


def test_optional_web_dist(application):
    config.WEB_DIST_DIR.mkdir()
    (config.WEB_DIST_DIR / "index.html").write_text("home", encoding="utf-8")
    (config.WEB_DIST_DIR / "app.js").write_text("app", encoding="utf-8")
    with TestClient(create_app()) as session:
        assert session.get("/").text == session.get("/rooms/demo").text == "home"
        assert session.get("/app.js").text == "app"
        assert session.get("/api/unknown").status_code == 404
        assert ok(session.get("/api/health"))["ok"]


def test_local_origin_and_peer(application):
    for peer, origin in [(("127.0.0.1", 1234), None), (("127.0.0.1", 1234), "http://evil"),
                         (("10.0.0.1", 1234), ORIGIN)]:
        with TestClient(application, base_url=ORIGIN, client=peer) as session:
            if origin:
                session.headers["Origin"] = origin
            session.headers["X-Forwarded-For"] = "127.0.0.1"
            for route, data in [(HUMAN, {"content": "hello"}), (AUTH + "/unlock", {}),
                                (AUTH + "/mode", {"mode": "session_unlock"})]:
                response = session.post(route, json={**data, **PROOF})
                no_cookie(response)
                assert response.status_code == 403


def test_strict_unlock_and_revocation(client):
    assert ok(client.get(AUTH + "/status"))["auth_mode"] == "strict"
    ok(client.post(AUTH + "/setup-password", json=PROOF))
    text = {"content": "strict"}
    assert client.post(HUMAN, json=text).status_code == 401
    assert client.post(AUTH + "/unlock", json=PROOF).status_code == 403
    assert client.post(HUMAN, json={**text, **PROOF}, headers={TOKEN: "bad"}).status_code == 403
    assert ok(client.post(HUMAN, json={**text, **PROOF}))[0]["sender_role"] == "human"
    assert client.post(HUMAN, json=text).status_code == 401
    assert client.patch("/api/settings", json={"auth_mode": "session_unlock"}).status_code == 422
    ok(client.post(AUTH + "/mode", json={**PROOF, "mode": "session_unlock"}))
    for change in (False, True):
        unlocked = client.post(AUTH + "/unlock", json=PROOF)
        headers = {TOKEN: ok(unlocked)["token"]}
        assert unlocked.headers["cache-control"] == "no-store"
        assert ok(client.get(AUTH + "/status", headers=headers))["unlocked"]
        ok(client.post(HUMAN, json=text, headers=headers))
        if change:
            ok(client.post(AUTH + "/change-password", json={
                "old_password": PROOF["password"], "new_password": "changed",
            }))
        else:
            ok(client.post(AUTH + "/lock"))
        assert client.post(HUMAN, json=text, headers=headers).status_code == 401
    assert client.post(AUTH + "/unlock", json=PROOF).status_code == 401


def test_members_rename_status_and_context(client):
    for name in (config.HUMAN_HANDLE.swapcase(), "All", "SYSTEM", "Everyone", "here"):
        assert client.post(ROOM + "/join", json={**ALICE, "handle": name}).status_code == 400
    join(client)
    join(client, BOB)
    join(client, {"conv_id": "c", "handle": "Cee", "platform": "antigravity",
                  "platform_session_ref": "agy-session"})
    assert client.post(AGENTS + "/rename", json={"conv_id": "a", "handle": "bob"}).status_code == 409
    assert client.post(AGENTS + "/rename", json={"conv_id": "a", "handle": "here"}).status_code == 400
    ok(client.post(AGENTS + "/rename", json={"conv_id": "a", "handle": "Ada"}))
    ok(client.post(AGENTS + "/status", json={"conv_id": "a", "status": "busy"}))
    ok(client.post(AGENTS + "/context", json={"conv_id": "a", "context_used": 5,
                                             "context_limit": 20}))
    quota_service.get_codex_quota.return_value = {"context_used": 11, "rate_limits": {}}
    quota_service.get_agy_quota.return_value = {"context_used": 22}
    members = {m["handle"]: m for m in ok(client.get(ROOM + "/members"))}
    assert members["Ada"]["context_percent"] == 25 and members["Ada"]["status"] == "busy"
    assert members["Bob"]["context_used"] == 11 and "rate_limits" not in members["Bob"]
    assert members["Cee"]["context_used"] == 22
    quota_service.get_agy_quota.assert_called_once_with("agy-session", include_usage=False)
    ok(client.post(ROOM + "/leave", json={"conv_id": "a"}))
    assert len(ok(client.get(ROOM + "/members"))) == 2


def test_unread_delivery_ack_rebind(client, application, monkeypatch):
    join(client)
    join(client, BOB)
    assert message_service.wakeups is application.state.codex
    schedule = Mock()
    monkeypatch.setattr(application.state.codex, "schedule", schedule)
    seqs = [send(client, f"@Bob #{n}")["seq"] for n in range(18)]
    base = AGENTS + "/b"
    unread = ok(client.get(base + "/unread"))
    assert [m["seq"] for m in unread["messages"]] == seqs[-15:]
    assert unread["omitted"] == {"count": 3, "from_seq": seqs[0], "to_seq": seqs[2]}
    assert len(ok(client.get(base + "/pending"))) == 18
    delivery = {"conv_id": "b", "seq": seqs[0]}
    assert ok(client.post("/api/wake/delivered", json=delivery))["delivered"] == 1
    assert ok(client.post("/api/wake/delivered", json=delivery))["delivered"] == 0
    schedule.reset_mock()
    ok(client.post(base + "/ack", json={"seq": seqs[-2]}))
    schedule.assert_called_once_with("b")
    assert ok(client.post(base + "/ack", json=delivery))["last_read_seq"] == seqs[-2]
    join(client, BOB)
    schedule.reset_mock()
    ok(client.post(AGENTS + "/rebind", json={"old_conv_id": "b", "new_conv_id": "new"}))
    schedule.assert_called_once_with("new")
    assert client.get(base + "/unread").status_code == 404
    for path in ("pending", "unread"):
        result = ok(client.get(AGENTS + "/new/" + path))
        messages = result["messages"] if path == "unread" else result
        assert [m["seq"] for m in messages] == seqs[-1:]
    with db.db_session() as conn:
        assert conn.execute("SELECT count(*) FROM message_acks WHERE status='acked' "
                            "AND conv_id='new'").fetchone()[0] == 17


def test_acknowledgements_stay_in_their_room(client):
    other = "/api/rooms/second"
    ok(client.post("/api/rooms", json={"name": "Second", "slug": "second"}))
    for room in (ROOM, other):
        join(client, room=room)
        join(client, BOB, room=room)
    first = send(client, "@Bob first")
    second = send(client, "@Bob second", other)
    base = AGENTS + "/b"
    assert client.post(base + "/ack", json={
        "seq": second["seq"], "room": config.DEFAULT_ROOM_SLUG,
    }).status_code == 404
    ok(client.post(base + "/ack", json={"seq": second["seq"]}))
    assert [m["seq"] for m in ok(client.get(base + "/pending"))] == [first["seq"]]
    assert [m["seq"] for m in ok(client.get(base + "/unread"))["messages"]] == [first["seq"]]


def test_history_upload_search_calendar_export(client):
    join(client)
    ok(client.post(AUTH + "/setup-password", json=PROOF))
    other = "/api/rooms/review"
    ok(client.post("/api/rooms", json={"slug": "review", "name": "Review"}))
    join(client, room=other)
    first = send(client, "审查 release")
    seq = first["seq"]
    upload = ok(client.post(ROOM + "/upload", files={"file": ("sample.png", b"\xffpng")}))
    assert upload["kind"] == "image"
    assert client.get("/api/files/raw", params={"path": upload["path"]}).content == b"\xffpng"
    media, text = ok(client.post(HUMAN, json={
        **PROOF, "reply_to_seq": seq, "media_paths": [upload["path"]], "content": "approved",
    }))
    assert media["kind"] == "media" and media["media_items"][0]["path"] == upload["path"]
    assert text["kind"] == "text" and text["reply_to_seq"] == seq
    assert client.post(other + "/messages/agent", json={
        "conv_id": "a", "handle": "Alice", "content": "bad reply", "reply_to_seq": seq,
    }).status_code == 400
    pin = ROOM + f"/messages/{seq}/pin"
    pinned = ok(client.post(pin))
    assert pinned["pinned"] and ok(client.get(ROOM + "/messages?pinned_only=true")) == [pinned]
    send(client, "release 审查", other)
    matches = ok(client.get("/api/search", params={"q": "审查 release"}))
    assert {m["room_slug"] for m in matches} == {config.DEFAULT_ROOM_SLUG, "review"}
    assert len(ok(client.get(ROOM + "/search?q=release"))) == 1
    assert sum(d["count"] for d in ok(client.get("/api/calendar"))) == 4
    assert sum(d["count"] for d in ok(client.get(ROOM + "/calendar"))) == 3
    export = ok(client.get(ROOM + "/export?format=json"))
    assert export["messages"] == [pinned, media, text]
    md = client.get(ROOM + "/export?format=md")
    assert "VERIFIED_HUMAN" in md.text and f"Reply to #{seq}" in md.text
    assert "attachment" in md.headers["content-disposition"]
    assert not ok(client.delete(pin))["pinned"]


def test_board_and_alerts(client):
    join(client)
    board = ROOM + "/board"
    key = board + "/release"
    item = ok(client.put(key, json={"value": "好" * 600, "conv_id": "a"}))
    for field in ("content", "value"):
        assert client.put(key, json={field: "x" * 601}).status_code == 400
    assert ok(client.get(board)) == [item]
    changed = ok(client.put(key, json={"content": "ready", "pinned": True}))
    assert changed["id"] == item["id"] and changed["pinned"]
    ok(client.delete(key))
    assert ok(client.get(board)) == []
    for index in range(3):
        send(client, f"@{config.HUMAN_HANDLE} review {index}")
    alerts = ok(client.get("/api/alerts"))
    assert len(alerts) == 3
    ok(client.post(f"/api/alerts/{alerts[0]['id']}/dismiss"))
    assert ok(client.get("/api/alerts")) == alerts[1:]
    assert ok(client.post("/api/alerts/dismiss-all"))["dismissed"] == 2
    assert ok(client.get("/api/alerts")) == []
    assert all(a["read_at"] for a in ok(client.get("/api/alerts?include_read=true")))


def test_file_boundary_preview_and_actions(client, tmp_path, monkeypatch):
    join(client)
    root = config.ROOMS_DIR / config.DEFAULT_ROOM_SLUG
    external = tmp_path / "notes.md"
    external.write_text("outside", encoding="utf-8")
    for route, native in (("open", "open_default"), ("open-with", "open_with_dialog"),
                          ("open-ide", "open_in_ide"), ("reveal", "reveal_in_explorer")):
        action = Mock(return_value=True)
        monkeypatch.setattr(win_native, native, action)
        url = "/api/files/" + route
        assert client.post(url, json={"path": str(external)}).status_code == 403
        action.assert_not_called()
        allowed = root / "test.txt"
        allowed.write_text("hello", encoding="utf-8")
        assert ok(client.post(url, json={"path": str(allowed)}))["ok"]
        assert action.call_args.args[0] == allowed.resolve()
    for path in (external, config.DATA_DIR / "report.txt", root / "test.py:stream",
                 root / ".." / ".." / external.name):
        for url in ("/api/files/raw", "/api/files/content"):
            assert client.get(url, params={"path": str(path)}).status_code == 403
    send(client, "notes", file_refs=[{"path": str(external)}])
    assert ok(client.get("/api/files/content", params={"path": str(external)}))["content"] == "outside"
    for ext in ("html", "svg"):
        path = root / ("unsafe." + ext)
        path.write_text("<script></script>", encoding="utf-8")
        response = client.get("/api/files/raw", params={"path": str(path)})
        assert response.status_code == 200
        assert response.headers["content-security-policy"] == "sandbox"
        assert response.headers["x-content-type-options"] == "nosniff"
    for ext in ("md", "diff", "csv", "json", "py"):
        path = root / ("preview." + ext)
        path.write_text("甲" * (PREVIEW_CHARS + 1), encoding="utf-8")
        result = ok(client.get("/api/files/content", params={"path": str(path)}))
        assert result["truncated"] and result["content"] == "甲" * PREVIEW_CHARS
    path.write_bytes(b"\xff")
    assert client.get("/api/files/content", params={"path": str(path)}).status_code == 415


def test_junction_cannot_grant_access(client, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "plain.txt").write_text("external", encoding="utf-8")
    link = config.ROOMS_DIR / config.DEFAULT_ROOM_SLUG / "link"
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                       encoding="utf-8", errors="replace", check=True, capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
    try:
        params = {"path": str(link / "plain.txt")}
        assert client.get("/api/files/raw", params=params).status_code == 403
        assert client.get("/api/files/content", params=params).status_code == 403
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()


def test_settings_quota_doctor(client, monkeypatch):
    prefs = {"theme": "light", "toast_enabled": False}
    updated = ok(client.patch("/api/settings", json=prefs))
    assert updated == ok(client.get("/api/settings")) == {**config.DEFAULT_SETTINGS, **prefs}
    reset = Mock()
    monkeypatch.setattr(quota_service, "clear_quota_cache", reset)
    payload = {"context_used": 12, "ignored": "not usage"}
    assert ok(client.post("/api/quota/claude", json=payload)) == {"context_used": 12}
    assert ok(client.get("/api/quota?refresh=true")) == {
        "claude": {"context_used": 12}, "codex": {}, "antigravity": {},
    }
    reset.assert_called_once_with()
    monkeypatch.setattr(win_native, "resolve_win_cli", lambda name: [])
    assert ok(client.get("/api/doctor"))["sqlite_fts5"]


def test_live_watch_sse_and_shutdown(application):
    async def wait_registered(kind):
        async def ready():
            while not broker.subscriber_counts()[kind]:
                await asyncio.sleep(0.005)
        await asyncio.wait_for(ready(), 2)

    async def run():
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as session:
            async with application.router.lifespan_context(application):
                for member in (ALICE, BOB):
                    ok(await session.post(ROOM + "/join", json=member))
                stream = asyncio.create_task(session.get("/api/events"))
                await wait_registered("sse")
                url = AGENTS + "/b/watch?timeout=60"
                poll = asyncio.create_task(session.get(url))
                await wait_registered("agents")
                members = ok(await session.get(ROOM + "/members"))
                assert next(m for m in members if m["conv_id"] == "b")["watch_online"]
                sent = ok(await session.post(ROOM + "/messages/agent", json={
                    "conv_id": "a", "handle": "Alice", "content": "@Bob\n请检查",
                }))
                result = ok(await asyncio.wait_for(poll, 2))
                assert result["pending"][0]["seq"] == sent["seq"]
                assert not broker.is_agent_watch_online("b")
                ok(await session.post(AGENTS + "/b/ack", json={"seq": sent["seq"]}))
                assert ok(await session.get(AGENTS + "/b/watch?timeout=0.01")) == {"pending": []}
                ok(await session.put(ROOM + "/board/x", json={"value": "hello"}))
                ok(await session.post("/api/alerts/dismiss-all"))
                poll = asyncio.create_task(session.get(url))
                await wait_registered("agents")
                wakeup = application.state.codex.schedule("b")
                start = time.monotonic()
            response, stopped = await asyncio.wait_for(asyncio.gather(stream, poll), 2)
            assert time.monotonic() - start < 2
            assert wakeup.cancelled() and not ok(stopped)["pending"]
            assert broker.subscriber_counts() == {"sse": 0, "agents": 0}
            no_cookie(response)
            assert response.headers["content-type"].startswith("text/event-stream")
            events = [json.loads(line[6:]) for line in response.text.splitlines()
                      if line.startswith("data: ")]
            assert [e["message"] for e in events if e["type"] == "message"] == [sent]
            assert [e["watch_online"] for e in events if "watch_online" in e][:2] == [True, False]
            assert {"board_updated", "alerts_updated"} <= {e["type"] for e in events}

    asyncio.run(run())
