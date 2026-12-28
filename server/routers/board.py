"""Keyed room board entries."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, model_validator

from .. import config, db, schemas
from ..events import broker
from . import get_room

router = APIRouter(prefix="/api/rooms/{slug}/board", tags=["board"])


class Entry(schemas.BoardWrite):
    conv_id: schemas.Name | None = None
    sort_order: int = Field(0, ge=-(2**63), le=2**63 - 1)

    @model_validator(mode="before")
    @classmethod
    def value_as_content(cls, data):
        if isinstance(data, dict) and "content" not in data and "value" in data:
            return {**data, "content": data["value"]}
        return data


def _notify(room_id: int, key: str) -> None:
    broker.publish_sse({"type": "board_updated", "room_id": room_id, "key": key}, room_id)


@router.get("", response_model=list[schemas.BoardItem])
def board(room: dict = Depends(get_room)):
    with db.db_session() as conn:
        return [db.serialize_board(row) for row in conn.execute(
            "SELECT * FROM board_items WHERE room_id=? ORDER BY pinned DESC,sort_order,id",
            (room["id"],),
        )]


@router.put("/{key}", response_model=schemas.BoardItem)
def put(key: schemas.Name, body: Entry, room: dict = Depends(get_room)):
    if body.item_key is not None and body.item_key != key:
        raise HTTPException(400, "Board key mismatch")
    limit = room["board_max_chars"]
    if max(len(body.content), len(body.value or "")) > limit:
        raise HTTPException(400, f"Board entry exceeds {limit} characters")
    role = "agent" if body.conv_id else "human"
    actor = body.conv_id or config.HUMAN_HANDLE
    now = db.now_iso()
    with db.db_session(write=True) as conn:
        if body.conv_id and not conn.execute(
            "SELECT 1 FROM room_members WHERE room_id=? AND conv_id=?", (room["id"], actor)
        ).fetchone():
            raise HTTPException(403, "Not a room member")
        conn.execute(
            "INSERT INTO board_items(room_id,item_key,content,label,value,icon,pinned,sort_order,"
            "author_role,author_id,created_at,updated_at,updated_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(room_id,item_key) DO UPDATE SET content=excluded.content,label=excluded.label,"
            "value=excluded.value,icon=excluded.icon,pinned=excluded.pinned,sort_order=excluded.sort_order,"
            "updated_at=excluded.updated_at,updated_by=excluded.updated_by",
            (room["id"], key, body.content, body.label, body.value, body.icon, body.pinned,
             body.sort_order, role, actor, now, now, actor),
        )
        result = db.serialize_board(conn.execute(
            "SELECT * FROM board_items WHERE room_id=? AND item_key=?", (room["id"], key)
        ).fetchone())
    _notify(room["id"], key)
    return result


@router.delete("/{key}")
def delete(key: schemas.Name, room: dict = Depends(get_room)):
    with db.db_session(write=True) as conn:
        if not conn.execute("DELETE FROM board_items WHERE room_id=? AND item_key=?",
                            (room["id"], key)).rowcount:
            raise HTTPException(404, "Board entry not found")
    _notify(room["id"], key)
    return {"ok": True}
