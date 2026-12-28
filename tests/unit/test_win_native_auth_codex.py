from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import bytes_to_base64url as b64, encode_cbor
from webauthn.helpers.exceptions import InvalidAuthenticationResponse

from server.services import auth_service as auth, codex_queue as queue, codex_resume as resume
from server.services import quota_service as quota, win_native as win

LOCAL = dict(host="localhost:8800", origin="http://localhost:8800", client_ip="127.0.0.1")
WINDOWS = pytest.mark.skipif(sys.platform != "win32", reason="Windows integration")


@pytest.fixture(autouse=True)
def reset_state():
    auth.lock()
    quota.clear_quota_cache()
    queue._recent.clear()
    yield
    auth.lock()
    quota.clear_quota_cache()
    queue._recent.clear()


def test_schema_defaults_and_upgrade(core):
    config, db = core
    expected = {
        "rooms": "board_max_chars collab_dir",
        "agents": "platform platform_session_ref host_id status status_updated_at heartbeat_at",
        "room_members": "handle",
        "messages": "kind file_refs media_items mentions_meta",
        "message_acks": "room_id target_handle status delivered_at",
        "board_items": "item_key label value icon sort_order updated_by",
        "room_tasks": "priority file_path sort_order due_at",
        "room_workflows": "title template status current_turn_index clean_passes target_passes consensus_file created_by",
        "workflow_submissions": "status message_seq artifact_path verdict",
        "alarms": "name timeout_at",
        "alarm_event_dedup": "alarm_id event_key",
    }
    with db.db_session(write=True) as conn:
        conn.execute("ALTER TABLE messages DROP COLUMN media_items")
        conn.execute("INSERT INTO messages(room_id,sender_id,sender_role,sender_handle,content) "
                     "VALUES(1,'1','human','H','hello')")
    db.init_db()
    db.init_db()
    with db.db_session(write=True) as conn:
        for table, names in expected.items():
            assert set(names.split()) <= {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        assert conn.execute("SELECT board_max_chars FROM rooms").fetchone()[0] == config.DEFAULT_BOARD_MAX_CHARS
        message = db.serialize_message(conn.execute("SELECT * FROM messages").fetchone())
        assert message["kind"] == "text"
        assert message["media_items"] == message["file_refs"] == message["mentions_meta"] == []
        conn.execute("INSERT INTO alarms(room_id,name,content) VALUES(1,'timer','check')")
        insert = "INSERT INTO alarm_event_dedup(alarm_id,event_key) VALUES(1,'fire')"
        conn.execute(insert)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert)
        conn.execute("DELETE FROM alarms")
        assert not conn.execute("SELECT * FROM alarm_event_dedup").fetchall()


def test_sessions_ttl_and_strict(core, monkeypatch):
    config, _ = core
    clock = Mock(return_value=10)
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=clock))
    sessions = auth.unlock_sessions
    with pytest.raises(PermissionError):
        sessions.issue(**LOCAL)
    assert not sessions.validate("made-up", **LOCAL)
    config.save_settings({"unlock_ttl_minutes": 1})
    auth.set_auth_mode("session_unlock")
    tokens = [sessions.issue(**LOCAL) for _ in range(9)]
    assert not sessions.validate(tokens[0], **LOCAL)
    assert all(sessions.validate(t, **LOCAL) for t in tokens[1:])
    clock.return_value = 69.99
    assert sessions.validate(tokens[-1], **LOCAL)
    clock.return_value = 70
    assert not sessions.validate(tokens[-1], **LOCAL)
    for action in (auth.lock, lambda: auth.set_auth_mode("strict")):
        token = sessions.issue(**LOCAL)
        action()
        assert not sessions.validate(token, **LOCAL)
        auth.set_auth_mode("session_unlock")
        assert not sessions.validate(token, **LOCAL)
    token = sessions.issue(**LOCAL)
    config.save_settings({"auth_mode": "strict"})
    assert not sessions.validate(token, **LOCAL)
    with pytest.raises(PermissionError):
        sessions.issue(**LOCAL)


