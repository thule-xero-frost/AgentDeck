"""Versioned workflow commands."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import AliasChoices, Field, model_validator

from .. import db, schemas
from ..services import workflow_service as service
from . import get_room
from .messages import _server_loop

router = APIRouter(prefix="/api/rooms/{slug}/workflows", tags=["workflows"])


class Create(schemas.WorkflowCreate):
    conv_id: schemas.Name | None = None
    consensus_file: schemas.PathText | None = None


class Patch(schemas.Payload):
    version: schemas.Seq
    title: str | None = None
    goal: str | None = None
    status: Literal["active", "paused", "cancelled"] | None = None
    target_passes: schemas.Seq | None = None
    consensus: str | None = None
    consensus_file: schemas.PathText | None = None
    consensus_message_seq: schemas.Seq | None = None
    blind_independent: bool | None = None
    allow_vote_only: bool | None = None

    @model_validator(mode="after")
    def check_changes(self):
        fields = self.model_fields_set - {"version"}
        nullable = {"consensus", "consensus_file", "consensus_message_seq"}
        if not fields or any(getattr(self, k) is None for k in fields - nullable):
            raise ValueError("Invalid workflow changes")
        return self


class Advance(schemas.Payload):
    version: schemas.Seq
    notify: bool = Field(True, validation_alias=AliasChoices("notify", "post_handoff"))


class Submit(Advance):
    conv_id: schemas.Name
    phase: Literal["independent_analysis", "serial_consensus"] | None = None
    content: str = ""
    message_seq: schemas.Seq | None = None
    artifact_path: schemas.PathText | None = None
    verdict: Literal["clean_pass", "no_edit", "minor_edit", "substantive_edit"] | None = None


@router.get("")
def workflows(room: dict = Depends(get_room)):
    return service.list_workflows(room["id"])


@router.post("")
def create(body: Create, room: dict = Depends(get_room)):
    return service.create(room["id"], body)


@router.get("/{wf_id}")
def get(wf_id: schemas.Seq, room: dict = Depends(get_room)):
    with db.db_session() as conn:
        return service.get(conn, room["id"], wf_id)


@router.patch("/{wf_id}")
def patch(wf_id: schemas.Seq, body: Patch, room: dict = Depends(get_room),
          loop=Depends(_server_loop)):
    return service.update(room["id"], wf_id, body, "patch", loop)


@router.post("/{wf_id}/submit")
def submit(wf_id: schemas.Seq, body: Submit, room: dict = Depends(get_room),
           loop=Depends(_server_loop)):
    return service.update(room["id"], wf_id, body, "submit", loop)


@router.post("/{wf_id}/advance")
def advance(wf_id: schemas.Seq, body: Advance, room: dict = Depends(get_room),
            loop=Depends(_server_loop)):
    return service.update(room["id"], wf_id, body, "advance", loop)
