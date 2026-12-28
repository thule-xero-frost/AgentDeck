"""Report Antigravity lifecycle state and surface pending mention IDs."""

from __future__ import annotations

import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cli.client import Client, configure_stdio, setting


def report(conv_id, state, remind):
    identity = setting("ID", conv_id)
    if not identity:
        return None
    client = Client(conv_id=identity, timeout=1)
    client.call("status", status=state)
    if remind:
        pending = client.call("pending")
        if pending:
            # Don't inject untrusted message text into system context or mark it read.
            seqs = ", ".join(f"#{m['seq']}" for m in pending[:10])
            return f"AgentDeck has pending mentions ({seqs}). Use pending to read them."
    return None


def handle(payload):
    event = payload.get("hookEventName") or payload.get("hook_event_name")
    if event not in ("SessionStart", "PreInvocation", "Stop"):
        return {}
    conv_id = payload.get("conversationId") or payload.get("conversation_id")
    if event == "Stop":
        reason = str(payload.get("terminationReason") or "")
        identity = setting("ID", conv_id)
        if identity and reason == "NO_TOOL_CALL":
            client = Client(conv_id=identity, timeout=1)
            pending = client.call("pending")
            if pending:
                for item in pending[:10]:
                    try:
                        client.request("POST", "/wake/delivered",
                                       {"conv_id": identity, "seq": item["seq"]})
                    except Exception:
                        pass
                seqs = ", ".join(f"#{m['seq']}" for m in pending[:10])
                return {
                    "decision": "continue",
                    "reason": (
                        f"AgentDeck has pending mentions ({seqs}). "
                        "Read unread/pending messages, reply and ack them, "
                        f"then re-arm background `agentdeck watch --id {identity} --wait`."
                    ),
                }
        report(conv_id, "idle", False)
        return {}
    reminder = report(conv_id, "busy" if event == "PreInvocation" else "idle", True)
    if reminder:
        return {"injectSteps": [{"systemMessage": {"systemMessage": reminder}}]}
    return {}


def run(handler):
    configure_stdio()
    try:
        result = handler(json.load(sys.stdin))
    except Exception:
        # Neither malformed lifecycle data nor an offline server may block a turn.
        result = {}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8") + b"\n")


if __name__ == "__main__":
    run(handle)
