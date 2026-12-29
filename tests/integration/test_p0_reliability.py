"""P0 reliability regression tests: queue batching, receipts, unread order, workflow history."""

from __future__ import annotations

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from server import config, db
from server.app import create_app
from server.events import broker
from server.services import codex_queue as queue, quota_service, win_native

ROOM = f"/api/rooms/{config.DEFAULT_ROOM_SLUG}"


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def app(core, monkeypatch):
    queue._recent.clear()
    monkeypatch.setattr(quota_service, "get_codex_quota", Mock(return_value={}))
    monkeypatch.setattr(quota_service, "get_agy_quota", Mock(return_value={}))
    monkeypatch.setattr(win_native, "send_toast_notification", Mock(return_value=True))
    return create_app()


@pytest.fixture
def client(app):
    with TestClient(app, base_url="http://localhost:42917", headers={"Origin": "http://localhost:42917"}) as session:
        yield session


def test_p0_queue_single_batch_recheck_during_send_and_new_message(client, monkeypatch):
    thread = str(uuid4())
    ok(client.post(ROOM + "/join", json={"conv_id": "a", "handle": "Alice", "platform": "claude"}))
    ok(client.post(ROOM + "/join", json={
        "conv_id": "b", "handle": "Bob", "platform": "codex", "platform_session_ref": thread,
    }))
    # Disable automatic loop scheduling during setup so we control exact delivery timing.
    monkeypatch.setattr(client.app.state.codex, "schedule", Mock())
    seqs = []
    for i in range(1, 21):
        content = f"@Bob mention #{i} secret-body-{i}" if i in (1, 18, 19, 20) else f"chatter #{i}"
        seqs.append(ok(client.post(ROOM + "/messages/agent", json={
            "conv_id": "a", "handle": "Alice", "content": content,
        }))["seq"])

    sent_prompts: list[str] = []
    new_seq_holder: list[int] = []

    async def fake_send(tid: str, message: str, timeout: float) -> bool:
        sent_prompts.append(message)
        if len(sent_prompts) == 1:
            # While the first batch notification is in flight, Bob acks #20 and #21 arrives!
            ok(client.post("/api/agents/b/ack", json={"seq": seqs[-1], "room": config.DEFAULT_ROOM_SLUG}))
            m21 = ok(client.post(ROOM + "/messages/agent", json={
                "conv_id": "a", "handle": "Alice", "content": "@Bob follow-up #21",
            }))
            new_seq_holder.append(m21["seq"])
        return True

    monkeypatch.setattr(queue, "_send", fake_send)

    async def run():
        wakeups = queue.Wakeups(delay=0)
        t1 = wakeups.schedule("b")
        t2 = wakeups.schedule("b")
        t3 = wakeups.schedule("b")
        t4 = wakeups.schedule("b")
        assert t1 is t2 is t3 is t4
        return await t1

    marked = asyncio.run(run())
    # First batch (#1-#20) sent ONCE (0 delivered because already acked), then ONE wakeup for #21!
    assert len(sent_prompts) == 2
    assert f"#{seqs[0]}-#{seqs[-1]}" in sent_prompts[0]
    assert "secret-body" not in sent_prompts[0]
    assert f"#{new_seq_holder[0]}" in sent_prompts[1]
    assert marked == 1
    with db.db_session() as conn:
        statuses = {
            r["seq"]: r["status"]
            for r in conn.execute("SELECT seq, status FROM message_acks WHERE conv_id='b'").fetchall()
        }
    assert statuses[seqs[0]] == statuses[seqs[17]] == statuses[seqs[18]] == statuses[seqs[19]] == "acked"
    assert statuses[new_seq_holder[0]] == "delivered"


