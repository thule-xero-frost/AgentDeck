"""Security & platform regression tests verifying all P0/P1/P2 audit fixes."""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

from server import app as app_mod, config, db
from server.services import win_native


def test_cross_site_csrf_blocked_on_all_mutating_endpoints(core):
    with TestClient(app_mod.create_app(), base_url="http://localhost:42917") as client:
        evil_headers = {"Origin": "https://evil.example"}
        sec_headers = {"Sec-Fetch-Site": "cross-site"}
        null_origin = {"Origin": "null"}

        # Cross-site join / agent send / settings / upload / file open must all be 403
        for headers in (evil_headers, sec_headers, null_origin):
            assert client.post(
                "/api/rooms/general/join",
                json={"conv_id": "x1", "handle": "EvilBot"},
                headers=headers,
            ).status_code == 403
            assert client.post(
                "/api/rooms/general/messages/agent",
                json={"conv_id": "x1", "handle": "EvilBot", "content": "@all pwn"},
                headers=headers,
            ).status_code == 403
            assert client.patch(
                "/api/settings",
                json={"theme": "light"},
                headers=headers,
            ).status_code == 403
            assert client.post(
                "/api/files/open",
                json={"path": "C:\\Windows\\notepad.exe"},
                headers=headers,
            ).status_code == 403

        # Same-origin local request and native CLI (no Origin/Sec-Fetch-Site) succeed
        assert client.post(
            "/api/rooms/general/join",
            json={"conv_id": "ok1", "handle": "GoodBot"},
        ).status_code == 200
        assert client.patch(
            "/api/settings",
            json={"theme": "light"},
            headers={"Origin": "http://localhost:42917", "Sec-Fetch-Site": "same-origin"},
        ).status_code == 200


def test_open_default_refuses_executables_and_scripts(core):
    ws = config.ensure_room_workspace("general")
    for name in ("payload.bat", "runner.cmd", "evil.ps1", "tool.exe", "shortcut.lnk", "script.py", "gui.pyw", "run.sh"):
        f = ws / name
        f.write_text("echo test", encoding="utf-8")
        assert win_native.is_executable_file(f) is True
        assert win_native.open_default(f) is False

    with TestClient(app_mod.create_app(), base_url="http://localhost:42917") as client:
        for blocked in ("payload.bat", "script.py", "gui.pyw"):
            resp = client.post("/api/files/open", json={"path": str(ws / blocked)})
            assert resp.status_code == 403


def test_ipv6_loopback_redirects_to_localhost(core):
    with TestClient(app_mod.create_app()) as client:
        resp = client.get("http://[::1]:42917/", follow_redirects=False)
        assert resp.status_code == 307
        assert resp.headers["location"].startswith("http://localhost:42917/")


def test_default_room_populates_collab_dir_and_windows_folder_not_false_positive(core):
    db.init_db()
    with db.db_session() as conn:
        row = conn.execute("SELECT collab_dir FROM rooms WHERE slug = 'general'").fetchone()
    assert row is not None and row["collab_dir"]
    assert Path(row["collab_dir"]).is_absolute()
    assert Path(row["collab_dir"]).is_dir()

    # Non-system 'windows' directory must not be blocked, while C:\Windows remains blocked
    custom_win_doc = Path(row["collab_dir"]) / "windows" / "guide.md"
    custom_win_doc.parent.mkdir(parents=True, exist_ok=True)
    custom_win_doc.write_text("# ok", encoding="utf-8")
    assert config.is_sensitive_path(custom_win_doc) is False
    assert config.is_sensitive_path(r"C:\Windows\System32\cmd.exe") is True


