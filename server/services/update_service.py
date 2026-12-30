"""Self-update checks, hardened Git/ZIP installation, and process cold-restart handoff."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import ntpath
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import config
from ..events import broker
from . import win_native

DEFAULT_REPO = "thule-xero-frost/AgentDeck"
DEFAULT_BRANCH = "main"
RESTART_EXIT_CODE = 75

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,100}$")
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_ALLOWED_GITHUB_HOSTS = frozenset({
    "api.github.com",
    "github.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
})

CACHE_TTL_SECONDS = 900.0
HTTP_TIMEOUT_SECONDS = 8.0
DOWNLOAD_TIMEOUT_SECONDS = 60.0
MAX_ZIP_BYTES = 64 * 1024 * 1024
MAX_EXTRACTED_BYTES = 200 * 1024 * 1024
MAX_ZIP_FILES = 5000
MAX_LOG_LINES = 80
AUTO_CHECK_INITIAL_DELAY = 12.0
AUTO_CHECK_INTERVAL = 6 * 3600.0

_PROTECTED_TOP = frozenset({
    "data",
    "rooms",
    ".venv",
    ".git",
    "visual_previews",
    "__pycache__",
    ".pytest_cache",
})
_PROTECTED_REL_PREFIXES = (
    ("web", "node_modules"),
    ("web", "dist"),
)

BOOT_ID = secrets.token_hex(12)


class UpdateConflictError(RuntimeError):
    """Raised when an update or restart is already running."""


_state_lock = threading.RLock()
_update_lock = threading.Lock()
_restart_lock = threading.Lock()
_run_mode = "external"
_restart_handler: Callable[[], None] | None = None
_status_cache: dict[str, Any] = {}
_checker_stop = threading.Event()
_checker_thread: threading.Thread | None = None


def get_boot_id() -> str:
    with _state_lock:
        return BOOT_ID


def rotate_boot_id() -> str:
    global BOOT_ID
    with _state_lock:
        BOOT_ID = secrets.token_hex(12)
        return BOOT_ID


def get_run_mode() -> str:
    with _restart_lock:
        return _run_mode


def can_restart() -> bool:
    with _restart_lock:
        return _restart_handler is not None


def register_restart_handler(run_mode: str, handler: Callable[[], None] | None) -> None:
    global _run_mode, _restart_handler
    with _restart_lock:
        _run_mode = run_mode if handler is not None else "external"
        _restart_handler = handler


def reset_runtime_state() -> None:
    """Clear in-memory update cache (intended for isolated tests)."""
    with _state_lock:
        _status_cache.clear()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _configured_repo() -> str:
    raw = (os.environ.get("AGENTDECK_UPDATE_REPO") or "").strip()
    if raw and _REPO_RE.fullmatch(raw):
        return raw
    return DEFAULT_REPO


def _validate_branch_name(branch: str) -> str:
    value = (branch or "").strip()
    if (
        not value
        or value.startswith("-")
        or value.startswith("/")
        or value.endswith("/")
        or value.endswith(".lock")
        or ".." in value
        or "//" in value
        or not _BRANCH_RE.fullmatch(value)
    ):
        raise ValueError("Invalid branch name")
    return value


def _configured_branch() -> str:
    raw = (os.environ.get("AGENTDECK_UPDATE_BRANCH") or "").strip()
    if raw:
        try:
            return _validate_branch_name(raw)
        except ValueError:
            return DEFAULT_BRANCH
    return DEFAULT_BRANCH


def _project_root() -> Path:
    return config.PROJECT_ROOT


def _state_file_path() -> Path:
    return config.DATA_DIR / "update-state.json"


def _load_persisted_state() -> dict[str, Any]:
    path = _state_file_path()
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _save_persisted_state(patch: dict[str, Any]) -> dict[str, Any]:
    path = _state_file_path()
    with _state_lock:
        merged = {**_load_persisted_state(), **patch}
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, encoding="utf-8", delete=False
        )
        try:
            with temp:
                json.dump(merged, temp, indent=2, ensure_ascii=False)
                temp.flush()
                os.fsync(temp.fileno())
            for attempt in range(6):
                try:
                    os.replace(temp.name, path)
                    return merged
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.025 * 2**attempt)
        finally:
            Path(temp.name).unlink(missing_ok=True)
    return merged


def _validate_github_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme.lower() != "https"
        or host not in _ALLOWED_GITHUB_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
    ):
        raise ValueError(f"Blocked non-allowlisted update URL host: {host or parsed.scheme}")
    return url


class _SafeGitHubRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_github_url(resolved)
        redirected = super().redirect_request(req, fp, code, msg, headers, resolved)
        if redirected is not None:
            old_host = (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
            new_host = (urllib.parse.urlsplit(resolved).hostname or "").lower()
            if old_host != new_host:
                redirected.remove_header("If-none-match")
                redirected.remove_header("Authorization")
        return redirected


def _build_github_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_SafeGitHubRedirectHandler())


def _github_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    version = config._app_version(_project_root())
    headers = {
        "User-Agent": f"AgentDeck/{version}",
        "Accept": "application/vnd.github+json",
    }
    if extra:
        headers.update(extra)
    return headers


def find_git_exe() -> str | None:
    """Locate git.exe safely without invoking a command shell."""
    if "AGENTDECK_GIT_BIN" in os.environ:
        override = os.environ["AGENTDECK_GIT_BIN"].strip()
        if not override:
            return None
        p = Path(override)
        if p.is_file():
            return str(p)
        found = shutil.which(override)
        return found if found and os.path.isabs(found) else None

    for name in ("git.exe", "git"):
        found = shutil.which(name)
        if found and os.path.isabs(found):
            return found

    if sys.platform == "win32":
        candidates: list[Path] = []
        for env_key, rel in (
            ("ProgramFiles", r"Git\cmd\git.exe"),
            ("ProgramFiles", r"Git\bin\git.exe"),
            ("ProgramFiles(x86)", r"Git\cmd\git.exe"),
            ("LOCALAPPDATA", r"Programs\Git\cmd\git.exe"),
        ):
            base = os.environ.get(env_key)
            if base:
                candidates.append(Path(base) / rel)
        for p in candidates:
            if p.is_file():
                return str(p)
        for drive in ("C:", "D:"):
            vs_root = Path(f"{drive}\\Program Files\\Microsoft Visual Studio")
            if vs_root.is_dir():
                for hit in vs_root.glob(
                    "*/*/Common7/IDE/CommonExtensions/Microsoft/TeamFoundation/Team Explorer/Git/cmd/git.exe"
                ):
                    if hit.is_file():
                        return str(hit)
    return None


def find_npm_cmd() -> list[str]:
    """Resolve npm to a direct [node.exe, npm-cli.js] argv prefix (no cmd.exe)."""
    if "AGENTDECK_NPM_BIN" in os.environ:
        override = os.environ["AGENTDECK_NPM_BIN"].strip()
        if not override:
            return []
        p = Path(override)
        if p.name.lower() == "npm-prefix.js" or p.suffix.lower() in (".cmd", ".ps1", ".bat"):
            return []
        if p.is_file():
            if p.suffix.lower() in (".js", ".cjs", ".mjs"):
                node = _find_node_exe(p.parent)
                return [node, str(p)] if node else []
            return [str(p)]
        return []

    resolved = win_native.resolve_win_cli("npm")
    if len(resolved) == 1 and Path(resolved[0]).suffix.lower() in ("", ".exe"):
        return resolved
    if (len(resolved) == 2 and Path(resolved[0]).name.lower() in ("node", "node.exe")
            and Path(resolved[1]).name.lower() == "npm-cli.js"):
        return resolved

    node = _find_node_exe()
    if node:
        node_dir = Path(node).parent
        for rel in (
            Path("node_modules") / "npm" / "bin" / "npm-cli.js",
            Path("..") / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js",
        ):
            cli = (node_dir / rel).resolve()
            if cli.is_file():
                return [node, str(cli)]
    return []


def _find_node_exe(hint_dir: Path | None = None) -> str | None:
    if hint_dir is not None:
        local = hint_dir / ("node.exe" if sys.platform == "win32" else "node")
        if local.is_file():
            return str(local)
    for name in ("node.exe", "node"):
        found = shutil.which(name)
        if found and os.path.isabs(found) and Path(found).name.lower() in ("node", "node.exe"):
            return found
    if sys.platform == "win32":
        for env_key, rel in (
            ("ProgramFiles", r"nodejs\node.exe"),
            ("ProgramFiles(x86)", r"nodejs\node.exe"),
            ("LOCALAPPDATA", r"Programs\nodejs\node.exe"),
        ):
            base = os.environ.get(env_key)
            if base:
                candidate = Path(base) / rel
                if candidate.is_file():
                    return str(candidate)
    return None


def _run_subprocess(
    argv: list[str], *, cwd: Path, timeout: float = 45.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        **win_native.subprocess_options(argv),
    )


def _norm_win(path: str | Path) -> str:
    return ntpath.normpath(os.path.normcase(os.fspath(path))).casefold()


def _is_protected_rel(rel_posix: str) -> bool:
    parts = [p for p in rel_posix.replace("\\", "/").split("/") if p and p != "."]
    if not parts:
        return True
    lower = [p.lower() for p in parts]
    if lower[0] in _PROTECTED_TOP:
        return True
    if any(part.startswith(".env") for part in lower):
        return True
    for prefix in _PROTECTED_REL_PREFIXES:
        if tuple(lower[: len(prefix)]) == prefix:
            return True
    return False


def _protected_absolute_roots() -> set[str]:
    roots = set()
    for path in (config.DATA_DIR, config.DB_PATH, config.ROOMS_DIR):
        for candidate in (os.path.abspath(path), os.path.realpath(path)):
            roots.add(_norm_win(candidate))
    return roots


def _is_under_protected_root(target: Path, protected_roots: set[str]) -> bool:
    for candidate in (os.path.abspath(target), os.path.realpath(target)):
        norm = _norm_win(candidate)
        if any(norm == root or norm.startswith(root + "\\") for root in protected_roots):
            return True
    return False


def _git_head_and_branch(git_exe: str, root: Path) -> tuple[str | None, str]:
    commit = None
    branch = _configured_branch()
    res = _run_subprocess([git_exe, "rev-parse", "HEAD"], cwd=root, timeout=8.0)
    if res.returncode == 0:
        out = res.stdout.strip()
        if _COMMIT_RE.fullmatch(out):
            commit = out.lower()
    br = _run_subprocess([git_exe, "rev-parse", "--abbrev-ref", "HEAD"], cwd=root, timeout=8.0)
    if br.returncode == 0:
        name = br.stdout.strip()
        if name and name != "HEAD":
            try:
                branch = _validate_branch_name(name)
            except ValueError:
                pass
    return commit, branch


def _git_dirty_files(git_exe: str, root: Path) -> list[str]:
    res = _run_subprocess(
        [git_exe, "status", "--porcelain", "--untracked-files=normal"], cwd=root, timeout=12.0
    )
    if res.returncode != 0:
        return ["<git status failed>"]
    dirty: list[str] = []
    for raw_line in res.stdout.splitlines():
        if len(raw_line) < 4:
            continue
        rel = raw_line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        rel = rel.strip('"')
        if not _is_protected_rel(rel):
            dirty.append(rel)
    return dirty


def _short_sha(sha: str | None) -> str | None:
    return sha[:7] if sha else None


def _compute_update_flags(
    install_mode: str, current_commit: str | None, latest_commit: str | None
) -> tuple[bool, bool]:
    if not latest_commit:
        return False, False
    if current_commit:
        return current_commit.lower() != latest_commit.lower(), False
    if install_mode == "zip":
        return True, True
    return False, False


def _build_snapshot(base: dict[str, Any] | None = None) -> dict[str, Any]:
    root = _project_root()
    persisted = _load_persisted_state()
    git_exe = find_git_exe()
    npm_cmd = find_npm_cmd()
    has_git = (root / ".git").exists() and bool(git_exe)
    install_mode = "git" if has_git else "zip"
    repo = _configured_repo()
    branch = _configured_branch()
    current_commit: str | None = None
    if has_git and git_exe:
        current_commit, branch = _git_head_and_branch(git_exe, root)
    else:
        saved_commit = persisted.get("installed_commit")
        if isinstance(saved_commit, str) and _COMMIT_RE.fullmatch(saved_commit):
            current_commit = saved_commit.lower()

    source = dict(base or {})
    latest_commit = source.get("latest_commit") or persisted.get("latest_commit")
    if not (isinstance(latest_commit, str) and _COMMIT_RE.fullmatch(latest_commit)):
        latest_commit = None
    else:
        latest_commit = latest_commit.lower()

    update_available, needs_baseline = _compute_update_flags(
        install_mode, current_commit, latest_commit
    )
    state = source.get("state")
    if not state:
        if latest_commit:
            state = "available" if update_available else "up_to_date"
        else:
            state = "idle"
    elif state in ("up_to_date", "available"):
        state = "available" if update_available else "up_to_date"

    settings = config.load_settings()
    release_url = source.get("release_url") or persisted.get("release_url")
    if not release_url and latest_commit:
        release_url = f"https://github.com/{repo}/commit/{latest_commit}"
    elif current_commit and latest_commit and current_commit != latest_commit:
        release_url = f"https://github.com/{repo}/compare/{current_commit[:7]}...{latest_commit[:7]}"

    return {
        "state": state,
        "repo": repo,
        "branch": branch,
        "install_mode": install_mode,
        "current_version": config._app_version(root),
        "current_commit": current_commit,
        "current_commit_short": _short_sha(current_commit),
        "latest_commit": latest_commit,
        "latest_commit_short": _short_sha(latest_commit),
        "latest_message": source.get("latest_message") or persisted.get("latest_message"),
        "published_at": source.get("published_at") or persisted.get("published_at"),
        "release_url": release_url,
        "update_available": update_available,
        "needs_baseline": needs_baseline,
        "can_self_update": True,
        "can_restart": can_restart(),
        "run_mode": get_run_mode(),
        "git_available": bool(git_exe),
        "npm_available": bool(npm_cmd),
        "checked_at": source.get("checked_at") or persisted.get("checked_at"),
        "retry_after": source.get("retry_after"),
        "step": source.get("step"),
        "progress": int(source.get("progress", 0)),
        "logs": list(source.get("logs", []))[-MAX_LOG_LINES:],
        "error": source.get("error"),
        "dirty_files": list(source.get("dirty_files", [])),
        "auto_check_updates": bool(settings.get("auto_check_updates", True)),
    }


def _broadcast(snapshot: dict[str, Any]) -> None:
    try:
        broker.publish_sse({"type": "update_status", "status": snapshot}, room_id=None)
    except RuntimeError:
        pass


def _update_cache(patch: dict[str, Any], *, broadcast: bool = True) -> dict[str, Any]:
    with _state_lock:
        merged = {**_status_cache, **patch}
        snapshot = _build_snapshot(merged)
        _status_cache.clear()
        _status_cache.update(snapshot)
    if broadcast:
        _broadcast(snapshot)
    return copy.deepcopy(snapshot)


def _append_log(message: str, *, step: str | None = None, progress: int | None = None) -> dict[str, Any]:
    with _state_lock:
        logs = list(_status_cache.get("logs", []))
        logs.append(message[:400])
        if len(logs) > MAX_LOG_LINES:
            logs = logs[-MAX_LOG_LINES:]
        patch: dict[str, Any] = {"logs": logs}
        if step is not None:
            patch["step"] = step
        if progress is not None:
            patch["progress"] = max(0, min(100, int(progress)))
    return _update_cache(patch, broadcast=True)


def get_status() -> dict[str, Any]:
    """Return cached update status immediately without making network requests."""
    with _state_lock:
        snapshot = _build_snapshot(_status_cache)
        _status_cache.clear()
        _status_cache.update(snapshot)
        return copy.deepcopy(snapshot)


def _parse_retry_after(headers: Any, now: float) -> int:
    if headers is None:
        return 300
    raw_retry = headers.get("Retry-After")
    if raw_retry:
        try:
            return max(30, min(3600, int(float(raw_retry))))
        except ValueError:
            pass
    raw_reset = headers.get("X-RateLimit-Reset")
    if raw_reset:
        try:
            delta = int(math.ceil(float(raw_reset) - now))
            return max(30, min(3600, delta))
        except ValueError:
            pass
    return 300


def check_for_updates(*, force: bool = False, _allow_during_update: bool = False) -> dict[str, Any]:
    """Check GitHub for latest commit with ETag, TTL cache, and offline/rate-limit resilience."""
    with _state_lock:
        if not _allow_during_update and _status_cache.get("state") in ("updating", "restarting"):
            return copy.deepcopy(_status_cache)

    persisted = _load_persisted_state()
    now = time.time()
    rate_until = float(persisted.get("rate_limit_until") or 0)
    if now < rate_until:
        retry_after = max(1, int(math.ceil(rate_until - now)))
        return _update_cache({
            "state": "rate_limited",
            "retry_after": retry_after,
            "error": "GitHub API rate limit reached; retry later",
        })

    checked_ts = float(persisted.get("checked_ts") or 0)
    if not force and persisted.get("latest_commit") and (now - checked_ts) < CACHE_TTL_SECONDS:
        return _update_cache({"error": None, "retry_after": None}, broadcast=False)

    current = get_status()
    repo = current["repo"]
    branch = _validate_branch_name(current["branch"])
    url = _validate_github_url(
        f"https://api.github.com/repos/{repo}/commits/{urllib.parse.quote(branch, safe='/')}"
    )
    extra_headers: dict[str, str] = {}
    etag = persisted.get("etag")
    if isinstance(etag, str) and etag and persisted.get("latest_commit"):
        extra_headers["If-None-Match"] = etag

    req = urllib.request.Request(url, headers=_github_headers(extra_headers), method="GET")
    opener = _build_github_opener()
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            raw = resp.read(2 * 1024 * 1024)
            payload = json.loads(raw.decode("utf-8", errors="replace"))
            sha = str(payload.get("sha") or "").strip().lower()
            if not _COMMIT_RE.fullmatch(sha):
                raise ValueError("Invalid commit SHA from GitHub")
            commit_obj = payload.get("commit") if isinstance(payload.get("commit"), dict) else {}
            message = str(commit_obj.get("message") or "").splitlines()[0].strip()[:160]
            committer = commit_obj.get("committer") or commit_obj.get("author") or {}
            published_at = str(committer.get("date") or "") or None
            html_url = str(payload.get("html_url") or "") or None
            new_etag = resp.headers.get("ETag") if resp.headers else None
            checked_at = _utc_now_iso()
            _save_persisted_state({
                "latest_commit": sha,
                "latest_message": message or None,
                "published_at": published_at,
                "release_url": html_url,
                "etag": new_etag,
                "checked_at": checked_at,
                "checked_ts": now,
                "rate_limit_until": 0,
            })
            return _update_cache({
                "state": "available",
                "latest_commit": sha,
                "latest_message": message or None,
                "published_at": published_at,
                "release_url": html_url,
                "checked_at": checked_at,
                "retry_after": None,
                "error": None,
            })
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            checked_at = _utc_now_iso()
            _save_persisted_state({
                "checked_at": checked_at,
                "checked_ts": now,
                "rate_limit_until": 0,
            })
            return _update_cache({
                "state": "available",
                "checked_at": checked_at,
                "retry_after": None,
                "error": None,
            })
        if exc.code in (403, 429):
            retry_after = _parse_retry_after(exc.headers, now)
            _save_persisted_state({"rate_limit_until": now + retry_after})
            return _update_cache({
                "state": "rate_limited",
                "retry_after": retry_after,
                "error": f"GitHub API rate limit reached (HTTP {exc.code})",
            })
        return _update_cache({
            "state": "error",
            "retry_after": None,
            "error": f"Update check failed (HTTP {exc.code})",
        })
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return _update_cache({
            "state": "offline",
            "retry_after": None,
            "error": f"Network unavailable: {type(exc).__name__}",
        })
    except ValueError as exc:
        return _update_cache({
            "state": "error",
            "retry_after": None,
            "error": str(exc)[:200],
        })


def _download_zipball(repo: str, branch: str, dest_zip: Path) -> None:
    safe_branch = _validate_branch_name(branch)
    url = _validate_github_url(
        f"https://api.github.com/repos/{repo}/zipball/{urllib.parse.quote(safe_branch, safe='/')}"
    )
    req = urllib.request.Request(url, headers=_github_headers(), method="GET")
    opener = _build_github_opener()
    total = 0
    with opener.open(req, timeout=DOWNLOAD_TIMEOUT_SECONDS) as resp, dest_zip.open("wb") as out:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_ZIP_BYTES:
                raise ValueError("Update archive exceeds maximum allowed size")
            out.write(chunk)


def _safe_extract_zip(zip_path: Path, stage_dir: Path) -> Path:
    """Extract a GitHub zipball into stage_dir with strict Zip-Slip, symlink, and size checks."""
    stage_resolved = stage_dir.resolve()
    total_bytes = 0
    file_count = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError("Empty update archive")
        if len(infos) > MAX_ZIP_FILES:
            raise ValueError("Update archive contains too many entries")

        # Determine single GitHub top-level wrapper folder (e.g. owner-repo-sha/)
        top_names = set()
        for info in infos:
            raw_name = info.filename.replace("\\", "/")
            if raw_name.startswith("/") or re.match(r"^[A-Za-z]:", raw_name):
                raise ValueError(f"Unsafe absolute archive path: {info.filename}")
            parts = [p for p in raw_name.split("/") if p]
            if not parts:
                continue
            top_names.add(parts[0])
        strip_prefix = next(iter(top_names)) if len(top_names) == 1 else None

        for info in infos:
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise ValueError(f"Symlinks are forbidden in update archive: {info.filename}")

            raw_name = info.filename.replace("\\", "/")
            if raw_name.startswith("/") or re.match(r"^[A-Za-z]:", raw_name):
                raise ValueError(f"Unsafe archive path: {info.filename}")
            parts = [p for p in raw_name.split("/") if p]
            if not parts:
                continue
            if strip_prefix and parts[0] == strip_prefix:
                parts = parts[1:]
                if not parts:
                    continue
            if any(p in (".", "..") for p in parts):
                raise ValueError(f"Path traversal in archive: {info.filename}")

            rel_posix = "/".join(parts)
            if config.unsafe_path_syntax(rel_posix):
                raise ValueError(f"Unsafe Windows path in archive: {rel_posix}")

            dest = (stage_resolved / Path(*parts)).resolve()
            if not dest.is_relative_to(stage_resolved):
                raise ValueError(f"Archive path escapes staging root: {rel_posix}")

            if info.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                continue

            file_count += 1
            if file_count > MAX_ZIP_FILES:
                raise ValueError("Update archive exceeds maximum file count")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, dest.open("wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > MAX_EXTRACTED_BYTES:
                        raise ValueError("Update archive exceeds maximum extracted size")
                    dst.write(chunk)
    return stage_resolved


def _copy_file_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(dir=dst.parent, delete=False)
    temp_path = Path(temp.name)
    try:
        with src.open("rb") as reader, temp:
            shutil.copyfileobj(reader, temp, length=65536)
            temp.flush()
        for attempt in range(5):
            try:
                os.replace(temp_path, dst)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        temp_path.unlink(missing_ok=True)


def _overlay_tree(stage_root: Path, project_root: Path) -> int:
    """Copy staged files into project_root while strictly protecting user data & runtime dirs."""
    protected_roots = _protected_absolute_roots()
    root_resolved = project_root.resolve()
    copied = 0
    for dirpath, dirnames, filenames in os.walk(stage_root, topdown=True, followlinks=False):
        rel_dir = Path(dirpath).relative_to(stage_root)
        # Prune protected subdirectories early
        kept_dirs = []
        for name in dirnames:
            rel_posix = (rel_dir / name).as_posix()
            dst_dir = project_root / rel_dir / name
            if _is_protected_rel(rel_posix) or _is_under_protected_root(dst_dir, protected_roots):
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs

        for fname in filenames:
            rel_file = rel_dir / fname
            rel_posix = rel_file.as_posix()
            if _is_protected_rel(rel_posix):
                continue
            dst_file = (project_root / rel_file).resolve()
            if not dst_file.is_relative_to(root_resolved):
                raise ValueError(f"Destination escapes project root: {rel_posix}")
            if _is_under_protected_root(dst_file, protected_roots):
                continue
            _copy_file_atomic(Path(dirpath) / fname, dst_file)
            copied += 1
    return copied


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _iter_web_source_files(project_root: Path) -> Iterator[Path]:
    web = project_root / "web"
    names = ("package.json", "package-lock.json", "index.html", "vite.config.ts", "tsconfig.json")
    paths = [web / name for name in names]
    for directory in (web / "src", web / "public"):
        paths.extend(directory.rglob("*"))
    for path in sorted(paths, key=lambda p: p.relative_to(project_root).as_posix()):
        if not path.is_symlink() and path.is_file():
            yield path


def compute_web_source_hash(project_root: Path) -> str | None:
    """Fingerprint the build inputs independently of the install path and timestamps."""
    digest = hashlib.sha256()
    try:
        if not (project_root / "web" / "package.json").is_file():
            return None
        for path in _iter_web_source_files(project_root):
            digest.update(path.relative_to(project_root).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.stat().st_size.to_bytes(8, "big"))
            with path.open("rb") as stream:
                while chunk := stream.read(65536):
                    digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def is_web_dist_stale(project_root: Path) -> bool:
    web = project_root / "web"
    if not (web / "package.json").is_file():
        return False
    index = web / "dist" / "index.html"
    if not index.is_file():
        return True
    saved_hash = _load_persisted_state().get("web_dist_source_hash")
    if saved_hash:
        return saved_hash != compute_web_source_hash(project_root)

    # Older installations have no fingerprint until their first successful rebuild.
    index_mtime = index.stat().st_mtime
    return any(path.stat().st_mtime > index_mtime for path in _iter_web_source_files(project_root))


def _rebuild_web_dist(project_root: Path, lock_before: str | None) -> tuple[bool, str]:
    """Rebuild web/dist with automatic backup and rollback on failure."""
    web_dir = project_root / "web"
    if not (web_dir / "package.json").is_file():
        return True, "No web/package.json found; skipped Web UI build."

    npm_cmd = find_npm_cmd()
    dist_dir = web_dir / "dist"
    index = dist_dir / "index.html"
    if not npm_cmd:
        if index.is_file():
            return True, "npm not found; kept existing web/dist."
        return False, "npm not found and web/dist is missing."

    with tempfile.TemporaryDirectory(prefix="agentdeck_dist_bak_") as bak_tmp:
        backup_dir = Path(bak_tmp) / "dist"
        had_dist = dist_dir.is_dir()
        if had_dist:
            shutil.copytree(dist_dir, backup_dir)

        def _restore_dist() -> None:
            if not had_dist:
                # A failed first build must not expose a partial UI through the live mount.
                index.unlink(missing_ok=True)
                return
            if not backup_dir.is_dir():
                return
            if dist_dir.exists():
                shutil.rmtree(dist_dir, ignore_errors=True)
            shutil.copytree(backup_dir, dist_dir, dirs_exist_ok=True)

        lock_after = _file_sha256(web_dir / "package-lock.json")
        node_modules = web_dir / "node_modules"
        need_install = not node_modules.is_dir() or (
            lock_before is not None and lock_after != lock_before
        )
        try:
            if need_install:
                _append_log("Installing Web UI dependencies (npm install)...", step="web_build", progress=68)
                res = _run_subprocess(
                    [*npm_cmd, "install", "--no-audit", "--no-fund"], cwd=web_dir, timeout=180.0
                )
                if res.returncode != 0:
                    tail = (res.stderr or res.stdout or "").strip()[-300:]
                    raise RuntimeError(f"npm install failed: {tail or res.returncode}")
                if not node_modules.is_dir():
                    raise RuntimeError("npm install exited successfully but web/node_modules is missing")

            _append_log("Building Web UI bundle (npm run build)...", step="web_build", progress=80)
            # An exit-zero no-op must not pass by leaving the previous bundle in place.
            index.unlink(missing_ok=True)
            res = _run_subprocess([*npm_cmd, "run", "build"], cwd=web_dir, timeout=180.0)
            if res.returncode != 0:
                tail = (res.stderr or res.stdout or "").strip()[-300:]
                raise RuntimeError(f"npm run build failed: {tail or res.returncode}")
            if not index.is_file():
                raise RuntimeError("npm run build exited successfully but web/dist/index.html was not produced")
            source_hash = compute_web_source_hash(project_root)
            if source_hash is not None:
                _save_persisted_state({"web_dist_source_hash": source_hash})
            return True, "Web UI rebuilt successfully."
        except Exception as exc:
            _restore_dist()
            rollback = " (restored previous web/dist)" if had_dist else ""
            return False, f"Web UI build error{rollback}: {exc}"


def ensure_fresh_web_dist(*, reload_pause_sec: float = 1.5) -> dict[str, Any] | None:
    """Repair a stale bundle and signal open tabs to reload without restarting the server."""
    root = _project_root()
    if not is_web_dist_stale(root) or not find_npm_cmd():
        return None
    if not _update_lock.acquire(blocking=False):
        return None
    try:
        _update_cache({
            "state": "updating",
            "step": "web_build",
            "progress": 70,
            "logs": ["Web UI is missing or outdated. Rebuilding on startup..."],
            "error": None,
        })
        ok, web_msg = _rebuild_web_dist(root, None)
        if not ok:
            return _update_cache({"state": "error", "step": "web_build", "error": web_msg})

        rotate_boot_id()
        _update_cache({"state": "restarting", "step": "restarting", "progress": 100})
        if reload_pause_sec > 0:
            _checker_stop.wait(reload_pause_sec)
        return _update_cache({"state": "up_to_date", "step": None, "progress": 0, "error": None})
    except Exception as exc:
        return _update_cache({"state": "error", "step": "web_build", "error": str(exc)[:300]})
    finally:
        _update_lock.release()


def _execute_update(auto_restart: bool) -> dict[str, Any]:
    root = _project_root()
    try:
        _append_log("Running preflight checks...", step="preflight", progress=10)
        initial = get_status()
        repo = initial["repo"]
        branch = _validate_branch_name(initial["branch"])
        latest_commit = initial.get("latest_commit")
        if not latest_commit:
            checked = check_for_updates(force=True, _allow_during_update=True)
            latest_commit = checked.get("latest_commit")
            if not latest_commit:
                return _update_cache({
                    "state": "error",
                    "step": "preflight",
                    "error": checked.get("error") or "Cannot reach GitHub to resolve latest commit",
                })
            _update_cache({"state": "updating", "step": "preflight", "progress": 15})

        lock_before = _file_sha256(root / "web" / "package-lock.json")
        install_mode = initial["install_mode"]

        if install_mode == "git":
            git_exe = find_git_exe()
            if not git_exe:
                return _update_cache({
                    "state": "error",
                    "step": "preflight",
                    "error": "git executable not found",
                })
            dirty = _git_dirty_files(git_exe, root)
            if dirty:
                _append_log(f"Aborted: local uncommitted changes detected ({len(dirty)} file(s)).")
                return _update_cache({
                    "state": "error",
                    "step": "preflight",
                    "error": "dirty_worktree",
                    "dirty_files": dirty[:20],
                })
            _append_log(f"Fetching origin/{branch}...", step="git_pull", progress=30)
            fetch = _run_subprocess(
                [git_exe, "fetch", "--", "origin", branch], cwd=root, timeout=45.0
            )
            if fetch.returncode != 0:
                tail = (fetch.stderr or fetch.stdout).strip()[-300:]
                return _update_cache({
                    "state": "error",
                    "step": "git_pull",
                    "error": f"git fetch failed: {tail or fetch.returncode}",
                })
            _append_log(f"Applying fast-forward pull on {branch}...", step="git_pull", progress=50)
            pull = _run_subprocess(
                [git_exe, "pull", "--ff-only", "--", "origin", branch], cwd=root, timeout=45.0
            )
            if pull.returncode != 0:
                tail = (pull.stderr or pull.stdout).strip()[-300:]
                return _update_cache({
                    "state": "error",
                    "step": "git_pull",
                    "error": f"git pull --ff-only failed: {tail or pull.returncode}",
                })
            new_commit, _ = _git_head_and_branch(git_exe, root)
            if new_commit:
                _save_persisted_state({"latest_commit": latest_commit})
            _append_log(
                f"Repository updated to {_short_sha(new_commit) or branch}.",
                step="git_pull",
                progress=60,
            )
        else:
            _append_log(f"Downloading GitHub archive ({repo}@{branch})...", step="downloading", progress=25)
            with tempfile.TemporaryDirectory(prefix="agentdeck_zip_") as tmp_dir:
                tmp_path = Path(tmp_dir)
                zip_path = tmp_path / "update.zip"
                stage_dir = tmp_path / "stage"
                stage_dir.mkdir(parents=True, exist_ok=True)
                _download_zipball(repo, branch, zip_path)
                _append_log("Validating archive safety...", step="downloading", progress=45)
                _safe_extract_zip(zip_path, stage_dir)
                _append_log("Applying update (preserving data/, rooms/, .venv/)...", step="downloading", progress=55)
                copied = _overlay_tree(stage_dir, root)
            _save_persisted_state({"installed_commit": latest_commit})
            _append_log(f"Updated {copied} files safely.", step="downloading", progress=60)

        ok, web_msg = _rebuild_web_dist(root, lock_before)
        _append_log(web_msg, step="web_build", progress=90)
        if not ok:
            return _update_cache({
                "state": "error",
                "step": "web_build",
                "error": web_msg,
            })

        _append_log("Update files ready.", step="done", progress=100)
        if auto_restart and can_restart():
            trigger_restart(delay_sec=0.4)
            return get_status()
        return _update_cache({
            "state": "restart_required",
            "step": "done",
            "progress": 100,
            "error": None,
            "dirty_files": [],
        })
    except Exception as exc:
        return _update_cache({
            "state": "error",
            "error": f"Update failed: {exc}"[:300],
        })
    finally:
        if _update_lock.locked():
            _update_lock.release()


def start_update(*, auto_restart: bool = True, background: bool = True) -> dict[str, Any]:
    """Start one-click update under a single-flight lock."""
    if not _update_lock.acquire(blocking=False):
        raise UpdateConflictError("Update already in progress")
    try:
        snapshot = _update_cache({
            "state": "updating",
            "step": "preflight",
            "progress": 5,
            "logs": ["Starting AgentDeck update..."],
            "error": None,
            "dirty_files": [],
        })
    except Exception:
        _update_lock.release()
        raise

    if not background:
        return _execute_update(auto_restart=auto_restart)

    worker = threading.Thread(
        target=_execute_update,
        kwargs={"auto_restart": auto_restart},
        name="agentdeck-updater",
        daemon=True,
    )
    worker.start()
    return snapshot


def trigger_restart(*, delay_sec: float = 0.35) -> dict[str, Any]:
    """Schedule a process-level cold restart via the registered launcher handler."""
    with _restart_lock:
        handler = _restart_handler
        mode = _run_mode
    if handler is None:
        return {
            "ok": False,
            "restarting": False,
            "boot_id": get_boot_id(),
            "run_mode": mode,
            "message": "Server is running under an external runner; please restart it manually.",
        }

    _update_cache({
        "state": "restarting",
        "step": "restarting",
        "progress": 100,
        "error": None,
    })

    def _run_handler() -> None:
        try:
            handler()
        except Exception:
            pass

    timer = threading.Timer(max(0.0, delay_sec), _run_handler)
    timer.name = "agentdeck-restart-timer"
    timer.daemon = True
    timer.start()
    return {
        "ok": True,
        "restarting": True,
        "boot_id": get_boot_id(),
        "run_mode": mode,
        "message": "Restart scheduled.",
    }


def start_auto_web_rebuild() -> None:
    """Check the Web UI once per startup, off the ASGI event loop."""
    if (
        "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("AGENTDECK_DISABLE_AUTO_WEB_REBUILD") == "1"
        or os.environ.get("AGENTDECK_DISABLE_AUTO_UPDATE_CHECK") == "1"
    ):
        return

    def _run() -> None:
        if not _checker_stop.is_set():
            ensure_fresh_web_dist()

    threading.Thread(target=_run, name="agentdeck-web-rebuild", daemon=True).start()


def start_background_checker() -> None:
    """Start non-blocking periodic update checker if enabled and not in test mode."""
    global _checker_thread
    if (
        os.environ.get("AGENTDECK_DISABLE_AUTO_UPDATE_CHECK") == "1"
        or "PYTEST_CURRENT_TEST" in os.environ
    ):
        return
    with _state_lock:
        if _checker_thread is not None and _checker_thread.is_alive():
            return
        _checker_stop.clear()

        def _loop() -> None:
            if _checker_stop.wait(AUTO_CHECK_INITIAL_DELAY):
                return
            while not _checker_stop.is_set():
                try:
                    if config.load_settings().get("auto_check_updates", True):
                        check_for_updates(force=False)
                except Exception:
                    pass
                if _checker_stop.wait(AUTO_CHECK_INTERVAL):
                    return

        _checker_thread = threading.Thread(
            target=_loop, name="agentdeck-update-checker", daemon=True
        )
        _checker_thread.start()


def stop_background_checker() -> None:
    global _checker_thread
    _checker_stop.set()
    with _state_lock:
        _checker_thread = None
