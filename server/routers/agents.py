"""Agent identities, room membership, read cursors and mention delivery."""

from __future__ import annotations

import asyncio
import socket
import sqlite3
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import AliasChoices, Field

from .. import config, db, schemas
from ..events import broker
from ..services import codex_queue, quota_service
from . import get_room
from .messages import _server_loop

router = APIRouter(prefix="/api", tags=["agents"])


class Identity(schemas.Payload):
    conv_id: schemas.Name


class Rename(Identity):
    handle: schemas.Handle = Field(validation_alias=AliasChoices("handle", "new_handle"))


class Rebind(schemas.Payload):
    old_conv_id: schemas.Name
    new_conv_id: schemas.Name
    platform_session_ref: schemas.Name | None = None


class Status(schemas.AgentStatus, Identity):
    pass


class Context(Identity):
    context_used: int | None = Field(None, ge=0, le=2**63 - 1)
    context_limit: schemas.Seq | None = None
    context_percent: float | None = Field(None, ge=0, le=100)


class Ack(schemas.Payload):
    seq: schemas.Seq
    conv_id: schemas.Name | None = None
    room: schemas.Name | None = None


def _check_handle(handle: str) -> None:
    if handle.casefold() in {config.HUMAN_HANDLE.casefold(), "human", "verified_human",
                             "all", "system", "everyone", "here"}:
        raise HTTPException(400, "Reserved handle")