def test_password_change_and_no_plaintext(core):
    config, db = core
    password = "旧密码-" + uuid4().hex
    replacement = "new-" + uuid4().hex
    assert not auth.verify_password(password)
    auth.setup_password(password)
    with pytest.raises(ValueError):
        auth.setup_password("overwrite")
    assert auth.verify_password(password)
    auth.set_auth_mode("session_unlock")
    token = auth.unlock_with_password(password, **LOCAL)
    with pytest.raises(PermissionError):
        auth.change_password("wrong", replacement)
    assert auth.unlock_sessions.validate(token, **LOCAL)
    auth.change_password(password, replacement)
    assert not auth.unlock_sessions.validate(token, **LOCAL)
    assert auth.verify_password(replacement) and not auth.verify_password(password)
    with db.db_session() as conn:
        row = conn.execute("SELECT * FROM auth_config").fetchone()
        assert len(row["password_hash"]) == 64 and len(row["password_salt"]) == 32
    for path in config.DATA_DIR.iterdir():
        raw = path.read_bytes()
        assert all(secret.encode(encoding="utf-8") not in raw for secret in (token, password, replacement))


@pytest.mark.parametrize("bad", [
    {"client_ip": "192.168.1.10"}, {"client_ip": "localhost"}, {"client_ip": "::2"},
    {"host": "evil.test:8800"}, {"host": "[::1]:8800", "origin": "http://[::1]:8800"},
    {"host": "127.0.0.1", "origin": "http://127.0.0.1"}, {"host": "[::1"},
    {"origin": "http://localhost:8801"}, {"origin": "null"}, {"origin": ""},
    {"origin": "http://localhost:8800@evil.test"}, {"origin": "http://localhost:8800/"},
    {"origin": "https://localhost.attacker.test"}, {"origin": "http://localhost:8800\n"},
])
def test_local_request_boundary(core, bad):
    auth.set_auth_mode("session_unlock")
    token = auth.unlock_sessions.issue(**LOCAL)
    for addr in ("::1", "[::1]"):
        assert auth.unlock_sessions.validate(token, **dict(LOCAL, client_ip=addr))
    request = {**LOCAL, **bad}
    assert not auth.unlock_sessions.validate(token, **request)
    with pytest.raises(PermissionError):
        auth.unlock_sessions.issue(**request)
    with pytest.raises(PermissionError):
        auth.begin_registration("wrong", **request)


