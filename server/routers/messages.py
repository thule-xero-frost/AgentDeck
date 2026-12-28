"""Room history, verified human sends, agent sends, uploads and discovery."""

from __future__ import annotations

import asyncio
import ntpath
import re
import shutil
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, UploadFile

from .. import config, schemas
from ..services import message_service as service
from . import get_room
from .auth import authorize_send, local_context, reject_strict_token
from .rooms import safe_child, workspace

router = APIRouter(prefix="/api", tags=["messages"], dependencies=[Depends(reject_strict_token)])
MAX_SEQ = 2**63 - 1


async def _server_loop() -> asyncio.AbstractEventLoop:
    # Sync endpoints run database work in a worker. Wakeups belong to the ASGI loop.
    return asyncio.get_running_loop()


@router.get("/rooms/{slug}/messages", response_model=list[schemas.Message])
def history(room: dict = Depends(get_room), since: int | None = Query(None, ge=0, le=MAX_SEQ),
            before: int | None = Query(None, gt=0, le=MAX_SEQ),
            limit: int = Query(100, ge=1, le=500), pinned_only: bool = False):
    return service.list_messages(room["id"], since=since, before=before,
                                 limit=limit, pinned_only=pinned_only)


@router.get("/rooms/{slug}/messages/range", response_model=list[schemas.Message])
def message_range(from_seq: int = Query(..., gt=0, le=MAX_SEQ),
                  to_seq: int = Query(..., gt=0, le=MAX_SEQ), room: dict = Depends(get_room)):
    if from_seq > to_seq:
        raise HTTPException(400, "Invalid sequence range")
    return service.list_messages(room["id"], since=from_seq - 1,
                                 before=to_seq + 1 if to_seq < MAX_SEQ else None,
                                 limit=to_seq - from_seq + 1)


@router.post("/rooms/{slug}/messages/human", response_model=list[schemas.Message])
def human_send(body: schemas.HumanMessage, request: Request, context: dict = Depends(local_context),
               room: dict = Depends(get_room), loop=Depends(_server_loop)):
    authorize_send(request, body, context)
    try:
        return service.send_human_messages(
            room["id"], body.content, reply_to_seq=body.reply_to_seq, media_paths=body.media_paths,
            file_refs=[ref.model_dump() for ref in body.file_refs], loop=loop,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/rooms/{slug}/messages/agent", response_model=schemas.Message)
def agent_send(body: schemas.AgentMessage, room: dict = Depends(get_room), loop=Depends(_server_loop)):
    try:
        return service.create_message(
            room["id"], sender_role="agent", sender_id=body.conv_id, sender_handle=body.handle,
            content=body.content, reply_to_seq=body.reply_to_seq, media_paths=body.media_paths,
            file_refs=[ref.model_dump() for ref in body.file_refs], kind=body.kind, loop=loop,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/rooms/{slug}/messages/{seq}/pin", response_model=schemas.Message)
@router.delete("/rooms/{slug}/messages/{seq}/pin", response_model=schemas.Message)
def toggle_pin(request: Request, seq: int = Path(..., gt=0, le=MAX_SEQ),
               room: dict = Depends(get_room)):
    try:
        return service.pin_message(room["id"], seq, pinned=request.method == "POST")
    except LookupError as exc:
        raise HTTPException(404, "Message not found") from exc


@router.post("/rooms/{slug}/upload", response_model=schemas.FileItem)
def upload(file: UploadFile, room: dict = Depends(get_room)):
    root = workspace(room, uploads=True)
    name = ntpath.basename(file.filename or "")
    name = re.sub(r"[^\w. -]", "_", name).strip(" .") or "upload"
    stem, ext = ntpath.splitext(name)
    name = f"{uuid4().hex}-{stem[:80]}{ext[:16]}"
    kind = config.classify_media_ext(name)
    folder = "media" if kind in ("image", "video") else "files"
    directory = safe_child(root, root / folder)
    directory.mkdir(exist_ok=True)
    path = safe_child(root, directory / name)
    # Preserve the uploaded bytes, including non-UTF-8 media.
    with path.open("xb") as target:
        try:
            shutil.copyfileobj(file.file, target)
            size = target.tell()
        except OSError:
            target.close()
            path.unlink(missing_ok=True)
            raise
    return {"name": name, "path": str(path), "kind": kind, "size": size}


@router.get("/rooms/{slug}/search", response_model=list[schemas.SearchResult])
def room_search(q: str = Query(..., min_length=1, max_length=4000),
                limit: int = Query(100, gt=0, le=500), offset: int = Query(0, ge=0, le=MAX_SEQ),
                room: dict = Depends(get_room)):
    return service.search_messages(q, room["id"], limit=limit, offset=offset)


@router.get("/search", response_model=list[schemas.SearchResult])
def search(q: str = Query(..., min_length=1, max_length=4000),
           limit: int = Query(100, gt=0, le=500), offset: int = Query(0, ge=0, le=MAX_SEQ)):
    return service.search_messages(q, limit=limit, offset=offset)


@router.get("/rooms/{slug}/calendar", response_model=list[schemas.ActiveDay])
def room_calendar(room: dict = Depends(get_room)):
    return service.active_days(room["id"])


@router.get("/calendar", response_model=list[schemas.ActiveDay])
def calendar():
    return service.active_days()
