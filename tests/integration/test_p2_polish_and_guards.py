"""P2 polish & protection regression tests: route filtering, upload limits, ping-pong guard, approval details, MCP validation, scope."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from cli.client import Client, ClientError
from cli import mcp_server
from server import config, mentions
from server.app import create_app
from server.events import broker
from server.services import quota_service, win_native

ROOM = f"/api/rooms/{config.DEFAULT_ROOM_SLUG}"


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def client(core, monkeypatch):
    monkeypatch.setattr(quota_service, "get_codex_quota", Mock(return_value={}))
    monkeypatch.setattr(quota_service, "get_agy_quota", Mock(return_value={}))
    monkeypatch.setattr(win_native, "send_toast_notification", Mock(return_value=True))
    with TestClient(
        create_app(),
        base_url="http://localhost:42917",
        headers={"Origin": "http://localhost:42917"},
    ) as session:
        ok(session.post(ROOM + "/join", json={"conv_id": "a", "handle": "Alice", "platform": "claude"}))
        ok(session.post(ROOM + "/join", json={"conv_id": "b", "handle": "Bob", "platform": "codex"}))
        yield session


def test_p2_route_strings_excluded_while_real_paths_and_explicit_refs_preserved(client):
    text = (
        "Check /api/events, /watch, /settings, /rooms/general/tasks, "
        "real file /var/log/test.log, /mnt/d/work/test.py, ~/docs/todo.md, "
        r"and D:\源码\app.py#L10-L20"
    )
    refs = mentions.extract_file_refs(text)
    paths = [r["path"] for r in refs]
    for route in ("/api/events", "/watch", "/settings", "/rooms/general/tasks"):
        assert route not in paths
    assert "/var/log/test.log" in paths
    assert "/mnt/d/work/test.py" in paths
    assert "~/docs/todo.md" in paths
    assert r"D:\源码\app.py" in paths
    win_ref = next(r for r in refs if r["path"] == r"D:\源码\app.py")
    assert win_ref["start_line"] == 10 and win_ref["end_line"] == 20

    # Explicit file_refs take priority and come first.
    msg = ok(client.post(ROOM + "/messages/agent", json={
        "conv_id": "a", "handle": "Alice",
        "content": "Discussing /api/events and /var/log/test.log",
        "file_refs": [{"path": r"D:\explicit\spec.md", "start_line": 3, "end_line": 9}],
    }))
    assert msg["file_refs"][0]["path"] == r"D:\explicit\spec.md"
    assert all(r["path"] != "/api/events" for r in msg["file_refs"])


def test_p2_upload_original_name_byte_limit_and_cleanup(client, monkeypatch):
    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 1024)
    uploads_root = config.ROOMS_DIR / config.DEFAULT_ROOM_SLUG / "files"

    # Valid PDF upload preserves original human-readable name alongside unique storage name.
    good = ok(client.post(ROOM + "/upload", files={"file": ("评审报告 (v2).pdf", b"%PDF-1.4\n" + b"a" * 200)}))
    assert good["original_name"] == "评审报告 (v2).pdf"
    assert good["name"] != good["original_name"]
    assert Path(good["path"]).is_file()
    # /files/content returns 415 for PDF while /files/raw serves bytes safely.
    assert client.get("/api/files/content", params={"path": good["path"]}).status_code == 415
    assert client.get("/api/files/raw", params={"path": good["path"]}).status_code == 200

    before = set(uploads_root.iterdir())
    # Oversized upload (> 1024 bytes) returns 413 and leaves zero partial files behind!
    too_big = client.post(ROOM + "/upload", files={"file": ("huge.bin", b"x" * 2048)})
    assert too_big.status_code == 413
    assert set(uploads_root.iterdir()) == before

    # Room scope categorizes shared uploads, workspace artifacts, and external message refs cleanly.
    ws = config.ensure_room_workspace(config.DEFAULT_ROOM_SLUG)
    (ws / "artifact_summary.md").write_text("# Summary", encoding="utf-8")
    scope = ok(client.get(ROOM + "/scope"))
    assert any(item["original_name"] == "评审报告 (v2).pdf" for item in scope["categories"]["shared"])
    assert any(item["name"] == "artifact_summary.md" for item in scope["categories"]["artifacts"])
    assert ok(client.get("/api/health"))["max_upload_bytes"] == 1024


def test_p2_agent_pingpong_cap_continue_stop_and_human_isolation(client, monkeypatch):
    monkeypatch.setattr(config, "AGENT_PINGPONG_MAX_TURNS", 3)
    events = Mock()
    monkeypatch.setattr(broker, "publish_sse", events)

    # 3 reciprocal handoffs (A->B, B->A, A->B, B->A): turn counts 0, 1, 2, 3 (hits cap at 3!).
    ok(client.post(ROOM + "/messages/agent", json={"conv_id": "a", "handle": "Alice", "content": "@Bob ping 0"}))
    ok(client.post(ROOM + "/messages/agent", json={"conv_id": "b", "handle": "Bob", "content": "@Alice pong 1"}))
    ok(client.post(ROOM + "/messages/agent", json={"conv_id": "a", "handle": "Alice", "content": "@Bob ping 2"}))
    capped = ok(client.post(ROOM + "/messages/agent", json={"conv_id": "b", "handle": "Bob", "content": "@Alice pong 3"}))
    # Auto-wakeup is paused on the capped turn (no pending ack created for Alice on capped message).
    assert capped["acks"] == []
    limits = ok(client.get(ROOM + "/turn-limits"))
    assert len(limits) == 1 and limits[0]["paused"] is True and limits[0]["turn_count"] == 3
    assert any(c.args[0].get("type") == "turn_limit" and c.args[0].get("paused") for c in events.call_args_list)

    # A subsequent message while already paused must NOT clobber last_seq or wake sender itself on continue!
    after_pause = ok(client.post(ROOM + "/messages/agent", json={"conv_id": "a", "handle": "Alice", "content": "@Bob extra while paused"}))
    assert after_pause["acks"] == []
    assert ok(client.get(ROOM + "/turn-limits"))[0]["last_seq"] == capped["seq"]

    # Independent task #task-99 is completely unaffected by the paused default pair!
    independent = ok(client.post(ROOM + "/messages/agent", json={
        "conv_id": "b", "handle": "Bob", "content": "@Alice check #task-99 independently",
    }))
    assert len(independent["acks"]) == 1 and independent["acks"][0]["conv_id"] == "a"

    # Resolving with action="continue" unpauses, extends quota, and wakes Alice for the original capped seq!
    resumed = ok(client.post(ROOM + "/turn-limit/resolve", json={
        "chain_key": limits[0]["chain_key"], "action": "continue", "extra_turns": 2,
    }))
    assert resumed["paused"] is False and resumed["max_turns"] == 5 and resumed["seq"] == capped["seq"]
    pending_a = [m["seq"] for m in ok(client.get("/api/agents/a/pending"))]
    assert capped["seq"] in pending_a and after_pause["seq"] not in pending_a
    assert ok(client.get(ROOM + "/turn-limits")) == []

    # Human message resets pair ping-pong guards cleanly and is never blocked.
    ok(client.post("/api/auth/setup-password", json={"password": "p2-test-password"}))
    human_msgs = ok(client.post(ROOM + "/messages/human", json={
        "password": "p2-test-password", "content": "@Alice @Bob new direction",
    }))
    assert len(human_msgs[0]["acks"]) == 2


def test_p2_waiting_approval_details_and_clear_on_resume(client):
    updated = ok(client.post("/api/agents/status", json={
        "conv_id": "b",
        "status": "waiting_approval",
        "approval_client": "Codex",
        "approval_task": "Run pytest suite",
        "approval_hint": "Switch back to Codex window and click Allow",
        "approval_kind": "client_auth",
    }))
    assert updated["approval_client"] == "Codex"
    assert updated["approval_kind"] == "client_auth"
    members = {m["conv_id"]: m for m in ok(client.get(ROOM + "/members"))}
    assert members["b"]["approval_task"] == "Run pytest suite"

    # Transitioning back to idle automatically clears stale approval details!
    resumed = ok(client.post("/api/agents/status", json={"conv_id": "b", "status": "idle"}))
    assert resumed["approval_client"] is None and resumed["approval_task"] is None


def test_p2_mcp_schemas_and_helpful_error_messages():
    tools = {t["name"]: t for t in mcp_server.dispatch(Client("http://127.0.0.1:42917", "a"), "tools/list", {})["tools"]}
    assert tools["unread"]["inputSchema"]["properties"]["order"]["enum"] == ["latest", "oldest"]
    assert tools["task_add"]["inputSchema"]["properties"]["priority"]["enum"] == ["low", "medium", "high", "urgent"]
    assert tools["task_update"]["inputSchema"]["properties"]["status"]["enum"] == [
        "todo", "in_progress", "review", "done", "blocked",
    ]
    assert tools["status"]["inputSchema"]["properties"]["status"]["enum"] == [
        "idle", "busy", "waiting_approval", "offline",
    ]
    assert tools["send"]["inputSchema"]["properties"]["content"]["maxLength"] == 4000
    assert tools["task_claim"]["inputSchema"]["additionalProperties"] is False

    # Passing wrong fields (e.g., room/conv_id to a tool that doesn't accept them) reports accepted fields and -32602!
    c = Client("http://127.0.0.1:42917", "a")
    reply = mcp_server.respond(
        c,
        json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "rooms", "arguments": {"room": "general", "conv_id": "a"}},
        }).encode("utf-8"),
    )
    assert reply["error"]["code"] == -32602
    assert "Accepted fields:" in reply["error"]["message"]
    assert "include_archived" in reply["error"]["message"]
