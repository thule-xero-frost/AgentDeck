"""AgentDeck CLI. Agent commands need only the Python standard library."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cli.client import Client, ClientError, DEFAULT_PORT, FIELD_TYPES, OPERATIONS, configure_stdio, segment


def cmd_serve(args):
    from server.services import update_service

    if getattr(args, "worker", False):
        import uvicorn

        restart_requested = [False]
        cfg = uvicorn.Config(
            "server.app:app",
            host=args.host,
            port=args.port,
            timeout_graceful_shutdown=2,
        )
        server = uvicorn.Server(cfg)

        def _request_restart() -> None:
            restart_requested[0] = True
            server.should_exit = True

        update_service.register_restart_handler("serve", _request_restart)
        try:
            server.run()
        finally:
            update_service.register_restart_handler("external", None)
        return update_service.RESTART_EXIT_CODE if restart_requested[0] else 0

    worker_cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "serve",
        "--worker",
        "--host",
        args.host,
        "--port",
        str(args.port),
    ]
    while True:
        proc = subprocess.Popen(worker_cmd)
        try:
            code = proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
            return 130
        if code != update_service.RESTART_EXIT_CODE:
            return code
        time.sleep(0.3)


def cmd_tray(args):
    from launcher.tray import run_tray

    run_tray(
        host=args.host,
        port=args.port,
        open_on_start=not getattr(args, "no_open", False),
        wait_pid=getattr(args, "wait_pid", None),
    )


def cmd_update(client, args):
    from server.services import update_service

    apply_mode = bool(getattr(args, "apply", False))
    force = bool(getattr(args, "force", False))
    auto_restart = not bool(getattr(args, "no_restart", False))
    if apply_mode:
        try:
            return client.request("POST", "/update/apply", {"auto_restart": auto_restart}, timeout=15)
        except ClientError:
            return update_service.start_update(auto_restart=False, background=False)
    try:
        return client.request("POST", "/update/check", {"force": force}, timeout=15)
    except ClientError:
        return update_service.check_for_updates(force=force)


def cmd_install(args):
    if args.target == "claude":
        from hooks.claude import install_hooks
    else:
        from hooks.antigravity import install_hooks
    action = "uninstall" if args.uninstall else args.action
    return getattr(install_hooks, action)(args.path)


def emit(result, as_json=False):
    if isinstance(result, str) and not as_json:
        print(result, end="" if result.endswith("\n") else "\n", flush=True)
    else:
        print(json.dumps(result, ensure_ascii=False, indent=None if as_json else 2), flush=True)


def watch(client, args):
    if not 0 <= args.timeout <= 120 or not 0 < args.retry_interval < float("inf"):
        raise ValueError("Use timeout 0..120 and a positive retry interval")
    conv_id = client.identity()
    path = "/agents/" + segment(conv_id) + "/watch"
    wait_mode = bool(getattr(args, "wait", False))
    poll_timeout = (args.timeout if args.timeout > 0 else 60) if wait_mode else args.timeout
    seen = set()
    while True:
        try:
            result = client.request("GET", path, {"timeout": poll_timeout}, timeout=poll_timeout + 5)
            pending = result["pending"]
            if pending and not args.include_busy:
                member = client.member(pending[0]["room_slug"], conv_id)
                if member["status"].casefold() == "busy":
                    pending = []
            fresh = [msg for msg in pending if msg["seq"] not in seen]
            seen = {msg["seq"] for msg in pending}
            if wait_mode:
                if fresh:
                    emit({"pending": fresh}, args.json)
                    return
                if not result["pending"]:
                    continue
            else:
                if args.once or fresh:
                    emit({"pending": fresh}, args.json)
                if args.once:
                    return
                if not result["pending"] and args.timeout:
                    continue
        except ClientError as exc:
            if args.once and not wait_mode:
                raise
            print(exc, file=sys.stderr)
        # Outstanding mentions stay pending until explicitly acknowledged.
        time.sleep(args.retry_interval)


def parser():
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--url", help="server base URL (AGENTDECK_URL, CROSSTALK_URL or CHATROOM_URL)")
    common.add_argument("--id", "--conv-id", dest="conv_id", help="AGENTDECK_ID, CROSSTALK_ID or CHATROOM_ID")
    common.add_argument("--room", "-r", help="room slug (default general)")
    common.add_argument("--json", action="store_true", help="compact JSON output")
    root = argparse.ArgumentParser(prog="agentdeck", parents=[common], description=__doc__)
    commands = root.add_subparsers(required=True, dest="command")

    def command(name, description, parent=commands):
        return parent.add_parser(name, parents=[common], help=description, description=description)

    for name in ("serve", "tray"):
        sub = command(name, "Start the local server" + (" with a tray icon" if name == "tray" else ""))
        sub.add_argument("--port", type=int, default=DEFAULT_PORT)
        sub.add_argument("--host", default="127.0.0.1", choices=("127.0.0.1", "localhost"))
        if name == "serve":
            sub.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
        if name == "tray":
            sub.add_argument("--no-open", action="store_true", help="Do not open the UI window automatically on start")
            sub.add_argument("--wait-pid", type=int, default=None, help=argparse.SUPPRESS)
    command("mcp", "Run the MCP server over stdio")
    command("doctor", "Run local diagnostics")
    sub = command("update", "Check for or install AgentDeck updates")
    sub.add_argument("--check", action="store_true", help="Check for updates (default)")
    sub.add_argument("--apply", action="store_true", help="Download/apply updates and rebuild Web UI")
    sub.add_argument("--force", action="store_true", help="Bypass check cache")
    sub.add_argument("--no-restart", action="store_true", help="Do not restart server automatically after apply")
    sub = command("install-hooks", "Manage a local lifecycle hook")
    sub.add_argument("target", choices=("antigravity", "claude"))
    sub.add_argument("--action", choices=("install", "uninstall", "status"), default="install")
    sub.add_argument("--uninstall", action="store_true")
    sub.add_argument("--path", type=Path, help="override the target JSON file")
    for name in ("create-room", "rename-room"):
        sub = command(name, "Create a room" if name == "create-room" else "Rename a room")
        sub.add_argument("slug")
        sub.add_argument("name")
        sub.add_argument("--description")
    sub = command("rebind", "Move membership to a new conversation ID")
    sub.add_argument("old_conv_id")
    sub.add_argument("new_conv_id")
    sub.add_argument("--platform-session-ref")
    command("quota", "Read quota information").add_argument("--refresh", action="store_true")
    sub = command("export", "Export the room transcript")
    sub.add_argument("--format", choices=("md", "json"), default="md")
    sub.add_argument("-o", "--output", type=Path)
    sub = command("watch", "Long-poll pending mentions without acknowledging them")
    sub.add_argument("--once", action="store_true")
    sub.add_argument("--wait", action="store_true",
                     help="Block via auto-reconnecting long-poll and exit immediately on the next mention")
    sub.add_argument("--timeout", type=float, default=30)
    sub.add_argument("--retry-interval", type=float, default=2)
    sub.add_argument("--include-busy", action="store_true")

    groups = {}
    for group in ("board", "task", "workflow", "alarm"):
        groups[group] = command(group, f"Room {group} commands").add_subparsers(required=True)
    for name, op in OPERATIONS.items():
        group, _, action = name.partition("_")
        if group in groups:
            sub = command(action, op.description, groups[group])
        else:
            sub = command(name.replace("_", "-"), op.description)
        sub.set_defaults(operation=name)
        for field in op.required.split():
            if name == "join":
                sub.add_argument("handle", nargs="?")
                sub.add_argument("--handle", dest="join_handle")
            elif name == "send":
                source = sub.add_mutually_exclusive_group(required=True)
                source.add_argument("content", nargs="?")
                source.add_argument("--file", type=Path, help="read UTF-8 message text")
                source.add_argument("--stdin", action="store_true")
            elif FIELD_TYPES.get(field) is list:
                sub.add_argument(field, nargs="+")
            else:
                sub.add_argument(field, type=FIELD_TYPES.get(field, str))
        for field in op.optional.split():
            flag = "--" + field.replace("_", "-")
            kind = FIELD_TYPES.get(field, str)
            if field == "reply_to_seq":
                sub.add_argument("--reply-to", flag, dest=field, type=int)
            elif kind is bool:
                sub.add_argument(flag, action="store_true", default=None,
                                 help="across all rooms" if field == "all" else None)
            else:
                sub.add_argument(flag, type=kind)
    return root


def run(client, args):
    name = args.command
    room = getattr(args, "room", client.room)
    if name == "install-hooks":
        return cmd_install(args)
    if name == "update":
        return cmd_update(client, args)
    if name == "doctor":
        return client.request("GET", "/doctor")
    if name == "quota":
        return client.request("GET", "/quota", {"refresh": args.refresh})
    if name == "rebind":
        data = {"old_conv_id": args.old_conv_id, "new_conv_id": args.new_conv_id}
        if args.platform_session_ref:
            data["platform_session_ref"] = args.platform_session_ref
        return client.request("POST", "/agents/rebind", data)
    if name in ("create-room", "rename-room"):
        data = {"name": args.name}
        if args.description is not None:
            data["description"] = args.description
        if name == "create-room":
            return client.request("POST", "/rooms", dict(data, slug=args.slug))
        return client.request("PATCH", "/rooms/" + segment(args.slug), data)
    if name == "export":
        result = client.request("GET", f"/rooms/{segment(room)}/export", {"format": args.format})
        if args.output:
            content = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=2)
            args.output.write_text(content, encoding="utf-8")
            return {"path": str(args.output)}
        return result
    if name == "watch":
        return watch(client, args)
    if name == "send":
        if args.file:
            args.content = args.file.read_text(encoding="utf-8")
        elif args.stdin:
            args.content = sys.stdin.read()
    if name == "join":
        if args.handle and args.join_handle:
            raise ValueError("Specify only one handle")
        args.handle = args.handle or args.join_handle
        if not args.handle:
            raise ValueError("join requires an agent handle")
    op = OPERATIONS[args.operation]
    fields = {k: value for k, value in vars(args).items() if k in op.fields and value is not None}
    return client.call(args.operation, **fields)


def main(argv=None):
    configure_stdio()
    args = parser().parse_args(argv)
    args.json = getattr(args, "json", False)
    try:
        if args.command == "serve":
            return cmd_serve(args)
        if args.command == "tray":
            return cmd_tray(args)
        client = Client(getattr(args, "url", None), getattr(args, "conv_id", None))
        if hasattr(args, "room"):
            client.room = args.room
        if args.command == "mcp":
            from cli.mcp_server import main as mcp_main
            return mcp_main(client)
        result = run(client, args)
        if result is not None:
            emit(result, args.json)
    except (OSError, ValueError, ClientError, ImportError) as exc:
        print(f"agentdeck: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
