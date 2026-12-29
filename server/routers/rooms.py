"""Room metadata, workspace browsing, local rules and transcript downloads."""

from __future__ import annotations

import json
import ntpath
import sqlite3
import stat
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, Response

from .. import config, db, schemas
from ..services import export_service
from . import get_room

router = APIRouter(prefix="/api/rooms", tags=["rooms"])


def _linked(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def workspace(room: dict, *, uploads: bool = False) -> Path:
    """Uploads always live under rooms/<slug>, even for a custom collaboration root."""
    try:
        if room["collab_dir"] and not uploads:
            root = Path(room["collab_dir"])
            if not root.is_absolute() or config.is_sensitive_path(root) or _linked(root):
                raise HTTPException(403, "Unsafe collaboration directory")
            return root.resolve(strict=True)
        if _linked(config.ROOMS_DIR / room["slug"]):
            raise HTTPException(403, "Linked room directory")
        return config.ensure_room_workspace(room["slug"]).resolve()
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(403, "Room workspace unavailable") from exc


def safe_child(root: Path, path: Path) -> Path:
    if (config.is_sensitive_path(path) or _linked(path)
            or not path.resolve().is_relative_to(root)):
        raise HTTPException(403, "Unsafe workspace path")
    return path


def _files(root: Path) -> list[dict]:
    pending = [root]
    files = []
    while pending:
        directory = pending.pop()
        try:
            safe_child(root, directory)
            children = list(directory.iterdir())
        except (HTTPException, OSError, RuntimeError):
            continue
        for path in children:
            try:
                safe_child(root, path)
                if path.is_dir():
                    pending.append(path)
                elif path.is_file():
                    files.append({
                        "path": path.relative_to(root).as_posix(), "name": path.name,
                        "kind": config.classify_media_ext(path), "size": path.stat().st_size,
                    })
            except (HTTPException, OSError, RuntimeError):
                continue
    return sorted(files, key=lambda item: item["path"].casefold())


@router.get("", response_model=list[schemas.Room])
def list_rooms(include_archived: bool = False):
    with db.db_session() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM rooms WHERE archived_at IS NULL OR ? ORDER BY id", (include_archived,),
        )]


@router.post("", response_model=schemas.Room)
def create_room(body: schemas.RoomCreate):
    with db.db_session(write=True) as conn:
        try:
            conn.execute(
                "INSERT INTO rooms(slug,name,description,created_at) VALUES(?,?,?,?)",
                (body.slug, body.name, body.description, db.now_iso()),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "Room already exists") from exc
        root = workspace({"slug": body.slug, "collab_dir": None})
        conn.execute("UPDATE rooms SET collab_dir=? WHERE slug=?", (str(root), body.slug))
    return get_room(body.slug)


@router.get("/{slug}", response_model=schemas.Room)
def read_room(room: dict = Depends(get_room)):
    return room


@router.patch("/{slug}", response_model=schemas.Room)
def rename_room(body: schemas.RoomRename, room: dict = Depends(get_room)):
    with db.db_session(write=True) as conn:
        conn.execute("UPDATE rooms SET name=?,description=COALESCE(?,description) WHERE id=?",
                     (body.name, body.description, room["id"]))
    return get_room(room["slug"])


@router.delete("/{slug}", response_model=schemas.Room)
def archive_room(room: dict = Depends(get_room)):
    with db.db_session(write=True) as conn:
        conn.execute("UPDATE rooms SET archived_at=COALESCE(archived_at,?) WHERE id=?",
                     (db.now_iso(), room["id"]))
    return get_room(room["slug"])


def _rule_path(room: dict) -> Path:
    root = workspace(room)
    path = safe_child(root, root / "RULE.md")
    if path.exists() and (not path.is_file() or path.stat().st_nlink > 1):
        raise HTTPException(403, "Unsafe rule file")
    return path


@router.get("/{slug}/rule", response_model=schemas.Rule)
def get_rule(room: dict = Depends(get_room)):
    try:
        return {"content": _rule_path(room).read_text(encoding="utf-8")}
    except FileNotFoundError:
        return {"content": ""}


@router.put("/{slug}/rule", response_model=schemas.Rule)
def write_rule(body: schemas.Rule, room: dict = Depends(get_room)):
    _rule_path(room).write_text(body.content, encoding="utf-8")
    return body