def test_webauthn_real_registration_zero_counter_and_replay(core, monkeypatch):
    _, db = core
    auth.setup_password("local password")
    clock = Mock(return_value=5)
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=clock))
    registration = auth.begin_registration("local password", **LOCAL)
    assert registration["rp"]["id"] == "localhost"
    assert registration["hints"] == ["client-device"]
    assert registration["authenticatorSelection"]["userVerification"] == "required"

    # An ephemeral platform authenticator with "none" attestation and ES256.
    key = ec.generate_private_key(ec.SECP256R1())
    point = key.public_key().public_numbers()
    cose = encode_cbor({1: 2, 3: -7, -1: 1, -2: point.x.to_bytes(32, "big"),
                        -3: point.y.to_bytes(32, "big")})
    rp_hash = hashlib.sha256(b"localhost").digest()
    raw_id = uuid4().bytes
    credential = {"id": b64(raw_id), "rawId": b64(raw_id), "type": "public-key"}

    def client_data(options, operation):
        return json.dumps({"type": "webauthn." + operation, "challenge": options["challenge"],
                           "origin": LOCAL["origin"]}).encode(encoding="utf-8")

    attested = rp_hash + b"\x45" + bytes(4 + 16) + len(raw_id).to_bytes(2, "big") + raw_id + cose
    response = {
        "clientDataJSON": b64(client_data(registration, "create")),
        "attestationObject": b64(encode_cbor({"fmt": "none", "attStmt": {}, "authData": attested})),
        "transports": ["internal"],
    }
    registered = dict(credential, response=response)
    credential_id = auth.finish_registration(registered, **LOCAL)
    assert credential_id == b64(raw_id)
    with pytest.raises(PermissionError):
        auth.finish_registration(registered, **LOCAL)

    def assertion(count=0):
        options = auth.begin_authentication(**LOCAL)
        assert options["allowCredentials"][0]["id"] == credential_id
        assert options["userVerification"] == "required"
        client = client_data(options, "get")
        data = rp_hash + b"\x05" + count.to_bytes(4, "big")
        sig = key.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return dict(credential, response={"clientDataJSON": b64(client),
                                         "authenticatorData": b64(data), "signature": b64(sig)})

    first = assertion()
    assert auth.finish_authentication(first, **LOCAL) is None
    with pytest.raises(PermissionError):
        auth.finish_authentication(first, **LOCAL)
    expired = assertion()
    clock.return_value += 121
    with pytest.raises(PermissionError):
        auth.finish_authentication(expired, **LOCAL)
    auth.set_auth_mode("session_unlock")
    token = auth.finish_authentication(assertion(), unlock=True, **LOCAL)
    assert auth.unlock_sessions.validate(token, **LOCAL)
    auth.finish_authentication(assertion(1), **LOCAL)
    with pytest.raises(InvalidAuthenticationResponse):
        auth.finish_authentication(assertion(1), **LOCAL)
    with db.db_session() as conn:
        row = conn.execute("SELECT * FROM webauthn_credentials").fetchone()
        assert row["sign_count"] == 1 and row["last_used_at"]
    assert auth.delete_credential(credential_id)
    assert not auth.unlock_sessions.validate(token, **LOCAL)


@pytest.mark.parametrize("suffix,script", [
    (".cmd", r'@"%_prog%" "%dp0%\node_modules\@openai\codex\bin\codex.js" %*'),
    (".ps1", '& "node$exe" "$basedir/node_modules/@openai/codex/bin/codex.js" $args'),
])
def test_npm_shim_and_child_env(tmp_path, monkeypatch, suffix, script):
    shim = tmp_path / ("codex" + suffix)
    shim.write_text(script, encoding="utf-8")
    entry = tmp_path / "node_modules/@openai/codex/bin/codex.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("", encoding="utf-8")
    node = tmp_path / "node.exe"
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(win.shutil, "which", {"codex": str(shim), "node.exe": str(node)}.get)
    cmd = win.resolve_win_cli("codex")
    assert cmd == [str(node), str(entry)]
    opts = win.subprocess_options(cmd)
    assert opts["env"]["PATH"].split(os.pathsep)[0] == str(tmp_path)
    assert opts["env"]["PYTHONUTF8"] == "1"
    if sys.platform == "win32":
        assert opts["creationflags"] == subprocess.CREATE_NO_WINDOW
    shim.write_text("unsafe %*", encoding="utf-8")
    assert not win.resolve_win_cli("codex")
    assert not win.resolve_win_cli("codex & calc")


