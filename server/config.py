"""Local settings, room workspaces and file access boundaries."""

from __future__ import annotations

import json
import ntpath
import os
import re
import tempfile
import threading
import time
from pathlib import Path

def _app_version(project_root: Path) -> str:
    """Read static [project].version from pyproject.toml using Python 3.10 stdlib."""
    try:
        in_project = False
        with (project_root / "pyproject.toml").open(encoding="utf-8") as stream:
            for line in stream:
                stripped = line.partition("#")[0].strip()
                if stripped.startswith("["):
                    in_project = stripped == "[project]"
                    continue
                if in_project:
                    match = re.fullmatch(r"""version\s*=\s*(['"])([^'"]+)\1""", stripped)
                    if match:
                        return match[2]
    except (OSError, UnicodeError):
        pass
    return "0.1.0"


def _default_db_path(data_dir: Path) -> Path:
    preferred = data_dir / "agentdeck.db"
    legacy = data_dir / "crosstalk.db"
    return legacy if not preferred.exists() and legacy.exists() else preferred


PROJECT_ROOT = Path(__file__).resolve().parents[1]
APP_VERSION = _app_version(PROJECT_ROOT)
DATA_DIR = Path(
    os.environ.get("AGENTDECK_DATA_DIR")
    or os.environ.get("CROSSTALK_DATA_DIR")
    or PROJECT_ROOT / "data"
)
DB_PATH = Path(
    os.environ.get("AGENTDECK_DB_PATH")
    or os.environ.get("CROSSTALK_DB_PATH")
    or _default_db_path(DATA_DIR)
)
SETTINGS_PATH = DATA_DIR / "settings.json"
UPDATE_STATE_PATH = DATA_DIR / "update-state.json"
ROOMS_DIR = Path(
    os.environ.get("AGENTDECK_ROOMS_DIR")
    or os.environ.get("CROSSTALK_ROOMS_DIR")
    or PROJECT_ROOT / "rooms"
)
WEB_DIST_DIR = PROJECT_ROOT / "web" / "dist"
MAX_MESSAGE_CHARS = 4000
DEFAULT_BOARD_MAX_CHARS = 600
MAX_UPLOAD_BYTES = max(1024, int(os.environ.get("AGENTDECK_MAX_UPLOAD_BYTES") or str(25 * 1024 * 1024)))
AGENT_PINGPONG_MAX_TURNS = max(2, int(os.environ.get("AGENTDECK_PINGPONG_MAX_TURNS") or "8"))
DEFAULT_SETTINGS = {
    "auth_mode": "strict",
    "unlock_ttl_minutes": 30,
    "theme": "dark",
    "language": "zh",
    "default_timezone": "local",
    "preferred_ide": "auto",
    "toast_enabled": True,
    "human_mention_alerts_enabled": True,
    "auto_check_updates": True,
}
_settings_lock = threading.RLock()


def _known_settings(values: dict) -> dict:
    return {
        key: values[key] for key, default in DEFAULT_SETTINGS.items()
        if type(values.get(key)) is type(default)
    }


def load_settings() -> dict:
    with _settings_lock:
        try:
            with SETTINGS_PATH.open(encoding="utf-8") as stream:
                saved = json.load(stream)
        except (FileNotFoundError, ValueError):
            saved = {}
        merged = {**DEFAULT_SETTINGS, **_known_settings(saved if isinstance(saved, dict) else {})}
        ttl = merged.get("unlock_ttl_minutes", DEFAULT_SETTINGS["unlock_ttl_minutes"])
        merged["unlock_ttl_minutes"] = max(1, min(1440, int(ttl)))
        return merged


def save_settings(settings: dict) -> dict:
    """Merge preferences and atomically replace the file, even on Windows."""
    with _settings_lock:
        values = {**load_settings(), **_known_settings(settings)}
        values["unlock_ttl_minutes"] = max(1, min(1440, int(values["unlock_ttl_minutes"])))
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp = tempfile.NamedTemporaryFile(
            mode="w", dir=SETTINGS_PATH.parent, encoding="utf-8", delete=False
        )
        try:
            with temp:
                json.dump(values, temp, indent=2, ensure_ascii=False)
                temp.flush()
                os.fsync(temp.fileno())
            for attempt in range(6):
                try:
                    os.replace(temp.name, SETTINGS_PATH)
                    return values
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.025 * 2**attempt)
        finally:
            Path(temp.name).unlink(missing_ok=True)


