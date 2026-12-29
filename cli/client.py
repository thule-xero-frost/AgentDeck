"""Shared HTTP transport and allowlisted agent operations for the CLI and MCP."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

DEFAULT_PORT = int(
    os.getenv("AGENTDECK_PORT")
    or os.getenv("CROSSTALK_PORT")
    or os.getenv("CHATROOM_PORT")
    or "42917"
)
DEFAULT_URL = f"http://127.0.0.1:{DEFAULT_PORT}"


def configure_stdio():
    if sys.stdin is None:
        sys.stdin = open(os.devnull, "r", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass


def setting(name, default=None):
    return (
        os.getenv("AGENTDECK_" + name)
        or os.getenv("CROSSTALK_" + name)
        or os.getenv("CHATROOM_" + name)
        or default
    )


class ClientError(Exception):
    """A user-facing API or connection failure."""


class _LoopbackBypassProxyHandler(ProxyHandler):
    def proxy_open(self, req, proxy, type):
        if urlsplit(req.full_url).hostname in ("localhost", "127.0.0.1", "::1"):
            return None
        return super().proxy_open(req, proxy, type)


def segment(value):
    text = str(value)
    if not text.strip() or text in (".", "..") or "/" in text or "\\" in text:
        raise ValueError("Invalid API path component")
    return quote(text, safe="")


@dataclass(frozen=True)
class Operation:
    description: str
    method: str
    path: str
    required: str = ""
    optional: str = ""
    agent: bool = False

    @property
    def fields(self):
        fields = self.required.split() + self.optional.split()
        if self.agent:
            fields.append("conv_id")
        if "{room}" in self.path or self.path.endswith(("/unread", "/ack", "/status")):
            fields.append("room")
        return fields


ROOM = "/rooms/{room}"
MESSAGES = ROOM + "/messages"
BOARD = ROOM + "/board"
TASKS = ROOM + "/tasks"
WORKFLOWS = ROOM + "/workflows"
ALARMS = ROOM + "/alarms"
TASK_FIELDS = "description status priority assignee assignee_id source_seq file_path sort_order due_at"
ALARM_FIELDS = "name target_kind target_id target_handle tz_name count"
SIGNAL = Operation("Trigger a named event in a room", "POST", ROOM + "/signals",
                   "name", "event_id", agent=True)

# Only these operations are available to MCP. Always supply the actor on writes
# for which the server would otherwise infer a human.
OPERATIONS = {
    "rooms": Operation("List rooms", "GET", "/rooms", optional="include_archived"),
    "join": Operation("Join a room as an agent", "POST", ROOM + "/join", "handle",
                      "display_name provider model cwd platform platform_session_ref host_id", True),
    "leave": Operation("Leave a room", "POST", ROOM + "/leave", agent=True),
    "members": Operation("List room members and their status", "GET", ROOM + "/members"),
    "send": Operation("Send agent text, optionally as a reply", "POST", MESSAGES + "/agent",
                      "content", "handle reply_to_seq", True),
    "send_media": Operation("Send local media paths as an agent", "POST", MESSAGES + "/agent",
                            "media_paths", "content handle reply_to_seq", True),
    "unread": Operation(
        "Read unread room messages without acknowledging (use order='oldest' to page forward; "
        "if omitted is non-null, read omitted pages via range or unread(order='oldest') before acking)",
        "GET", "/agents/{conv_id}/unread", optional="limit order all", agent=True,
    ),
    "pending": Operation(
        "List pending (undelivered) mentions across rooms; empty pending only means no mentions "
        "are waiting for delivery — call unread to check unread room messages",
        "GET", "/agents/{conv_id}/pending", agent=True,
    ),
    "range": Operation("Get an inclusive sequence range", "GET", MESSAGES + "/range",
                       "from_seq to_seq"),
    "ack": Operation(
        "Acknowledge messages in one room through seq; only ack up to the last contiguous message "
        "you actually read (handle omitted pages first)",
        "POST", "/agents/{conv_id}/ack", "seq", agent=True,
    ),
    "history": Operation("Read room message history", "GET", MESSAGES,
                         optional="since before limit pinned_only"),
    "pin": Operation("Pin a message", "POST", MESSAGES + "/{seq}/pin", "seq"),
    "unpin": Operation("Unpin a message", "DELETE", MESSAGES + "/{seq}/pin", "seq"),
    "search": Operation("Search messages in a room or all rooms", "GET", ROOM + "/search",
                        "q", "limit offset all"),
    "status": Operation(
        "Report agent status, context usage, and optional waiting_approval client/task details",
        "POST", "/agents/status", "status",
        "context_used context_limit context_percent model approval_client approval_task approval_hint approval_kind",
        True,
    ),
    "board_list": Operation("List board entries", "GET", BOARD),
    "board_set": Operation("Write a keyed board entry", "PUT", BOARD + "/{key}", "key content",
                           "label value icon pinned sort_order", True),
    "board_rm": Operation("Remove a board entry", "DELETE", BOARD + "/{key}", "key"),
    "task_list": Operation("List tasks", "GET", TASKS, optional="status assignee"),
    "task_add": Operation("Create a task", "POST", TASKS, "title", TASK_FIELDS, True),
    "task_claim": Operation("Atomically claim an unassigned task (returns 409 if already claimed)",
                            "POST", TASKS + "/{task_id}/claim", "task_id", "assignee version", True),
    "task_update": Operation("Change task fields (pass version for optimistic concurrency)",
                             "PATCH", TASKS + "/{task_id}", "task_id", "title version " + TASK_FIELDS),
    "task_rm": Operation("Remove a task", "DELETE", TASKS + "/{task_id}", "task_id"),
    "workflow_status": Operation("List workflows or read one by ID", "GET", WORKFLOWS,
                                 optional="wf_id"),
    "workflow_start": Operation("Start a workflow with member IDs or handles", "POST", WORKFLOWS,
                                "goal participants",
                                "title template target_passes consensus_file blind_independent allow_vote_only", True),
    "workflow_submit": Operation("Submit analysis or a consensus verdict", "POST",
                                 WORKFLOWS + "/{wf_id}/submit", "wf_id version",
                                 "content phase message_seq artifact_path verdict notify", True),
    "workflow_advance": Operation("Advance the current workflow turn", "POST",
                                  WORKFLOWS + "/{wf_id}/advance", "wf_id version", "notify"),
    "alarm_list": Operation("List room alarms", "GET", ALARMS, optional="state"),
    "alarm_in": Operation("Schedule a reminder after a delay", "POST", ALARMS,
                          "after_seconds content", ALARM_FIELDS, True),
    "alarm_at": Operation("Schedule a reminder at HH:MM or ISO time", "POST", ALARMS,
                          "at content", ALARM_FIELDS, True),
    "alarm_every": Operation("Repeat a reminder at an interval", "POST", ALARMS,
                             "every_seconds content", ALARM_FIELDS, True),
    "alarm_on": Operation("Schedule a reminder on a named event", "POST", ALARMS,
                          "event content", ALARM_FIELDS + " timeout_seconds timeout_at", True),
    "alarm_cancel": Operation("Cancel an alarm", "PATCH", "/alarms/{alarm_id}", "alarm_id"),
    "alarm_trigger": SIGNAL,
    "signal": SIGNAL,
    "files": Operation("List workspace files", "GET", ROOM + "/files"),
}

FIELD_TYPES = {
    **dict.fromkeys(("seq from_seq to_seq source_seq message_seq reply_to_seq since before limit "
                     "offset context_used context_limit sort_order task_id wf_id version target_passes "
                     "every_seconds count alarm_id").split(), int),
    **dict.fromkeys("after_seconds timeout_seconds context_percent".split(), float),
    **dict.fromkeys("include_archived pinned_only pinned all notify blind_independent allow_vote_only".split(), bool),
    "participants": list, "media_paths": list,
}


class Client:
    def __init__(self, url=None, conv_id=None, timeout=15):
        self.url = (url or setting("URL", DEFAULT_URL)).rstrip("/")
        if not self.url.endswith("/api"):
            self.url += "/api"
        self.conv_id = conv_id or setting("ID")
        self.room = setting(
            "ROOM",
            os.getenv("AGENTDECK_DEFAULT_ROOM_SLUG")
            or os.getenv("CROSSTALK_DEFAULT_ROOM_SLUG")
            or "general",
        )
        self.timeout = timeout
        self.opener = build_opener(_LoopbackBypassProxyHandler())

    def request(self, method, path, data=None, *, timeout=None):
        url = self.url + path
        body = None
        if method == "GET" and data:
            url += "?" + urlencode(data)
        elif data is not None and method != "GET":
            body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        req = Request(url, data=body, method=method, headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=timeout or self.timeout) as response:
                raw = response.read().decode("utf-8")
                if response.headers.get_content_type() == "text/markdown":
                    return raw
                return json.loads(raw) if raw else None
        except HTTPError as exc:
            with exc:
                detail = exc.read().decode("utf-8", errors="replace")
            try:
                detail = json.loads(detail)["detail"]
                if isinstance(detail, list):
                    parts = []
                    for item in detail:
                        if not isinstance(item, dict):
                            continue
                        msg = str(item.get("msg") or "")
                        if not msg:
                            continue
                        loc = item.get("loc")
                        if isinstance(loc, list):
                            field = ".".join(str(p) for p in loc if p not in ("body", "query"))
                            parts.append(f"{field}: {msg}" if field else msg)
                        else:
                            parts.append(msg)
                    detail = ", ".join(parts)
                elif isinstance(detail, dict) and "message" in detail:
                    detail = str(detail["message"])
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
            raise ClientError(f"HTTP {exc.code}: {detail or exc.reason}") from exc
        except (OSError, HTTPException, ValueError) as exc:
            raise ClientError(f"Request to {self.url} failed: {exc}") from exc

    def identity(self, value=None):
        identity = value or self.conv_id
        if not identity or not identity.strip():
            raise ValueError("Specify conv_id, --id or AGENTDECK_ID")
        return identity.strip()

    def member(self, room, conv_id):
        for member in self.call("members", room=room):
            if member["conv_id"] == conv_id:
                return member
        raise ClientError(f"Join room {room} first")

    def call(self, name, /, **args):
        op = OPERATIONS[name]
        allowed = sorted(set(op.fields))
        extra = args.keys() - set(op.fields)
        missing = set(op.required.split()) - args.keys()
        if extra or missing:
            problems = []
            if extra:
                problems.append("unexpected field(s): " + ", ".join(sorted(extra)))
            if missing:
                problems.append("missing required field(s): " + ", ".join(sorted(missing)))
            accepted = ", ".join(allowed) if allowed else "(none)"
            raise ValueError(
                f"Tool '{name}' invalid arguments ({'; '.join(problems)}). "
                f"Accepted fields: {accepted}"
            )
        for key, value in args.items():
            kind = FIELD_TYPES.get(key, str)
            if kind is float and type(value) is int:
                continue
            if type(value) is not kind or (kind is list and (
                    not value or not all(isinstance(x, str) for x in value))):
                raise ValueError(f"Invalid {key}, expected {kind.__name__}")

        path = op.path
        room = args.pop("room", self.room)
        if op.agent:
            args["conv_id"] = self.identity(args.get("conv_id"))
        if name in ("send", "send_media") and not args.get("handle"):
            args["handle"] = self.member(room, args["conv_id"])["handle"]
        if name == "status" and "model" in args:
            # Only registration accepts model. Refresh existing membership in place.
            member = self.member(room, args["conv_id"])
            self.call("join", room=room, conv_id=args["conv_id"], handle=member["handle"],
                      model=args.pop("model"))
        if name == "workflow_status" and "wf_id" in args:
            path += "/{wf_id}"
        if name == "alarm_cancel":
            args["state"] = "cancelled"
        if name.startswith("alarm_") and path == ALARMS and op.agent:
            args["creator_role"] = "agent"
        across_rooms = args.pop("all", False)
        if name == "search" and across_rooms:
            path = "/search"
        if name in ("unread", "ack") and not across_rooms:
            args["room"] = room
        if "{room}" in path:
            args["room"] = room
        values = {key: segment(args.pop(key)) for key in re.findall(r"{(\w+)}", path)}
        return self.request(op.method, path.format(**values), args or None)
