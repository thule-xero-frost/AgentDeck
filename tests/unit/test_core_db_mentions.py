from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from server.events import EventBroker
from server.mentions import extract_file_paths, extract_file_refs, parse_mentions


def insert_message(conn, content):
    return conn.execute(
        "INSERT INTO messages(room_id, sender_role, sender_id, sender_handle, content) "
        "VALUES (1, 'agent', 'conv1', 'Ada', ?)", (content,)
    ).lastrowid


def test_wal_writers(core, monkeypatch):
    _, db = core
    with db.db_session() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 5000

    statements = []
    connect = db.connect_db

    def traced_connect():
        connection = connect()
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(db, "connect_db", traced_connect)
    barrier = threading.Barrier(16, timeout=10)

    def write(number):
        barrier.wait()
        with db.db_session(write=True) as conn:
            assert conn.in_transaction
            return insert_message(conn, str(number))

    with ThreadPoolExecutor(max_workers=16) as pool:
        seqs = list(pool.map(write, range(16)))
    assert sorted(seqs) == list(range(1, 17))
    assert statements.count("BEGIN IMMEDIATE") == 16
    with pytest.raises(RuntimeError):
        with db.db_session(write=True) as conn:
            insert_message(conn, "rolled back")
            raise RuntimeError("abort")
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
    with db.db_session() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 16
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_fts_search_sync_and_rebuild(core):
    _, db = core
    with db.db_session(write=True) as conn:
        def search(query):
            return [r[0] for r in conn.execute(
                "SELECT rowid FROM messages_fts WHERE messages_fts MATCH ? ORDER BY rowid",
                (db.cjk_tokenize_for_fts(query),),
            )]

        first = insert_message(conn, "请检查数据库SQLite WAL")
        second = insert_message(conn, "数据库备份")
        for seq in (first, second):
            db.sync_message_fts(conn, seq)
        assert search("数据库") == [first, second]
        assert search("SQLite") == search("wal 检查") == [first]
        db.delete_message_fts(conn, first)
        assert not search("WAL")
        db.rebuild_fts(conn)
        assert search("SQLite") == [first]
        conn.execute("UPDATE messages SET content='修复问题' WHERE seq=?", (first,))
        db.sync_message_fts(conn, first)
        assert not search("SQLite")
        assert search("修复") == [first]
        conn.execute("UPDATE messages SET deleted_at=? WHERE seq=?", (db.now_iso(), second))
        db.sync_message_fts(conn, second)
        db.rebuild_fts(conn)
        assert not search("备份")
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('integrity-check')")
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_schema_rebind_serializers_and_cas(core):
    config, db = core
    db.init_db()
    with db.db_session(write=True) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {
            "auth_config", "webauthn_credentials", "rooms", "agents", "room_members",
            "messages", "messages_fts", "message_acks", "room_tasks", "room_workflows",
            "workflow_submissions", "alarms", "alarm_runs", "alarm_signals", "human_alerts",
            "board_items",
        } <= tables

        def columns(table):
            return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}

        def first(table):
            return conn.execute(f"SELECT * FROM {table}").fetchone()

        assert {"reply_to_seq", "pinned", "pinned_at", "pinned_by"} <= columns("messages")
        assert {"context_used", "context_limit", "context_updated_at"} <= columns("agents")
        assert {"creator_role", "creator_id", "target_kind", "target_id", "target_handle",
                "schedule_kind", "tz_name", "local_spec", "period", "remaining", "state",
                "created_at", "updated_at"} <= columns("alarms")
        assert "version" in columns("room_workflows")
        assert not any("token" in name for t in tables for name in columns(t))
        assert first("rooms")["slug"] == config.DEFAULT_ROOM_SLUG
        conn.execute("INSERT INTO webauthn_credentials(credential_id, public_key) VALUES ('a', X'01')")
        assert first("webauthn_credentials")["label"] == "Windows Hello"
        conn.execute("INSERT INTO agents(conv_id, handle) VALUES ('conv1', 'Ada')")
        conn.execute("INSERT INTO room_members(room_id, conv_id) VALUES (1, 'conv1')")
        seq = insert_message(conn, "ready")
        conn.execute("INSERT INTO message_acks(seq, conv_id) VALUES (?, 'conv1')", (seq,))
        conn.execute("UPDATE agents SET conv_id='conv2' WHERE conv_id='conv1'")
        assert first("room_members")["conv_id"] == first("message_acks")["conv_id"] == "conv2"
        msg = db.serialize_message(first("messages"))
        assert msg["pinned"] is False and msg["mentions"] == []
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE messages SET sender_role='system'")
        with pytest.raises(sqlite3.IntegrityError):
            insert_message(conn, "x" * (config.MAX_MESSAGE_CHARS + 1))
        conn.execute("INSERT INTO room_workflows(room_id) VALUES (1)")
        workflow = db.serialize_workflow(first("room_workflows"))
        assert workflow["participants"] == []
        update = "UPDATE room_workflows SET phase='consensus', version=version+1 WHERE version=?"
        assert conn.execute(update, (workflow["version"],)).rowcount == 1
        assert conn.execute(update, (workflow["version"],)).rowcount == 0
        conn.execute("INSERT INTO room_tasks(room_id,title,creator_role,creator_id) "
                     "VALUES (1,'Check','agent','conv2')")
        assert db.serialize_task(first("room_tasks"))["status"] == "todo"
        conn.execute("INSERT INTO board_items(room_id,content,author_role,author_id) "
                     "VALUES (1,'Ready','agent','conv2')")
        assert db.serialize_board(first("board_items"))["pinned"] is False
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_alarm_schedule_runs_and_delivery(core):
    _, db = core
    with db.db_session(write=True) as conn:
        alarm_id = conn.execute(
            "INSERT INTO alarms(room_id, content, creator_role, creator_id, target_kind, "
            "target_id, target_handle, schedule_kind, tz_name, local_spec, period, remaining, "
            "next_run_at) VALUES (1, 'Review', 'human', 'Human', 'agent', 'conv1', "
            "'Ada', 'interval', 'Asia/Shanghai', '09:00', 86400, 3, '2026-01-01T01:00:00Z')"
        ).lastrowid
        alarm = conn.execute("SELECT * FROM alarms WHERE id=?", (alarm_id,)).fetchone()
        assert alarm["tz_name"] == "Asia/Shanghai"
        assert alarm["created_at"] and alarm["updated_at"]
        assert db.parse_iso(alarm["next_run_at"]) == db.parse_iso("2026-01-01T09:00:00+08:00")
        run = "INSERT INTO alarm_runs(alarm_id, scheduled_at) VALUES (?, ?)"
        params = (alarm_id, alarm["next_run_at"])
        run_id = conn.execute(run, params).lastrowid
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(run, params)
        signal = "INSERT INTO alarm_signals(run_id, target_id) VALUES (?, ?)"
        conn.execute(signal, (run_id, alarm["target_id"]))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(signal, (run_id, alarm["target_id"]))
        conn.execute("DELETE FROM alarms WHERE id=?", (alarm_id,))
        assert not conn.execute("SELECT * FROM alarm_signals").fetchall()


