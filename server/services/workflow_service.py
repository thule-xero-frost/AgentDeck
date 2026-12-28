"""Independent contributions followed by round-robin review of one shared result."""

from __future__ import annotations

import json

from fastapi import HTTPException

from .. import config, db
from ..events import broker
from . import message_service

INDEPENDENT = "independent_analysis"
CONSENSUS = "serial_consensus"
COMPLETED = "completed"


def _serialize(conn, row):
    workflow = db.serialize_workflow(row)
    workflow["submissions"] = [dict(item) for item in conn.execute(
        "SELECT * FROM workflow_submissions WHERE workflow_id=? ORDER BY submitted_at,conv_id",
        (workflow["id"],),
    )]
    workflow["current_turn"] = (
        workflow["participants"][workflow["current_turn_index"]]
        if workflow["phase"] == CONSENSUS else None
    )
    return workflow


def get(conn, room_id, wf_id):
    row = conn.execute("SELECT * FROM room_workflows WHERE room_id=? AND id=?",
                       (room_id, wf_id)).fetchone()
    if not row:
        raise HTTPException(404, "Workflow not found")
    return _serialize(conn, row)


def list_workflows(room_id):
    with db.db_session() as conn:
        return [_serialize(conn, row) for row in conn.execute(
            "SELECT * FROM room_workflows WHERE room_id=?", (room_id,)
        )]


def _publish(workflow):
    room_id = workflow["room_id"]
    broker.publish_sse({"type": "workflow_updated", "room_id": room_id,
                        "workflow": workflow}, room_id)
    return workflow


def create(room_id, body):
    with db.db_session(write=True) as conn:
        members = message_service._members(conn, room_id)
        ids = {m["conv_id"] for m in members}
        handles = {m["handle"].casefold(): m["conv_id"] for m in members}
        participants = [
            p if p in ids else handles.get(p.lstrip("@").casefold()) for p in body.participants
        ]
        if not participants or None in participants or len(set(participants)) != len(participants):
            raise HTTPException(400, "Participants must be distinct room members")
        if body.conv_id and body.conv_id not in ids:
            raise HTTPException(403, "Not a room member")
        now = db.now_iso()
        existing = conn.execute(
            "SELECT id, phase, status FROM room_workflows WHERE room_id = ?", (room_id,)
        ).fetchone()
        if existing:
            if existing["phase"] != COMPLETED and existing["status"] not in ("completed", "cancelled"):
                raise HTTPException(409, "Room already has an active workflow")
            conn.execute("DELETE FROM workflow_submissions WHERE workflow_id = ?", (existing["id"],))
            conn.execute(
                "UPDATE room_workflows SET phase=?, status='active', title=?, goal=?, participants=?, "
                "template=?, current_turn_index=0, clean_passes=0, target_passes=?, consensus=NULL, "
                "consensus_file=?, created_by=?, created_at=?, updated_at=?, version=version+1 "
                "WHERE id=?",
                (INDEPENDENT, body.title, body.goal, json.dumps(participants), body.template,
                 body.target_passes, body.consensus_file, body.conv_id or config.HUMAN_HANDLE,
                 now, now, existing["id"]),
            )
            workflow = get(conn, room_id, existing["id"])
        else:
            cursor = conn.execute(
                "INSERT INTO room_workflows(room_id,phase,title,goal,participants,template,"
                "target_passes,consensus_file,created_by,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (room_id, INDEPENDENT, body.title, body.goal, json.dumps(participants), body.template,
                 body.target_passes, body.consensus_file, body.conv_id or config.HUMAN_HANDLE, now, now),
            )
            workflow = get(conn, room_id, cursor.lastrowid)
    return _publish(workflow)


def _advance(workflow, changes):
    if workflow["phase"] == INDEPENDENT:
        changes.update(phase=CONSENSUS, current_turn_index=0)
    else:
        changes["current_turn_index"] = (
            (workflow["current_turn_index"] + 1) % len(workflow["participants"])
        )


