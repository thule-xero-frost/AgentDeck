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
    title: schemas.Name | None = None
    description: str | None = None
    status: Status | None = None
    priority: Priority | None = None
    assignee: schemas.Name | None = None
    source_seq: schemas.Seq | None = None
    file_path: schemas.PathText | None = None
    sort_order: int | None = Field(None, ge=-(2**63), le=2**63 - 1)
    due_at: schemas.Timestamp | None = None

    @model_validator(mode="after")
    def check_fields(self):
        required = {"title", "description", "status", "priority", "sort_order"}
        if not self.model_fields_set or any(
            getattr(self, k) is None for k in required & self.model_fields_set
        ):
            raise ValueError("Missing task fields")
        return self


class TaskCreate(TaskPatch):
    title: schemas.Name
    conv_id: schemas.Name | None = None
    priority: Priority = "medium"


def _serialize(row):
    task = db.serialize_task(row)
    task["priority"] = PRIORITIES[task["priority"]]
    return task


def _fields(conn, room_id, body):
    fields = body.model_dump(exclude_unset=True, exclude={"conv_id"})
    if "priority" in fields:
        fields["priority"] = PRIORITIES.index(body.priority)
    if body.source_seq and not conn.execute(
        "SELECT 1 FROM messages WHERE seq=? AND room_id=? AND deleted_at IS NULL",
        (body.source_seq, room_id),
    ).fetchone():
        raise HTTPException(400, "Invalid source message for room")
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
            "AND (? IS NULL OR assignee=? COLLATE NOCASE) ORDER BY sort_order,id",
            (room["id"], status, status, assignee, assignee),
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


@router.patch("/{task_id}")
def patch(task_id: schemas.Seq, body: TaskPatch, room: dict = Depends(get_room)):
    with db.db_session(write=True) as conn:
        fields = _fields(conn, room["id"], body)
        fields["updated_at"] = db.now_iso()
        columns = ",".join(f"{key}=?" for key in fields)
        conn.execute(f"UPDATE room_tasks SET {columns} WHERE room_id=? AND id=?",
                     (*fields.values(), room["id"], task_id))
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