def test_upgrade_preserves_rows_and_reindexes(core):
    _, db = core
    with db.db_session(write=True) as conn:
        insert_message(conn, "升级")
        conn.execute("DROP TABLE messages_fts")
        conn.execute("ALTER TABLE messages DROP COLUMN pinned_by")
        conn.execute("ALTER TABLE room_workflows DROP COLUMN version")
        conn.execute("ALTER TABLE alarms DROP COLUMN tz_name")
    db.init_db()
    db.init_db()
    with db.db_session() as conn:
        assert conn.execute("SELECT pinned_by FROM messages").fetchone()[0] is None
        assert conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0] == 1
        conn.execute("SELECT version FROM room_workflows")
        conn.execute("SELECT tz_name FROM alarms")
    for suffix in ("Z", "z"):
        assert db.parse_iso("2026-01-01T01:00:00" + suffix).utcoffset() == timedelta()
    assert db.parse_iso("2026-01-01T09:00:00+08:00").utcoffset() == timedelta(hours=8)


def test_broker_worker_delivery_and_shutdown():
    async def scenario():
        broker = EventBroker()
        broker.bind_loop(asyncio.get_running_loop())
        queue = broker.subscribe_sse(1)
        other = broker.subscribe_sse(2)
        event = broker.register_agent_waiter("agent")
        sleeping = broker.register_agent_waiter("other")
        assert broker.current_agent_waiters("agent") == 1
        assert broker.subscriber_counts() == {"sse": 2, "agents": 2}
        assert broker.is_agent_watch_online("agent")
        reading = asyncio.create_task(queue.get())
        waiting = asyncio.create_task(event.wait())
        await asyncio.sleep(0)
        await asyncio.to_thread(broker.publish_sse, {"seq": 1}, 1)
        await asyncio.to_thread(broker.notify_agent, "agent")
        assert await reading == {"seq": 1}
        assert await waiting and not sleeping.is_set() and other.empty()
        broker.unregister_agent_waiter("agent", event)
        assert not broker.is_agent_watch_online("agent")
        broker.unsubscribe_sse(other)
        await asyncio.to_thread(broker.begin_shutdown)
        assert await queue.get() is None and other.empty()
        assert await sleeping.wait()
        assert broker.subscriber_counts() == {"sse": 0, "agents": 0}
        assert await broker.register_agent_waiter("late").wait()
        assert await broker.subscribe_sse().get() is None
        broker.reset_shutdown()
        assert not broker.register_agent_waiter("new").is_set()
        broker.begin_shutdown()

    asyncio.run(asyncio.wait_for(scenario(), timeout=5), debug=True)