def test_p0_queue_dual_rooms_retry_cap_and_manual_retry(client, monkeypatch):
    thread = str(uuid4())
    ok(client.post("/api/rooms", json={"name": "Second", "slug": "second"}))
    for room_url in (ROOM, "/api/rooms/second"):
        ok(client.post(room_url + "/join", json={"conv_id": "a", "handle": "Alice", "platform": "claude"}))
        ok(client.post(room_url + "/join", json={
            "conv_id": "b", "handle": "Bob", "platform": "codex", "platform_session_ref": thread,
        }))
    monkeypatch.setattr(client.app.state.codex, "schedule", Mock())
    m1 = ok(client.post(ROOM + "/messages/agent", json={"conv_id": "a", "handle": "Alice", "content": "@Bob in general"}))
    m2 = ok(client.post("/api/rooms/second/messages/agent", json={"conv_id": "a", "handle": "Alice", "content": "@Bob in second"}))

    # Fail 4 times: auto-retry must cap at MAX_AUTO_RETRIES (3).
    fail_send = AsyncMock(return_value=False)
    monkeypatch.setattr(queue, "_send", fail_send)
    for _ in range(4):
        asyncio.run(queue.deliver_pending("b"))
    # 2 rooms * 3 attempts = 6 calls; 4th call makes 0 calls!
    assert fail_send.await_count == 2 * queue.MAX_AUTO_RETRIES

    msgs = ok(client.get(ROOM + "/messages"))
    ack_row = next(m for m in msgs if m["seq"] == m1["seq"])["acks"][0]
    assert ack_row["status"] == "pending" and ack_row["retry_count"] == queue.MAX_AUTO_RETRIES

    # Manual retry resets retry_count and triggers real delivery on the server loop!
    import time
    ok_send = AsyncMock(return_value=True)
    monkeypatch.setattr(queue, "_send", ok_send)
    retried = ok(client.post(f"{ROOM}/messages/{m1['seq']}/retry-delivery", json={"conv_id": "b"}))
    assert retried[0]["retry_count"] == 0
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        cur = next(m for m in ok(client.get(ROOM + "/messages")) if m["seq"] == m1["seq"])["acks"][0]
        if cur["status"] == "delivered":
            break
        time.sleep(0.05)
    assert cur["status"] == "delivered" and ok_send.await_count >= 1
    # Acking room 2 does NOT ack room 1.
    ok(client.post("/api/agents/b/ack", json={"seq": m2["seq"], "room": "second"}))
    unread_general = ok(client.get(f"/api/agents/b/unread?room={config.DEFAULT_ROOM_SLUG}&order=oldest"))
    assert [m["seq"] for m in unread_general["messages"]] == [m1["seq"]]


def test_p0_unread_oldest_order_and_acks_sse(client, monkeypatch):
    ok(client.post(ROOM + "/join", json={"conv_id": "a", "handle": "Alice", "platform": "claude"}))
    ok(client.post(ROOM + "/join", json={"conv_id": "b", "handle": "Bob", "platform": "claude"}))
    events = Mock()
    monkeypatch.setattr(broker, "publish_sse", events)

    seqs = [
        ok(client.post(ROOM + "/messages/agent", json={
            "conv_id": "a", "handle": "Alice", "content": f"@Bob item {i}",
        }))["seq"]
        for i in range(1, 21)
    ]
    oldest = ok(client.get("/api/agents/b/unread?limit=15&order=oldest"))
    assert [m["seq"] for m in oldest["messages"]] == seqs[:15]
    assert oldest["omitted"] == {"count": 5, "from_seq": seqs[15], "to_seq": seqs[19]}

    latest = ok(client.get("/api/agents/b/unread?limit=15"))
    assert [m["seq"] for m in latest["messages"]] == seqs[-15:]
    assert latest["omitted"] == {"count": 5, "from_seq": seqs[0], "to_seq": seqs[4]}

    # Delivered and ack emit acks_updated SSE and update message list receipts.
    ok(client.post("/api/wake/delivered", json={"conv_id": "b", "seq": seqs[0]}))
    ok(client.post("/api/agents/b/ack", json={"seq": seqs[0], "room": config.DEFAULT_ROOM_SLUG}))
    sse_types = [call.args[0]["type"] for call in events.call_args_list]
    assert sse_types.count("acks_updated") >= 2
    listed = ok(client.get(ROOM + "/messages"))
    first = next(m for m in listed if m["seq"] == seqs[0])
    second = next(m for m in listed if m["seq"] == seqs[1])
    assert first["acks"][0]["status"] == "acked" and first["acks"][0]["acked_at"] is not None
    assert second["acks"][0]["status"] == "pending" and second["acks"][0]["acked_at"] is None


