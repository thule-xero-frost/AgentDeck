"""Room messages, transactional delivery records and post-commit notifications."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import threading
from pathlib import PureWindowsPath

from .. import config, db, mentions
from ..events import broker
from ..schemas import MessageInput
from . import codex_queue, win_native

wakeups = codex_queue.Wakeups()


def _reserved(handle: str) -> bool:
    return handle.casefold() in {
        config.HUMAN_HANDLE.casefold(), "human", "all", "system", "verified_human",
    }


def _members(conn: sqlite3.Connection, room_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT a.conv_id, COALESCE(NULLIF(m.handle,''),a.handle) AS handle, "
        "lower(COALESCE(a.platform,a.provider,'codex')) AS platform "
        "FROM room_members m JOIN agents a USING(conv_id) WHERE m.room_id=? ORDER BY a.conv_id",
        (room_id,),
    ).fetchall()


def _file_refs(content: str, supplied: list[dict]) -> list[dict]:
    refs = {}
    for ref in mentions.extract_file_refs(content) + supplied:
        if not config.is_sensitive_path(ref["path"]):
            refs[(ref["path"], ref["start_line"], ref["end_line"])] = ref
    return list(refs.values())


def _media(paths: list[str]) -> list[dict]:
    items = []
    for path in paths:
        if (not path.strip() or ".." in PureWindowsPath(path).parts
                or config.is_sensitive_path(path)):
            raise ValueError("Unsafe media path")
        items.append({"path": path, "kind": config.classify_media_ext(path)})
    return items


def _insert(conn: sqlite3.Connection, room_id: int, sender_role: str, sender_id: str,
            sender_handle: str, *, content: str, media: list[dict], reply_to_seq: int | None,
            refs: list[dict], handles: list[str], targets: list[sqlite3.Row], alert: bool) -> dict:
    meta = [{"conv_id": t["conv_id"], "handle": t["handle"]} for t in targets]
    now = db.now_iso()
    seq = conn.execute(
        "INSERT INTO messages(room_id,sender_role,sender_id,sender_handle,content,kind,"
        "media_items,file_refs,reply_to_seq,mentions,mentions_meta,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (room_id, sender_role, sender_id, sender_handle, content, "media" if media else "text",
         json.dumps(media, ensure_ascii=False), json.dumps(refs, ensure_ascii=False),
         reply_to_seq, json.dumps(handles), json.dumps(meta), now),
    ).lastrowid
    db.sync_message_fts(conn, seq)
    conn.executemany(
        "INSERT INTO message_acks(seq,room_id,conv_id,target_handle,status) "
        "VALUES(?,?,?,?,'pending')",
        ((seq, room_id, t["conv_id"], t["handle"]) for t in targets),
    )
    if alert:
        conn.execute(
            "INSERT INTO human_alerts(room_id,message_seq,kind,content,created_at) "
            "VALUES(?,?,'mention',?,?)", (room_id, seq, content, now),
        )
    return db.serialize_message(conn.execute("SELECT * FROM messages WHERE seq=?", (seq,)).fetchone())


def _notify(targets, loop: asyncio.AbstractEventLoop | None) -> None:
    if loop is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Offline callers leave durable pending rows for the server to deliver.
            pass
    for target in targets:
        conv_id = target["conv_id"]
        broker.notify_agent(conv_id)
        if target["platform"] == "codex" and loop and not loop.is_closed():
            loop.call_soon_threadsafe(wakeups.schedule, conv_id)


def _send(room_id: int, role: str, sender_id: str, handle: str, payload: MessageInput,
          split: bool, loop: asyncio.AbstractEventLoop | None) -> list[dict]:
    if role == "agent":
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", handle) or _reserved(handle):
            raise ValueError("Invalid or reserved agent handle")
        if not sender_id.strip():
            raise ValueError("Missing agent id")
    elif role != "human" or handle != config.HUMAN_HANDLE:
        raise ValueError("Invalid sender")

    text = payload.content if payload.content.strip() else ""
    media = _media(payload.media_paths)
    refs = _file_refs(text, [ref.model_dump() for ref in payload.file_refs])
    handles = mentions.parse_mentions(text)
    names = {name.casefold() for name in handles}
    settings = config.load_settings()
    alert = (role == "agent" and config.HUMAN_HANDLE.casefold() in names
             and settings["human_mention_alerts_enabled"])
    reply = payload.reply_to_seq
    messages = []
    with db.db_session(write=True) as conn:
        room = conn.execute("SELECT * FROM rooms WHERE id=?", (room_id,)).fetchone()
        if not room or room["archived_at"]:
            raise ValueError("Room unavailable")
        if reply is not None and not conn.execute(
            "SELECT 1 FROM messages WHERE seq=? AND room_id=? AND deleted_at IS NULL",
            (reply, room_id),
        ).fetchone():
            raise ValueError("Invalid reply_to_seq for this room")
        members = _members(conn, room_id)
        if role == "agent" and not any(
            m["conv_id"] == sender_id and m["handle"].casefold() == handle.casefold()
            for m in members
        ):
            raise ValueError("Agent identity does not match room membership")
        targets = [
            m for m in members if not _reserved(m["handle"])
            and (role != "agent" or m["conv_id"] != sender_id)
            and ("all" in names or m["handle"].casefold() in names)
        ]
        if split and media and text:
            messages.append(_insert(
                conn, room_id, role, sender_id, handle, content="[media]", media=media,
                reply_to_seq=reply, refs=[], handles=[], targets=[], alert=False,
            ))
            media = []
        messages.append(_insert(
            conn, room_id, role, sender_id, handle, content=text or "[media]", media=media,
            reply_to_seq=reply, refs=refs, handles=handles, targets=targets, alert=alert,
        ))

    for message in messages:
        broker.publish_sse({"type": "message", "message": message}, room_id)
    _notify(targets, loop)
    if alert:
        broker.publish_sse({"type": "human_alert", "seq": messages[-1]["seq"]}, room_id)
        if settings["toast_enabled"]:
            threading.Thread(
                target=win_native.send_toast_notification,
                args=(room["name"], handle, text[:200]),
                daemon=True,
            ).start()
    return messages


def create_message(room_id: int, *, sender_role: str, sender_id: str, sender_handle: str,
                   content: str = "", media_paths: list[str] | None = None,
                   file_refs: list[dict] | None = None, reply_to_seq: int | None = None,
                   kind: str | None = None, loop: asyncio.AbstractEventLoop | None = None) -> dict:
    payload = MessageInput(content=content, media_paths=media_paths or [], file_refs=file_refs or [],
                           reply_to_seq=reply_to_seq, kind=kind)
    if kind == "text" and payload.media_paths:
        raise ValueError("Text messages cannot contain media")
    return _send(room_id, sender_role, sender_id, sender_handle, payload, False, loop)[0]


def send_human_messages(room_id: int, content: str = "", *, media_paths: list[str] | None = None,
                        file_refs: list[dict] | None = None, reply_to_seq: int | None = None,
                        loop: asyncio.AbstractEventLoop | None = None) -> list[dict]:
    payload = MessageInput(content=content, media_paths=media_paths or [], file_refs=file_refs or [],
                           reply_to_seq=reply_to_seq)
    return _send(room_id, "human", config.HUMAN_HANDLE, config.HUMAN_HANDLE, payload, True, loop)


def pin_message(room_id: int, seq: int, pinned: bool = True, pinned_by: str | None = None) -> dict:
    with db.db_session(write=True) as conn:
        result = conn.execute(
            "UPDATE messages SET pinned=?,pinned_by=?,pinned_at=? "
            "WHERE room_id=? AND seq=? AND deleted_at IS NULL",
            (pinned, (pinned_by or config.HUMAN_HANDLE) if pinned else None,
             db.now_iso() if pinned else None, room_id, seq),
        )
        if not result.rowcount:
            raise LookupError("Message not found")
        message = db.serialize_message(conn.execute(
            "SELECT * FROM messages WHERE seq=?", (seq,)
        ).fetchone())
    broker.publish_sse({"type": "pin", "message": message}, room_id)
    return message


def list_messages(room_id: int, *, since: int | None = None, before: int | None = None,
                  limit: int = 100, pinned_only: bool = False) -> list[dict]:
    # Backfill from the newest end, but page forward when polling since a cursor.
    sql = "SELECT * FROM messages WHERE room_id=? AND deleted_at IS NULL"
    params = [room_id]
    if since is not None:
        sql += " AND seq>?"
        params.append(since)
    if before is not None:
        sql += " AND seq<?"
        params.append(before)
    if pinned_only:
        sql += " AND pinned=1"
    sql += " ORDER BY seq " + ("ASC" if since is not None else "DESC") + " LIMIT ?"
    with db.db_session() as conn:
        rows = [db.serialize_message(row) for row in conn.execute(sql, (*params, limit))]
    return rows if since is not None else rows[::-1]


def search_messages(query: str, room_id: int | None = None, *, limit: int = 100,
                    offset: int = 0) -> list[dict]:
    # Quote terms so punctuation and FTS operators in user input remain literal.
    terms = db.cjk_tokenize_for_fts(query.replace("\x00", " ")).split()
    match = " ".join(
        '"' + term.replace('"', '""') + '"' for term in terms if any(ch.isalnum() for ch in term)
    )
    if not match:
        return []
    sql = (
        "SELECT m.*, r.slug AS room_slug, r.name AS room_name FROM messages_fts "
        "JOIN messages m ON m.seq=messages_fts.rowid JOIN rooms r ON r.id=m.room_id "
        "WHERE messages_fts MATCH ? AND m.deleted_at IS NULL"
    )
    params = [match]
    if room_id is not None:
        sql += " AND m.room_id=?"
        params.append(room_id)
    sql += " ORDER BY m.seq DESC LIMIT ? OFFSET ?"
    with db.db_session() as conn:
        return [db.serialize_message(r) for r in conn.execute(sql, (*params, limit, offset))]


def active_days(room_id: int | None = None) -> list[dict]:
    """Group ISO timestamps by UTC day, including legacy SQLite UTC timestamps."""
    sql = (
        "SELECT date(created_at) AS date, count(*) AS count, min(seq) AS first_seq, "
        "max(seq) AS last_seq FROM messages WHERE deleted_at IS NULL"
    )
    params = []
    if room_id is not None:
        sql += " AND room_id=?"
        params.append(room_id)
    with db.db_session() as conn:
        return [dict(row) for row in conn.execute(sql + " GROUP BY date ORDER BY date", params)]
