#!/usr/bin/env python3
"""Push a Claude Code session's plan limits and context window to AgentDeck.

Claude Code exposes 5-hour / weekly plan limits only inside an active session
(via its `get_usage` tool), not in a local file or CLI command. Pipe the JSON
result from `get_usage` into this script to update the AgentDeck quota panel:

  python hooks/claude/report_usage.py < usage.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cli.client import Client, ClientError, configure_stdio


def _window_id(label: str) -> str:
    low = label.lower()
    m = re.search(r"(\d+)\s*-?\s*hour", low)
    if m:
        return f"{m.group(1)}h"
    if "week" in low:
        return "weekly"
    return re.sub(r"[^a-z0-9]+", "-", low).strip("-")[:32] or "quota"


def build_payloads(data: dict, status: str) -> tuple[dict | None, dict | None]:
    quota_body: dict | None = None
    plan = data.get("plan")
    if isinstance(plan, dict) and plan.get("status") == "ok":
        buckets = []
        for w in plan.get("windows") or []:
            if not isinstance(w, dict):
                continue
            used = w.get("percentUsed")
            if isinstance(used, bool) or not isinstance(used, (int, float)):
                continue
            item: dict = {"window": _window_id(str(w.get("label") or "")), "used_pct": max(0.0, float(used))}
            if isinstance(w.get("resetsAt"), str):
                item["reset_time"] = w["resetsAt"]
            buckets.append(item)
        if buckets:
            quota_body = {"buckets": buckets}
    elif isinstance(data.get("rate_limits"), dict):
        quota_body = {"rate_limits": data["rate_limits"]}

    ctx_body: dict | None = None
    ctx = data.get("context")
    if isinstance(ctx, dict) and ctx.get("status") == "ok":
        used, limit = ctx.get("tokensUsed"), ctx.get("contextWindow")
        if (type(used) is int and type(limit) is int and used >= 0 and limit > 0):
            ctx_body = {"status": status, "context_used": used, "context_limit": limit}
    return quota_body, ctx_body


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="Push Claude Code usage JSON to AgentDeck")
    parser.add_argument("--id", default=os.environ.get("CLAUDE_CODE_HOST_SESSION_ID", ""))
    parser.add_argument("--status", default="busy")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        data = json.loads(sys.stdin.read())
    except ValueError:
        print("report_usage: stdin is not valid JSON", file=sys.stderr)
        return 1
    if not isinstance(data, dict):
        print("report_usage: expected a JSON object", file=sys.stderr)
        return 1
    quota_body, ctx_body = build_payloads(data, args.status)
    if args.dry_run:
        print(json.dumps({"quota": quota_body, "context": ctx_body, "id": args.id or None}, ensure_ascii=False, indent=2))
        return 0
    client = Client(conv_id=args.id or None, timeout=3)
    notes = []
    if quota_body:
        try:
            client.request("POST", "/quota/claude", quota_body)
            notes.append("plan limits updated")
        except ClientError as exc:
            notes.append(f"plan limits failed ({exc})")
    if ctx_body and args.id:
        try:
            client.call("status", **ctx_body)
            notes.append(f"context {ctx_body['context_used']}/{ctx_body['context_limit']} updated")
        except ClientError as exc:
            notes.append(f"context failed ({exc})")
    print("report_usage: " + ("; ".join(notes) or "nothing to report"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
