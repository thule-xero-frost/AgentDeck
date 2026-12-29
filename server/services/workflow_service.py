"""Independent contributions followed by round-robin review of one shared result."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi import HTTPException

from .. import config, db
from ..events import broker
from . import message_service

INDEPENDENT = "independent_analysis"
CONSENSUS = "serial_consensus"
COMPLETED = "completed"


def _is_blind_active(workflow: dict) -> bool:
    return (
        bool(workflow.get("blind_independent", True))
        and workflow["phase"] == INDEPENDENT
        and workflow["status"] in ("active", "paused")
    )


def _mask_entry(item: dict, *, blind: bool) -> dict:
    if not blind or item.get("phase") != INDEPENDENT:
        return {**item, "hidden": False}
    return {
        **item,
        "content": "",
        "artifact_path": None,
        "message_seq": None,
        "hidden": True,
    }


def _serialize(conn, row):
    workflow = db.serialize_workflow(row)
    blind = _is_blind_active(workflow)
    workflow["submissions_hidden"] = blind
    workflow["submissions"] = [
        _mask_entry(dict(item), blind=blind)
        for item in conn.execute(
            "SELECT * FROM workflow_submissions WHERE workflow_id=? ORDER BY submitted_at,conv_id",
            (workflow["id"],),
        )
    ]
    workflow["revisions"] = [
        _mask_entry(dict(item), blind=blind)
        for item in conn.execute(
            "SELECT * FROM workflow_submission_revisions WHERE workflow_id=? ORDER BY id",
            (workflow["id"],),
        )
    ]
    workflow["current_turn"] = (
        workflow["participants"][workflow["current_turn_index"]]
        if workflow["phase"] == CONSENSUS and workflow["status"] != "cancelled" else None
    )
    return workflow


def _has_accessible_file(conn, room_id: int, file_path: str | None) -> bool:
    raw = (file_path or "").strip()
    if not raw or config.is_sensitive_path(raw):
        return False
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        try:
            resolved = candidate.resolve(strict=True)
            return resolved.is_file() and not config.is_sensitive_path(resolved)
        except (OSError, ValueError, RuntimeError):
            return False
    room = conn.execute("SELECT slug, collab_dir FROM rooms WHERE id=?", (room_id,)).fetchone()
    if not room:
        return False
    roots = [config.ROOMS_DIR / room["slug"]]
    if room["collab_dir"]:
        roots.insert(0, Path(room["collab_dir"]))
    for root in roots:
        try:
            base = root.resolve()
            resolved = (base / candidate).resolve(strict=True)
            if resolved.is_relative_to(base) and resolved.is_file() and not config.is_sensitive_path(resolved):
                return True
        except (OSError, ValueError, RuntimeError):
            continue
    return False


def _has_deliverable(conn, room_id: int, consensus: str | None, consensus_file: str | None,
                     consensus_message_seq: int | None) -> bool:
    if (consensus or "").strip():
        return True
    if consensus_message_seq is not None and conn.execute(
        "SELECT 1 FROM messages WHERE room_id=? AND seq=? AND deleted_at IS NULL",
        (room_id, consensus_message_seq),
    ).fetchone():
        return True
    if _has_accessible_file(conn, room_id, consensus_file):
        return True
    return False


def get(conn, room_id, wf_id):
    row = conn.execute("SELECT * FROM room_workflows WHERE room_id=? AND id=?",
                       (room_id, wf_id)).fetchone()
    if not row:
        raise HTTPException(404, "Workflow not found")
    return _serialize(conn, row)


def list_workflows(room_id):
    with db.db_session() as conn:
        return [_serialize(conn, row) for row in conn.execute(
            "SELECT * FROM room_workflows WHERE room_id=? "
            "ORDER BY CASE WHEN status IN ('active', 'paused') AND phase != 'completed' "
            "THEN 0 ELSE 1 END, id DESC",
            (room_id,),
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
        open_wf = conn.execute(
            "SELECT id FROM room_workflows WHERE room_id = ? "
            "AND status IN ('active', 'paused') AND phase != ?",
            (room_id, COMPLETED),
        ).fetchone()
        if open_wf:
            raise HTTPException(409, "Room already has an active workflow")
        try:
            cursor = conn.execute(
                "INSERT INTO room_workflows(room_id,phase,status,title,goal,participants,template,"
                "target_passes,consensus_file,blind_independent,allow_vote_only,created_by,"
                "created_at,updated_at) VALUES(?,?,'active',?,?,?,?,?,?,?,?,?,?,?)",
                (room_id, INDEPENDENT, body.title, body.goal, json.dumps(participants), body.template,
                 body.target_passes, body.consensus_file, int(body.blind_independent),
                 int(body.allow_vote_only), body.conv_id or config.HUMAN_HANDLE, now, now),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "Room already has an active workflow") from exc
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
        prev_clean = int(workflow["clean_passes"] or 0)
        prev_consensus = (workflow["consensus"] or "").strip()
        new_content = body.content.strip()
        prev_file = (workflow["consensus_file"] or "").strip()
        new_file = (body.artifact_path or "").strip()
        substantive_change = (
            body.verdict == "substantive_edit"
            or (prev_clean > 0 and (
                (bool(prev_consensus) and bool(new_content) and new_content != prev_consensus
                 and body.verdict in ("clean_pass", "no_edit"))
                or (bool(prev_file) and bool(new_file) and new_file != prev_file)
            ))
        )
        clean = 0 if substantive_change else workflow["clean_passes"] + 1
        changes["clean_passes"] = clean
        if new_content:
            changes["consensus"] = body.content
        if body.artifact_path:
            changes["consensus_file"] = body.artifact_path
        if body.message_seq:
            changes["consensus_message_seq"] = body.message_seq
        if clean >= workflow["target_passes"]:
            final_consensus = changes.get("consensus", workflow["consensus"])
            final_file = changes.get("consensus_file", workflow["consensus_file"])
            final_seq = changes.get("consensus_message_seq", workflow.get("consensus_message_seq"))
            if not workflow["allow_vote_only"] and not _has_deliverable(
                conn, workflow["room_id"], final_consensus, final_file, final_seq,
            ):
                raise HTTPException(
                    400,
                    "Cannot complete workflow without consensus text, an accessible file, or a cited message",
                )
            changes.update(phase=COMPLETED, status=COMPLETED)
        else:
            _advance(workflow, changes)

    # Retain current per-phase snapshot and append an immutable revision log entry.
    now = db.now_iso()
    conn.execute(
        "INSERT INTO workflow_submissions(workflow_id,conv_id,phase,content,submitted_at,"
        "message_seq,artifact_path,verdict) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(workflow_id,conv_id,phase) DO UPDATE SET content=excluded.content,"
        "submitted_at=excluded.submitted_at,message_seq=excluded.message_seq,"
        "artifact_path=excluded.artifact_path,verdict=excluded.verdict",
        (workflow["id"], body.conv_id, phase, body.content, now,
         body.message_seq, body.artifact_path, body.verdict),
    )
    conn.execute(
        "INSERT INTO workflow_submission_revisions(workflow_id,conv_id,phase,workflow_version,"
        "content,message_seq,artifact_path,verdict,submitted_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (workflow["id"], body.conv_id, phase, workflow["version"] + 1, body.content,
         body.message_seq, body.artifact_path, body.verdict, now),
    )
    return changes


def _handoff(conn, workflow, *, prev_turn: str | None, prev_phase: str):
    room_id = workflow["room_id"]
    done = workflow["phase"] == COMPLETED
    if not done:
        if not workflow["current_turn"]:
            return None
        if workflow["current_turn"] == prev_turn and workflow["phase"] == prev_phase:
            return None
    kind = "completed" if done else f"turn:{workflow['current_turn']}"
    inserted = conn.execute(
        "INSERT INTO workflow_notifications(workflow_id,workflow_version,kind) "
        "VALUES(?,?,?) ON CONFLICT DO NOTHING",
        (workflow["id"], workflow["version"], kind),
    ).rowcount
    if not inserted:
        return None
    members = message_service._members(conn, room_id)
    if done:
        creator = workflow.get("created_by") or config.HUMAN_HANDLE
        creator_agent = next((m for m in members if m["conv_id"] == creator), None)
        if creator_agent:
            targets = [creator_agent]
            handle = creator_agent["handle"]
            alert = False
        else:
            targets = []
            handle = config.HUMAN_HANDLE
            alert = True
        refs = []
        extra = [f"#workflow-{workflow['id']}"]
        if workflow.get("consensus_file"):
            extra.append(workflow["consensus_file"])
            if not config.is_sensitive_path(workflow["consensus_file"]):
                refs.append({"path": workflow["consensus_file"], "start_line": None, "end_line": None})
        if workflow.get("consensus_message_seq"):
            extra.append(f"#{workflow['consensus_message_seq']}")
        suffix = " · ".join(extra)
        content = f"@{handle} consensus complete — {workflow['title'] or workflow['goal']} ({suffix})"
        message = message_service._insert(
            conn, room_id, "agent", "system", "System", content=content[:config.MAX_MESSAGE_CHARS],
            media=[], reply_to_seq=workflow.get("consensus_message_seq"), refs=refs,
            handles=[handle], targets=targets, alert=alert,
        )
    else:
        targets = [m for m in members if m["conv_id"] == workflow["current_turn"]]
        if not targets:
            return None
        handle = targets[0]["handle"]
        content = (
            f"@{handle} your consensus turn — {workflow['title'] or workflow['goal']} "
            f"(#workflow-{workflow['id']} v{workflow['version']})"
        )
        message = message_service._insert(
            conn, room_id, "agent", "system", "System", content=content[:config.MAX_MESSAGE_CHARS],
            media=[], reply_to_seq=None, refs=[], handles=[handle], targets=targets, alert=False,
        )
    conn.execute(
        "UPDATE workflow_notifications SET message_seq=? "
        "WHERE workflow_id=? AND workflow_version=? AND kind=?",
        (message["seq"], workflow["id"], workflow["version"], kind),
    )
    return message, targets


def update(room_id, wf_id, body, action, loop):
    notice = None
    with db.db_session(write=True) as conn:
        workflow = get(conn, room_id, wf_id)
        prev_turn = workflow["current_turn"]
        prev_phase = workflow["phase"]
        if workflow["version"] != body.version:
            raise HTTPException(409, "Stale workflow version")
        if workflow["phase"] == COMPLETED or workflow["status"] in (COMPLETED, "cancelled"):
            raise HTTPException(409, "Workflow is closed")
        if action == "patch":
            changes = body.model_dump(exclude_unset=True, exclude={"version"})
            if "blind_independent" in changes:
                changes["blind_independent"] = int(bool(changes["blind_independent"]))
            if "allow_vote_only" in changes:
                changes["allow_vote_only"] = int(bool(changes["allow_vote_only"]))
            if "consensus_message_seq" in changes and changes["consensus_message_seq"] is not None:
                if not conn.execute(
                    "SELECT 1 FROM messages WHERE room_id=? AND seq=? AND deleted_at IS NULL",
                    (room_id, changes["consensus_message_seq"]),
                ).fetchone():
                    raise HTTPException(400, "Invalid consensus message for room")
            # Substantive edits to consensus text or artifact reset clean pass count.
            artifact_changed = (
                ("consensus" in changes and (changes["consensus"] or "").strip() != (workflow["consensus"] or "").strip())
                or ("consensus_file" in changes and (changes["consensus_file"] or "").strip() != (workflow["consensus_file"] or "").strip())
            )
            if artifact_changed:
                changes["clean_passes"] = 0
            eff_clean = changes.get("clean_passes", workflow["clean_passes"])
            eff_target = changes.get("target_passes", workflow["target_passes"])
            eff_vote_only = bool(changes.get("allow_vote_only", workflow["allow_vote_only"]))
            if eff_target <= eff_clean and changes.get("status") != "cancelled":
                final_consensus = changes.get("consensus", workflow["consensus"])
                final_file = changes.get("consensus_file", workflow["consensus_file"])
                final_seq = changes.get("consensus_message_seq", workflow.get("consensus_message_seq"))
                if not eff_vote_only and not _has_deliverable(
                    conn, room_id, final_consensus, final_file, final_seq,
                ):
                    raise HTTPException(
                        400,
                        "Cannot complete workflow without consensus text, an accessible file, or a cited message",
                    )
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
            notice = _handoff(conn, workflow, prev_turn=prev_turn, prev_phase=prev_phase)

    if notice:
        message, targets = notice
        broker.publish_sse({"type": "message", "message": message}, room_id)
        message_service._notify(targets, loop)
        if not targets and workflow["phase"] == COMPLETED:
            broker.publish_sse({"type": "human_alert", "seq": message["seq"]}, room_id)
    return _publish(workflow)