def test_workflow_can_restart_after_completion_or_cancel(core):
    with TestClient(app_mod.create_app(), base_url="http://localhost:42917") as client:
        client.post("/api/rooms/general/join", json={"conv_id": "a1", "handle": "Alpha"})
        w1 = client.post(
            "/api/rooms/general/workflows",
            json={"title": "Run 1", "goal": "First pass", "participants": ["a1"], "target_passes": 1},
        ).json()
        # Active workflow blocks concurrent second workflow
        assert client.post(
            "/api/rooms/general/workflows",
            json={"title": "Dup", "goal": "Should fail", "participants": ["a1"]},
        ).status_code == 409
        # Complete workflow
        w1 = client.post(
            f"/api/rooms/general/workflows/{w1['id']}/submit",
            json={"conv_id": "a1", "phase": "independent_analysis", "version": w1["version"], "content": "done"},
        ).json()
        w1 = client.post(
            f"/api/rooms/general/workflows/{w1['id']}/submit",
            json={"conv_id": "a1", "phase": "serial_consensus", "version": w1["version"], "content": "lgtm", "verdict": "clean_pass"},
        ).json()
        assert w1["phase"] == "completed"
        # Starting a new workflow in the same room now succeeds!
        w2 = client.post(
            "/api/rooms/general/workflows",
            json={"title": "Run 2", "goal": "Second cycle", "participants": ["a1"], "target_passes": 2},
        )
        assert w2.status_code == 200
        assert w2.json()["title"] == "Run 2"
        assert w2.json()["phase"] == "independent_analysis"
        assert w2.json()["clean_passes"] == 0
        # Cancelling an active workflow also allows starting a new workflow
        w2_data = w2.json()
        cancelled = client.patch(
            f"/api/rooms/general/workflows/{w2_data['id']}",
            json={"version": w2_data["version"], "status": "cancelled"},
        )
        assert cancelled.status_code == 200
        w3 = client.post(
            "/api/rooms/general/workflows",
            json={"title": "Run 3", "goal": "Post-cancel cycle", "participants": ["a1"], "target_passes": 1},
        )
        assert w3.status_code == 200
        assert w3.json()["title"] == "Run 3"