@WINDOWS
def test_ps1_outside_pathext(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("PATHEXT", ".EXE;.CMD")
    shim = tmp_path / "sample.ps1"
    shim.write_text('& "node$exe" "$basedir/node_modules/sample/app.js" $args', encoding="utf-8")
    node = tmp_path / "node.exe"
    node.write_text("", encoding="utf-8")
    entry = tmp_path / "node_modules/sample/app.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("", encoding="utf-8")
    assert win.resolve_win_cli("sample") == [str(node), str(entry)]


def test_doctor_uses_local_diagnostics(tmp_path, monkeypatch):
    monkeypatch.setattr(win.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(win, "resolve_win_cli", lambda name: [name + ".exe"])
    monkeypatch.setattr(win, "check_windows_hello_available", lambda: True)
    result = win.run_doctor()
    assert result["sqlite_fts5"] and result["windows_hello"]
    assert result["python"] == sys.version.split()[0]
    assert set(result["tools"]) == {"code", "cursor", "antigravity", "msedge", "codex", "agy", "claude"}
    assert not any(result["hooks"].values())


@WINDOWS
def test_toast_untrusted_text_only_in_environment(monkeypatch):
    run = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(win.subprocess, "run", run)
    values = ("room</text><evil/>", "'$env:TEMP&", '"$(Start-Process calc)" <&>')
    assert win.send_toast_notification(*values)
    args, kwargs = run.call_args
    assert kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW
    assert kwargs["env"]["PYTHONUTF8"] == "1" and not kwargs.get("shell")
    for name, value in zip(("CT_ROOM", "CT_SENDER", "CT_PREVIEW"), values):
        assert value not in " ".join(args[0])
        assert kwargs["env"][name] == html.escape(value)
        assert "$env:" + name in args[0][-1]


@WINDOWS
def test_reveal_and_open_safe_fallback(core, tmp_path, monkeypatch):
    select = Mock(return_value=True)
    launch = Mock(return_value=True)
    monkeypatch.setattr(win, "_select_item", select)
    monkeypatch.setattr(win, "_launch", launch)
    target = tmp_path / "doc & notes.txt"
    target.write_text("ok", encoding="utf-8")
    for unsafe in (r"\\server\share", str(target) + ":ads", core[0].DB_PATH,
                   str(target) + '" /root,', tmp_path / "missing"):
        assert not win.reveal_in_explorer(unsafe)
    select.assert_not_called()
    assert win.reveal_in_explorer(target)
    launch.assert_not_called()
    select.side_effect = OSError()
    assert win.reveal_in_explorer(target)
    assert launch.call_args.args[0][1:] == ["/select,", str(target.resolve())]
    assert win.open_with_dialog(target)
    assert launch.call_args.args[0][1] == "shell32.dll,OpenAs_RunDLL"
    monkeypatch.setattr(win, "resolve_win_cli", lambda name: ["Cursor.exe"] if name == "cursor" else [])
    assert win.open_in_ide(target) and launch.call_args.args[0] == ["Cursor.exe", str(target.resolve())]
    assert not win.open_in_ide(target, "cmd")


@WINDOWS
def test_hello_is_nonblocking_and_cached(monkeypatch):
    gate = threading.Event()
    entered = threading.Event()
    finished = threading.Event()

    def probe():
        entered.set()
        gate.wait(2)
        with win._hello_lock:
            win._hello_available = True
            win._hello_pending = False
            win._hello_expires = float("inf")
        finished.set()

    mock_probe = Mock(side_effect=probe)
    monkeypatch.setattr(win, "_probe_hello", mock_probe)
    monkeypatch.setattr(win, "_hello_available", False)
    monkeypatch.setattr(win, "_hello_pending", False)
    monkeypatch.setattr(win, "_hello_expires", 0)
    assert not win.check_windows_hello_available()
    assert entered.wait(1)
    assert not win.check_windows_hello_available()
    gate.set()
    assert finished.wait(1)
    assert win.check_windows_hello_available()
    mock_probe.assert_called_once()


def fake_process():
    return SimpleNamespace(pid=None, returncode=None, kill=Mock(), wait=AsyncMock(return_value=0),
                           stdin=Mock(drain=AsyncMock()), stdout=Mock(readline=AsyncMock()))


@pytest.mark.parametrize("exc", [asyncio.TimeoutError, TimeoutError])
def test_stdio_timeout_kills_and_reaps(monkeypatch, exc):
    proc = fake_process()
    proc.stdout.readline.side_effect = exc
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(resume, "resolve_win_cli", lambda name: ["codex.exe"])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert not asyncio.run(resume.resume_thread(str(uuid4()), "test"))
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()
    assert spawn.call_args.args == ("codex.exe", "app-server", "--stdio")
    assert spawn.call_args.kwargs["env"]["PYTHONUTF8"] == "1"
    assert spawn.call_args.kwargs["creationflags"] == win.CREATE_NO_WINDOW


def test_stdio_noise_and_turn_completion(monkeypatch):
    thread = str(uuid4())
    proc = fake_process()
    proc.returncode = 0
    proc.stdout.readline.side_effect = [
        b"startup text\n", b"\xff\n", b"[]\n", b'{"id":0,"result":{}}\n',
        b'{"id":1,"result":{}}\n', b'{"method":"thread/started"}\n',
        b'{"id":2,"result":{}}\n', b'{"id":3,"result":{"turn":{"id":"a"}}}\n',
        json.dumps({"method": "turn/completed", "params": {"threadId": thread,
                    "turn": {"id": "a", "status": "completed"}}}).encode(encoding="utf-8"),
    ]
    monkeypatch.setattr(resume, "resolve_win_cli", lambda name: ["codex.exe"])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    assert asyncio.run(resume.resume_thread(thread, "检查"))
    calls = [json.loads(call.args[0]) for call in proc.stdin.write.call_args_list]
    assert [p["method"] for p in calls] == ["initialize", "initialized", "thread/resume", "turn/start"]
    assert calls[-1]["params"]["input"][0]["text"] == "检查"
    proc.stdin.close.assert_called_once()
    proc.kill.assert_not_called()


def test_pending_delivery_wakeups_and_retry(core, monkeypatch):
    _, db = core
    thread = str(uuid4())
    with db.db_session(write=True) as conn:
        conn.execute("INSERT INTO agents(conv_id,handle,platform,platform_session_ref) "
                     "VALUES('agent','Bot','codex',?)", (thread,))
        conn.execute("INSERT INTO messages(room_id,sender_id,sender_role,sender_handle,content) "
                     "VALUES(1,'1','human','H','private message')")
        conn.execute("INSERT INTO message_acks(seq,conv_id,status) VALUES(1,'agent','pending')")
    proc = fake_process()
    proc.returncode = 0
    proc.wait.side_effect = [1, 0]
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(queue, "resolve_win_cli", lambda name: ["node.exe", "codex.js"])

    async def scenario():
        wakeups = queue.Wakeups(delay=0)
        assert not await queue.deliver_pending("agent")
        one = wakeups.schedule("agent")
        assert one is wakeups.schedule("agent")
        assert await one == 1
        assert not await queue.deliver_pending("agent")
        cancelled = wakeups.schedule("agent")
        await wakeups.close()
        assert cancelled.cancelled()

    asyncio.run(scenario())
    assert spawn.await_count == 2
    assert spawn.call_args.args[:-1] == ("node.exe", "codex.js", "queue", "--thread", thread, "--message")
    assert "private message" not in spawn.call_args.args[-1]
    assert spawn.call_args.kwargs["creationflags"] == win.CREATE_NO_WINDOW
    assert spawn.call_args.kwargs["env"]["PYTHONUTF8"] == "1"
    with db.db_session() as conn:
        ack = conn.execute("SELECT * FROM message_acks").fetchone()
        assert ack["status"] == "delivered" and db.parse_iso(ack["delivered_at"]).tzinfo


def test_queue_concurrency_cooldown_and_invalid_uuid(monkeypatch):
    clock = Mock(return_value=0)
    monkeypatch.setattr(queue, "time", SimpleNamespace(monotonic=clock))
    thread = str(uuid4())

    async def send(*args):
        await asyncio.sleep(0)
        return True

    capture = AsyncMock(side_effect=send)
    monkeypatch.setattr(queue, "_send", capture)

    async def scenario():
        for bad in ("x", thread.replace("-", ""), thread + " --version", None):
            assert not await queue.queue_message(bad, "wake")
            assert not await resume.resume_thread(bad, "wake")
        capture.assert_not_called()
        delivered = await asyncio.gather(*(queue.queue_message(thread, "wake") for _ in range(20)))
        assert sum(delivered) == 1
        clock.return_value = 599.9
        assert not await queue.queue_message(thread.upper(), "wake")
        clock.return_value = 600
        assert await queue.queue_message(thread, "wake")
        assert await queue.queue_alarm(thread, 4, "timer")
        assert not await queue.queue_alarm(thread, 4, "timer")
        assert not queue._locks
        capture.side_effect = None
        capture.return_value = False
        fallback = AsyncMock(return_value=True)
        monkeypatch.setattr(queue, "resume_thread", fallback)
        assert await queue.queue_message(thread, "other", resume_on_failure=True)
        fallback.assert_awaited_once_with(thread, "other")

    asyncio.run(scenario())


def test_queue_timeout_and_tree_cleanup(monkeypatch):
    proc = fake_process()
    proc.pid = 12345
    proc.wait.side_effect = [asyncio.TimeoutError, 1]
    kill = Mock()
    monkeypatch.setattr(resume, "kill_process_tree", kill)
    monkeypatch.setattr(queue, "resolve_win_cli", lambda name: ["codex.exe"])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    assert not asyncio.run(queue.queue_message(str(uuid4()), "wake"))
    if sys.platform == "win32":
        kill.assert_called_once_with(proc.pid)
    proc.kill.assert_called_once()
    assert proc.wait.await_count == 2
    assert not queue._locks


def test_claude_quota_concurrent_replace_and_retry(core, monkeypatch):
    config, _ = core
    replace = os.replace
    attempts = []

    def retry(source, target):
        attempts.append(source)
        if len(attempts) <= 2:
            raise PermissionError(5, "busy")
        replace(source, target)

    monkeypatch.setattr(os, "replace", retry)

    def write_and_read(number):
        payload = {"five_hour": {"used_percentage": number, "resets_at": "2026-01-01T04:00:00Z"},
                   "seven_day": {"used_percentage": number}, "access_token": "excluded"}
        quota.store_claude_quota(payload)
        current = quota.get_claude_quota()
        assert current["five_hour"]["used_percentage"] == current["seven_day"]["used_percentage"]
        assert current["five_hour"]["resets_at"].endswith("Z")
        assert "access_token" not in current

    before = set(config.DATA_DIR.iterdir())
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(write_and_read, range(200)))
    assert len(attempts) >= 202
    path = config.DATA_DIR / "claude-quota.json"
    assert set(config.DATA_DIR.iterdir()) - before == {path}
    assert "excluded" not in path.read_text(encoding="utf-8")


def test_codex_tail_and_ttl(tmp_path, monkeypatch):
    clock = Mock(return_value=100)
    monkeypatch.setattr(quota, "time", SimpleNamespace(monotonic=clock))
    session_id = str(uuid4())
    file = tmp_path / "2026/01/02" / f"rollout-date-{session_id}.jsonl"
    file.parent.mkdir(parents=True)
    info = {"last_token_usage": {"total_tokens": 4000}, "total_token_usage": {"total_tokens": 99999},
            "model_context_window": 16000}
    event = {"type": "event_msg", "payload": {"type": "token_count", "info": info}}
    limits = {"primary": {"used_percent": 55}}
    latest = {"type": "token_count", "rate_limits": limits, "info": None}
    file.write_text("x" * 1100000 + "\n" + json.dumps(event) + "\n" + json.dumps(latest)
                    + '\n{"partial"', encoding="utf-8")
    expected = {"rate_limits": limits, "context_used": 4000, "context_limit": 16000,
                "context_percent": 25.0}
    assert quota.get_codex_quota(session_id, root=tmp_path) == expected
    assert quota.get_codex_quota("other", root=tmp_path) == {}
    file.write_text("", encoding="utf-8")
    assert quota.get_codex_quota(session_id, root=tmp_path) == expected
    clock.return_value += 31
    assert quota.get_codex_quota(session_id, root=tmp_path) == {}


def test_agy_usage_and_transcript(tmp_path, monkeypatch):
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout='{"remaining":75}'))
    monkeypatch.setattr(quota, "resolve_win_cli", lambda name: ["agy.exe"])
    monkeypatch.setattr(quota.subprocess, "run", run)
    path = tmp_path / "conversation/.system_generated/logs/transcript.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text('{"metadata":{"tokenUsage":{"inputTokens":300,"outputTokens":20,'
                    '"contextWindow":1000}}}\nnot-json\n', encoding="utf-8")
    result = quota.get_agy_quota("conversation", root=tmp_path)
    assert result == {"rate_limits": {"remaining": 75}, "context_used": 320,
                      "context_limit": 1000, "context_percent": 32.0}
    assert run.call_args.args[0] == ["agy.exe", "usage", "--json"]
    assert run.call_args.kwargs["env"]["PYTHONUTF8"] == "1"
    assert run.call_args.kwargs["creationflags"] == win.CREATE_NO_WINDOW
    assert quota.get_agy_quota("conversation", root=tmp_path) == result
    run.assert_called_once()
    quota.clear_quota_cache()
    assert quota.get_agy_quota(root=tmp_path) == result
    assert run.call_count == 2


