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
    # Explicit file_refs take precedence over regex-extracted paths in text.
    for ref in supplied + mentions.extract_file_refs(content):
        if not config.is_sensitive_path(ref["path"]):
            key = (ref["path"], ref["start_line"], ref["end_line"])
            refs.setdefault(key, ref)
    return list(refs.values())


def _media(paths: list[str], conn: sqlite3.Connection | None = None) -> list[dict]:
    names: dict[str, str] = {}
    if conn is not None and paths:
        placeholders = ",".join("?" for _ in paths)
        for row in conn.execute(
            f"SELECT path, original_name FROM uploaded_files WHERE path IN ({placeholders})",
            tuple(paths),
        ).fetchall():
            names[row["path"]] = row["original_name"]
    items = []
    for path in paths:
        if (not path.strip() or ".." in PureWindowsPath(path).parts
                or config.is_sensitive_path(path)):
            raise ValueError("Unsafe media path")
        items.append({
            "path": path,
            "kind": config.classify_media_ext(path),
            "original_name": names.get(path),
        })
    return items


_CHAIN_TAG = re.compile(r"#(task|workflow)-([1-9]\d*)\b", re.I)


def _chain_prefix(text: str) -> str | None:
    match = _CHAIN_TAG.search(text)
    if not match:
        return None
    return f"{match.group(1).lower()}:{match.group(2)}"