def test_unlock_ttl_cap_and_nanosecond_iso_and_doctor_hooks(core, monkeypatch):
    # 1..9 digit RFC3339Nano timestamps all parse cleanly in Python 3.10
    for ts, expected_us in (
        ("2026-12-28T15:00:00.5Z", 500000),
        ("2026-12-28T15:00:00.12Z", 120000),
        ("2026-12-28T15:00:00.1234Z", 123400),
        ("2026-12-28T15:00:00.12345Z", 123450),
        ("2026-12-28T15:00:00.123456789Z", 123456),
    ):
        dt = db.parse_iso(ts)
        assert dt.year == 2026 and dt.microsecond == expected_us

    # Disk-tampered TTL is clamped on both load_settings() and save_settings()
    config.SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    config.SETTINGS_PATH.write_text('{"unlock_ttl_minutes": 999999}', encoding="utf-8")
    assert config.load_settings()["unlock_ttl_minutes"] == 1440
    config.SETTINGS_PATH.write_text('{"unlock_ttl_minutes": -5}', encoding="utf-8")
    assert config.load_settings()["unlock_ttl_minutes"] == 1
    assert config.save_settings({"unlock_ttl_minutes": 99999})["unlock_ttl_minutes"] == 1440

    # Cross-port local Origin is rejected with 403
    with TestClient(app_mod.create_app(), base_url="http://localhost:42917") as client:
        assert client.patch(
            "/api/settings",
            json={"theme": "light"},
            headers={"Origin": "http://localhost:9999"},
        ).status_code == 403

    # _agy_transcript_path rejects drive prefixes, illegal chars, and never walks scratch/
    from server.services import quota_service
    brain = config.DATA_DIR / "mock_brain"
    (brain / "sess-1" / ".system_generated" / "logs").mkdir(parents=True, exist_ok=True)
    good = brain / "sess-1" / ".system_generated" / "logs" / "transcript.jsonl"
    good.write_text('{"token_usage":{"total_tokens":100,"contextWindow":1000}}\n', encoding="utf-8")
    (brain / "sess-1" / "scratch" / "nested").mkdir(parents=True, exist_ok=True)
    (brain / "sess-1" / "scratch" / "nested" / "transcript.jsonl").write_text('{"token_usage":{"total_tokens":999,"contextWindow":1000}}\n', encoding="utf-8")
    assert quota_service._agy_transcript_path(brain, "sess-1") == good
    for bad_sid in ("D:foo", "C:bar", "agy:session-1", "a*b", "a?b", "../escape", "sess-1/scratch"):
        assert quota_service._agy_transcript_path(brain, bad_sid) is None
    # Joining an Antigravity agent with colon conv_id must not crash /members with HTTP 500
    with TestClient(app_mod.create_app(), base_url="http://localhost:42917") as client:
        assert client.post(
            "/api/rooms/general/join",
            json={"conv_id": "agy:session-1", "handle": "AgyColon", "platform": "antigravity"},
        ).status_code == 200
        assert client.get("/api/rooms/general/members").status_code == 200

    # Same-timestamp signal conflict must not decrement remaining
    from datetime import datetime, timezone
    from server.services import alarm_service
    with db.db_session(write=True) as conn:
        aid = conn.execute(
            "INSERT INTO alarms(room_id,content,schedule_kind,name,remaining,state) "
            "VALUES(1,'evt','event','dup.evt',2,'active')"
        ).lastrowid
        alarm = dict(conn.execute("SELECT * FROM alarms WHERE id=?", (aid,)).fetchone())
        fixed_now = datetime(2026, 12, 28, 16, 0, 0, tzinfo=timezone.utc)
        first = alarm_service._run(conn, alarm, fixed_now, signal=True)
        assert first is not None
        alarm_after_1 = dict(conn.execute("SELECT * FROM alarms WHERE id=?", (aid,)).fetchone())
        assert alarm_after_1["remaining"] == 1
        second = alarm_service._run(conn, alarm_after_1, fixed_now, signal=True)
        assert second is None
        alarm_after_2 = dict(conn.execute("SELECT * FROM alarms WHERE id=?", (aid,)).fetchone())
        assert alarm_after_2["remaining"] == 1

    with TestClient(app_mod.create_app(), base_url="http://localhost:42917") as client:
        assert client.patch("/api/settings", json={"unlock_ttl_minutes": 10**310}).status_code == 422
        assert client.patch("/api/settings", json={"unlock_ttl_minutes": 1441}).status_code == 422
        assert client.patch("/api/settings", json={"unlock_ttl_minutes": 60}).status_code == 200

    # Doctor hooks reflect actual hook installer status
    from hooks.antigravity import install_hooks as agy_hooks
    from hooks.claude import install_hooks as claude_hooks
    monkeypatch.setattr(agy_hooks, "status", lambda *a, **k: {"installed": True})
    monkeypatch.setattr(claude_hooks, "status", lambda *a, **k: {"installed": False})
    doc = win_native.run_doctor()
    assert doc["hooks"]["agy"] is True
    assert doc["hooks"]["claude"] is False


def test_pythonw_none_stdio_and_open_ide_line(monkeypatch, tmp_path):
    from cli import client as cli_client
    orig_in, orig_out, orig_err = sys.stdin, sys.stdout, sys.stderr
    try:
        sys.stdin = None  # type: ignore[assignment]
        sys.stdout = None  # type: ignore[assignment]
        sys.stderr = None  # type: ignore[assignment]
        cli_client.configure_stdio()
        assert sys.stdin is not None and sys.stdout is not None and sys.stderr is not None
    finally:
        for s in (sys.stdin, sys.stdout, sys.stderr):
            if s not in (orig_in, orig_out, orig_err) and s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        sys.stdin, sys.stdout, sys.stderr = orig_in, orig_out, orig_err

    sample = tmp_path / "demo.py"
    sample.write_text("print('hi')\n", encoding="utf-8")
    launched = []
    monkeypatch.setattr(win_native, "resolve_win_cli", lambda name: ["code.exe"] if name == "code" else [])
    monkeypatch.setattr(win_native, "_launch", lambda cmd: launched.append(cmd) or True)
    assert win_native.open_in_ide(sample, preferred="code", line=42) is True
    assert launched == [["code.exe", "--goto", f"{sample}:42"]]
