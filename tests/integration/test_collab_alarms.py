"""Integration coverage for room collaboration and durable alarm delivery."""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from server import config, db
from server.app import create_app
from server.events import broker
from server.services import alarm_service as alarms
from server.services import codex_queue, win_native

ROOM = f"/api/rooms/{config.DEFAULT_ROOM_SLUG}"
TASKS = ROOM + "/tasks"
WORKFLOWS = ROOM + "/workflows"
ALARMS = ROOM + "/alarms"


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def application(core, monkeypatch):
    monkeypatch.setattr(win_native, "send_toast_notification", Mock(return_value=True))
    monkeypatch.setattr(codex_queue, "queue_alarm", AsyncMock(return_value=False))
    return create_app()


@pytest.fixture
def client(application):
    with TestClient(application) as session:
        for conv_id, handle, platform in [("a", "Alice", "claude"), ("b", "Bob", "codex")]:
            ok(session.post(ROOM + "/join", json={
                "conv_id": conv_id, "handle": handle, "platform": platform,
                "platform_session_ref": "thread-" + conv_id,
            }))
        yield session


def test_task_board(client, monkeypatch):
    message = ok(client.post(ROOM + "/messages/agent", json={
        "conv_id": "a", "handle": "Alice", "content": "Prepare a draft",
    }))
    ok(client.post("/api/rooms", json={"name": "Other", "slug": "other"}))
    other = "/api/rooms/other/tasks"
    events = Mock()
    monkeypatch.setattr(broker, "publish_sse", events)
    first = ok(client.post(TASKS, json={"title": "Draft", "priority": "high", "assignee": "Alice",
                                        "conv_id": "a", "file_path": "draft.md", "sort_order": 2,
                                        "source_seq": message["seq"],
                                        "due_at": "2027-01-01T00:00:00z"}))
    assert first["creator_role"] == "agent" and first["priority"] == "high"
    second = ok(client.post(TASKS, json={"title": "Review"}))
    assert second["creator_role"] == "human"
    assert ok(client.get(TASKS)) == [second, first]
    url = TASKS + f"/{first['id']}"
    assert first["source_seq"] == message["seq"]
    assert client.post(other, json={"title": "Bad", "source_seq": message["seq"]}).status_code == 400
    assert client.delete(other + f"/{first['id']}").status_code == 404
    update = ok(client.patch(url, json={"status": "review", "priority": "urgent", "due_at": None}))
    assert update["due_at"] is None and update["file_path"] == "draft.md"
    assert ok(client.get(TASKS + "?assignee=alice&status=review")) == [update]
    assert not ok(client.get(TASKS + "?assignee=Alice&status=todo"))
    for change in ({"title": None}, {"status": "bogus"}, {"priority": "normal"}):
        assert client.patch(url, json=change).status_code == 422
    assert client.patch(url, json={"source_seq": 999}).status_code == 400
    ok(client.delete(url))
    assert ok(client.get(TASKS)) == [second]
    assert client.delete(url).status_code == 404
    assert [call.args[0]["type"] for call in events.call_args_list] == [
        "task_created", "task_created", "task_updated", "task_deleted",
    ]


def workflow(client):
    result = ok(client.post(WORKFLOWS, json={
        "goal": "Check conclusions", "participants": ["a", "@Bob"], "target_passes": 2,
    }))
    assert result["phase"] == "independent_analysis" and result["participants"] == ["a", "b"]
    assert ok(client.get(WORKFLOWS)) == [result]
    return WORKFLOWS + f"/{result['id']}", result


def test_independent_consensus(client, monkeypatch):
    events = Mock()
    monkeypatch.setattr(broker, "publish_sse", events)
    url, current = workflow(client)

    def submit(actor, **changes):
        nonlocal current
        current = ok(client.post(url + "/submit", json={
            "version": current["version"], "conv_id": actor, "phase": current["phase"], **changes,
        }))
        return current

    assert submit("a", content="First")["phase"] == "independent_analysis"
    assert submit("b", artifact_path="analysis.md", notify=True)["phase"] == "serial_consensus"
    assert len(current["submissions"]) == 2 and current["current_turn"] == "a"
    assert ok(client.get("/api/agents/a/pending"))[0]["content"].startswith("@Alice")
    assert client.post(url + "/submit", json={
        "version": current["version"], "conv_id": "b", "verdict": "clean_pass",
    }).status_code == 409
    assert submit("a", verdict="clean_pass")["clean_passes"] == 1
    assert submit("b", verdict="substantive_edit", content="New draft")["clean_passes"] == 0
    assert submit("a", verdict="minor_edit")["clean_passes"] == 1
    assert submit("b", verdict="no_edit", notify=True)["phase"] == "completed"
    assert current["status"] == "completed" and current["consensus"] == "New draft"
    assert current["clean_passes"] == 2 and current["current_turn"] is None
    assert ok(client.get(url)) == current
    assert ok(client.get("/api/alerts"))[0]["content"].startswith("@" + config.HUMAN_HANDLE)
    assert sum(c.args[0]["type"] == "workflow_updated" for c in events.call_args_list) == 7