def test_p0_legacy_workflow_migration_preserves_submissions(core):
    # Build a legacy room_workflows table WITH table-level UNIQUE(room_id) and existing submissions.
    conn = sqlite3.connect(config.DB_PATH, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("INSERT INTO agents(conv_id, handle, platform) VALUES('a', 'Alice', 'claude')")
        conn.execute("INSERT INTO agents(conv_id, handle, platform) VALUES('b', 'Bob', 'codex')")
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DROP TABLE workflow_submission_revisions")
        conn.execute("DROP TABLE workflow_submissions")
        conn.execute("DROP TABLE room_workflows")
        conn.execute(
            "CREATE TABLE room_workflows ("
            "  id INTEGER PRIMARY KEY,"
            "  room_id INTEGER NOT NULL UNIQUE REFERENCES rooms(id) ON DELETE CASCADE,"
            "  phase TEXT NOT NULL DEFAULT 'independent_analysis',"
            "  goal TEXT NOT NULL DEFAULT '',"
            "  participants TEXT NOT NULL DEFAULT '[]',"
            "  consensus TEXT,"
            "  version INTEGER NOT NULL DEFAULT 1,"
            "  title TEXT NOT NULL DEFAULT '',"
            "  template TEXT,"
            "  status TEXT NOT NULL DEFAULT 'active',"
            "  current_turn_index INTEGER NOT NULL DEFAULT 0,"
            "  clean_passes INTEGER NOT NULL DEFAULT 0,"
            "  target_passes INTEGER NOT NULL DEFAULT 1,"
            "  consensus_file TEXT,"
            "  created_by TEXT,"
            "  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,"
            "  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP"
            ")"
        )
        conn.execute(
            "CREATE TABLE workflow_submissions ("
            "  workflow_id INTEGER NOT NULL REFERENCES room_workflows(id) ON DELETE CASCADE,"
            "  conv_id TEXT NOT NULL REFERENCES agents(conv_id) ON UPDATE CASCADE ON DELETE CASCADE,"
            "  phase TEXT NOT NULL,"
            "  content TEXT NOT NULL,"
            "  submitted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,"
            "  status TEXT NOT NULL DEFAULT 'submitted',"
            "  message_seq INTEGER REFERENCES messages(seq) ON DELETE SET NULL,"
            "  artifact_path TEXT,"
            "  verdict TEXT,"
            "  PRIMARY KEY (workflow_id, conv_id, phase)"
            ")"
        )
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            "INSERT INTO room_workflows(id, room_id, phase, goal, participants, version, title, status) "
            "VALUES(7, 1, 'completed', 'Legacy goal', '[\"a\",\"b\"]', 5, 'Legacy Run', 'completed')"
        )
        conn.execute(
            "INSERT INTO workflow_submissions(workflow_id, conv_id, phase, content) "
            "VALUES(7, 'a', 'independent_analysis', 'Alice legacy draft'),"
            "      (7, 'b', 'independent_analysis', 'Bob legacy draft')"
        )
    finally:
        conn.close()

    # Running init_db twice must migrate cleanly without losing workflow #7 or its submissions!
    db.init_db()
    db.init_db()
    with db.db_session() as check:
        wf = check.execute("SELECT * FROM room_workflows WHERE id=7").fetchone()
        assert wf is not None and wf["version"] == 5 and wf["title"] == "Legacy Run"
        subs = check.execute("SELECT * FROM workflow_submissions WHERE workflow_id=7").fetchall()
        assert len(subs) == 2
        revs = check.execute("SELECT * FROM workflow_submission_revisions WHERE workflow_id=7").fetchall()
        assert len(revs) == 2
        assert check.execute("PRAGMA foreign_key_check").fetchall() == []


