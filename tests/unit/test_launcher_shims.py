"""Unit tests for Windows tray launcher, CLI shims, and unified default port."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from cli import chatroom, client
from launcher import tray

ROOT = Path(__file__).resolve().parents[2]


def test_unified_default_port_is_42917(monkeypatch):
    monkeypatch.delenv("AGENTDECK_PORT", raising=False)
    monkeypatch.delenv("CROSSTALK_PORT", raising=False)
    monkeypatch.delenv("CHATROOM_PORT", raising=False)
    assert client.DEFAULT_PORT == 42917
    assert client.DEFAULT_URL == "http://127.0.0.1:42917"
    parsed_serve = chatroom.parser().parse_args(["serve"])
    parsed_tray = chatroom.parser().parse_args(["tray"])
    assert parsed_serve.port == 42917
    assert parsed_tray.port == 42917
    assert parsed_tray.no_open is False
    parsed_no_open = chatroom.parser().parse_args(["tray", "--no-open"])
    assert parsed_no_open.no_open is True


def test_tray_icon_and_pwa_app_command():
    img = tray.create_tray_icon_image(64)
    assert img.size == (64, 64)
    assert img.mode == "RGBA"
    assert tray.local_ui_url(42917) == "http://localhost:42917/"
    cmd = tray.build_app_window_command(42917, browser=r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    assert cmd == [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        "--app=http://localhost:42917/",
    ]
    assert tray.build_app_window_command(42917, browser="") is None
    assert tray.DEFAULT_STARTUP_TIMEOUT >= 60.0


def test_run_tray_reuses_already_running_server(monkeypatch):
    opened: list[tuple[int, bool]] = []
    monkeypatch.setattr(tray, "is_server_alive", lambda host, port, timeout=1.5: True)
    monkeypatch.setattr(tray, "open_web_ui", lambda port, app_mode=True: opened.append((port, app_mode)) or True)
    tray.run_tray(host="127.0.0.1", port=42917, open_on_start=True)
    assert opened == [(42917, True)]


def test_tray_cold_restart_command_wait_pid_and_cli_update_parser(monkeypatch):
    cmd = tray.build_tray_restart_command("127.0.0.1", 42918, wait_pid=9876, open_on_start=False)
    assert cmd[0] == sys.executable
    assert cmd[2:] == ["tray", "--host", "127.0.0.1", "--port", "42918", "--no-open", "--wait-pid", "9876"]

    events: list[str] = []
    monkeypatch.setattr(tray, "wait_for_pid_exit", lambda pid, timeout=20.0: events.append(f"wait:{pid}") or True)
    monkeypatch.setattr(tray, "is_server_alive", lambda host, port, timeout=1.5: events.append("alive") or True)
    monkeypatch.setattr(tray, "open_web_ui", lambda port, app_mode=True: events.append("open") or True)
    tray.run_tray(host="127.0.0.1", port=42917, open_on_start=False, wait_pid=9876)
    assert events[0] == "wait:9876"
    assert "alive" in events[1:]

    parsed_tray = chatroom.parser().parse_args(["tray", "--no-open", "--wait-pid", "4321"])
    assert parsed_tray.wait_pid == 4321
    parsed_serve = chatroom.parser().parse_args(["serve", "--worker", "--port", "42918"])
    assert parsed_serve.worker is True
    assert parsed_serve.port == 42918
    parsed_upd = chatroom.parser().parse_args(["update", "--apply", "--no-restart"])
    assert parsed_upd.command == "update"
    assert parsed_upd.apply is True
    assert parsed_upd.no_restart is True
    # Ensure app self-update/restart are never exposed as MCP agent operations
    assert not any(
        op in ("update", "check_update", "apply_update", "restart", "restart_server")
        or op.startswith(("update_", "restart_"))
        for op in client.OPERATIONS
    )


def test_windows_cmd_and_ps1_shims_help():
    if sys.platform != "win32":
        return
    for name in ("agentdeck", "chatroom"):
        cmd_shim = ROOT / "bin" / f"{name}.cmd"
        ps1_shim = ROOT / "bin" / f"{name}.ps1"
        assert cmd_shim.is_file()
        assert ps1_shim.is_file()

        proc_cmd = subprocess.run(
            ["cmd.exe", "/c", str(cmd_shim), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        assert proc_cmd.returncode == 0
        assert "usage: agentdeck" in proc_cmd.stdout.lower()

        proc_ps1 = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1_shim), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        assert proc_ps1.returncode == 0
        assert "usage: agentdeck" in proc_ps1.stdout.lower()
