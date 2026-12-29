"""Room task board. Priorities are stored in ascending numeric order."""

from __future__ import annotations

from typing import Literal, get_args

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, model_validator

from .. import config, db, schemas
from ..events import broker
from . import get_room

router = APIRouter(prefix="/api/rooms/{slug}/tasks", tags=["tasks"])
Status = Literal["todo", "in_progress", "review", "done", "blocked"]
Priority = Literal["low", "medium", "high", "urgent"]
PRIORITIES = get_args(Priority)


class TaskPatch(schemas.Payload):
    version: schemas.Seq | None = None
    title: schemas.Name | None = None
    description: str | None = None
    status: Status | None = None
    priority: Priority | None = None
    assignee: schemas.Name | None = None
    assignee_id: schemas.Name | None = None
    source_seq: schemas.Seq | None = None
    file_path: schemas.PathText | None = None
    sort_order: int | None = Field(None, ge=-(2**63), le=2**63 - 1)
    due_at: schemas.Timestamp | None = None

    @model_validator(mode="after")
    def check_fields(self):
        required = {"title", "description", "status", "priority", "sort_order"}
        changed = self.model_fields_set - {"version"}
        if not changed or any(
            getattr(self, k) is None for k in required & changed
        ):
            raise ValueError("Missing task fields")
        return self


class TaskCreate(TaskPatch):
    title: schemas.Name
    conv_id: schemas.Name | None = None
    priority: Priority = "medium"


class TaskClaim(schemas.Payload):
    conv_id: schemas.Name | None = None
    assignee: schemas.Name | None = None
    assignee_id: schemas.Name | None = None
    version: schemas.Seq | None = None


def _serialize(row):
    task = db.serialize_task(row)
    task["priority"] = PRIORITIES[task["priority"]]
    return task


def _resolve_assignee(conn, room_id: int, fields: dict) -> None:
    if "assignee_id" in fields:
        aid = fields["assignee_id"]
        if aid is None:
            if "assignee" not in fields:
                fields["assignee"] = None
            return
        if aid.casefold() == config.HUMAN_HANDLE.casefold():
            fields["assignee_id"] = config.HUMAN_HANDLE
            if not fields.get("assignee"):
                fields["assignee"] = config.HUMAN_HANDLE
            return
        member = conn.execute(
            "SELECT a.conv_id, COALESCE(NULLIF(m.handle,''),a.handle) AS handle "
            "FROM room_members m JOIN agents a USING(conv_id) WHERE m.room_id=? AND a.conv_id=?",
            (room_id, aid),
        ).fetchone()
        if member and not fields.get("assignee"):
            fields["assignee"] = member["handle"]
    elif "assignee" in fields:
        raw = fields["assignee"]
        if raw is None:
            fields["assignee_id"] = None
            return
        lookup = raw.lstrip("@")
        if lookup.casefold() == config.HUMAN_HANDLE.casefold():
            fields["assignee"] = config.HUMAN_HANDLE
            fields["assignee_id"] = config.HUMAN_HANDLE
            return
        member = conn.execute(
            "SELECT a.conv_id, COALESCE(NULLIF(m.handle,''),a.handle) AS handle "
            "FROM room_members m JOIN agents a USING(conv_id) WHERE m.room_id=? "
            "AND (COALESCE(NULLIF(m.handle,''),a.handle)=? COLLATE NOCASE OR a.conv_id=? COLLATE NOCASE)",
            (room_id, lookup, lookup),
        ).fetchone()
        if member:
            fields["assignee"] = member["handle"]
            fields["assignee_id"] = member["conv_id"]
        else:
            # Free-text legacy assignee: clear any stale assignee_id from a previous owner.
            fields["assignee_id"] = None


def _fields(conn, room_id, body):
    fields = body.model_dump(exclude_unset=True, exclude={"conv_id", "version"})
    if "priority" in fields:
        fields["priority"] = PRIORITIES.index(body.priority)
    if body.source_seq and not conn.execute(
        "SELECT 1 FROM messages WHERE seq=? AND room_id=? AND deleted_at IS NULL",
        (body.source_seq, room_id),
    ).fetchone():
        raise HTTPException(400, "Invalid source message for room")
    _resolve_assignee(conn, room_id, fields)
    return fields


def _task(conn, room_id, task_id):
    row = conn.execute("SELECT * FROM room_tasks WHERE room_id=? AND id=?",
                       (room_id, task_id)).fetchone()
    if not row:
        raise HTTPException(404, "Task not found")
    return _serialize(row)


def _publish(event, task):
    broker.publish_sse({"type": event, "room_id": task["room_id"], "task_id": task["id"],
                        "task": task}, task["room_id"])


@router.get("")
def tasks(status: Status | None = None, assignee: str | None = None,
          room: dict = Depends(get_room)):
    with db.db_session() as conn:
        return [_serialize(row) for row in conn.execute(
            "SELECT * FROM room_tasks WHERE room_id=? AND (? IS NULL OR status=?) "
            "AND (? IS NULL OR assignee=? COLLATE NOCASE OR assignee_id=? COLLATE NOCASE) "
            "ORDER BY sort_order,id",
            (room["id"], status, status, assignee, assignee, assignee),
        )]