_DEVICE = re.compile(
    r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])", re.I
)
_PRIVATE_COMPONENTS = {".ssh", ".codex", ".gemini", ".claude", ".aws", ".gnupg", ".git"}


def unsafe_path_syntax(path: str) -> bool:
    """Check the original spelling before Windows normalizes device names or dots."""
    name = path.replace("/", "\\")
    if not name or name.startswith(("\\\\", "\\??\\")) or re.search(r'[\x00-\x1f<>|"*?]', name):
        return True
    if re.match(r"^[a-zA-Z]:\\", name):
        name = name[2:]
    if ":" in name:
        return True
    for part in name.split("\\"):
        if part in ("", ".", ".."):
            continue
        if part.endswith((".", " ")) or _DEVICE.fullmatch(part.split(".")[0].rstrip()):
            return True
    return False


def _normalized(path: str) -> str:
    return ntpath.normpath(os.path.normcase(path)).casefold()


def _private_components(path: str) -> bool:
    parts = _normalized(path).split("\\")
    if any(p in _PRIVATE_COMPONENTS or p.startswith(".env") for p in parts):
        return True
    return any(
        parts[i] == "appdata" and parts[i + 1] in ("local", "roaming")
        and parts[i + 2:i + 4] == ["microsoft", "credentials"]
        for i in range(len(parts) - 3)
    )


def is_sensitive_path(path: str | os.PathLike[str]) -> bool:
    """Check both the supplied path and its destination after junction resolution."""
    try:
        raw = os.fspath(path)
        if unsafe_path_syntax(raw):
            return True
        raw = re.sub(r"^/mnt/([a-zA-Z])/", r"\1:/", raw, flags=re.I)
        expanded = os.path.expanduser(raw)
        if unsafe_path_syntax(expanded) or _private_components(expanded):
            return True
        roots = (DATA_DIR, DB_PATH, os.environ.get("SystemRoot") or r"C:\Windows")
        blocked = {
            _normalized(candidate)
            for root in roots
            for candidate in (os.path.abspath(root), os.path.realpath(root))
        }
        for name in (os.path.abspath(expanded), os.path.realpath(expanded)):
            if unsafe_path_syntax(name) or _private_components(name):
                return True
            normalized = _normalized(name)
            if any(normalized == root or normalized.startswith(root + "\\") for root in blocked):
                return True
        return False
    except (OSError, ValueError, TypeError):
        return True


def _valid_slug(slug: str) -> bool:
    return bool(re.fullmatch(r"[\w-]{1,80}", slug)) and not unsafe_path_syntax(slug)


_handle = (
    os.environ.get("AGENTDECK_HUMAN_HANDLE")
    or os.environ.get("CROSSTALK_HUMAN_HANDLE")
    or ""
).strip().lstrip("@")
HUMAN_HANDLE = (
    _handle
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", _handle) and _handle.lower() != "all"
    else "Human"
)
_slug = (
    os.environ.get("AGENTDECK_DEFAULT_ROOM_SLUG")
    or os.environ.get("CROSSTALK_DEFAULT_ROOM_SLUG")
    or ""
).strip()
DEFAULT_ROOM_SLUG = _slug if _valid_slug(_slug) else "general"


def ensure_room_workspace(slug: str = DEFAULT_ROOM_SLUG) -> Path:
    if not _valid_slug(slug):
        raise ValueError("Invalid room slug")
    root = ROOMS_DIR.resolve()
    workspace = root / slug
    if workspace.resolve().parent != root or is_sensitive_path(workspace):
        raise ValueError("Unsafe room workspace")
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def classify_media_ext(path: str | os.PathLike[str]) -> str:
    name = os.fspath(path).lower()
    ext = ntpath.splitext(name)[1] or name
    ext = ext.lstrip(".")
    if ext in {"png", "jpg", "jpeg", "gif", "webp", "bmp", "avif"}:
        return "image"
    if ext in {"mp4", "webm", "mov", "mkv", "avi"}:
        return "video"
    if ext in {"mp3", "wav", "ogg", "m4a", "flac", "aac"}:
        return "audio"
    return "file"
