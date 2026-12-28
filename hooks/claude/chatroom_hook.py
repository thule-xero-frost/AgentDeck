"""Claude Code lifecycle adapter. Never forward prompts or transcript contents."""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cli.client import Client
from hooks.antigravity.chatroom_hook import report, run

STATES = {"SessionStart": "idle", "UserPromptSubmit": "busy", "Stop": "idle", "SessionEnd": "offline"}


def handle(payload):
    event = payload.get("hook_event_name")
    if event not in STATES:
        return {}
    reminder = report(payload.get("session_id"), STATES[event],
                      event in ("SessionStart", "UserPromptSubmit"))
    usage = {key: payload[key] for key in ("rate_limits", "context_window")
             if isinstance(payload.get(key), dict)}
    if usage:
        Client(timeout=1).request("POST", "/quota/claude", usage)
    if reminder:
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": reminder}}
    return {}


if __name__ == "__main__":
    run(handle)