def test_workflow_compare_and_swap_and_manual_advance(client):
    url, initial = workflow(client)
    barrier = Barrier(2)

    def race(actor):
        barrier.wait(timeout=5)
        return client.post(url + "/submit", json={"conv_id": actor, "version": initial["version"]})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(race, ["a", "b"]))
    assert sorted(r.status_code for r in results) == [200, 409]
    current = ok(client.get(url))
    assert current["version"] == 2 and len(current["submissions"]) == 1
    assert client.patch(url, json={"version": 1, "title": "Stale"}).status_code == 409
    assert ok(client.patch(url, json={"version": 2, "consensus_file": "notes.md"}))["version"] == 3
    assert ok(client.post(url + "/advance", json={"version": 3}))["current_turn"] == "a"
    assert ok(client.post(url + "/advance", json={"version": 4}))["current_turn"] == "b"
    assert client.post(url + "/advance", json={"version": 4}).status_code == 409


def alarm(client, **kwargs):
    return ok(client.post(ALARMS, json={"content": "Check report", **kwargs}))


def runs(client, item):
    return ok(client.get(f"/api/alarms/{item['id']}/runs"))


def test_alarm_clocks_and_management(client, monkeypatch):
    day = (datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat()
    expected = db.parse_iso(day + "T02:30:00Z")
    for stamp in ("T02:30:00Z", "T02:30:00z", "T10:30:00+08:00"):
        assert db.parse_iso(alarm(client, at=day + stamp)["next_run_at"]) == expected
    once = alarm(client, at="09:15", tz_name="UTC")
    assert db.parse_iso(once["next_run_at"]).strftime("%H:%M") == "09:15"
    assert once["schedule_kind"] == "once"
    daily = alarm(client, daily_time="12:45")
    assert daily["tz_name"] == "local"
    assert db.parse_iso(daily["next_run_at"]).astimezone().strftime("%H:%M") == "12:45"
    monkeypatch.setattr(alarms, "ZoneInfo", Mock(side_effect=alarms.ZoneInfoNotFoundError))
    fallback = alarm(client, at="07:30", tz_name="Asia/Shanghai")
    assert db.parse_iso(fallback["next_run_at"]).astimezone().strftime("%H:%M") == "07:30"
    assert ok(client.get(ALARMS)) == ok(client.get("/api/alarms"))
    url = f"/api/alarms/{daily['id']}"
    changed = ok(client.patch(url, json={"state": "paused", "content": "Later"}))
    assert changed["content"] == "Later" and changed["state"] == "paused"
    ok(client.delete(url))
    assert client.get(url + "/runs").status_code == 404
    for invalid in ({"at": "25:61"}, {"at": "10:00", "after_seconds": 5},
                    {"every_seconds": 0}, {"after_seconds": 10, "target_kind": "agent"}):
        assert client.post(ALARMS, json={"content": "Oops", **invalid}).status_code in (400, 422)


def test_signals_dedup_and_delivery(client):
    item = alarm(client, conv_id="a", event="ready", target_kind="all", count=2)
    assert item["creator_role"] == "agent" and item["creator_id"] == "a"
    data = {"name": "ready", "event_id": "one"}
    waiter = broker.register_agent_waiter("a")
    try:
        assert ok(client.post(ROOM + "/signals", json=data))["triggered"] == 1
        assert waiter.is_set()
    finally:
        broker.unregister_agent_waiter("a", waiter)
    assert ok(client.post(ALARMS + "/trigger", json=data))["triggered"] == 0
    history = runs(client, item)
    assert len(history) == 1 and history[0]["state"] == "fired"
    message = ok(client.get("/api/agents/a/pending"))[0]
    assert message["sender_handle"] == "System" and message["seq"] == history[0]["message_seq"]
    assert ok(client.get("/api/alerts"))[0]["run_id"] == history[0]["id"]
    assert codex_queue.queue_alarm.await_args.args[:2] == ("thread-b", item["id"])
    win_native.send_toast_notification.assert_called_once()
    with db.db_session() as conn:
        assert conn.execute("SELECT count(*) FROM alarm_signals").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM alarm_event_dedup").fetchone()[0] == 1
    data["event_id"] = "two"
    assert ok(client.post(ALARMS + "/trigger", json=data))["triggered"] == 1
    assert len(runs(client, item)) == 2


def test_live_timers_and_timeout(client):
    once = alarm(client, after_seconds=0.1, target_kind="human")
    timeout = alarm(client, schedule_kind="event", name="unanswered", timeout_seconds=0.15)
    interval = alarm(client, every_seconds=1, count=2)
    deadline = time.monotonic() + 5
    while len(runs(client, interval)) < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(runs(client, interval)) == 2
    assert len(runs(client, once)) == len(runs(client, timeout)) == 1
    assert ok(client.get("/api/alerts"))[0]["kind"] == "alarm"
    assert ok(client.post(ROOM + "/signals", json={"event": "unanswered"}))["triggered"] == 0
    assert len(ok(client.get("/api/alarms?state=completed"))) == 3


def test_recovery_no_replay(application):
    past = (alarms._now() - timedelta(seconds=30)).isoformat()
    with db.db_session(write=True) as conn:
        for item in (1, 2):
            conn.execute("INSERT INTO alarms(id,room_id,content,next_run_at) VALUES(?,1,'old',?)",
                         (item, past))
        conn.execute("INSERT INTO alarm_runs(alarm_id,scheduled_at,state) VALUES(1,?,'sending')",
                     (past,))
    with TestClient(application) as session:
        for item in ok(session.get(ALARMS)):
            history = runs(session, item)
            assert len(history) == 1 and history[0]["state"] == "missed"
            assert item["state"] == "missed"
        assert not ok(session.get(ROOM + "/messages"))


def test_sleep_and_relative_monotonic_clock(core, monkeypatch):
    scheduler = alarms.AlarmScheduler()
    now = alarms._now()
    mono = time.monotonic()
    monkeypatch.setattr(alarms, "_now", lambda: now)
    monkeypatch.setattr(alarms, "time", Mock(monotonic=lambda: mono))
    with db.db_session(write=True) as conn:
        conn.execute(
            "INSERT INTO alarms(room_id,content,schedule_kind,period,remaining,next_run_at) "
            "VALUES(1,'wake','interval',10,5,?)", ((now + timedelta(seconds=10)).isoformat(),)
        )
    assert not scheduler._tick()[0]
    now += timedelta(seconds=35)
    mono += 35
    assert not scheduler._tick()[0]
    with db.db_session() as conn:
        assert conn.execute("SELECT state FROM alarm_runs").fetchone()[0] == "missed"
        assert not conn.execute("SELECT * FROM messages").fetchall()
        item = alarms.get(conn, 1)
        assert item["remaining"] == 2
        assert db.parse_iso(item["next_run_at"]) == now + timedelta(seconds=5)
    assert not scheduler._tick()[0]
    now -= timedelta(hours=1)
    mono += 5
    assert len(scheduler._tick()[0]) == 1
    with db.db_session() as conn:
        assert db.parse_iso(alarms.get(conn, 1)["next_run_at"]) == now + timedelta(seconds=10)
    now += timedelta(seconds=10)
    mono += 10
    assert len(scheduler._tick()[0]) == 1
    with db.db_session() as conn:
        assert alarms.get(conn, 1)["state"] == "completed"


def test_shutdown_cancels_pending_delivery(application, monkeypatch):
    started, cancelled = Event(), Event()

    async def delayed(*args):
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            cancelled.set()

    monkeypatch.setattr(codex_queue, "queue_alarm", delayed)
    with TestClient(application) as session:
        ok(session.post(ROOM + "/join", json={"conv_id": "b", "handle": "Bob", "platform": "codex"}))
        alarm(session, event="go", target_handle="Bob")
        alarm(session, after_seconds=3600)
        ok(session.post(ROOM + "/signals", json={"name": "go"}))
        assert started.wait(1)
        start = time.monotonic()
    assert time.monotonic() - start < 2
    assert cancelled.is_set() and not application.state.alarms._pending