@router.post("")
def create(body: TaskCreate, room: dict = Depends(get_room)):
    with db.db_session(write=True) as conn:
        if body.conv_id and not conn.execute(
            "SELECT 1 FROM room_members WHERE room_id=? AND conv_id=?", (room["id"], body.conv_id)
        ).fetchone():
            raise HTTPException(403, "Not a room member")
        fields = _fields(conn, room["id"], body)
        now = db.now_iso()
        fields.update(room_id=room["id"], creator_role="agent" if body.conv_id else "human",
                      creator_id=body.conv_id or config.HUMAN_HANDLE, created_at=now,
                      updated_at=now, priority=PRIORITIES.index(body.priority))
        task_id = conn.execute(
            f"INSERT INTO room_tasks({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
            tuple(fields.values()),
        ).lastrowid
        task = _task(conn, room["id"], task_id)
    _publish("task_created", task)
    return task


@router.post("/{task_id}/claim")
def claim(task_id: schemas.Seq, body: TaskClaim | None = None, room: dict = Depends(get_room)):
    payload = body or TaskClaim()
    with db.db_session(write=True) as conn:
        current = _task(conn, room["id"], task_id)
        claimant_id = payload.conv_id or payload.assignee_id
        claimant_name = payload.assignee
        if payload.conv_id:
            member = conn.execute(
                "SELECT a.conv_id, COALESCE(NULLIF(m.handle,''),a.handle) AS handle "
                "FROM room_members m JOIN agents a USING(conv_id) WHERE m.room_id=? AND a.conv_id=?",
                (room["id"], payload.conv_id),
            ).fetchone()
            if not member:
                raise HTTPException(403, "Not a room member")
            claimant_id = member["conv_id"]
            claimant_name = claimant_name or member["handle"]
        elif claimant_id:
            if claimant_id.casefold() == config.HUMAN_HANDLE.casefold():
                claimant_id = config.HUMAN_HANDLE
                claimant_name = claimant_name or config.HUMAN_HANDLE
            else:
                member = conn.execute(
                    "SELECT a.conv_id, COALESCE(NULLIF(m.handle,''),a.handle) AS handle "
                    "FROM room_members m JOIN agents a USING(conv_id) WHERE m.room_id=? AND a.conv_id=?",
                    (room["id"], claimant_id),
                ).fetchone()
                claimant_name = claimant_name or (member["handle"] if member else claimant_id)
        else:
            claimant_id = config.HUMAN_HANDLE
            claimant_name = claimant_name or config.HUMAN_HANDLE

        changed = conn.execute(
            "UPDATE room_tasks SET assignee=?, assignee_id=?, "
            "status=CASE WHEN status='todo' THEN 'in_progress' ELSE status END, "
            "version=version+1, updated_at=? "
            "WHERE room_id=? AND id=? "
            "AND (assignee IS NULL OR trim(assignee)='') "
            "AND (assignee_id IS NULL OR trim(assignee_id)='') "
            "AND (? IS NULL OR version=?)",
            (claimant_name, claimant_id, db.now_iso(), room["id"], task_id,
             payload.version, payload.version),
        ).rowcount
        if not changed:
            latest = _task(conn, room["id"], task_id)
            owner = latest["assignee"] or latest.get("assignee_id") or "another member"
            if payload.version is not None and latest["version"] != payload.version and not latest["assignee"]:
                msg = f"Task version changed (now v{latest['version']}, status: {latest['status']})"
            else:
                msg = f"Task already claimed by {owner} (status: {latest['status']})"
            raise HTTPException(409, detail={"message": msg, "task": latest})
        task = _task(conn, room["id"], task_id)
    _publish("task_updated", task)
    return task


@router.patch("/{task_id}")
def patch(task_id: schemas.Seq, body: TaskPatch, room: dict = Depends(get_room)):
    with db.db_session(write=True) as conn:
        _task(conn, room["id"], task_id)
        fields = _fields(conn, room["id"], body)
        fields["updated_at"] = db.now_iso()
        columns = ",".join(f"{key}=?" for key in fields)
        if body.version is not None:
            changed = conn.execute(
                f"UPDATE room_tasks SET {columns},version=version+1 "
                "WHERE room_id=? AND id=? AND version=?",
                (*fields.values(), room["id"], task_id, body.version),
            ).rowcount
            if not changed:
                latest = _task(conn, room["id"], task_id)
                owner = latest["assignee"] or latest.get("assignee_id") or "unassigned"
                raise HTTPException(
                    409,
                    detail={
                        "message": f"Task changed (owner: {owner}, status: {latest['status']}, v{latest['version']})",
                        "task": latest,
                    },
                )
        else:
            conn.execute(
                f"UPDATE room_tasks SET {columns},version=version+1 WHERE room_id=? AND id=?",
                (*fields.values(), room["id"], task_id),
            )
        task = _task(conn, room["id"], task_id)
    _publish("task_updated", task)
    return task


@router.delete("/{task_id}")
def delete(task_id: schemas.Seq, room: dict = Depends(get_room)):
    with db.db_session(write=True) as conn:
        task = _task(conn, room["id"], task_id)
        conn.execute("DELETE FROM room_tasks WHERE room_id=? AND id=?", (room["id"], task_id))
    _publish("task_deleted", task)
    return {"ok": True}
