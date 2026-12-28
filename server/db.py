"""SQLite storage. Each session owns and closes its connection."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from typing import Iterator

from . import config

DB_LOCK = threading.RLock()


_ISO_FRAC = re.compile(r"\.(\d+)(?=(?:[+-]\d{2}:\d{2})?$)")


def parse_iso(value: str) -> datetime:
    value = value.strip()
    if value.endswith(("Z", "z")):
        value = value[:-1] + "+00:00"
    value = _ISO_FRAC.sub(lambda m: "." + (m.group(1) + "000000")[:6], value)
    return datetime.fromisoformat(value)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def connect_db() -> sqlite3.Connection:
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(config.DB_PATH, timeout=5, isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout = 5000")
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA journal_mode = WAL")
        return db
    except BaseException:
        db.close()
        raise


@contextmanager
def db_session(write: bool = False) -> Iterator[sqlite3.Connection]:
    with DB_LOCK if write else nullcontext():
        db = connect_db()
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    password_hash TEXT,
    password_salt TEXT,
    user_id TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS webauthn_credentials (
    credential_id TEXT PRIMARY KEY NOT NULL,
    public_key BLOB NOT NULL,
    sign_count INTEGER NOT NULL DEFAULT 0,
    transports TEXT NOT NULL DEFAULT '[]',
    label TEXT NOT NULL DEFAULT 'Windows Hello',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_used_at TEXT
);
CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    archived_at TEXT
);
CREATE TABLE IF NOT EXISTS agents (
    conv_id TEXT PRIMARY KEY NOT NULL,
    handle TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT,
    provider TEXT,
    model TEXT,
    cwd TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen_at TEXT
);
CREATE TABLE IF NOT EXISTS room_members (
    room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    conv_id TEXT NOT NULL REFERENCES agents(conv_id) ON UPDATE CASCADE ON DELETE CASCADE,
    joined_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_read_seq INTEGER NOT NULL DEFAULT 0 CHECK (last_read_seq >= 0),
    last_ack_seq INTEGER NOT NULL DEFAULT 0 CHECK (last_ack_seq >= 0),
    PRIMARY KEY (room_id, conv_id)
);
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    sender_role TEXT NOT NULL CHECK (sender_role IN ('human', 'agent')),
    sender_id TEXT NOT NULL,
    sender_handle TEXT NOT NULL,
    content TEXT NOT NULL CHECK (length(content) BETWEEN 1 AND 4000),
    mentions TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    edited_at TEXT,
    deleted_at TEXT
);
CREATE TABLE IF NOT EXISTS message_acks (
    seq INTEGER NOT NULL REFERENCES messages(seq) ON DELETE CASCADE,
    conv_id TEXT NOT NULL REFERENCES agents(conv_id) ON UPDATE CASCADE ON DELETE CASCADE,
    acked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (seq, conv_id)
);
CREATE TABLE IF NOT EXISTS room_tasks (
    id INTEGER PRIMARY KEY,
    room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'todo',
    assignee TEXT,
    creator_role TEXT NOT NULL CHECK (creator_role IN ('human', 'agent')),
    creator_id TEXT NOT NULL,
    source_seq INTEGER REFERENCES messages(seq) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS room_workflows (
    id INTEGER PRIMARY KEY,
    room_id INTEGER NOT NULL UNIQUE REFERENCES rooms(id) ON DELETE CASCADE,
    phase TEXT NOT NULL DEFAULT 'independent',
    goal TEXT NOT NULL DEFAULT '',
    participants TEXT NOT NULL DEFAULT '[]',
    consensus TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS workflow_submissions (
    workflow_id INTEGER NOT NULL REFERENCES room_workflows(id) ON DELETE CASCADE,
    conv_id TEXT NOT NULL REFERENCES agents(conv_id) ON UPDATE CASCADE ON DELETE CASCADE,
    phase TEXT NOT NULL,
    content TEXT NOT NULL,
    submitted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workflow_id, conv_id, phase)
);
CREATE TABLE IF NOT EXISTS alarms (
    id INTEGER PRIMARY KEY,
    room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    content TEXT NOT NULL,
    next_run_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS alarm_event_dedup (
    alarm_id INTEGER NOT NULL REFERENCES alarms(id) ON DELETE CASCADE,
    event_key TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (alarm_id, event_key)
);
CREATE TABLE IF NOT EXISTS alarm_runs (
    id INTEGER PRIMARY KEY,
    alarm_id INTEGER NOT NULL REFERENCES alarms(id) ON DELETE CASCADE,
    scheduled_at TEXT NOT NULL,
    fired_at TEXT,
    state TEXT NOT NULL DEFAULT 'pending',
    message_seq INTEGER REFERENCES messages(seq) ON DELETE SET NULL,
    error TEXT,
    UNIQUE (alarm_id, scheduled_at)
);
CREATE TABLE IF NOT EXISTS alarm_signals (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES alarm_runs(id) ON DELETE CASCADE,
    target_id TEXT NOT NULL,
    target_handle TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    acked_at TEXT,
    UNIQUE (run_id, target_id)
);
CREATE TABLE IF NOT EXISTS human_alerts (
    id INTEGER PRIMARY KEY,
    room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    message_seq INTEGER REFERENCES messages(seq) ON DELETE CASCADE,
    run_id INTEGER REFERENCES alarm_runs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    read_at TEXT
);
CREATE TABLE IF NOT EXISTS board_items (
    id INTEGER PRIMARY KEY,
    room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    content TEXT NOT NULL,
    author_role TEXT NOT NULL CHECK (author_role IN ('human', 'agent')),
    author_id TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

# Use the same column definitions for upgrades and new databases.
_ADDITIONS = {
    "webauthn_credentials": {"label": "TEXT NOT NULL DEFAULT 'Windows Hello'"},
    "rooms": {
        "board_max_chars": f"INTEGER NOT NULL DEFAULT {config.DEFAULT_BOARD_MAX_CHARS}",
        "collab_dir": "TEXT",
    },
    "agents": {
        "platform": "TEXT",
        "platform_session_ref": "TEXT",
        "host_id": "TEXT",
        "status": "TEXT NOT NULL DEFAULT 'offline'",
        "status_updated_at": "TEXT",
        "heartbeat_at": "TEXT",
        "context_used": "INTEGER",
        "context_limit": "INTEGER",
        "context_percent": "REAL",
        "context_updated_at": "TEXT",
    },
    "room_members": {
        "handle": "TEXT COLLATE NOCASE",
        "last_read_seq": "INTEGER NOT NULL DEFAULT 0",
        "last_ack_seq": "INTEGER NOT NULL DEFAULT 0",
    },
    "messages": {
        "kind": "TEXT NOT NULL DEFAULT 'text'",
        "file_refs": "TEXT NOT NULL DEFAULT '[]'",
        "media_items": "TEXT NOT NULL DEFAULT '[]'",
        "mentions_meta": "TEXT NOT NULL DEFAULT '[]'",
        "reply_to_seq": "INTEGER REFERENCES messages(seq) ON DELETE SET NULL",
        "pinned": "INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0,1))",
        "pinned_by": "TEXT",
        "pinned_at": "TEXT",
        "mentions": "TEXT NOT NULL DEFAULT '[]'",
        "edited_at": "TEXT",
        "deleted_at": "TEXT",
    },
    "message_acks": {
        "room_id": "INTEGER REFERENCES rooms(id) ON DELETE CASCADE",
        "target_handle": "TEXT COLLATE NOCASE",
        "status": "TEXT NOT NULL DEFAULT 'acked'",
        "delivered_at": "TEXT",
    },
    "board_items": {
        "item_key": "TEXT",
        "label": "TEXT",
        "value": "TEXT",
        "icon": "TEXT",
        "sort_order": "INTEGER NOT NULL DEFAULT 0",
        "updated_by": "TEXT",
    },
    "room_tasks": {
        "priority": "INTEGER NOT NULL DEFAULT 0",
        "file_path": "TEXT",
        "sort_order": "INTEGER NOT NULL DEFAULT 0",
        "due_at": "TEXT",
    },
    "room_workflows": {
        "version": "INTEGER NOT NULL DEFAULT 1",
        "title": "TEXT NOT NULL DEFAULT ''",
        "template": "TEXT",
        "status": "TEXT NOT NULL DEFAULT 'active'",
        "current_turn_index": "INTEGER NOT NULL DEFAULT 0",
        "clean_passes": "INTEGER NOT NULL DEFAULT 0",
        "target_passes": "INTEGER NOT NULL DEFAULT 1",
        "consensus_file": "TEXT",
        "created_by": "TEXT",
    },
    "workflow_submissions": {
        "status": "TEXT NOT NULL DEFAULT 'submitted'",
        "message_seq": "INTEGER REFERENCES messages(seq) ON DELETE SET NULL",
        "artifact_path": "TEXT",
        "verdict": "TEXT",
    },
    "alarms": {
        "name": "TEXT",
        "timeout_at": "TEXT",
        "creator_role": "TEXT NOT NULL DEFAULT 'agent' CHECK (creator_role IN ('human','agent'))",
        "creator_id": "TEXT NOT NULL DEFAULT ''",
        "target_kind": "TEXT NOT NULL DEFAULT 'room'",
        "target_id": "TEXT",
        "target_handle": "TEXT",
        "schedule_kind": "TEXT NOT NULL DEFAULT 'once'",
        "tz_name": "TEXT NOT NULL DEFAULT 'local'",
        "local_spec": "TEXT",
        "period": "INTEGER",
        "remaining": "INTEGER",
        "state": "TEXT NOT NULL DEFAULT 'active'",
        "next_run_at": "TEXT",
        "created_at": "TEXT",
        "updated_at": "TEXT",
    },
}

_INDEXES = """
CREATE INDEX IF NOT EXISTS messages_room_seq ON messages(room_id, seq);
CREATE INDEX IF NOT EXISTS room_tasks_status ON room_tasks(room_id, status);
CREATE INDEX IF NOT EXISTS alarms_due ON alarms(state, next_run_at);
CREATE INDEX IF NOT EXISTS signals_pending ON alarm_signals(target_id, acked_at);
CREATE INDEX IF NOT EXISTS alerts_pending ON human_alerts(read_at, id);
CREATE INDEX IF NOT EXISTS board_room ON board_items(room_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS board_key ON board_items(room_id, item_key);
CREATE INDEX IF NOT EXISTS acks_pending ON message_acks(conv_id, status, seq);
"""

_CJK = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af"
    r"\uf900-\ufaff\U00020000-\U000323af]"
)


def cjk_tokenize_for_fts(text: str) -> str:
    return " ".join(_CJK.sub(r" \g<0> ", text).split())


def delete_message_fts(db: sqlite3.Connection, seq: int) -> None:
    db.execute("DELETE FROM messages_fts WHERE rowid = ?", (seq,))


def sync_message_fts(db: sqlite3.Connection, seq: int) -> None:
    """Call within the message write transaction, including edits and soft deletes."""
    row = db.execute(
        "SELECT content FROM messages WHERE seq = ? AND deleted_at IS NULL", (seq,)
    ).fetchone()
    delete_message_fts(db, seq)
    if row:
        db.execute(
            "INSERT INTO messages_fts(rowid, content) VALUES (?, ?)",
            (seq, cjk_tokenize_for_fts(row["content"])),
        )


def rebuild_fts(db: sqlite3.Connection) -> None:
    db.execute("DELETE FROM messages_fts")
    rows = db.execute("SELECT seq, content FROM messages WHERE deleted_at IS NULL")
    db.executemany(
        "INSERT INTO messages_fts(rowid, content) VALUES (?, ?)",
        ((seq, cjk_tokenize_for_fts(content)) for seq, content in rows),
    )


def _execute_ddl(db: sqlite3.Connection, ddl: str) -> None:
    # executescript() implicitly commits, which would break atomic upgrades.
    for statement in ddl.split(";"):
        if statement.strip():
            db.execute(statement)


def init_db() -> None:
    with db_session(write=True) as db:
        _execute_ddl(db, _SCHEMA)
        for table, additions in _ADDITIONS.items():
            existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
            for name, definition in additions.items():
                if name not in existing:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        db.execute(
            "UPDATE alarms SET created_at = COALESCE(created_at, CURRENT_TIMESTAMP), "
            "updated_at = COALESCE(updated_at, created_at, CURRENT_TIMESTAMP) "
            "WHERE created_at IS NULL OR updated_at IS NULL"
        )
        _execute_ddl(db, _INDEXES)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'messages_fts'").fetchone():
            db.execute("CREATE VIRTUAL TABLE messages_fts USING fts5(content, tokenize='unicode61')")
            rebuild_fts(db)
        default_dir = str(config.ensure_room_workspace(config.DEFAULT_ROOM_SLUG))
        db.execute(
            "INSERT INTO rooms(slug, name, collab_dir) VALUES (?, ?, ?) ON CONFLICT(slug) DO NOTHING",
            (config.DEFAULT_ROOM_SLUG, config.DEFAULT_ROOM_SLUG, default_dir),
        )
        missing_dirs = db.execute(
            "SELECT id, slug FROM rooms WHERE collab_dir IS NULL OR collab_dir = ''"
        ).fetchall()
        for row in missing_dirs:
            ws = str(config.ensure_room_workspace(row["slug"]))
            db.execute("UPDATE rooms SET collab_dir = ? WHERE id = ?", (ws, row["id"]))


def serialize_message(row: sqlite3.Row) -> dict:
    message = dict(row)
    message["pinned"] = bool(message["pinned"])
    for field in ("mentions", "file_refs", "media_items", "mentions_meta"):
        if field in message:
            message[field] = json.loads(message[field])
    return message


def serialize_board(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["pinned"] = bool(item["pinned"])
    return item


def serialize_task(row: sqlite3.Row) -> dict:
    return dict(row)


def serialize_workflow(row: sqlite3.Row) -> dict:
    workflow = dict(row)
    workflow["participants"] = json.loads(workflow["participants"])
    return workflow
