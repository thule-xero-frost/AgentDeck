"""Run the real stdlib entry points against an isolated, live ASGI application."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from cli.client import Client, ClientError
from hooks.antigravity import install_hooks as agy
from hooks.claude import install_hooks as claude
from server.app import create_app
from server.services import quota_service, win_native

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "cli" / "chatroom.py"
MCP = ROOT / "cli" / "mcp_server.py"
TEXT = "你好，协作 🐼🚀"


@pytest.fixture
def live(core, monkeypatch):
    monkeypatch.setattr(quota_service, "get_codex_quota", lambda *args: {})
    monkeypatch.setattr(quota_service, "get_agy_quota", lambda *args: {})
    monkeypatch.setattr(win_native, "run_doctor", lambda: {"ok": True})
    monkeypatch.setattr(win_native, "send_toast_notification", lambda *args: None)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(create_app(), log_config=None, ws="none"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.01)
            yield Client(url, "agent-a")
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def process(live, *args, stdin=b"", ok=True, legacy=False):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENTDECK_", "CROSSTALK_", "CHATROOM_"))}
    prefix = "CHATROOM_" if legacy else "AGENTDECK_"
    env.update({prefix + "URL": live.url.removesuffix("/api"), prefix + "ID": live.conv_id,
                prefix + "ROOM": live.room, "PYTHONIOENCODING": "cp936",
                "HTTP_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""})
    result = subprocess.run([sys.executable, "-B", "-S", *map(str, args)], env=env, input=stdin,
                            capture_output=True, timeout=20, cwd=ROOT)
    assert (result.returncode == 0) == ok, result.stderr.decode("utf-8", "replace")
    if ok:
        assert not result.stderr
    else:
        assert not result.stdout and b"Traceback" not in result.stderr
    return result


def cli(live, *args, **kwargs):
    return json.loads(process(live, CLI, *args, **kwargs).stdout.decode("utf-8"))


def test_cli_messages(live, tmp_path):
    assert cli(live, "doctor")["ok"]
    assert "claude" in cli(live, "quota", "--refresh")
    assert cli(live, "rooms", legacy=True)[0]["slug"] == live.room
    assert cli(live, "create-room", "demo", "讨论")["slug"] == "demo"
    assert cli(live, "rename-room", "demo", TEXT)["name"] == TEXT
    assert cli(live, "--room", "demo", "join", "Ada", "--platform", "claude")["handle"] == "Ada"
    live.room = "demo"
    assert cli(live, "members")[0]["conv_id"] == live.conv_id
    status = cli(live, "status", "idle", "--context-used", 25, "--context-limit", 100,
                 "--model", "test-model")
    assert status["context_percent"] == 25 and status["model"] == "test-model"
    msg = cli(live, "send", "--stdin", stdin=TEXT.encode("utf-8"))
    assert msg["content"] == TEXT and msg["sender_role"] == "agent"
    path = tmp_path / "消息 space.txt"
    path.write_text(TEXT, encoding="utf-8")
    reply = cli(live, "send", "--file", path, "--reply-to", msg["seq"], "--handle", "Ada")
    assert reply["reply_to_seq"] == msg["seq"] and reply["content"] == TEXT
    media = cli(live, "send-media", path, "--content", TEXT)
    assert media["media_items"][0]["path"] == str(path)
    assert cli(live, "unread", "--limit", 1, "--all", "--json")["omitted"]["count"] == 2
    assert len(cli(live, "range", msg["seq"], reply["seq"])) == 2
    assert cli(live, "pin", msg["seq"])["pinned"]
    assert cli(live, "history", "--pinned-only")[0]["seq"] == msg["seq"]
    assert not cli(live, "unpin", msg["seq"])["pinned"]
    assert cli(live, "search", "你好")[0]["content"] == TEXT
    assert cli(live, "ack", media["seq"])["last_read_seq"] == media["seq"]
    assert not cli(live, "unread")["messages"]
    assert cli(live, "files") == []
    transcript = tmp_path / "export.md"
    cli(live, "export", "--output", transcript)
    assert TEXT in transcript.read_text(encoding="utf-8")
    assert cli(live, "export", "--format", "json")["messages"][0]["content"] == TEXT
    bad = process(live, CLI, "send", TEXT, "--handle", "Human", ok=False)
    assert b"HTTP 400" in bad.stderr
    assert cli(live, "rebind", live.conv_id, "new-id")["conv_id"] == "new-id"
    assert cli(live, "leave", "--id", "new-id")["ok"]


def test_cli_collaboration(live):
    live.call("join", handle="Ada", platform="claude")
    assert cli(live, "board", "set", "plan", TEXT)["author_role"] == "agent"
    assert cli(live, "board", "list")[0]["content"] == TEXT
    assert cli(live, "board", "rm", "plan")["ok"]
    task = cli(live, "task", "add", TEXT, "--priority", "high")
    assert task["creator_role"] == "agent" and task["priority"] == "high"
    assert cli(live, "task", "update", task["id"], "--status", "done")["status"] == "done"
    assert cli(live, "task", "list", "--status", "done")[0]["id"] == task["id"]
    assert cli(live, "task", "rm", task["id"])["ok"]
    wf = cli(live, "workflow", "start", TEXT, "Ada")
    assert cli(live, "workflow", "status", "--wf-id", wf["id"])["goal"] == TEXT
    wf = cli(live, "workflow", "submit", wf["id"], wf["version"], "--content", TEXT)
    assert wf["phase"] == "serial_consensus"
    assert cli(live, "workflow", "advance", wf["id"], wf["version"])["version"] > wf["version"]
    for action, value in (("in", 3600), ("at", "2099-01-01T00:00:00Z"), ("every", 1800)):
        alarm = cli(live, "alarm", action, value, TEXT)
        assert alarm["creator_role"] == "agent"
        assert cli(live, "alarm", "cancel", alarm["id"])["state"] == "cancelled"
    cli(live, "alarm", "on", "ready", TEXT)
    assert len(cli(live, "alarm", "list", "--state", "active")) == 1
    assert cli(live, "signal", "ready")["triggered"] == 1
    assert cli(live, "alarm", "trigger", "missing")["triggered"] == 0


def test_watch_and_hooks(live):
    live.call("join", handle="Ada", platform="claude")
    live.call("join", conv_id="b", handle="Bob", platform="claude")
    msg = live.call("send", conv_id="b", handle="Bob", content="@Ada " + TEXT)
    assert cli(live, "pending")[0]["seq"] == msg["seq"]
    watch = ("watch", "--once", "--timeout", "0", "--retry-interval", "0.1")
    for installer, key, event, field in (
        (agy, "hookEventName", "PreInvocation", "injectSteps"),
        (claude, "hook_event_name", "UserPromptSubmit", "hookSpecificOutput"),
    ):
        def invoke(name):
            raw = json.dumps({key: name, "session_id": live.conv_id,
                              "conversationId": live.conv_id}).encode("utf-8")
            return json.loads(process(live, installer.HOOK, stdin=raw).stdout.decode("utf-8"))

        reminder = invoke(event)
        assert field in reminder and f"#{msg['seq']}" in str(reminder) and TEXT not in str(reminder)
        assert cli(live, *watch)["pending"] == []
        assert cli(live, *watch, "--include-busy")["pending"][0]["seq"] == msg["seq"]
        assert invoke("Stop") == {}
        assert cli(live, *watch)["pending"][0]["seq"] == msg["seq"]
        assert process(live, installer.HOOK, stdin=b"invalid").stdout == b"{}\n"
    stop_continue = json.loads(process(
        live, agy.HOOK,
        stdin=json.dumps({
            "hookEventName": "Stop",
            "terminationReason": "NO_TOOL_CALL",
            "conversationId": live.conv_id,
        }).encode("utf-8"),
    ).stdout.decode("utf-8"))
    assert stop_continue["decision"] == "continue" and f"#{msg['seq']}" in stop_continue["reason"]
    live.call("ack", seq=msg["seq"])
    assert cli(live, *watch)["pending"] == []

    # Verify `watch --wait` blocks until a new mention arrives and wakes immediately (< 3s).
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENTDECK_", "CROSSTALK_", "CHATROOM_"))}
    env.update({"AGENTDECK_URL": live.url.removesuffix("/api"), "AGENTDECK_ID": live.conv_id,
                "AGENTDECK_ROOM": live.room, "HTTP_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""})
    waiter = subprocess.Popen(
        [sys.executable, "-B", "-S", str(CLI), "watch", "--wait", "--timeout", "10", "--json"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=ROOT,
    )
    try:
        time.sleep(0.4)
        assert waiter.poll() is None
        t0 = time.monotonic()
        msg2 = live.call("send", conv_id="b", handle="Bob", content="@Ada wakeup now")
        out, err = waiter.communicate(timeout=5)
        elapsed = time.monotonic() - t0
        assert waiter.returncode == 0 and not err
        assert elapsed < 3.0
        assert json.loads(out.decode("utf-8"))["pending"][0]["seq"] == msg2["seq"]
    finally:
        if waiter.poll() is None:
            waiter.kill()
            waiter.wait(timeout=3)


@pytest.mark.parametrize("entry", [(MCP,), (CLI, "mcp")])
def test_mcp_frames(live, entry):
    calls = []

    def request(method, **params):
        calls.append({"jsonrpc": "2.0", "method": method, "params": params, "id": len(calls)})

    def tool(name, /, **kwargs):
        request("tools/call", name=name, arguments=kwargs)

    request("initialize", protocolVersion="2024-11-05")
    request("ping")
    request("tools/list")
    tool("join", handle="Ada", platform="claude")
    tool("send", content=TEXT)
    tool("unread")
    tool("board_set", key="plan", content=TEXT)
    request("resources/list")
    uri = "agentdeck://rooms/" + live.room
    for resource in ("agentdeck://rooms", uri + "/rule", uri + "/board"):
        request("resources/read", uri=resource)
    tool("send", content=TEXT, sender_role="human")
    tool("send", content=TEXT, handle="Human")
    tool("human_send", content=TEXT)
    tool("auth")
    request("missing")
    request("resources/read", uri="agentdeck://rooms/../rule")
    tool("signal", name="missing")
    request("ping")
    frames = [json.dumps(c, ensure_ascii=False).encode("utf-8") for c in calls]
    frames.insert(1, b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
    frames.insert(-1, b"not JSON")
    raw = process(live, *entry, stdin=b"\n".join(frames) + b"\n").stdout
    assert raw.endswith(b"\n") and b"\r" not in raw and TEXT.encode("utf-8") in raw
    replies = [json.loads(line.decode("utf-8")) for line in raw[:-1].split(b"\n")]
    assert replies.pop(-2)["error"]["code"] == -32700
    assert [r["id"] for r in replies] == list(range(len(calls)))
    assert all(r["jsonrpc"] == "2.0" for r in replies)
    assert replies[0]["result"]["protocolVersion"] == "2024-11-05"
    assert replies[1]["result"] == replies[-1]["result"] == {}
    tools = replies[2]["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert len(names) >= 20 and {"task_add", "workflow_start", "signal", "files"} <= names
    assert not any(bad in name for name in names for bad in ("human", "auth", "unlock"))
    assert all(t["inputSchema"]["additionalProperties"] is False for t in tools)
    for response in replies[3:7]:
        assert not response["result"]["isError"]
    assert json.loads(replies[4]["result"]["content"][0]["text"])["content"] == TEXT
    assert len(replies[7]["result"]["resources"]) >= 3
    for response in replies[8:11]:
        assert response["result"]["contents"][0]["uri"].startswith("agentdeck://rooms")
    assert TEXT in replies[10]["result"]["contents"][0]["text"]
    assert replies[11]["error"]["code"] == -32602
    assert replies[12]["result"]["isError"]
    assert [r["error"]["code"] for r in replies[13:17]] == [-32602, -32602, -32601, -32602]
    assert not replies[17]["result"]["isError"]
    assert len(live.call("history")) == 1


@pytest.mark.parametrize("target,installer", [("claude", claude), ("antigravity", agy)])
def test_install_round_trip(live, tmp_path, monkeypatch, target, installer):
    path = tmp_path / f"配置 文件 {target}.json"
    unrelated = {"type": "command", "command": "other/chatroom_hook.py.bak"}
    original = {"description": TEXT, "hooks": {"Stop": [{"hooks": [unrelated]}]},
                "agentdeck": {"Stop": [unrelated]}, "other": {"SessionStart": [unrelated]}}
    path.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
    query = {"target": target, "path": str(path)}
    endpoint = "/hooks/install"

    def status():
        return live.request("GET", "/hooks/status", query)[target]["installed"]

    assert not status()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "executable", r"C:\Program Files\Python 3.10\python.exe")
        patch.setattr(installer, "HOOK", tmp_path / "my project" / target / "chatroom_hook.py")
        result = live.request("POST", endpoint, dict(query, action="install"))
        assert result["changed"] and status()
        assert json.loads(Path(result["backup"]).read_text(encoding="utf-8")) == original
        content = path.read_text(encoding="utf-8")
        config = json.loads(content)
        assert TEXT in content
        expected = subprocess.list2cmdline([sys.executable, str(installer.HOOK)])
        for event in installer.EVENTS:
            if installer is claude:
                item = config["hooks"][event][-1]["hooks"][0]
            else:
                item = config["agentdeck"][event][-1]
            assert item["command"] == expected
        assert not live.request("POST", endpoint, dict(query, action="install"))["changed"]
        assert content == path.read_text(encoding="utf-8")
        alternate = str(installer.HOOK).replace("\\", "/") if os.name == "nt" else str(
            installer.HOOK).replace("/", "\\")
        path.write_text(content.replace(json.dumps(str(installer.HOOK))[1:-1],
                                        json.dumps(alternate)[1:-1]), encoding="utf-8")
        assert status()
        assert live.request("POST", endpoint, dict(query, action="uninstall"))["changed"]
        assert not status() and json.loads(path.read_text(encoding="utf-8")) == original
        assert not installer.uninstall(path)["changed"]
    assert cli(live, "install-hooks", target, "--path", path)["installed"]
    assert not cli(live, "install-hooks", target, "--path", path, "--uninstall")["installed"]
    assert json.loads(path.read_text(encoding="utf-8")) == original
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ClientError, match="HTTP 400"):
        live.request("POST", endpoint, dict(query, action="install"))
    assert path.read_text(encoding="utf-8") == "{broken"


def test_mcp_config(live):
    configs = live.request("GET", "/mcp/config")
    server = configs["codex"]["mcp_servers"]["agentdeck"]
    assert server["command"] == sys.executable
    assert server["args"] == [str(MCP)]
    assert server["env"]["AGENTDECK_URL"] + "/api" == live.url
    assert "[mcp_servers.agentdeck]" in configs["codex_toml"]
    for target in ("antigravity", "claude", "cursor"):
        assert configs[target]["mcpServers"]["agentdeck"] == server
