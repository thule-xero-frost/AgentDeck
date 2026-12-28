"""Manage AgentDeck commands in Claude Code's nested matcher groups."""

from __future__ import annotations

import sys
from pathlib import Path

HOOK = Path(__file__).resolve().with_name("chatroom_hook.py")
if __package__ in (None, ""):
    sys.path.insert(0, str(HOOK.parents[2]))

from hooks.antigravity.install_hooks import handler, main, matches, update

EVENTS = ("SessionStart", "UserPromptSubmit", "Stop", "SessionEnd")


def default_path():
    return Path.home() / ".claude" / "settings.json"


def _edit(config, install):
    hooks = config.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("Expected a hooks object")
    found = []
    for event in EVENTS:
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"Invalid {event} hook groups")
        kept = []
        removed = False
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                kept.append(group)
                continue
            handlers = [item for item in group["hooks"] if not matches(item, HOOK)]
            if len(handlers) == len(group["hooks"]):
                kept.append(group)
            else:
                removed = True
                if handlers:
                    kept.append(dict(group, hooks=handlers))
        found.append(removed)
        if install:
            kept.append({"hooks": [handler(HOOK)]})
        if install or removed:
            if kept:
                hooks[event] = kept
            else:
                hooks.pop(event)
    if install:
        config["hooks"] = hooks
    elif any(found) and not hooks:
        config.pop("hooks")
    return all(found)


def install(path=None):
    return update(path or default_path(), "install", _edit)


def uninstall(path=None):
    return update(path or default_path(), "uninstall", _edit)


def status(path=None):
    return update(path or default_path(), "status", _edit)


if __name__ == "__main__":
    main(install, uninstall, status)