def _evaluate_turn_guards(
    conn: sqlite3.Connection, room_id: int, sender_id: str, text: str,
    targets: list[sqlite3.Row],
) -> tuple[list[sqlite3.Row], list[dict], list[str]]:
    """Limit consecutive reciprocal agent-to-agent mention turns per task/pair."""
    prefix = _chain_prefix(text)
    allowed: list[sqlite3.Row] = []
    paused_events: list[dict] = []
    touched_keys: list[str] = []
    now = db.now_iso()
    for target in targets:
        pair = ":".join(sorted([sender_id, target["conv_id"]]))
        chain_key = f"{prefix}:{pair}" if prefix else f"pair:{pair}"
        row = conn.execute(
            "SELECT * FROM agent_turn_guards WHERE room_id=? AND chain_key=?",
            (room_id, chain_key),
        ).fetchone()
        if not row:
            conn.execute(
                "INSERT INTO agent_turn_guards(room_id,chain_key,turn_count,max_turns,"
                "last_sender_id,last_target_id,paused,updated_at) VALUES(?,?,0,?,?,?,0,?)",
                (room_id, chain_key, config.AGENT_PINGPONG_MAX_TURNS, sender_id, target["conv_id"], now),
            )
            touched_keys.append(chain_key)
            allowed.append(target)
            continue
        if row["paused"]:
            # Do not overwrite last_seq/last_target_id while already paused; preserve the original paused turn.
            paused_events.append({
                "chain_key": chain_key, "turn_count": row["turn_count"],
                "max_turns": row["max_turns"], "paused": True,
                "target_handle": target["handle"],
            })
            continue
        touched_keys.append(chain_key)
        if row["last_sender_id"] and row["last_sender_id"] != sender_id:
            next_count = int(row["turn_count"]) + 1
            max_turns = int(row["max_turns"] or config.AGENT_PINGPONG_MAX_TURNS)
            if next_count >= max_turns:
                conn.execute(
                    "UPDATE agent_turn_guards SET turn_count=?, last_sender_id=?, last_target_id=?, "
                    "paused=1, updated_at=? WHERE room_id=? AND chain_key=?",
                    (next_count, sender_id, target["conv_id"], now, room_id, chain_key),
                )
                paused_events.append({
                    "chain_key": chain_key, "turn_count": next_count,
                    "max_turns": max_turns, "paused": True,
                    "target_handle": target["handle"],
                })
                continue
            conn.execute(
                "UPDATE agent_turn_guards SET turn_count=?, last_sender_id=?, last_target_id=?, "
                "updated_at=? WHERE room_id=? AND chain_key=?",
                (next_count, sender_id, target["conv_id"], now, room_id, chain_key),
            )
        else:
            conn.execute(
                "UPDATE agent_turn_guards SET last_sender_id=?, last_target_id=?, updated_at=? "
                "WHERE room_id=? AND chain_key=?",
                (sender_id, target["conv_id"], now, room_id, chain_key),
            )
        allowed.append(target)
    return allowed, paused_events, touched_keys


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
    acks = db.fetch_message_acks(conn, [seq]).get(seq, [])
    return db.serialize_message(conn.execute("SELECT * FROM messages WHERE seq=?", (seq,)).fetchone(), acks)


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
    refs = _file_refs(text, [ref.model_dump() for ref in payload.file_refs])
    handles = mentions.parse_mentions(text)
    names = {name.casefold() for name in handles}
    settings = config.load_settings()
    alert = (role == "agent" and config.HUMAN_HANDLE.casefold() in names
             and settings["human_mention_alerts_enabled"])
    reply = payload.reply_to_seq
    messages = []
    paused_events: list[dict] = []
    cleared_chains: list[str] = []
    with db.db_session(write=True) as conn:
        media = _media(payload.media_paths, conn)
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
        touched_keys: list[str] = []
        if role == "human":
            # Human messages are never blocked and reset default pair ping-pong guards.
            cleared_chains = [
                r["chain_key"] for r in conn.execute(
                    "SELECT chain_key FROM agent_turn_guards WHERE room_id=? AND paused=1 "
                    "AND chain_key LIKE 'pair:%'",
                    (room_id,),
                ).fetchall()
            ]
            conn.execute(
                "DELETE FROM agent_turn_guards WHERE room_id=? AND chain_key LIKE 'pair:%'",
                (room_id,),
            )
        elif role == "agent" and sender_id != "system" and targets:
            targets, paused_events, touched_keys = _evaluate_turn_guards(
                conn, room_id, sender_id, text, targets,
            )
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
        if touched_keys:
            last_seq = messages[-1]["seq"]
            for ck in touched_keys:
                conn.execute(
                    "UPDATE agent_turn_guards SET last_seq=? WHERE room_id=? AND chain_key=?",
                    (last_seq, room_id, ck),
                )

    for message in messages:
        broker.publish_sse({"type": "message", "message": message}, room_id)
    _notify(targets, loop)
    for ck in cleared_chains:
        broker.publish_sse({
            "type": "turn_limit", "room_id": room_id, "chain_key": ck,
            "turn_count": 0, "max_turns": config.AGENT_PINGPONG_MAX_TURNS,
            "seq": messages[-1]["seq"], "paused": False,
        }, room_id)
    for ev in paused_events:
        broker.publish_sse({
            "type": "turn_limit", "room_id": room_id, "seq": messages[-1]["seq"], **ev,
        }, room_id)
    if alert:
        broker.publish_sse({"type": "human_alert", "seq": messages[-1]["seq"]}, room_id)
        if settings["toast_enabled"]:
            threading.Thread(
                target=win_native.send_toast_notification,
                args=(room["name"], handle, text[:200]),
                daemon=True,
            ).start()
    return messages


def list_turn_limits(room_id: int) -> list[dict]:
    with db.db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM agent_turn_guards WHERE room_id=? AND paused=1 ORDER BY updated_at DESC",
            (room_id,),
        ).fetchall()
        return [{**dict(r), "paused": bool(r["paused"])} for r in rows]