def test_agy_usage_official_groups_and_claude_buckets(core, tmp_path, monkeypatch):
    official_json = json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.586, "reset_time": "2027-01-04T04:04:06Z"},
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.727, "reset_time": "2026-12-28T21:44:47Z"},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0},
                            {"id": "3p-5h", "window": "5h", "remaining_fraction": 0.9},
                        ],
                    },
                ]
            },
        },
    })
    monkeypatch.setattr(quota, "resolve_win_cli", lambda name: ["agy.exe"])
    monkeypatch.setattr(
        quota.subprocess,
        "run",
        Mock(return_value=SimpleNamespace(returncode=0, stdout=official_json)),
    )
    res = quota.get_agy_quota(root=tmp_path)
    rl = res["rate_limits"]
    assert rl["five_hour"] == {"used_percentage": 27.3, "remaining_percentage": 72.7, "resets_at": "2026-12-28T21:44:47Z"}
    assert rl["seven_day"] == {"used_percentage": 41.4, "remaining_percentage": 58.6, "resets_at": "2027-01-04T04:04:06Z"}
    assert len(rl["groups"]) == 2
    assert rl["groups"][1]["name"] == "Claude and GPT models"
    assert rl["groups"][1]["five_hour"]["used_percentage"] == 10.0

    # Claude bucket-style payload normalization (report_usage.py format)
    stored = quota.store_claude_quota({
        "buckets": [
            {"window": "5h", "used_pct": 18.5, "reset_time": "2026-12-29T05:00:00Z"},
            {"window": "weekly", "used_pct": 42.0, "reset_time": "2027-01-04T00:00:00Z"},
        ]
    })
    assert stored["rate_limits"]["five_hour"]["used_percentage"] == 18.5
    assert stored["rate_limits"]["seven_day"]["used_percentage"] == 42.0
    assert quota.get_claude_quota()["rate_limits"]["five_hour"]["used_percentage"] == 18.5


@WINDOWS
def test_ntfs_junction_refused(tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    root.mkdir()
    other = tmp_path / "sessions-other"
    other.mkdir()
    (other / "transcript.jsonl").write_text('{"usage":{"totalTokens":123}}', encoding="utf-8")
    (other / "rollout.jsonl").write_text('{"type":"token_count","rate_limits":{"used":1}}',
                                         encoding="utf-8")
    junction = root / "linked"
    cmd = ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(other)]
    subprocess.run(cmd, **win.subprocess_options(cmd), capture_output=True,
                   check=True, encoding="utf-8", errors="replace")
    monkeypatch.setattr(quota, "resolve_win_cli", lambda name: [])
    try:
        assert not quota._inside(root, junction / "transcript.jsonl")
        assert quota.get_agy_quota(root=root) == {}
        assert quota.get_codex_quota(root=root) == {}
        assert quota.get_codex_quota(root=junction) == {}
    finally:
        junction.rmdir()
