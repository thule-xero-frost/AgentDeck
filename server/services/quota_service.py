"""Read bounded local usage summaries without retaining transcript content."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

from .. import config, db
from .win_native import resolve_win_cli, subprocess_options

_claude_lock = threading.RLock()
_cache_lock = threading.RLock()
_cache: OrderedDict[tuple, tuple[float, dict]] = OrderedDict()
_CACHE_TTL = 30
_TAIL_BYTES = 1024 * 1024


def clear_quota_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _cached(key: tuple, collect) -> dict:
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.monotonic() < hit[0]:
            return copy.deepcopy(hit[1])
    result = collect()
    with _cache_lock:
        _cache[key] = (time.monotonic() + _CACHE_TTL, copy.deepcopy(result))
        if len(_cache) > 64:
            _cache.popitem(last=False)
    return result


def _inside(root: Path, path: Path) -> bool:
    """Reject redirected roots and entries, including NTFS directory junctions."""
    try:
        base = os.path.normcase(os.path.abspath(root))
        actual = os.path.normcase(os.path.realpath(path, strict=True))
        return (os.path.normcase(os.path.realpath(root, strict=True)) == base
                and os.path.commonpath([base, actual]) == base
                and os.path.normcase(os.path.abspath(path)) == actual)
    except (OSError, ValueError):
        return False


def _latest(root: Path, pattern: str, session_id: str | None, *, max_depth: int = 4) -> Path | None:
    if not _inside(root, root):
        return None
    base_depth = len(root.parts)
    newest = None
    latest = -1
    for directory, children, files in os.walk(root, topdown=True, followlinks=False):
        folder = Path(directory)
        depth = len(folder.parts) - base_depth
        if depth >= max_depth:
            children[:] = []
        else:
            children.sort(reverse=True)
            children[:] = [name for name in children if _inside(root, folder / name)]
        for name in files:
            path = folder / name
            if not path.match(pattern) or (session_id and not (
                    session_id in path.relative_to(root).parts or path.stem.endswith(session_id))):
                continue
            if not _inside(root, path):
                continue
            try:
                modified = path.stat().st_mtime_ns
            except OSError:
                continue
            if modified > latest:
                newest, latest = path, modified
    return newest


def _tail(root: Path, path: Path | None):
    if path is None or not _inside(root, path):
        return
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            offset = max(0, os.fstat(stream.fileno()).st_size - _TAIL_BYTES)
            if offset:
                stream.seek(offset)
                stream.readline(_TAIL_BYTES)
            lines = stream.read(_TAIL_BYTES).splitlines()
    except OSError:
        return
    for line in reversed(lines):
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(data, dict):
            yield data


def _context(used, limit) -> dict:
    result = {}
    if type(used) is int and used >= 0:
        result["context_used"] = used
    if type(limit) is int and limit > 0:
        result["context_limit"] = limit
        if "context_used" in result:
            result["context_percent"] = round(used * 100 / limit, 2)
    return result


def _codex(root: Path, session_id: str | None) -> dict:
    result = {}
    for record in _tail(root, _latest(root, "*.jsonl", session_id)):
        event = record.get("payload", record)
        if not isinstance(event, dict) or event.get("type") != "token_count":
            continue
        limits = event.get("rate_limits")
        if isinstance(limits, dict) and limits:
            result.setdefault("rate_limits", limits)
        info = event.get("info")
        if isinstance(info, dict) and "context_used" not in result:
            usage = info.get("last_token_usage")
            if isinstance(usage, dict):
                result.update(_context(usage.get("total_tokens"), info.get("model_context_window")))
        if "rate_limits" in result and "context_used" in result:
            break
    return result


def get_codex_quota(session_id: str | None = None, *, root: Path | None = None) -> dict:
    root = root or Path.home() / ".codex" / "sessions"
    return _cached(("codex", root, session_id), lambda: _codex(root, session_id))


def _agy_timeout_seconds() -> float:
    for var in ("AGENTDECK_AGY_TIMEOUT_SECONDS", "CROSSTALK_AGY_TIMEOUT_SECONDS", "CHATROOM_AGY_TIMEOUT_SECONDS"):
        raw = os.environ.get(var, "").strip()
        if raw:
            try:
                val = float(raw)
                if val > 0:
                    return val
            except ValueError:
                pass
    return 30.0


def _clamp_pct(value: float) -> float:
    return round(max(0.0, min(100.0, value)), 1)


def _normalize_agy_usage(data: dict) -> dict:
    """Normalize `agy usage --json` command.data.groups[].buckets[] into five_hour/seven_day + groups."""
    cmd = data.get("command")
    payload = cmd.get("data") if isinstance(cmd, dict) else None
    raw_groups = payload.get("groups") if isinstance(payload, dict) else None
    if not isinstance(raw_groups, list):
        return data
    status = str(data.get("status") or "").upper()
    if status and status != "SUCCESS":
        return {}
    groups: list[dict] = []
    for item in raw_groups:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip() or "Models"
        raw_buckets = item.get("buckets")
        if not isinstance(raw_buckets, list):
            continue
        group_entry: dict = {"name": name}
        for bucket in raw_buckets:
            if not isinstance(bucket, dict):
                continue
            frac = bucket.get("remaining_fraction")
            if isinstance(frac, bool) or not isinstance(frac, (int, float)):
                continue
            rem = _clamp_pct(float(frac) * 100.0)
            used = _clamp_pct(100.0 - rem)
            slot: dict = {"used_percentage": used, "remaining_percentage": rem}
            reset = bucket.get("reset_time")
            if isinstance(reset, str) and reset.strip():
                slot["resets_at"] = reset.strip()
            win = str(bucket.get("window") or "").strip().lower()
            if win in ("5h", "five_hour", "5hr"):
                group_entry["five_hour"] = slot
            elif win in ("weekly", "7d", "week", "seven_day"):
                group_entry["seven_day"] = slot
        if "five_hour" in group_entry or "seven_day" in group_entry:
            groups.append(group_entry)
    if not groups:
        return {}
    normalized: dict = {"groups": groups}
    primary = groups[0]
    if "five_hour" in primary:
        normalized["five_hour"] = primary["five_hour"]
    if "seven_day" in primary:
        normalized["seven_day"] = primary["seven_day"]
    return normalized


def _agy_usage() -> dict:
    cmd = resolve_win_cli("agy")
    if not cmd:
        return {}
    try:
        proc = subprocess.run([*cmd, "usage", "--json"], stdin=subprocess.DEVNULL,
                              **subprocess_options(cmd),
                              capture_output=True, encoding="utf-8", errors="replace",
                              timeout=_agy_timeout_seconds())
        data = json.loads(proc.stdout) if proc.returncode == 0 else {}
        return _normalize_agy_usage(data) if isinstance(data, dict) else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}


def _agy_transcript_path(root: Path, session_id: str | None) -> Path | None:
    """Locate Antigravity transcript.jsonl in O(1)/shallow scan without walking scratch/ repos."""
    if not _inside(root, root):
        return None
    candidates: list[Path] = []
    if session_id:
        if (
            config.unsafe_path_syntax(session_id)
            or "/" in session_id
            or "\\" in session_id
            or session_id in (".", "..")
        ):
            return None
        session_part = Path(session_id)
        if session_part.drive or len(session_part.parts) != 1:
            return None
        for rel in (
            session_part / ".system_generated" / "logs" / "transcript.jsonl",
            session_part / "transcript.jsonl",
        ):
            cand = root / rel
            if not _inside(root, cand):
                continue
            try:
                if cand.is_file():
                    return cand
            except OSError:
                continue
        return None
    try:
        entries = list(root.iterdir())
    except OSError:
        return None
    for child in entries:
        if not _inside(root, child):
            continue
        try:
            if not child.is_dir():
                continue
        except OSError:
            continue
        for rel in (
            Path(".system_generated") / "logs" / "transcript.jsonl",
            Path("transcript.jsonl"),
        ):
            cand = child / rel
            if not _inside(root, cand):
                continue
            try:
                if cand.is_file():
                    candidates.append(cand)
                    break
            except OSError:
                continue
    best: Path | None = None
    latest = -1
    for cand in candidates:
        try:
            mt = cand.stat().st_mtime_ns
        except OSError:
            continue
        if mt > latest:
            best, latest = cand, mt
    return best


def _agy_context(root: Path, session_id: str | None) -> dict:
    for event in _tail(root, _agy_transcript_path(root, session_id)):
        for source in (event, event.get("metadata"), event.get("message"), event.get("payload")):
            if not isinstance(source, dict):
                continue
            usage = (source.get("tokenUsage") or source.get("token_usage")
                     or source.get("usageMetadata") or source.get("usage") or source)
            if not isinstance(usage, dict):
                continue
            used = usage.get("total_tokens", usage.get("totalTokens", usage.get("totalTokenCount")))
            if used is None:
                inputs = usage.get("input_tokens", usage.get("inputTokens", usage.get("promptTokenCount")))
                outputs = usage.get("output_tokens", usage.get("outputTokens", 0))
                if type(inputs) is int and type(outputs) is int:
                    used = inputs + outputs
            limit = (usage.get("context_limit") or usage.get("contextWindow")
                     or source.get("model_context_window") or source.get("contextWindow"))
            context = _context(used, limit)
            if "context_used" in context:
                return context
    return {}


def get_agy_quota(session_id: str | None = None, *, root: Path | None = None,
                  include_usage: bool = True) -> dict:
    gemini = Path.home() / ".gemini"
    roots = (root,) if root else (gemini / "antigravity-cli/brain", gemini / "antigravity/brain")

    def collect():
        result = {}
        if include_usage:
            quota = _cached(("agy-usage",), _agy_usage)
            if quota:
                result["rate_limits"] = quota
        for directory in roots:
            context = _agy_context(directory, session_id)
            if context:
                result.update(context)
                break
        return result

    return _cached(("agy", roots, session_id, include_usage), collect)


# Only persist numeric usage data and reset times from the Claude status hook.
_QUOTA_FIELDS = {
    "rate_limits", "five_hour", "seven_day", "seven_day_sonnet", "seven_day_opus",
    "session", "weekly", "context_window", "context_window_size", "used_percentage",
    "remaining_percentage", "used_percent", "utilization", "resets_at", "reset_at",
    "updated_at", "timestamp", "context_used", "context_limit", "context_percent",
    "total_input_tokens", "total_output_tokens", "current_usage", "input_tokens",
    "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
}


def _quota_fields(payload: dict) -> dict:
    result = {}
    for name, value in payload.items():
        if name not in _QUOTA_FIELDS:
            continue
        if isinstance(value, dict):
            result[name] = _quota_fields(value)
        elif type(value) in (int, float) or value is None:
            result[name] = value
        elif isinstance(value, str) and name in ("resets_at", "reset_at", "updated_at", "timestamp"):
            try:
                db.parse_iso(value)
            except ValueError:
                continue
            result[name] = value
    # Also accept bucket-style payloads (e.g. from hooks/claude/report_usage.py)
    buckets = payload.get("buckets")
    if isinstance(buckets, list):
        limits = result.setdefault("rate_limits", {})
        if isinstance(limits, dict):
            for bucket in buckets:
                if not isinstance(bucket, dict):
                    continue
                win = str(bucket.get("window") or "").strip().lower()
                used = bucket.get("used_pct", bucket.get("used_percentage"))
                if isinstance(used, bool) or not isinstance(used, (int, float)):
                    continue
                entry: dict = {"used_percentage": _clamp_pct(float(used))}
                reset = bucket.get("reset_time") or bucket.get("resets_at")
                if isinstance(reset, str):
                    try:
                        db.parse_iso(reset)
                        entry["resets_at"] = reset
                    except ValueError:
                        pass
                if win in ("5h", "five_hour", "5hr"):
                    limits.setdefault("five_hour", entry)
                elif win in ("weekly", "7d", "week", "seven_day"):
                    limits.setdefault("seven_day", entry)
    return result


def store_claude_quota(payload: dict) -> dict:
    data = _quota_fields(payload)
    with _claude_lock:
        path = config.DATA_DIR / "claude-quota.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False)
        try:
            with temp:
                json.dump(data, temp, ensure_ascii=False, allow_nan=False)
                temp.flush()
                os.fsync(temp.fileno())
            for attempt in range(6):
                try:
                    os.replace(temp.name, path)
                    break
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.025 * 2**attempt)
        finally:
            Path(temp.name).unlink(missing_ok=True)
        return data


def get_claude_quota() -> dict:
    with _claude_lock:
        path = config.DATA_DIR / "claude-quota.json"
        if not _inside(config.DATA_DIR, path):
            return {}
        try:
            with path.open(encoding="utf-8") as stream:
                data = json.load(stream)
            return _quota_fields(data) if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}