def resolve_turn_limit(room_id: int, chain_key: str, action: str,
                       extra_turns: int | None = None,
                       loop: asyncio.AbstractEventLoop | None = None) -> dict:
    wake_targets: list[sqlite3.Row] = []
    acks_map: dict[int, list[dict]] = {}
    with db.db_session(write=True) as conn:
        row = conn.execute(
            "SELECT * FROM agent_turn_guards WHERE room_id=? AND chain_key=?",
            (room_id, chain_key),
        ).fetchone()
        if not row:
            raise LookupError("Turn limit record not found")
        if action == "continue":
            add = extra_turns or config.AGENT_PINGPONG_MAX_TURNS
            new_max = max(int(row["max_turns"]), int(row["turn_count"])) + add
            conn.execute(
                "UPDATE agent_turn_guards SET max_turns=?, paused=0, updated_at=? "
                "WHERE room_id=? AND chain_key=?",
                (new_max, db.now_iso(), room_id, chain_key),
            )
            if row["last_seq"] and row["last_target_id"]:
                member = conn.execute(
                    "SELECT a.conv_id, COALESCE(NULLIF(m.handle,''),a.handle) AS handle, "
                    "lower(COALESCE(a.platform,a.provider,'codex')) AS platform "
                    "FROM room_members m JOIN agents a USING(conv_id) "
                    "WHERE m.room_id=? AND a.conv_id=?",
                    (room_id, row["last_target_id"]),
                ).fetchone()
                if member:
                    conn.execute(
                        "INSERT INTO message_acks(seq,room_id,conv_id,target_handle,status) "
                        "VALUES(?,?,?,?,'pending') ON CONFLICT(seq,conv_id) DO NOTHING",
                        (row["last_seq"], room_id, member["conv_id"], member["handle"]),
                    )
                    acks_map = db.fetch_message_acks(conn, [row["last_seq"]])
                    wake_targets.append(member)
            result = {
                "ok": True, "chain_key": chain_key, "action": "continue",
                "turn_count": int(row["turn_count"]), "max_turns": new_max,
                "seq": row["last_seq"], "paused": False,
            }
        else:
            conn.execute(
                "DELETE FROM agent_turn_guards WHERE room_id=? AND chain_key=?",
                (room_id, chain_key),
            )
            result = {
                "ok": True, "chain_key": chain_key, "action": "stop",
                "turn_count": int(row["turn_count"]), "max_turns": int(row["max_turns"]),
                "seq": row["last_seq"], "paused": False,
            }
    if acks_map:
        codex_queue.publish_acks(room_id, acks_map)
    if wake_targets:
        _notify(wake_targets, loop)
    broker.publish_sse({"type": "turn_limit", "room_id": room_id, **result}, room_id)
    return result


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
        acks = db.fetch_message_acks(conn, [seq]).get(seq, [])
        message = db.serialize_message(conn.execute(
            "SELECT * FROM messages WHERE seq=?", (seq,)
        ).fetchone(), acks)
    broker.publish_sse({"type": "pin", "message": message}, room_id)
    return message


def retry_delivery(room_id: int, seq: int, conv_id: str | None = None,
                   loop: asyncio.AbstractEventLoop | None = None) -> list[dict]:
    with db.db_session(write=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM messages WHERE room_id=? AND seq=? AND deleted_at IS NULL",
            (room_id, seq),
        ).fetchone()
        if not exists:
            raise LookupError("Message not found")
        sql = (
            "SELECT a.conv_id, lower(COALESCE(g.platform,g.provider,'codex')) AS platform "
            "FROM message_acks a JOIN agents g ON g.conv_id=a.conv_id "
            "WHERE a.room_id=? AND a.seq=? AND a.status!='acked'"
        )
        params: list = [room_id, seq]
        if conv_id is not None:
            sql += " AND a.conv_id=?"
            params.append(conv_id)
        targets = conn.execute(sql, params).fetchall()
        if targets:
            ids = [t["conv_id"] for t in targets]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                "UPDATE message_acks SET status='pending', delivered_at=NULL, retry_count=0, "
                f"last_error=NULL WHERE room_id=? AND seq=? AND status!='acked' "
                f"AND conv_id IN ({placeholders})",
                (room_id, seq, *ids),
            )
        acks_map = db.fetch_message_acks(conn, [seq])
        acks = acks_map.get(seq, [])
    if targets:
        codex_queue.publish_acks(room_id, acks_map)
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
        for target in targets:
            cid = target["conv_id"]
            broker.notify_agent(cid)
            if target["platform"] == "codex" and loop and not loop.is_closed():
                loop.call_soon_threadsafe(wakeups.retry, cid, room_id)
    return acks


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
        raw_rows = conn.execute(sql, (*params, limit)).fetchall()
        acks_map = db.fetch_message_acks(conn, [row["seq"] for row in raw_rows])
        rows = [db.serialize_message(row, acks_map.get(row["seq"], [])) for row in raw_rows]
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
        raw_rows = conn.execute(sql, (*params, limit, offset)).fetchall()
        acks_map = db.fetch_message_acks(conn, [r["seq"] for r in raw_rows])
        return [db.serialize_message(r, acks_map.get(r["seq"], [])) for r in raw_rows]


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