def _agent(conn, conv_id: str) -> dict:
    row = conn.execute("SELECT * FROM agents WHERE conv_id=?", (conv_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Agent not found")
    return dict(row)


def _platform(agent: dict) -> str:
    return (agent["platform"] or agent["provider"] or "codex").casefold()


def _publish(conv_id: str, **changes) -> None:
    broker.publish_sse({"type": "agent_updated", "conv_id": conv_id, **changes})


@router.get("/rooms/{slug}/members")
def members(room: dict = Depends(get_room)):
    with db.db_session() as conn:
        result = [dict(row) for row in conn.execute(
            "SELECT COALESCE(NULLIF(m.handle,''),a.handle) AS handle,a.*,m.joined_at,"
            "m.last_read_seq,m.last_ack_seq FROM room_members m JOIN agents a USING(conv_id) "
            "WHERE m.room_id=? ORDER BY handle COLLATE NOCASE", (room["id"],)
        )]
    # Local usage collection can involve a CLI or transcript scan.
    local = {"", "local", "localhost", socket.gethostname().casefold()}
    for agent in result:
        agent["watch_online"] = broker.is_agent_watch_online(agent["conv_id"])
        if (agent["host_id"] or "").casefold() not in local:
            continue
        session = agent["platform_session_ref"] or agent["conv_id"]
        if _platform(agent) == "codex":
            usage = quota_service.get_codex_quota(session)
        elif _platform(agent) in ("agy", "antigravity", "antigravity-cli"):
            usage = quota_service.get_agy_quota(session, include_usage=False)
        else:
            continue
        for field in ("context_used", "context_limit", "context_percent"):
            if field in usage:
                agent[field] = usage[field]
    return result


def _rename(conn, conv_id: str, handle: str) -> None:
    _check_handle(handle)
    try:
        conn.execute("UPDATE agents SET handle=? WHERE conv_id=?", (handle, conv_id))
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "Handle already in use") from exc
    conn.execute("UPDATE room_members SET handle=? WHERE conv_id=?", (handle, conv_id))


@router.post("/rooms/{slug}/join")
def join(body: schemas.AgentRegister, room: dict = Depends(get_room)):
    if room["archived_at"]:
        raise HTTPException(400, "Room archived")
    _check_handle(body.handle)
    now = db.now_iso()
    with db.db_session(write=True) as conn:
        try:
            conn.execute(
                "INSERT INTO agents(conv_id,handle,created_at) VALUES(?,?,?) "
                "ON CONFLICT(conv_id) DO NOTHING", (body.conv_id, body.handle, now),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "Handle already in use") from exc
        _rename(conn, body.conv_id, body.handle)
        fields = body.model_dump(exclude_unset=True, exclude={"handle", "conv_id"})
        fields.update(last_seen_at=now, heartbeat_at=now)
        _update(conn, body.conv_id, fields)
        conn.execute(
            "INSERT INTO room_members(room_id,conv_id,handle,joined_at) VALUES(?,?,?,?) "
            "ON CONFLICT(room_id,conv_id) DO NOTHING", (room["id"], body.conv_id, body.handle, now)
        )
        agent = _agent(conn, body.conv_id)
    _publish(body.conv_id, room_id=room["id"], joined=True)
    return agent


@router.post("/rooms/{slug}/leave")
def leave(body: Identity, room: dict = Depends(get_room)):
    with db.db_session(write=True) as conn:
        args = (room["id"], body.conv_id)
        if not conn.execute("DELETE FROM room_members WHERE room_id=? AND conv_id=?", args).rowcount:
            raise HTTPException(404, "Not a member")
        conn.execute("DELETE FROM message_acks WHERE room_id=? AND conv_id=? AND status!='acked'",
                     args)
    _publish(body.conv_id, room_id=room["id"], joined=False)
    return {"ok": True}


@router.post("/agents/rename")
def rename(body: Rename):
    with db.db_session(write=True) as conn:
        _rename(conn, body.conv_id, body.handle)
        agent = _agent(conn, body.conv_id)
    _publish(body.conv_id, handle=body.handle)
    return agent


@router.post("/agents/rebind")
def rebind(body: Rebind, request: Request, loop=Depends(_server_loop)):
    with db.db_session(write=True) as conn:
        old = _agent(conn, body.old_conv_id)
        session = body.platform_session_ref
        if session is None and old["platform_session_ref"] != body.old_conv_id:
            session = old["platform_session_ref"]
        # Membership and acknowledgement foreign keys cascade in the same transaction.
        try:
            conn.execute(
                "UPDATE agents SET conv_id=?,platform_session_ref=?,last_seen_at=? WHERE conv_id=?",
                (body.new_conv_id, session, db.now_iso(), body.old_conv_id),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "Conversation already bound") from exc
        agent = _agent(conn, body.new_conv_id)
        needs_wakeup = _platform(agent) == "codex" and conn.execute(
            "SELECT 1 FROM message_acks WHERE conv_id=? AND status='pending' LIMIT 1",
            (body.new_conv_id,),
        ).fetchone()
    # A queued wakeup for the old ID can no longer find the cascaded rows.
    if needs_wakeup:
        loop.call_soon_threadsafe(request.app.state.codex.schedule, body.new_conv_id)
    broker.notify_agent(body.old_conv_id)
    _publish(body.new_conv_id, old_conv_id=body.old_conv_id)
    return agent


def _update(conn, conv_id: str, fields: dict) -> None:
    # Column names come only from the strict payload models and server timestamps.
    columns = ",".join(f"{key}=?" for key in fields)
    conn.execute(f"UPDATE agents SET {columns} WHERE conv_id=?", (*fields.values(), conv_id))


def _report(body: Status | Context) -> dict:
    fields = body.model_dump(exclude_unset=True, exclude={"conv_id"})
    if not fields or (fields.get("context_used") or 0) > 2**63 - 1:
        raise HTTPException(400, "Invalid context")
    now = db.now_iso()
    if "status" in fields:
        fields["status_updated_at"] = now
        if fields["status"] != "waiting_approval":
            for key in ("approval_client", "approval_task", "approval_hint", "approval_kind"):
                fields.setdefault(key, None)
    with db.db_session(write=True) as conn:
        agent = _agent(conn, body.conv_id)
        if any(key.startswith("context_") for key in fields):
            fields["context_updated_at"] = now
            used = fields.get("context_used", agent["context_used"])
            limit = fields.get("context_limit", agent["context_limit"])
            if "context_percent" not in fields:
                fields["context_percent"] = (
                    min(100, round(used * 100 / limit, 2)) if limit and used is not None else None
                )
        fields.update(last_seen_at=now, heartbeat_at=now)
        _update(conn, body.conv_id, fields)
        result = _agent(conn, body.conv_id)
    _publish(body.conv_id, **fields)
    return result


@router.post("/agents/status")
def status(body: Status):
    return _report(body)


@router.post("/agents/context")
def context(body: Context):
    return _report(body)


@router.get("/agents/{conv_id}/unread")
def unread(conv_id: str, room: str | None = None, limit: int = Query(15, ge=1, le=500),
           order: Literal["latest", "oldest"] = Query("latest")):
    with db.db_session() as conn:
        _agent(conn, conv_id)
        source = (
            " FROM messages m JOIN room_members b ON b.room_id=m.room_id "
            "JOIN rooms r ON r.id=m.room_id WHERE b.conv_id=? AND m.seq>b.last_read_seq "
            "AND m.deleted_at IS NULL AND r.archived_at IS NULL AND (? IS NULL OR r.slug=?)"
        )
        args = (conv_id, room, room)
        direction = "ASC" if order == "oldest" else "DESC"
        raw_rows = conn.execute(
            f"SELECT m.*,r.slug AS room_slug{source} ORDER BY m.seq {direction} LIMIT ?",
            (*args, limit),
        ).fetchall()
        acks_map = db.fetch_message_acks(conn, [row["seq"] for row in raw_rows])
        rows = [db.serialize_message(row, acks_map.get(row["seq"], [])) for row in raw_rows]
        omitted = None
        if len(rows) == limit:
            if order == "oldest":
                count, first, last = conn.execute(
                    "SELECT count(*),min(m.seq),max(m.seq)" + source + " AND m.seq>?",
                    (*args, rows[-1]["seq"]),
                ).fetchone()
            else:
                count, first, last = conn.execute(
                    "SELECT count(*),min(m.seq),max(m.seq)" + source + " AND m.seq<?",
                    (*args, rows[-1]["seq"]),
                ).fetchone()
            if count:
                omitted = {"count": count, "from_seq": first, "to_seq": last}
    messages = rows if order == "oldest" else rows[::-1]
    return {"messages": messages, "omitted": omitted}


@router.post("/agents/{conv_id}/ack")
def ack(conv_id: str, body: Ack, request: Request, loop=Depends(_server_loop)):
    if body.conv_id is not None and body.conv_id != conv_id:
        raise HTTPException(400, "Conversation mismatch")
    acks_map: dict[int, list[dict]] = {}
    has_remaining_pending = False
    with db.db_session(write=True) as conn:
        agent = _agent(conn, conv_id)
        row = conn.execute(
            "SELECT b.* FROM room_members b JOIN messages m ON b.room_id=m.room_id "
            "JOIN rooms r ON r.id=m.room_id WHERE b.conv_id=? AND m.seq=? "
            "AND m.deleted_at IS NULL AND (? IS NULL OR r.slug=?)",
            (conv_id, body.seq, body.room, body.room),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Message not found for this member")
        room_id = row["room_id"]
        conn.execute(
            "UPDATE room_members SET last_read_seq=max(last_read_seq,?),"
            "last_ack_seq=max(last_ack_seq,?) WHERE room_id=? AND conv_id=?",
            (body.seq, body.seq, room_id, conv_id),
        )
        updated_seqs = [
            r["seq"] for r in conn.execute(
                "SELECT a.seq FROM message_acks a JOIN messages m ON m.seq=a.seq "
                "WHERE a.conv_id=? AND a.seq<=? AND a.status!='acked' AND m.room_id=?",
                (conv_id, body.seq, room_id),
            ).fetchall()
        ]
        if updated_seqs:
            placeholders = ",".join("?" for _ in updated_seqs)
            conn.execute(
                "UPDATE message_acks SET status='acked',acked_at=?,last_error=NULL "
                f"WHERE conv_id=? AND status!='acked' AND seq IN ({placeholders})",
                (db.now_iso(), conv_id, *updated_seqs),
            )
            acks_map = db.fetch_message_acks(conn, updated_seqs)
        has_remaining_pending = bool(conn.execute(
            "SELECT 1 FROM message_acks WHERE conv_id=? AND status='pending' LIMIT 1",
            (conv_id,),
        ).fetchone())
    if acks_map:
        codex_queue.publish_acks(room_id, acks_map)
    if _platform(agent) == "codex" and has_remaining_pending:
        loop.call_soon_threadsafe(request.app.state.codex.schedule, conv_id)
    cursor = max(row["last_read_seq"], body.seq)
    _publish(conv_id, room_id=room_id, last_read_seq=cursor)
    return {"ok": True, "last_read_seq": cursor}


@router.get("/agents/{conv_id}/pending")
def pending(conv_id: str):
    with db.db_session() as conn:
        _agent(conn, conv_id)
        raw_rows = conn.execute(
            "SELECT m.*,r.slug AS room_slug,a.status,a.target_handle FROM message_acks a "
            "JOIN messages m USING(seq) JOIN rooms r ON r.id=m.room_id WHERE a.conv_id=? "
            "AND a.status='pending' AND m.deleted_at IS NULL AND r.archived_at IS NULL "
            "ORDER BY m.seq", (conv_id,)
        ).fetchall()
        acks_map = db.fetch_message_acks(conn, [row["seq"] for row in raw_rows])
        return [db.serialize_message(row, acks_map.get(row["seq"], [])) for row in raw_rows]


@router.post("/wake/delivered")
def delivered(body: schemas.AgentAck):
    room_id = None
    acks_map: dict[int, list[dict]] = {}
    with db.db_session(write=True) as conn:
        changed = conn.execute(
            "UPDATE message_acks SET status='delivered',delivered_at=?,last_error=NULL "
            "WHERE conv_id=? AND seq=? AND status='pending'",
            (db.now_iso(), body.conv_id, body.seq),
        ).rowcount
        if changed:
            row = conn.execute("SELECT room_id FROM messages WHERE seq=?", (body.seq,)).fetchone()
            if row:
                room_id = row["room_id"]
                acks_map = db.fetch_message_acks(conn, [body.seq])
    if room_id is not None and acks_map:
        codex_queue.publish_acks(room_id, acks_map)
    return {"ok": True, "delivered": changed}


@router.get("/agents/{conv_id}/watch")
async def watch(conv_id: str, timeout: float = Query(30, ge=0, le=120)):
    # Subscribe before reading durable state so a concurrent send cannot be missed.
    event = broker.register_agent_waiter(conv_id)
    try:
        if broker.current_agent_waiters(conv_id) == 1:
            _publish(conv_id, watch_online=True)
        messages = await asyncio.to_thread(pending, conv_id)
        if not messages and timeout:
            try:
                await asyncio.wait_for(event.wait(), timeout)
            except (asyncio.TimeoutError, TimeoutError):
                pass
            else:
                messages = await asyncio.to_thread(pending, conv_id)
        return {"pending": messages}
    finally:
        broker.unregister_agent_waiter(conv_id, event)
        if not broker.is_agent_watch_online(conv_id):
            _publish(conv_id, watch_online=False)
