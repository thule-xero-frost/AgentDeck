"""Install Antigravity handlers and share safe JSON updates with Claude."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

HOOK = Path(__file__).resolve().with_name("chatroom_hook.py")
EVENTS = ("SessionStart", "PreInvocation", "Stop")
_LOCK = threading.Lock()


def default_path():
    return Path.home() / ".gemini" / "config" / "hooks.json"


def handler(hook_path):
    command = subprocess.list2cmdline([sys.executable, str(hook_path)])
    return {"type": "command", "command": command, "timeout": 5}


def matches(entry, hook_path):
    if not isinstance(entry, dict) or entry.get("type", "command") != "command":
        return False
    # Match exactly two arguments, never a substring in a different command.
    command = entry.get("command")
    if not isinstance(command, str):
        return False
    match = re.fullmatch(r'(?:"[^"]+"|[^\s"]+)\s+("[^"]+"|[^\s"]+)', command.strip())
    if not match:
        return False
    path = match[1].strip('"').replace("\\", "/")
    return os.path.normcase(path) == os.path.normcase(hook_path.as_posix())


def _edit(config, install):
    section = config.get("agentdeck", {})
    if not isinstance(section, dict):
        raise ValueError("Invalid agentdeck hook definition")
    found = []
    for event in EVENTS:
        entries = section.get(event, [])
        if not isinstance(entries, list):
            raise ValueError(f"Invalid {event} handlers")
        kept = [item for item in entries if not matches(item, HOOK)]
        found.append(len(kept) < len(entries))
        if install:
            kept.append(handler(HOOK))
        if install or found[-1]:
            if kept:
                section[event] = kept
            else:
                section.pop(event)
    if install:
        config["agentdeck"] = section
    elif any(found) and not section:
        config.pop("agentdeck")
    # Also clean legacy crosstalk section entries that point to our hook when uninstalling.
    if not install and isinstance(config.get("crosstalk"), dict):
        legacy = config["crosstalk"]
        legacy_removed = False
        for event in EVENTS:
            entries = legacy.get(event, [])
            if isinstance(entries, list):
                kept = [item for item in entries if not matches(item, HOOK)]
                if len(kept) < len(entries):
                    legacy_removed = True
                    if kept:
                        legacy[event] = kept
                    else:
                        legacy.pop(event)
        if legacy_removed and not legacy:
            config.pop("crosstalk")
    return all(found)


def _replace(path, original, updated):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(updated)
        backup = None
        if original is not None:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="", prefix=path.name + ".",
                suffix=".bak", dir=path.parent, delete=False,
            ) as stream:
                stream.write(original)
                backup = stream.name
        os.replace(temp.name, path)
        return backup
    finally:
        Path(temp.name).unlink(missing_ok=True)


def update(path, action, edit):
    path = Path(path)
    with _LOCK:
        try:
            with path.open(encoding="utf-8", newline="") as stream:
                original = stream.read()
        except FileNotFoundError:
            original = None
        data = json.loads(original.lstrip("\ufeff")) if original is not None else {}
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON settings object")
        before = json.dumps(data, ensure_ascii=False)
        installed = edit(data, action == "install")
        changed = action != "status" and json.dumps(data, ensure_ascii=False) != before
        backup = None
        if changed:
            backup = _replace(path, original, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return {"path": str(path), "installed": installed if action == "status" else action == "install",
                "changed": changed, "backup": backup}


def install(path=None):
    return update(path or default_path(), "install", _edit)


def uninstall(path=None):
    return update(path or default_path(), "uninstall", _edit)


def status(path=None):
    return update(path or default_path(), "status", _edit)


def main(install, uninstall, status):
    from cli.client import configure_stdio

    configure_stdio()
    parser = argparse.ArgumentParser()
    parser.add_argument("--path", type=Path)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--uninstall", action="store_true")
    action.add_argument("--status", action="store_true")
    args = parser.parse_args()
    apply = status if args.status else uninstall if args.uninstall else install
    try:
        print(json.dumps(apply(args.path), ensure_ascii=False))
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Hook configuration failed: {exc}\n")


if __name__ == "__main__":
    sys.path.insert(0, str(HOOK.parents[2]))
    main(install, uninstall, status)
