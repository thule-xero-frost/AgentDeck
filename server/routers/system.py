"""Local diagnostics, event stream, preferences and guarded file access."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse

from hooks.antigravity import install_hooks as antigravity_hooks
from hooks.claude import install_hooks as claude_hooks

from .. import config, db, schemas
from ..events import broker
from ..services import quota_service, update_service, win_native
from . import get_room

router = APIRouter(prefix="/api", tags=["system"])
PREVIEW_CHARS = 256 * 1024
TEXT_EXTENSIONS = frozenset(
    ".md .markdown .mdx .diff .patch .csv .tsv .json .jsonl .jsonc .txt .log .rst "
    ".yaml .yml .toml .ini .cfg .xml .html .htm .svg .css .scss .less .vue .svelte "
    ".js .jsx .ts .tsx .mjs .cjs .py .pyi .java .kt .kts .go .rs .rb .php .swift "
    ".c .cc .cpp .h .hpp .cs .fs .scala .sql .sh .bash .ps1 .bat .cmd .lua .r .dart".split()
)


@router.get("/health")
def health():
    status = update_service.get_status()
    return {
        "ok": True,
        "human_handle": config.HUMAN_HANDLE,
        "default_room": config.DEFAULT_ROOM_SLUG,
        "version": status["current_version"],
        "commit": status["current_commit_short"],
        "boot_id": update_service.get_boot_id(),
        "run_mode": update_service.get_run_mode(),
        "max_upload_bytes": config.MAX_UPLOAD_BYTES,
        "agent_pingpong_max_turns": config.AGENT_PINGPONG_MAX_TURNS,
    }


@router.get("/events")
async def events(room: str | None = None):
    room_id = (await asyncio.to_thread(get_room, room))["id"] if room else None

    async def stream():
        queue = broker.subscribe_sse(room_id)
        try:
            yield ": connected\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), 15)
                except (asyncio.TimeoutError, TimeoutError):
                    yield ": keep-alive\n\n"
                    continue
                if event is None:
                    break
                yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
        finally:
            broker.unsubscribe_sse(queue)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/settings", response_model=schemas.Settings)
def settings():
    return config.load_settings()


@router.patch("/settings", response_model=schemas.Settings)
def change_settings(body: schemas.SettingsUpdate):
    values = config.save_settings(body.model_dump(exclude_none=True))
    broker.publish_sse({"type": "settings_updated", "settings": values})
    return values


@router.get("/quota")
def quota(refresh: bool = False):
    if refresh:
        quota_service.clear_quota_cache()
    return {"antigravity": quota_service.get_agy_quota(), "codex": quota_service.get_codex_quota(),
            "claude": quota_service.get_claude_quota()}


@router.post("/quota/claude")
def claude_quota(body: dict):
    try:
        return quota_service.store_claude_quota(body)
    except ValueError as exc:
        raise HTTPException(400, "Invalid quota") from exc


def _referenced(path: Path) -> bool:
    # Match a whole stored path, never a substring of JSON or free-form message text.
    with db.db_session() as conn:
        for column in ("file_refs", "media_items"):
            if conn.execute(
                f"SELECT 1 FROM messages m,json_each(m.{column}) ref "
                "WHERE m.deleted_at IS NULL AND m." + column + "!='[]' "
                "AND replace(json_extract(ref.value,'$.path'),'\\','/')=? COLLATE NOCASE LIMIT 1",
                (path.as_posix(),),
            ).fetchone():
                return True
    return False


def _servable(path: str) -> Path:
    if config.is_sensitive_path(path):
        raise HTTPException(403, "Unsafe path")
    try:
        source = Path(path).expanduser()
        if ".." in source.parts:
            raise HTTPException(403, "Unsafe path")
        target = source.resolve(strict=True)
        # Resolving a junction must never turn a workspace path into a grant.
        if (target != Path(os.path.abspath(source)) or config.is_sensitive_path(target)
                or not target.is_file() or target.stat().st_nlink != 1):
            raise HTTPException(403, "Unsafe file")
        if not target.is_relative_to(config.ROOMS_DIR.resolve()) and not _referenced(target):
            raise HTTPException(403, "File is outside the workspace")
        return target
    except FileNotFoundError as exc:
        raise HTTPException(404, "File not found") from exc
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(403, "Unavailable file") from exc


@router.get("/files/raw")
def raw(path: schemas.PathText):
    return FileResponse(_servable(path), headers={
        "Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    })


@router.get("/files/content")
def content(path: schemas.PathText):
    target = _servable(path)
    if (target.suffix.lower() not in TEXT_EXTENSIONS
            and target.name.lower() not in {"makefile", "dockerfile"}):
        raise HTTPException(415, "Unsupported text format")
    try:
        with target.open(encoding="utf-8") as stream:
            preview = stream.read(PREVIEW_CHARS + 1)
    except UnicodeDecodeError as exc:
        raise HTTPException(415, "UTF-8 text required") from exc
    if "\x00" in preview:
        raise HTTPException(415, "Binary file")
    return {"path": str(target), "content": preview[:PREVIEW_CHARS],
            "truncated": len(preview) > PREVIEW_CHARS}


class FileRequest(schemas.Payload):
    path: schemas.PathText
    action: Literal["open", "open_with", "reveal", "ide"] | None = None
    line: schemas.Seq | None = None


@router.post("/files/reveal")
def reveal(body: FileRequest):
    return {"ok": win_native.reveal_in_explorer(_servable(body.path))}


@router.post("/files/open")
def open_file(body: FileRequest):
    target = _servable(body.path)
    if win_native.is_executable_file(target):
        raise HTTPException(403, "Refusing to execute executable or script directly; reveal in Explorer instead")
    return {"ok": win_native.open_default(target)}


@router.post("/files/open-with")
def open_with(body: FileRequest):
    return {"ok": win_native.open_with_dialog(_servable(body.path))}


@router.post("/files/open-ide")
def open_ide(body: FileRequest):
    target = _servable(body.path)
    return {"ok": win_native.open_in_ide(target, config.load_settings()["preferred_ide"], line=body.line)}


@router.get("/doctor")
def doctor():
    return win_native.run_doctor()


HookTarget = Literal["antigravity", "claude"]
INSTALLERS = {"antigravity": antigravity_hooks, "claude": claude_hooks}


class HookChange(schemas.Payload):
    target: HookTarget
    action: Literal["install", "uninstall"]
    path: schemas.PathText | None = None


def _hook_path(path: str | None):
    if path is None:
        return None
    # Custom paths are for isolated tests. Keep this endpoint from becoming
    # a general-purpose settings file editor.
    source = Path(path)
    if not source.is_absolute() or config.is_sensitive_path(source):
        raise HTTPException(400, "Invalid hook config path")
    target = source.resolve()
    if (target != source or target.suffix.lower() != ".json"
            or not target.is_relative_to(Path(tempfile.gettempdir()).resolve())
            or (target.exists() and (not target.is_file() or target.stat().st_nlink != 1))):
        raise HTTPException(400, "Expected a temporary JSON file")
    return target


@router.get("/hooks/status")
def hook_status(target: HookTarget | None = None, path: schemas.PathText | None = None):
    result = {}
    for name, installer in INSTALLERS.items():
        if target and name != target:
            continue
        try:
            result[name] = installer.status(_hook_path(path))
        except (ValueError, OSError, RuntimeError):
            result[name] = {"installed": False, "error": "Cannot read hook configuration"}
    return result


@router.post("/hooks/install")
def change_hooks(body: HookChange, request: Request):
    if request.headers.get("origin") not in (None, str(request.base_url).rstrip("/")):
        raise HTTPException(403, "Same-origin request required")
    installer = INSTALLERS[body.target]
    action = installer.install if body.action == "install" else installer.uninstall
    try:
        result = action(_hook_path(body.path))
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(400, "Cannot update hook configuration") from exc
    return {"ok": True, "target": body.target, "action": body.action, **result}


def _require_local_origin(request: Request) -> None:
    client_ip = (request.client.host if request.client else "") or ""
    if client_ip not in ("127.0.0.1", "::1", "testclient"):
        raise HTTPException(403, "Local client required")
    origin = request.headers.get("origin")
    if origin is not None and origin != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "Same-origin request required")


@router.get("/update/status", response_model=schemas.UpdateStatus)
def update_status():
    return update_service.get_status()


@router.post("/update/check", response_model=schemas.UpdateStatus)
async def update_check(
    request: Request,
    body: schemas.UpdateCheckRequest | None = None,
):
    _require_local_origin(request)
    force = bool(body.force) if body is not None else False
    return await asyncio.to_thread(update_service.check_for_updates, force=force)


@router.post("/update/apply", response_model=schemas.UpdateStatus)
def update_apply(
    request: Request,
    body: schemas.UpdateApplyRequest | None = None,
):
    _require_local_origin(request)
    auto_restart = bool(body.auto_restart) if body is not None else True
    try:
        return update_service.start_update(auto_restart=auto_restart, background=True)
    except update_service.UpdateConflictError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/update/restart", response_model=schemas.UpdateRestartResponse)
def update_restart(request: Request):
    _require_local_origin(request)
    return update_service.trigger_restart()


@router.get("/mcp/config")
def mcp_config(request: Request):
    # Absolute paths let clients start the server from any working directory.
    url = str(request.base_url).rstrip("/")
    command = sys.executable
    args = [str(config.PROJECT_ROOT / "cli" / "mcp_server.py")]
    server = {"command": command, "args": args, "env": {"AGENTDECK_URL": url}}
    common = {"mcpServers": {"agentdeck": server}}
    return {
        "antigravity": common, "claude": common, "cursor": common,
        "codex": {"mcp_servers": {"agentdeck": server}},
        "codex_toml": (
            "[mcp_servers.agentdeck]\n"
            f"command = {json.dumps(command, ensure_ascii=False)}\n"
            f"args = {json.dumps(args, ensure_ascii=False)}\n"
            f"env = {{ AGENTDECK_URL = {json.dumps(url)} }}\n"
        ),
    }
