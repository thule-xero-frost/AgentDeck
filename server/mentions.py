"""Explicit wake mentions and local file references in chat text."""

from __future__ import annotations

import re
from urllib.parse import unquote

from .config import unsafe_path_syntax

_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})")
_INLINE = re.compile(r"(?<!\x60)(\x60+)(?!\x60).*?(?<!\x60)\1(?!\x60)", re.S)
_MENTION = re.compile(
    r"(?<![\w@./\\+\-])@([A-Za-z][A-Za-z0-9_-]{0,63})(?![\w@/\-]|\.[\w])"
)


def strip_code_spans(text: str) -> str:
    """Mask inline code and fenced blocks, including unclosed fences."""
    lines = []
    fence = ""
    for line in text.splitlines(keepends=True):
        match = _FENCE.match(line)
        if fence:
            if match and match[1].startswith(fence) and not line[match.end():].strip():
                fence = ""
            lines.append("\n")
        elif match and not (match[1][0] == "`" and "`" in line[match.end():]):
            fence = match[1]
            lines.append("\n")
        else:
            lines.append(line)
    return _INLINE.sub(" ", "".join(lines))


def parse_mentions(text: str) -> list[str]:
    """Return handles without @, in first occurrence order, ignoring case duplicates."""
    handles = {}
    for match in _MENTION.finditer(strip_code_spans(text)):
        handle = match[1]
        handles.setdefault(handle.casefold(), handle)
    return list(handles.values())


# Match a whole candidate before validation so an invalid prefix cannot expose
# a valid-looking suffix. Quotes or backticks delimit names containing spaces.
_PATH = re.compile(
    r"""(?:^|(?<=[\s(\[{<,;=，。；：（【]))"""
    r"""(?P<quote>["'\x60])?"""
    r"""(?P<path>(?:file://|[a-z]:[\\/]|~/|/|\\\\)"""
    r"""(?(quote)(?:(?!(?P=quote))[^\r\n])+|[^\s<>"'\x60，。；！？、（）【】]+))"""
    r"""(?(quote)(?P=quote))(?P<anchor>#L\d+(?:-L?\d+)?)?""",
    re.I,
)
_LINE = re.compile(r"#L([1-9]\d{0,8})(?:-L?([1-9]\d{0,8}))?$", re.I)
_ROUTE_ROOTS = frozenset({
    "api", "ws", "wss", "v1", "v2", "v3", "oauth", "auth", "rooms", "agents", "workflows",
    "tasks", "alarms", "alerts", "hooks", "mcp", "update", "settings", "watch", "events",
    "health", "search", "calendar", "export", "upload", "quota", "doctor", "files", "wake",
    "board", "signals", "turn-limit", "turn-limits", "scope", "reports", "rule",
})
_POSIX_FS_ROOTS = frozenset({
    "mnt", "var", "etc", "tmp", "opt", "usr", "home", "users", "srv", "root",
    "bin", "lib", "app", "workspace", "work", "data", "private", "volumes",
})
_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,10}$")


def _looks_like_posix_file(path: str, *, has_anchor: bool) -> bool:
    parts = [p for p in path.split("/") if p]
    if not parts:
        return False
    first = parts[0].lower()
    if first in _ROUTE_ROOTS:
        return False
    if len(parts) == 1:
        return has_anchor and bool(_EXT_RE.search(parts[0]))
    if first in _POSIX_FS_ROOTS:
        return True
    return has_anchor or bool(_EXT_RE.search(parts[-1]))


def extract_file_refs(text: str) -> list[dict]:
    """Return distinct path, start_line and end_line triples as dictionaries."""
    refs = []
    seen = set()
    for match in _PATH.finditer(text):
        path = match["path"]
        if not match["quote"]:
            path = path.rstrip(".,;!?")
            for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
                while path.endswith(closing) and path.count(closing) > path.count(opening):
                    path = path[:-1]
        path += match["anchor"] or ""
        start = end = None
        anchor = _LINE.search(path)
        if anchor:
            start = int(anchor[1])
            end = int(anchor[2]) if anchor[2] else start
            if end < start:
                continue
            path = path[:anchor.start()]
        explicit_file_uri = path.lower().startswith("file://")
        if explicit_file_uri:
            path = unquote(path[7:])
            if not path.startswith("/"):
                continue
            if re.match(r"^/[a-zA-Z]:/", path):
                path = path[1:]
        if path in ("/", "~/") or unsafe_path_syntax(path):
            continue
        if not explicit_file_uri and path.startswith("/") and not _looks_like_posix_file(
            path, has_anchor=start is not None,
        ):
            continue
        key = (path, start, end)
        if key not in seen:
            refs.append({"path": path, "start_line": start, "end_line": end})
            seen.add(key)
    return refs


def extract_file_paths(text: str) -> list[str]:
    return list(dict.fromkeys(ref["path"] for ref in extract_file_refs(text)))