def test_p0_workflow_multi_history_concurrent_start_and_late_submission(client):
    ok(client.post(ROOM + "/join", json={"conv_id": "a", "handle": "Alice", "platform": "claude"}))
    ok(client.post(ROOM + "/join", json={"conv_id": "b", "handle": "Bob", "platform": "codex"}))
    wf_url = ROOM + "/workflows"

    # Workflow A: complete it
    wf_a = ok(client.post(wf_url, json={"title": "Flow A", "goal": "Goal A", "participants": ["a"]}))
    wf_a = ok(client.post(f"{wf_url}/{wf_a['id']}/submit", json={
        "conv_id": "a", "version": wf_a["version"], "phase": "independent_analysis", "content": "A indep",
    }))
    wf_a = ok(client.post(f"{wf_url}/{wf_a['id']}/submit", json={
        "conv_id": "a", "version": wf_a["version"], "phase": "serial_consensus",
        "content": "A consensus", "verdict": "clean_pass",
    }))
    assert wf_a["phase"] == "completed" and len(wf_a["revisions"]) == 2

    # Workflow B: create and cancel it
    wf_b = ok(client.post(wf_url, json={"title": "Flow B", "goal": "Goal B", "participants": ["a", "b"]}))
    assert wf_b["id"] > wf_a["id"]
    wf_b = ok(client.patch(f"{wf_url}/{wf_b['id']}", json={"version": wf_b["version"], "status": "cancelled"}))
    assert wf_b["status"] == "cancelled"

    # Concurrent double-click to start C -> strictly one 200 and one 409!
    barrier = Barrier(2)

    def start_c(idx: int):
        barrier.wait(timeout=5)
        return client.post(wf_url, json={"title": f"Flow C-{idx}", "goal": "Goal C", "participants": ["a", "b"]})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start_c, [1, 2]))
    assert sorted(r.status_code for r in results) == [200, 409]
    wf_c = next(r.json() for r in results if r.status_code == 200)
    assert wf_c["id"] > wf_b["id"]

    # All 3 workflows remain intact and ordered active-first then id DESC.
    all_wfs = ok(client.get(wf_url))
    assert [w["id"] for w in all_wfs] == [wf_c["id"], wf_b["id"], wf_a["id"]]
    assert len(ok(client.get(f"{wf_url}/{wf_a['id']}"))["submissions"]) == 2
    assert len(ok(client.get(f"{wf_url}/{wf_a['id']}"))["revisions"]) == 2

    # Late submission to A or B fails with 409 and never mutates C.
    assert client.post(f"{wf_url}/{wf_a['id']}/submit", json={
        "conv_id": "a", "version": wf_a["version"], "content": "late",
    }).status_code == 409
    assert client.post(f"{wf_url}/{wf_b['id']}/submit", json={
        "conv_id": "a", "version": wf_b["version"], "content": "late",
    }).status_code == 409
    assert ok(client.get(f"{wf_url}/{wf_c['id']}"))["version"] == 1

    # Export preserves both legacy workflow key and full workflows history.
    exported = ok(client.get(ROOM + "/export?format=json"))
    assert exported["workflow"]["id"] == wf_c["id"]
    assert [w["id"] for w in exported["workflows"]] == [wf_c["id"], wf_b["id"], wf_a["id"]]

    # Rebind cascades into workflow_submission_revisions with valid FKs.
    ok(client.post("/api/agents/rebind", json={"old_conv_id": "a", "new_conv_id": "a-rebound"}))
    with db.db_session() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        revs = conn.execute("SELECT conv_id FROM workflow_submission_revisions WHERE workflow_id=?", (wf_a["id"],)).fetchall()
        assert {r["conv_id"] for r in revs} == {"a-rebound"}