def _submit(conn, workflow, body):
    phase = workflow["phase"]
    if body.phase and body.phase != phase:
        raise HTTPException(409, "Workflow phase changed")
    if body.conv_id not in workflow["participants"] or not conn.execute(
        "SELECT 1 FROM room_members WHERE room_id=? AND conv_id=?",
        (workflow["room_id"], body.conv_id),
    ).fetchone():
        raise HTTPException(403, "Not a participating room member")
    if body.message_seq and not conn.execute(
        "SELECT 1 FROM messages WHERE room_id=? AND seq=? AND deleted_at IS NULL",
        (workflow["room_id"], body.message_seq),
    ).fetchone():
        raise HTTPException(400, "Invalid submission message for room")

    changes = {}
    if phase == INDEPENDENT:
        if body.verdict:
            raise HTTPException(400, "Verdicts apply only to consensus turns")
        submitted = {s["conv_id"] for s in workflow["submissions"] if s["phase"] == phase}
        if submitted | {body.conv_id} == set(workflow["participants"]):
            _advance(workflow, changes)
    else:
        if body.conv_id != workflow["current_turn"]:
            raise HTTPException(409, "Out of turn")
        if not body.verdict:
            raise HTTPException(400, "Consensus verdict required")
        clean = 0 if body.verdict == "substantive_edit" else workflow["clean_passes"] + 1
        changes["clean_passes"] = clean
        if body.content:
            changes["consensus"] = body.content
        if clean >= workflow["target_passes"]:
            changes.update(phase=COMPLETED, status=COMPLETED)
        else:
            _advance(workflow, changes)

    # The schema retains the latest contribution per participant and phase.
    conn.execute(
        "INSERT INTO workflow_submissions(workflow_id,conv_id,phase,content,submitted_at,"
        "message_seq,artifact_path,verdict) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(workflow_id,conv_id,phase) DO UPDATE SET content=excluded.content,"
        "submitted_at=excluded.submitted_at,message_seq=excluded.message_seq,"
        "artifact_path=excluded.artifact_path,verdict=excluded.verdict",
        (workflow["id"], body.conv_id, phase, body.content, db.now_iso(),
         body.message_seq, body.artifact_path, body.verdict),
    )
    return changes


def _handoff(conn, workflow):
    room_id = workflow["room_id"]
    done = workflow["phase"] == COMPLETED
    targets = [m for m in message_service._members(conn, room_id)
               if m["conv_id"] == workflow["current_turn"]]
    if not targets and not done:
        return None
    handle = config.HUMAN_HANDLE if done else targets[0]["handle"]
    action = "consensus complete" if done else "your consensus turn"
    content = f"@{handle} {action} — {workflow['title'] or workflow['goal']}"
    message = message_service._insert(
        conn, room_id, "agent", "system", "System", content=content[:config.MAX_MESSAGE_CHARS],
        media=[], reply_to_seq=None, refs=[], handles=[handle], targets=targets, alert=done,
    )
    return message, targets


def update(room_id, wf_id, body, action, loop):
    notice = None
    with db.db_session(write=True) as conn:
        workflow = get(conn, room_id, wf_id)
        if workflow["version"] != body.version:
            raise HTTPException(409, "Stale workflow version")
        if workflow["phase"] == COMPLETED:
            raise HTTPException(409, "Workflow is complete")
        if action == "patch":
            changes = body.model_dump(exclude_unset=True, exclude={"version"})
            if changes.get("target_passes", workflow["target_passes"]) <= workflow["clean_passes"]:
                changes.update(phase=COMPLETED, status=COMPLETED)
        elif workflow["status"] != "active":
            raise HTTPException(409, "Workflow is inactive")
        elif action == "submit":
            changes = _submit(conn, workflow, body)
        else:
            changes = {}
            _advance(workflow, changes)

        changes["updated_at"] = db.now_iso()
        columns = ",".join(f"{key}=?" for key in changes)
        if not conn.execute(
            f"UPDATE room_workflows SET {columns},version=version+1 "
            "WHERE room_id=? AND id=? AND version=?",
            (*changes.values(), room_id, wf_id, body.version),
        ).rowcount:
            raise HTTPException(409, "Stale workflow version")
        workflow = get(conn, room_id, wf_id)
        if action != "patch" and body.notify:
            notice = _handoff(conn, workflow)

    if notice:
        message, targets = notice
        broker.publish_sse({"type": "message", "message": message}, room_id)
        message_service._notify(targets, loop)
        if not targets:
            broker.publish_sse({"type": "human_alert", "seq": message["seq"]}, room_id)
    return _publish(workflow)
