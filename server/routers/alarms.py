"""Alarm schedules, run history and room-scoped event signals."""

from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AliasChoices, Field, model_validator

from .. import config, db, schemas
from ..services import alarm_service as service
from . import get_room

router = APIRouter(prefix="/api", tags=["alarms"])


class AlarmPatch(schemas.Payload):
    name: schemas.Name | None = None
    content: str | None = Field(None, min_length=1, max_length=config.MAX_MESSAGE_CHARS,
                                pattern=r"^[^\x00]*$")
    target_kind: Literal["room", "human", "agent", "all"] | None = None
    target_id: schemas.Name | None = None
    target_handle: schemas.Handle | None = None
    state: Literal["active", "paused", "cancelled"] | None = None
    tz_name: schemas.Name | None = None
    schedule_kind: Literal["once", "interval", "daily", "event"] | None = None
    after_seconds: float | None = Field(None, gt=0, allow_inf_nan=False)
    at: str | None = Field(None, validation_alias=AliasChoices("at", "next_run_at"))
    every_seconds: schemas.Seq | None = Field(None, validation_alias=AliasChoices("every_seconds", "period"))
    count: schemas.Seq | None = Field(None, validation_alias=AliasChoices("count", "remaining"))
    daily_time: str | None = None
    event: schemas.Name | None = Field(None, validation_alias=AliasChoices("event", "event_name"))
    timeout_seconds: float | None = Field(None, gt=0, allow_inf_nan=False)
    timeout_at: schemas.Timestamp | None = None

    @model_validator(mode="after")
    def valid_changes(self):
        if not self.model_fields_set or any(getattr(self, k) is None for k in self.model_fields_set):
            raise ValueError("Missing alarm fields")
        return self


class AlarmCreate(AlarmPatch):
    content: str = Field(min_length=1, max_length=config.MAX_MESSAGE_CHARS, pattern=r"^[^\x00]*$")
    conv_id: schemas.Name | None = None
    creator_role: schemas.Role | None = None
    creator_id: schemas.Name | None = None


class Signal(schemas.Payload):
    name: schemas.Name = Field(validation_alias=AliasChoices("name", "event", "event_name"))
    event_id: schemas.Name | None = None
    conv_id: schemas.Name | None = None


def _list(room_id=None, state=None):
    with db.db_session() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM alarms WHERE (? IS NULL OR room_id=?) AND (? IS NULL OR state=?) "
            "ORDER BY id", (room_id, room_id, state, state),
        )]


@router.get("/alarms")
def alarms(state: str | None = None):
    return _list(state=state)


@router.get("/rooms/{slug}/alarms")
def room_alarms(room: dict = Depends(get_room), state: str | None = None):
    return _list(room["id"], state)


@router.post("/rooms/{slug}/alarms")
async def create(body: AlarmCreate, request: Request, room: dict = Depends(get_room)):
    if room["archived_at"]:
        raise HTTPException(400, "Room archived")
    alarm = await asyncio.to_thread(service.save, body, room_id=room["id"])
    request.app.state.alarms.changed(alarm)
    return alarm


@router.patch("/alarms/{alarm_id}")
async def patch(alarm_id: schemas.Seq, body: AlarmPatch, request: Request):
    alarm = await asyncio.to_thread(service.save, body, alarm_id=alarm_id)
    request.app.state.alarms.changed(alarm)
    return alarm


@router.delete("/alarms/{alarm_id}")
def delete(alarm_id: schemas.Seq):
    with db.db_session(write=True) as conn:
        if not conn.execute("DELETE FROM alarms WHERE id=?", (alarm_id,)).rowcount:
            raise HTTPException(404, "Alarm not found")
    return {"ok": True}


@router.get("/alarms/{alarm_id}/runs")
def runs(alarm_id: schemas.Seq):
    with db.db_session() as conn:
        service.get(conn, alarm_id)
        return [dict(row) for row in conn.execute(
            "SELECT * FROM alarm_runs WHERE alarm_id=? ORDER BY id DESC", (alarm_id,)
        )]


@router.post("/rooms/{slug}/signals")
@router.post("/rooms/{slug}/alarms/trigger")
async def signal(body: Signal, request: Request, room: dict = Depends(get_room)):
    deliveries = await asyncio.to_thread(service.trigger, room["id"], body)
    for delivery in deliveries:
        request.app.state.alarms.notify(delivery)
    return {"triggered": len(deliveries), "run_ids": [d["run_id"] for d in deliveries]}