def test_strict_mentions():
    text = (
        "@Ada @all, @Human! @ada @Bob-2 @bot_1\n"
        "`@inline` ``x ` @nested``\n"
        "```python\n@code\n```\n"
        "~~~\n@hidden\n~~~\n"
        "name@host.com @@admin @123 @foo.com @some/path +@x\n"
        "@End.\n```\n@unclosed"
    )
    assert parse_mentions(text) == ["Ada", "all", "Human", "Bob-2", "bot_1", "End"]
    assert parse_mentions("```@hidden``` @visible") == ["visible"]


def test_windows_and_posix_file_refs():
    text = (
        r'D:\源码\app.py#L10-L20, C:/work/a.py. file:///D:/My%20Code/src.py#L7 '
        r'~/docs/todo.md； /mnt/d/work/test.py! (/var/log/test.log) '
        r'"D:\My Files\job.py"#L5 `C:/src/code.py` D:\源码\app.py'
    )
    refs = extract_file_refs(text)
    assert refs[0] == {"path": r"D:\源码\app.py", "start_line": 10, "end_line": 20}
    assert refs[2]["start_line"] == refs[2]["end_line"] == 7
    assert refs[6]["start_line"] == 5
    assert extract_file_paths(text) == [
        r"D:\源码\app.py", "C:/work/a.py", "D:/My Code/src.py", "~/docs/todo.md",
        "/mnt/d/work/test.py", "/var/log/test.log", r"D:\My Files\job.py", "C:/src/code.py",
    ]


@pytest.mark.parametrize("path", [
    r"\\server\share\secret.txt", "//server/share/file.py", r"\\?\D:\file",
    r"\\.\pipe\test", "C:/tmp/file.txt:stream", r"D:\work\aux.txt",
    r"C:\data\COM1.log", "file://server/share/a", "file:///C:/doc%3Astream",
    "file:////host/share", "/tmp/foo:ads", "https://host/path/file.py",
])
def test_invalid_refs(path):
    assert extract_file_paths(path) == []


def test_sensitive_paths_and_room_workspace(core, tmp_path):
    config, _ = core
    for name in [
        r"C:\Users\user\AppData\Roaming\Microsoft\Credentials\item",
        r"C:\Users\user\appdata\LOCAL\microsoft\credentials\item",
        r"C:\WiNdOwS\System32\drivers", "/mnt/c/WINDOWS/system32",
        "~/.SSH/key", "~/.codex/notes", "~/.GEMINI/config", "~/.claude/config",
        "D:/src/.ENV", "D:/src/.Env.local", "D:/src/file.", "D:/src/dir /a",
        r"D:\file:stream", r"\\?\C:\foo", r"\\server\share\foo", r"D:\NUL.txt",
        config.DATA_DIR, str(config.DATA_DIR / "sample").upper(),
    ]:
        assert config.is_sensitive_path(name), name
    assert not config.is_sensitive_path(tmp_path / "database" / "file.txt")
    assert not config.is_sensitive_path(r"D:\projects\windows-tools\readme.md")
    assert config.ensure_room_workspace("demo-1").is_dir()
    for slug in ("..", "NUL", "a/b", "D:/x", "room."):
        with pytest.raises(ValueError):
            config.ensure_room_workspace(slug)
    assert config.classify_media_ext("demo.PNG") == "image"


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions require Windows")
def test_sensitive_ntfs_junction(core, tmp_path):
    config, _ = core
    junction = tmp_path / "public"
    subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(config.DATA_DIR)],
        check=True, capture_output=True, encoding="utf-8", errors="replace",
    )
    try:
        assert config.is_sensitive_path(junction / "report.txt")
    finally:
        junction.rmdir()


def test_atomic_settings_and_retry(core, monkeypatch):
    config, _ = core
    assert config.load_settings() == config.DEFAULT_SETTINGS
    assert config.DEFAULT_SETTINGS["auth_mode"] == "strict"
    replace = os.replace
    attempts = []

    def replace_after_retry(source, destination):
        attempts.append(source)
        if len(attempts) < 3:
            raise PermissionError("busy")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", replace_after_retry)
    config.save_settings({"preferred_ide": "编辑器", "unlock_token": "must-be-ignored"})
    assert len(attempts) == 3
    saved = config.SETTINGS_PATH.read_text(encoding="utf-8")
    assert "编辑器" in saved and "must-be-ignored" not in saved
    assert json.loads(saved) == config.load_settings()
    config.save_settings({"theme": "light"})
    assert config.load_settings()["preferred_ide"] == "编辑器"