def _upload_names(room_id: int) -> dict[str, str]:
    with db.db_session() as conn:
        rows = conn.execute(
            "SELECT path, original_name FROM uploaded_files WHERE room_id=?", (room_id,)
        ).fetchall()
    mapping: dict[str, str] = {}
    for row in rows:
        mapping[row["path"]] = row["original_name"]
        mapping[Path(row["path"]).name] = row["original_name"]
    return mapping


@router.get("/{slug}/files", response_model=list[schemas.FileItem])
def room_files(room: dict = Depends(get_room)):
    root = workspace(room)
    items = _files(root)
    names = _upload_names(room["id"])
    for item in items:
        full = str((root / item["path"]).resolve())
        orig = names.get(full) or names.get(item["name"])
        if orig:
            item["original_name"] = orig
    return items


@router.get("/{slug}/scope")
def room_scope(room: dict = Depends(get_room)):
    collab = workspace(room)
    uploads = workspace(room, uploads=True)
    with db.db_session() as conn:
        upload_rows = conn.execute(
            "SELECT path, original_name, size FROM uploaded_files WHERE room_id=? ORDER BY created_at DESC",
            (room["id"],),
        ).fetchall()
        msg_rows = conn.execute(
            "SELECT seq, file_refs, media_items FROM messages "
            "WHERE room_id=? AND deleted_at IS NULL AND (file_refs!='[]' OR media_items!='[]') "
            "ORDER BY seq DESC LIMIT 500",
            (room["id"],),
        ).fetchall()

    shared_paths: set[str] = set()
    shared: list[dict] = []
    for row in upload_rows:
        p = Path(row["path"])
        if p.exists() and p.is_file() and not config.is_sensitive_path(p):
            resolved = str(p.resolve())
            shared_paths.add(resolved.casefold())
            shared.append({
                "path": resolved,
                "name": p.name,
                "original_name": row["original_name"],
                "kind": config.classify_media_ext(p),
                "size": p.stat().st_size,
                "source": "shared",
            })

    # Include any files placed directly under uploads/(media|files) even before uploaded_files existed.
    for sub in ("media", "files"):
        sub_dir = uploads / sub
        if sub_dir.is_dir():
            for item in _files(sub_dir):
                full = str((sub_dir / item["path"]).resolve())
                if full.casefold() not in shared_paths:
                    shared_paths.add(full.casefold())
                    shared.append({**item, "path": full, "source": "shared"})

    artifacts: list[dict] = []
    for item in _files(collab):
        full = str((collab / item["path"]).resolve())
        if full.casefold() in shared_paths:
            continue
        artifacts.append({**item, "path": full, "rel_path": item["path"], "source": "artifact"})

    referenced: list[dict] = []
    seen_refs: set[str] = set()
    for row in msg_rows:
        for col in ("file_refs", "media_items"):
            for entry in json.loads(row[col]):
                raw_path = entry.get("path", "")
                if not raw_path or config.is_sensitive_path(raw_path):
                    continue
                key = raw_path.replace("\\", "/").casefold()
                if key in seen_refs:
                    continue
                try:
                    resolved = Path(raw_path).expanduser().resolve()
                    res_key = str(resolved).casefold()
                    if res_key in shared_paths or resolved.is_relative_to(collab):
                        continue
                    exists = resolved.is_file()
                except (OSError, ValueError, RuntimeError):
                    exists = False
                seen_refs.add(key)
                referenced.append({
                    "path": raw_path,
                    "name": entry.get("original_name") or ntpath.basename(raw_path) or raw_path,
                    "kind": config.classify_media_ext(raw_path),
                    "exists": exists,
                    "message_seq": row["seq"],
                    "source": "referenced",
                })

    return {
        "collab_dir": str(collab),
        "uploads_dir": str(uploads),
        "categories": {
            "shared": shared,
            "artifacts": artifacts,
            "referenced": referenced,
        },
    }


@router.get("/{slug}/reports", response_model=list[schemas.FileItem])
def room_reports(room: dict = Depends(get_room)):
    root = workspace(room)
    reports = safe_child(root, root / "reports")
    return _files(reports) if reports.is_dir() else []


@router.get("/{slug}/export")
def download(format: Literal["md", "json"] = "md", room: dict = Depends(get_room)):
    name = quote(room["slug"], safe="") + "." + format
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{name}"}
    if format == "json":
        return JSONResponse(export_service.export_json(room["id"]), headers=headers)
    return Response(export_service.export_markdown(room["id"]), media_type="text/markdown",
                    headers=headers)
