"""Unit and API tests for AgentDeck update checks, safe installation, and restart handoff."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from email.message import Message as EmailMessage
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from server import config
from server.app import create_app
from server.services import quota_service, update_service, win_native

ORIGIN = "http://localhost:8765"
SHA_OLD = "1111111111111111111111111111111111111111"
SHA_NEW = "2222222222222222222222222222222222222222"


@pytest.fixture(autouse=True)
def isolate_update_state(core, tmp_path, monkeypatch):
    project_root = tmp_path / "repo"
    project_root.mkdir(parents=True, exist_ok=True)
    (project_root / "pyproject.toml").write_text(
        '[project]\nname = "agentdeck"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    monkeypatch.setattr(config, "PROJECT_ROOT", project_root)
    monkeypatch.setenv("AGENTDECK_DISABLE_AUTO_UPDATE_CHECK", "1")
    monkeypatch.setenv("AGENTDECK_GIT_BIN", "")
    monkeypatch.setenv("AGENTDECK_NPM_BIN", "")
    update_service.reset_runtime_state()
    update_service.register_restart_handler("external", None)
    yield project_root
    update_service.reset_runtime_state()
    update_service.register_restart_handler("external", None)


class _FakeResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None, status: int = 200):
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = EmailMessage()
        for k, v in (headers or {}).items():
            self.headers[k] = v

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _make_zip(path: Path, entries: dict[str, bytes], *, symlink_entry: str | None = None) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        if symlink_entry is not None:
            info = zipfile.ZipInfo(symlink_entry)
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, b"/etc/passwd")
    return path


def test_github_url_and_redirect_ssrf_allowlist():
    for ok_url in (
        "https://api.github.com/repos/thule-xero-frost/AgentDeck/commits/main",
        "https://github.com/thule-xero-frost/AgentDeck",
        "https://codeload.github.com/thule-xero-frost/AgentDeck/legacy.zip/refs/heads/main",
        "https://objects.githubusercontent.com/github-production-release-asset/foo",
    ):
        assert update_service._validate_github_url(ok_url) == ok_url

    for bad_url in (
        "http://api.github.com/repos/a/b",
        "file:///C:/Windows/System32/drivers/etc/hosts",
        "https://127.0.0.1/api",
        "https://evil.example/zip",
        "https://user:pass@api.github.com/repos/a/b",
        "https://api.github.com:8443/repos/a/b",
    ):
        with pytest.raises(ValueError):
            update_service._validate_github_url(bad_url)

    handler = update_service._SafeGitHubRedirectHandler()
    req = urllib.request.Request(
        "https://api.github.com/repos/thule-xero-frost/AgentDeck/zipball/main",
        headers={"If-None-Match": '"abc"'},
    )
    for bad_target in ("http://127.0.0.1:42917/api/health", "https://evil.test/x.zip", "file:///etc/passwd"):
        with pytest.raises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, bad_target)

    redirected = handler.redirect_request(
        req, None, 302, "Found", {},
        "https://codeload.github.com/thule-xero-frost/AgentDeck/legacy.zip/main",
    )
    assert redirected is not None
    assert redirected.full_url.startswith("https://codeload.github.com/")
    assert not redirected.has_header("If-none-match")


def test_branch_validation_rejects_flag_injection():
    assert update_service._validate_branch_name("main") == "main"
    assert update_service._validate_branch_name("release/v1.0") == "release/v1.0"
    for bad in ("--upload-pack=calc", "-u", "../main", "a//b", "branch.lock", ""):
        with pytest.raises(ValueError):
            update_service._validate_branch_name(bad)


def test_safe_extract_zip_rejects_traversal_ads_device_symlink_and_bomb(tmp_path, monkeypatch):
    bad_cases = [
        ({"owner-repo-1/../../escape.txt": b"evil"}, None),
        ({"/abs/escape.txt": b"evil"}, None),
        ({"C:/Windows/escape.txt": b"evil"}, None),
        ({"owner-repo-1/server/a:ads.txt": b"evil"}, None),
        ({"owner-repo-1/server/CON.txt": b"evil"}, None),
        ({"owner-repo-1/server/ok.py": b"ok"}, "owner-repo-1/server/link"),
    ]
    for idx, (entries, symlink) in enumerate(bad_cases):
        zp = _make_zip(tmp_path / f"bad_{idx}.zip", entries, symlink_entry=symlink)
        stage = tmp_path / f"stage_{idx}"
        stage.mkdir()
        with pytest.raises(ValueError):
            update_service._safe_extract_zip(zp, stage)

    # Zip bomb protection (exceeds MAX_EXTRACTED_BYTES)
    monkeypatch.setattr(update_service, "MAX_EXTRACTED_BYTES", 1024)
    bomb = _make_zip(tmp_path / "bomb.zip", {"owner-repo-1/big.txt": b"A" * 4096})
    stage_bomb = tmp_path / "stage_bomb"
    stage_bomb.mkdir()
    with pytest.raises(ValueError, match="maximum extracted size"):
        update_service._safe_extract_zip(bomb, stage_bomb)


def test_zip_overlay_preserves_protected_data_rooms_venv_and_records_baseline(isolate_update_state, tmp_path, monkeypatch):
    root = isolate_update_state
    # Populate protected sentinel files inside project root AND custom DATA_DIR/ROOMS_DIR
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "data" / "agentdeck.db").write_bytes(b"KEEP-LOCAL-DB")
    (root / "data" / "settings.json").write_text('{"theme":"glass"}', encoding="utf-8")
    (root / "rooms" / "general").mkdir(parents=True, exist_ok=True)
    (root / "rooms" / "general" / "keep.txt").write_text("USER-ROOM-FILE", encoding="utf-8")
    (root / ".venv" / "Scripts").mkdir(parents=True, exist_ok=True)
    (root / ".venv" / "Scripts" / "python.exe").write_bytes(b"KEEP-VENV")
    (root / ".env").write_text("SECRET=1", encoding="utf-8")
    (root / "web" / "dist").mkdir(parents=True, exist_ok=True)
    (root / "web" / "dist" / "index.html").write_text("OLD-DIST", encoding="utf-8")
    (root / "server").mkdir(parents=True, exist_ok=True)
    (root / "server" / "old.py").write_text("v=1", encoding="utf-8")

    # Initial ZIP install has no baseline commit
    zip_bytes = io.BytesIO()
    with zipfile.ZipFile(zip_bytes, "w") as zf:
        zf.writestr("thule-xero-frost-AgentDeck-2222222/pyproject.toml", '[project]\nname = "agentdeck"\nversion = "0.2.0"\n')
        zf.writestr("thule-xero-frost-AgentDeck-2222222/server/old.py", "v=2")
        zf.writestr("thule-xero-frost-AgentDeck-2222222/data/agentdeck.db", "OVERWRITE-ATTEMPT")
        zf.writestr("thule-xero-frost-AgentDeck-2222222/rooms/general/keep.txt", "OVERWRITE-ROOM")
        zf.writestr("thule-xero-frost-AgentDeck-2222222/.venv/Scripts/python.exe", "OVERWRITE-VENV")
        zf.writestr("thule-xero-frost-AgentDeck-2222222/.env", "OVERWRITE-ENV")
        zf.writestr("thule-xero-frost-AgentDeck-2222222/web/dist/index.html", "OVERWRITE-DIST")
    archive = zip_bytes.getvalue()

    commit_payload = json.dumps({
        "sha": SHA_NEW,
        "html_url": f"https://github.com/thule-xero-frost/AgentDeck/commit/{SHA_NEW}",
        "commit": {"message": "feat: auto updater\n\ndetails", "committer": {"date": "2026-12-29T08:00:00Z"}},
    }).encode("utf-8")

    class _FakeOpener:
        def open(self, req, timeout=8):
            if "/commits/" in req.full_url:
                return _FakeResponse(commit_payload, {"ETag": '"etag-1"'})
            if "/zipball/" in req.full_url:
                return _FakeResponse(archive)
            raise AssertionError(f"Unexpected URL: {req.full_url}")

    monkeypatch.setattr(update_service, "_build_github_opener", lambda: _FakeOpener())

    checked = update_service.check_for_updates(force=True)
    assert checked["install_mode"] == "zip"
    assert checked["current_commit"] is None
    assert checked["update_available"] is True
    assert checked["needs_baseline"] is True

    result = update_service.start_update(auto_restart=False, background=False)
    assert result["state"] == "restart_required"
    assert result["current_version"] == "0.2.0"
    assert result["current_commit"] == SHA_NEW
    assert result["update_available"] is False
    assert result["needs_baseline"] is False

    # Verify code updated while ALL protected files kept byte-for-byte
    assert (root / "server" / "old.py").read_text(encoding="utf-8") == "v=2"
    assert (root / "data" / "agentdeck.db").read_bytes() == b"KEEP-LOCAL-DB"
    assert (root / "data" / "settings.json").read_text(encoding="utf-8") == '{"theme":"glass"}'
    assert (root / "rooms" / "general" / "keep.txt").read_text(encoding="utf-8") == "USER-ROOM-FILE"
    assert (root / ".venv" / "Scripts" / "python.exe").read_bytes() == b"KEEP-VENV"
    assert (root / ".env").read_text(encoding="utf-8") == "SECRET=1"
    assert (root / "web" / "dist" / "index.html").read_text(encoding="utf-8") == "OLD-DIST"

    # Subsequent check against same SHA reports up_to_date
    rechecked = update_service.check_for_updates(force=True)
    assert rechecked["state"] == "up_to_date"
    assert rechecked["update_available"] is False


def test_etag_304_rate_limit_and_offline_degradation(monkeypatch):
    seen_headers: list[dict[str, str]] = []
    commit_payload = json.dumps({
        "sha": SHA_NEW,
        "html_url": f"https://github.com/thule-xero-frost/AgentDeck/commit/{SHA_NEW}",
        "commit": {"message": "release notes", "committer": {"date": "2026-12-29T08:00:00Z"}},
    }).encode("utf-8")

    mode = ["ok"]

    class _FakeOpener:
        def open(self, req, timeout=8):
            seen_headers.append(dict(req.header_items()))
            if mode[0] == "ok":
                return _FakeResponse(commit_payload, {"ETag": '"v1"'})
            if mode[0] == "304":
                raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", EmailMessage(), None)
            if mode[0] == "429":
                hdrs = EmailMessage()
                hdrs["Retry-After"] = "120"
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", hdrs, None)
            raise urllib.error.URLError("offline")

    monkeypatch.setattr(update_service, "_build_github_opener", lambda: _FakeOpener())

    first = update_service.check_for_updates(force=True)
    assert first["latest_commit"] == SHA_NEW

    # Second check sends If-None-Match and survives 304 without losing cached SHA
    mode[0] = "304"
    second = update_service.check_for_updates(force=True)
    assert any(h.get("If-none-match") == '"v1"' for h in seen_headers)
    assert second["latest_commit"] == SHA_NEW
    assert second["error"] is None

    # Offline returns structured status without raising
    mode[0] = "offline"
    off = update_service.check_for_updates(force=True)
    assert off["state"] == "offline"
    assert off["error"]

    # Rate limit returns retry_after and caches backoff (no extra HTTP call while backed off)
    mode[0] = "429"
    calls_before = len(seen_headers)
    rl = update_service.check_for_updates(force=True)
    assert rl["state"] == "rate_limited"
    assert rl["retry_after"] == 120
    assert len(seen_headers) == calls_before + 1
    rl2 = update_service.check_for_updates(force=True)
    assert rl2["state"] == "rate_limited"
    assert len(seen_headers) == calls_before + 1


@pytest.mark.parametrize("name", ["npm", "npx"])
@pytest.mark.parametrize("base", ["%~dp0", "$PSScriptRoot", "${PSScriptRoot}"])
def test_resolve_win_cli_skips_npm_prefix(tmp_path, monkeypatch, name, base):
    node = tmp_path / "node.exe"
    node.touch()
    bin_dir = tmp_path / "node_modules/npm/bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "npm-prefix.js").touch()
    cli = bin_dir / f"{name}-cli.js"
    cli.touch()
    if base == "%~dp0":
        shim = tmp_path / f"{name}.cmd"
        script = (
            r'SET "NPM_PREFIX_JS=%~dp0\node_modules\npm\bin\npm-prefix.js"' "\n"
            rf'SET "{name.upper()}_CLI_JS=%~dp0\node_modules\npm\bin\{cli.name}"'
        )
    else:
        shim = tmp_path / f"{name}.ps1"
        script = (
            f'$NPM_PREFIX_JS="{base}/node_modules/npm/bin/npm-prefix.js"\n'
            f'$NPM_CLI_JS="{base}/node_modules/npm/bin/{cli.name}"'
        )
    shim.write_text(script, encoding="utf-8")
    monkeypatch.setattr(win_native, "_which", {shim.name: str(shim)}.get)
    assert win_native.resolve_win_cli(name) == [str(node), str(cli)]
    cli.unlink()
    assert win_native.resolve_win_cli(name) == []


def test_resolve_win_cli_prefers_named_cli_then_first_valid_entry(tmp_path, monkeypatch):
    shim = tmp_path / "npm.cmd"
    shim.write_text(
        '"%~dp0/node_modules/../npm-cli.js"\n'
        '"%~dp0/node_modules/missing/npm-cli.js"\n'
        '"%~dp0/node_modules/helper.js"\n'
        '"%~dp0/node_modules/other.js"\n'
        '"%~dp0/node_modules/npm-cli.js"',
        encoding="utf-8",
    )
    (tmp_path / "npm-cli.js").touch()
    modules = tmp_path / "node_modules"
    modules.mkdir()
    for filename in ("helper.js", "other.js", "npm-cli.js"):
        (modules / filename).touch()
    node = str(tmp_path / "external/node.exe")
    monkeypatch.setattr(win_native, "_which", {"npm.cmd": str(shim), "node.exe": node}.get)
    assert win_native.resolve_win_cli("npm") == [node, str(modules / "npm-cli.js")]
    (modules / "npm-cli.js").unlink()
    assert win_native.resolve_win_cli("npm") == [node, str(modules / "helper.js")]


@pytest.mark.parametrize("override", ["", "npm-prefix.js", "npm.CMD", "npm.ps1"])
def test_find_npm_cmd_rejects_invalid_override(tmp_path, monkeypatch, override):
    if override:
        path = tmp_path / override
        path.touch()
        monkeypatch.setenv("AGENTDECK_NPM_BIN", str(path))
    monkeypatch.setattr(win_native, "resolve_win_cli", lambda name: ["npm.exe"])
    monkeypatch.setattr(update_service, "_find_node_exe", lambda hint_dir=None: "node.exe")
    assert update_service.find_npm_cmd() == []


@pytest.mark.parametrize("entry", ["npm-prefix.js", "other.js"])
def test_find_npm_cmd_falls_back_to_node_sibling(tmp_path, monkeypatch, entry):
    monkeypatch.delenv("AGENTDECK_NPM_BIN")
    node = tmp_path / "node.exe"
    node.touch()
    cli = tmp_path / "node_modules/npm/bin/npm-cli.js"
    cli.parent.mkdir(parents=True)
    invalid = cli.with_name(entry)
    invalid.touch()
    monkeypatch.setattr(win_native, "resolve_win_cli", lambda name: [str(node), str(invalid)])
    monkeypatch.setattr(update_service, "_find_node_exe", lambda: str(node))
    assert update_service.find_npm_cmd() == []
    cli.touch()
    assert update_service.find_npm_cmd() == [str(node), str(cli)]


def test_git_dirty_worktree_refusal_and_web_dist_rollback(isolate_update_state, monkeypatch):
    root = isolate_update_state
    (root / ".git").mkdir()
    monkeypatch.setattr(update_service, "find_git_exe", lambda: "C:/fake/git.exe")

    calls: list[list[str]] = []

    def _fake_run(argv, *, cwd, timeout=45.0):
        calls.append(list(argv))
        if argv[1:3] == ["rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(argv, 0, SHA_OLD + "\n", "")
        if argv[1:3] == ["rev-parse", "--abbrev-ref"]:
            return subprocess.CompletedProcess(argv, 0, "main\n", "")
        if argv[1] == "status":
            return subprocess.CompletedProcess(argv, 0, " M server/app.py\n?? data/agentdeck.db\n", "")
        raise AssertionError(f"Should not execute git pull on dirty tree: {argv}")

    monkeypatch.setattr(update_service, "_run_subprocess", _fake_run)
    update_service._save_persisted_state({"latest_commit": SHA_NEW})

    res = update_service.start_update(auto_restart=False, background=False)
    assert res["state"] == "error"
    assert res["error"] == "dirty_worktree"
    assert res["dirty_files"] == ["server/app.py"]
    assert not any("pull" in cmd for cmd in calls)

    # Now test web/dist backup + rollback when npm run build wipes dist and fails
    (root / "web" / "dist").mkdir(parents=True, exist_ok=True)
    (root / "web" / "node_modules").mkdir(parents=True, exist_ok=True)
    (root / "web" / "package.json").write_text('{"name":"w"}', encoding="utf-8")
    (root / "web" / "dist" / "index.html").write_text("KEEP-WORKING-UI", encoding="utf-8")
    monkeypatch.setattr(update_service, "find_npm_cmd", lambda: ["C:/fake/node.exe", "C:/fake/npm-cli.js"])

    def _failing_build(argv, *, cwd, timeout=45.0):
        # Simulate Vite emptying web/dist before failing
        (root / "web" / "dist" / "index.html").unlink(missing_ok=True)
        return subprocess.CompletedProcess(argv, 1, "", "tsc error")

    monkeypatch.setattr(update_service, "_run_subprocess", _failing_build)
    ok, msg = update_service._rebuild_web_dist(root, None)
    assert ok is False
    assert "restored previous web/dist" in msg
    assert "tsc error" in msg
    assert (root / "web" / "dist" / "index.html").read_text(encoding="utf-8") == "KEEP-WORKING-UI"


@pytest.mark.parametrize(("failure", "expected"), [
    ("install_noop", "web/node_modules"),
    ("install_error", "install error"),
    ("install_timeout", "timed out"),
    ("build_noop", "web/dist/index.html was not produced"),
    ("build_timeout", "timed out"),
    ("build_exception", "unexpected failure"),
])
def test_web_dist_rollback_after_install_or_build(isolate_update_state, monkeypatch, failure, expected):
    root = isolate_update_state
    web = root / "web"
    dist = web / "dist"
    dist.mkdir(parents=True)
    (web / "package.json").write_text("{}", encoding="utf-8")
    index = dist / "index.html"
    index.write_bytes(b"working")
    asset = dist / "app.js"
    asset.write_bytes(b"original")
    monkeypatch.setattr(update_service, "find_npm_cmd", lambda: ["node.exe", "npm-cli.js"])

    def fake_npm(argv, *, cwd, timeout):
        assert cwd == web
        if argv[2] == "install":
            assert index.read_bytes() == b"working"
            if failure.startswith("install_"):
                asset.write_bytes(b"partial install")
                if failure == "install_timeout":
                    raise subprocess.TimeoutExpired(argv, timeout)
                if failure == "install_error":
                    return subprocess.CompletedProcess(argv, 1, "", "install error")
            else:
                (web / "node_modules").mkdir()
        else:
            assert argv[2:] == ["run", "build"]
            assert (web / "node_modules").is_dir()
            assert not index.exists()
            if failure != "build_noop":
                index.write_bytes(b"incomplete")
                asset.unlink()
                if failure == "build_timeout":
                    raise subprocess.TimeoutExpired(argv, timeout)
                raise ValueError("unexpected failure")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(update_service, "_run_subprocess", fake_npm)
    ok, msg = update_service._rebuild_web_dist(root, None)
    assert ok is False
    assert "restored previous web/dist" in msg
    assert expected in msg
    assert index.read_bytes() == b"working"
    assert asset.read_bytes() == b"original"


@pytest.fixture
def legacy_web(isolate_update_state):
    web = isolate_update_state / "web"
    (web / "src" / "components").mkdir(parents=True)
    (web / "public" / "icons").mkdir(parents=True)
    (web / "dist").mkdir()
    (web / "node_modules").mkdir()
    (web / "package.json").write_bytes(b"{}")
    (web / "src/components/App.tsx").write_bytes(b"new UI")
    index = web / "dist/index.html"
    index.write_bytes(b"old UI")
    os.utime(index, (1000000000, 1000000000))
    return web


def test_web_dist_missing_package_or_index(isolate_update_state):
    root = isolate_update_state
    assert not update_service.is_web_dist_stale(root)
    assert update_service.compute_web_source_hash(root) is None
    (root / "web").mkdir()
    (root / "web/package.json").write_bytes(b"{}")
    update_service._save_persisted_state({
        "web_dist_source_hash": update_service.compute_web_source_hash(root),
    })
    assert update_service.is_web_dist_stale(root)


@pytest.mark.parametrize("source", [
    "package.json", "index.html", "vite.config.ts", "tsconfig.json",
    "src/components/App.tsx", "public/icons/logo.svg",
])
def test_legacy_web_dist_uses_latest_source_mtime(legacy_web, source):
    web = legacy_web
    index = web / "dist/index.html"
    (web / source).touch()
    for path in (web / "package.json", web / "src/components/App.tsx", web / source):
        os.utime(path, (1000000000, 1000000000))
    os.utime(index, (1000000010, 1000000010))
    (web / "dist/generated.js").touch()
    (web / "node_modules/dependency.js").touch()
    assert not update_service.is_web_dist_stale(web.parent)
    os.utime(web / source, (1000000020, 1000000020))
    assert update_service.is_web_dist_stale(web.parent)


def test_web_dist_hash_takes_precedence_over_mtime(legacy_web):
    root = legacy_web.parent
    source = legacy_web / "src/components/App.tsx"
    digest = update_service.compute_web_source_hash(root)
    assert digest and len(digest) == 64
    update_service._save_persisted_state({"web_dist_source_hash": digest})
    source.touch()
    assert not update_service.is_web_dist_stale(root)
    source.write_bytes(b"changed")
    (legacy_web / "dist/index.html").touch()
    assert update_service.is_web_dist_stale(root)
    source.write_bytes(b"new UI")
    source.rename(source.with_name("Renamed.tsx"))
    assert update_service.is_web_dist_stale(root)


def test_ensure_fresh_web_dist_reloads_once(legacy_web, monkeypatch):
    root = legacy_web.parent
    old_id = update_service.get_boot_id()
    monkeypatch.setattr(update_service, "BOOT_ID", old_id)
    monkeypatch.setattr(update_service, "find_npm_cmd", lambda: ["npm"])
    events = []

    def capture(event, *, room_id):
        assert event["type"] == "update_status" and room_id is None
        events.append((event["status"], update_service.get_boot_id()))

    def build(argv, *, cwd, timeout):
        assert update_service._update_lock.locked()
        assert argv == ["npm", "run", "build"] and cwd == legacy_web
        (cwd / "dist/index.html").write_bytes(b"rebuilt")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(update_service.broker, "publish_sse", capture)
    monkeypatch.setattr(update_service, "_run_subprocess", build)
    result = update_service.ensure_fresh_web_dist(reload_pause_sec=0)
    assert result["state"] == "up_to_date" and result["error"] is None
    assert result["step"] is None and result["progress"] == 0
    assert not update_service._update_lock.locked()
    assert (legacy_web / "dist/index.html").read_bytes() == b"rebuilt"
    saved = update_service._load_persisted_state()
    assert saved["web_dist_source_hash"] == update_service.compute_web_source_hash(root)
    first, initial_id = events[0]
    assert (first["state"], first["step"], first["progress"]) == ("updating", "web_build", 70)
    assert first["logs"] and initial_id == old_id
    restart, new_id = events[-2]
    assert (restart["state"], restart["step"], restart["progress"]) == ("restarting", "restarting", 100)
    assert new_id == update_service.get_boot_id() != old_id
    assert events[-1] == (result, new_id)
    count = len(events)
    assert update_service.ensure_fresh_web_dist(reload_pause_sec=0) is None
    assert len(events) == count


@pytest.mark.parametrize("had_dist", [True, False])
def test_ensure_fresh_web_dist_rolls_back_on_failure(legacy_web, monkeypatch, had_dist):
    index = legacy_web / "dist/index.html"
    if not had_dist:
        index.unlink()
        index.parent.rmdir()
    old_id = update_service.get_boot_id()
    update_service._save_persisted_state({"web_dist_source_hash": "previous"})
    monkeypatch.setattr(update_service, "find_npm_cmd", lambda: ["npm"])

    def fail_build(argv, *, cwd, timeout):
        index.parent.mkdir(exist_ok=True)
        index.write_bytes(b"partial")
        return subprocess.CompletedProcess(argv, 1, "", "build failed")

    monkeypatch.setattr(update_service, "_run_subprocess", fail_build)
    result = update_service.ensure_fresh_web_dist(reload_pause_sec=0)
    assert result["state"] == "error" and result["step"] == "web_build"
    assert "build failed" in result["error"]
    if had_dist:
        assert index.read_bytes() == b"old UI"
    else:
        assert not index.exists()
    assert update_service._load_persisted_state()["web_dist_source_hash"] == "previous"
    assert update_service.get_boot_id() == old_id
    assert not update_service._update_lock.locked()


def test_ensure_fresh_web_dist_skips_missing_npm_and_busy_lock(legacy_web, monkeypatch):
    rebuild = Mock()
    monkeypatch.setattr(update_service, "_rebuild_web_dist", rebuild)
    assert update_service.ensure_fresh_web_dist() is None
    monkeypatch.setattr(update_service, "find_npm_cmd", lambda: ["npm"])
    with update_service._update_lock:
        assert update_service.ensure_fresh_web_dist() is None
    rebuild.assert_not_called()
    assert not update_service._status_cache


@pytest.mark.parametrize("guard", [
    "PYTEST_CURRENT_TEST", "AGENTDECK_DISABLE_AUTO_UPDATE_CHECK", "AGENTDECK_DISABLE_AUTO_WEB_REBUILD",
])
def test_auto_web_rebuild_guards(monkeypatch, guard):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AGENTDECK_DISABLE_AUTO_UPDATE_CHECK")
    monkeypatch.delenv("AGENTDECK_DISABLE_AUTO_WEB_REBUILD", raising=False)
    monkeypatch.setenv(guard, "1")
    thread = Mock()
    monkeypatch.setattr(update_service.threading, "Thread", thread)
    update_service.start_auto_web_rebuild()
    thread.assert_not_called()


def test_web_app_serves_dist_created_after_startup(isolate_update_state, monkeypatch):
    dist = isolate_update_state / "web/dist"
    monkeypatch.setattr(config, "WEB_DIST_DIR", dist)
    with TestClient(create_app(), base_url=ORIGIN) as client:
        for response in (client.get("/"), client.post("/demo")):
            assert response.status_code == 404 and response.text == "Not Found"
        dist.mkdir(parents=True)
        assert client.get("/rooms/demo").status_code == 404
        (dist / "index.html").write_bytes(b"new UI")
        for path in ("/", "/rooms/demo"):
            response = client.get(path)
            assert response.status_code == 200 and response.text == "new UI"
            assert response.headers["cache-control"] == "no-store"


def test_pythonw_none_stdio_and_single_flight_lock(isolate_update_state, monkeypatch):
    # Verify _run_subprocess always uses DEVNULL + CREATE_NO_WINDOW even with None stdio handles
    captured_kwargs = {}

    def _fake_subproc_run(argv, **kwargs):
        captured_kwargs.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")

    monkeypatch.setattr(subprocess, "run", _fake_subproc_run)
    monkeypatch.setattr(sys, "stdin", None)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    update_service._run_subprocess(["git.exe", "--version"], cwd=isolate_update_state)
    assert captured_kwargs["stdin"] is subprocess.DEVNULL
    assert captured_kwargs["stdout"] is subprocess.PIPE
    assert captured_kwargs["stderr"] is subprocess.PIPE
    if sys.platform == "win32":
        assert captured_kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW

    # Verify single-flight lock rejects concurrent updates
    assert update_service._update_lock.acquire(blocking=False)
    try:
        with pytest.raises(update_service.UpdateConflictError):
            update_service.start_update(auto_restart=False, background=False)
    finally:
        update_service._update_lock.release()


def test_update_http_endpoints_security_and_html_no_store(isolate_update_state, monkeypatch, tmp_path):
    web_dist = tmp_path / "web_dist"
    web_dist.mkdir()
    (web_dist / "index.html").write_text("<html>v1</html>", encoding="utf-8")
    (web_dist / "app.js").write_text("const version = 1", encoding="utf-8")
    monkeypatch.setattr(config, "WEB_DIST_DIR", web_dist)
    monkeypatch.setattr(quota_service, "get_codex_quota", Mock(return_value={}))
    monkeypatch.setattr(quota_service, "get_agy_quota", Mock(return_value={}))

    app = create_app()
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        for path in ("/", "/index.html", "/rooms/demo"):
            home = client.get(path)
            assert home.status_code == 200
            assert home.text == "<html>v1</html>"
            assert home.headers.get("cache-control") == "no-store"
        asset = client.get("/app.js")
        assert asset.status_code == 200
        assert asset.text == "const version = 1"
        assert "no-store" not in asset.headers.get("cache-control", "")

        # /api/health returns version, boot_id, run_mode
        health = client.get("/api/health")
        assert health.status_code == 200
        hdata = health.json()
        assert hdata["ok"] is True
        assert hdata["boot_id"] == update_service.get_boot_id()
        assert hdata["version"] == "0.1.0"

        # /api/update/status returns 200 with zero Set-Cookie
        st = client.get("/api/update/status")
        assert st.status_code == 200
        assert "set-cookie" not in st.headers

        # Offline check still returns HTTP 200 structured status (never 5xx/4xx)
        monkeypatch.setattr(
            update_service,
            "_build_github_opener",
            lambda: Mock(open=Mock(side_effect=urllib.error.URLError("offline"))),
        )
        chk = client.post("/api/update/check", json={"force": True})
        assert chk.status_code == 200
        assert chk.json()["state"] == "offline"
        assert "set-cookie" not in chk.headers

        # Concurrent apply returns 409
        assert update_service._update_lock.acquire(blocking=False)
        try:
            conflict = client.post("/api/update/apply", json={"auto_restart": False})
            assert conflict.status_code == 409
        finally:
            update_service._update_lock.release()

        # Cross-origin and cross-site requests blocked with 403
        for bad_headers in (
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
            {"Origin": "http://localhost:9999"},
            {"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"},
        ):
            for path in ("/api/update/check", "/api/update/apply", "/api/update/restart"):
                resp = client.post(path, headers=bad_headers)
                assert resp.status_code == 403, (path, bad_headers, resp.status_code)
                assert "set-cookie" not in resp.headers

    # Non-loopback peer blocked with 403
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}, client=("10.0.0.5", 1234)) as remote:
        for path in ("/api/update/check", "/api/update/apply", "/api/update/restart"):
            resp = remote.post(path)
            assert resp.status_code == 403
            assert "set-cookie" not in resp.headers

    # Restart endpoint invokes registered handler cleanly
    restarted = []
    update_service.register_restart_handler("tray", lambda: restarted.append(True))
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        rr = client.post("/api/update/restart")
        assert rr.status_code == 200
        assert rr.json()["restarting"] is True
        assert rr.json()["run_mode"] == "tray"
    deadline = time.monotonic() + 2.0
    while not restarted and time.monotonic() < deadline:
        time.sleep(0.05)
    assert restarted == [True]
