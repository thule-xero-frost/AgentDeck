"""Launch a live isolated AgentDeck instance, seed rich multi-agent data,
and capture Desktop (1440x900) & Mobile (390x844) screenshots in Microsoft Edge
while asserting zero console/page/HTTP errors, zero horizontal overflow,
zero cookies/token storage leaks, and strict HTML preview sandboxing.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
PREVIEW_DIR = ROOT / "visual_previews"
EDGE_CANDIDATES = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _api(
    base: str,
    method: str,
    path: str,
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> dict | list:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req_headers = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    req = Request(f"{base}{path}", data=data, headers=req_headers, method=method)
    try:
        with urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"API {method} {path} failed ({exc.code}): {body}") from exc


def _wait_health(base: str, timeout: float = 45.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            res = _api(base, "GET", "/api/health")
            if isinstance(res, dict) and res.get("ok"):
                return
        except Exception:
            time.sleep(0.15)
    raise TimeoutError(f"Server did not become healthy at {base}")


def _seed_demo_data(base: str, rooms_dir: Path) -> dict[str, str]:
    origin = base.replace("127.0.0.1", "localhost")
    local_headers = {"Origin": origin, "Host": origin.split("://", 1)[1]}

    # 1. Configure password & RAM-only unlock session for clean seeding
    _api(base, "POST", "/api/auth/setup-password", {"password": "demo-password-2026"}, local_headers)
    _api(
        base,
        "POST",
        "/api/auth/mode",
        {"mode": "session_unlock", "password": "demo-password-2026"},
        local_headers,
    )
    unlock = _api(base, "POST", "/api/auth/unlock", {"password": "demo-password-2026"}, local_headers)
    token = unlock["token"]
    human_headers = {**local_headers, "X-Human-Unlock-Token": token}

    # 2. Rooms
    _api(base, "PATCH", "/api/rooms/general", {"name": "主研发协作室", "description": "Windows 多 Agent 架构评审与并行交付"})
    _api(base, "POST", "/api/rooms", {"slug": "release-ops", "name": "发布与压测", "description": "自动化测试、性能基准与发版清单"})

    # 3. Join three agents + report rich context, waiting_approval detail & Claude quota
    agents = [
        ("agy-conv-001", "Gemini", "antigravity", "Gemini 3 Pro", 214000, 524288, "idle"),
        ("codex-conv-002", "Codex", "codex", "gpt-6.3-astra", 97200, 258000, "waiting_approval"),
        ("claude-conv-003", "Opus", "claude", "claude-opus-4", 182000, 400000, "idle"),
    ]
    for cid, handle, platform, model, used, limit, status in agents:
        _api(
            base,
            "POST",
            "/api/rooms/general/join",
            {"conv_id": cid, "handle": handle, "platform": platform, "model": model},
        )
        status_body: dict = {
            "conv_id": cid,
            "status": status,
            "context_used": used,
            "context_limit": limit,
            "context_percent": round((used / limit) * 100.0, 1),
        }
        if status == "waiting_approval":
            status_body.update({
                "approval_client": "Codex",
                "approval_task": "运行端到端验证脚本",
                "approval_hint": "请切回 Codex 窗口点击批准后返回",
                "approval_kind": "client_auth",
            })
        _api(base, "POST", "/api/agents/status", status_body)
    _api(
        base,
        "POST",
        "/api/rooms/release-ops/join",
        {"conv_id": "codex-conv-002", "handle": "Codex", "platform": "codex", "model": "gpt-6.3-astra"},
    )
    _api(
        base,
        "POST",
        "/api/quota/claude",
        {
            "plan": "Max",
            "rate_limits": {
                "five_hour": {"used_percentage": 24, "resets_at": "2026-12-29T04:00:00Z"},
                "seven_day": {"used_percentage": 38, "resets_at": "2027-01-03T00:00:00Z"},
            },
        },
    )

    # 4. Workspace files for PreviewDrawer (Markdown+KaTeX+Mermaid, Diff, CSV, Sandboxed HTML)
    gen_dir = rooms_dir / "general"
    gen_dir.mkdir(parents=True, exist_ok=True)
    md_path = gen_dir / "architecture-review.md"
    md_path.write_text(
        "# AgentDeck 架构评审结论\n\n"
        "本报告汇总三端 Agent 对 **Windows 原生多代理聊天室** 的联合验证结果。\n\n"
        "## 1. 核心吞吐与信噪比指标\n\n"
        "单机 SQLite WAL + `BEGIN IMMEDIATE` 并发写入吞吐公式：\n\n"
        "$$\\text{Throughput} = \\frac{N_{\\text{batch}}}{t_{\\text{wal}} + t_{\\text{fts5}}}$$\n\n"
        "| 模块 | 测试数 | 状态 | Windows 适配 |\n"
        "|---|---:|---|---|\n"
        "| SQLite FTS5 & WAL | 23 | ✅ PASS | NTFS 联接与短路径拦截 |\n"
        "| Auth & WinNative | 35 | ✅ PASS | Windows Hello + RAM 解锁 |\n"
        "| MCP Stdio Server | 35 Tools | ✅ PASS | 纯标准库 UTF-8 LF 帧 |\n\n"
        "## 2. 协作唤醒数据流\n\n"
        "```mermaid\n"
        "flowchart LR\n"
        "  H[\"VERIFIED_HUMAN\"] -->|\"@all / @Agent\"| S[\"FastAPI + SQLite\"]\n"
        "  S -->|\"codex queue\"| C[\"Codex\"]\n"
        "  S -->|\"watch + Hook\"| G[\"Antigravity\"]\n"
        "  S -->|\"MCP stdio\"| O[\"Opus / Cursor\"]\n"
        "```\n",
        encoding="utf-8",
    )
    diff_path = gen_dir / "win_native.diff"
    diff_path.write_text(
        "--- a/server/services/win_native.py\n"
        "+++ b/server/services/win_native.py\n"
        "@@ -152,8 +152,11 @@ def send_toast_notification(room: str, sender: str, preview: str) -> bool:\n"
        "-    script = f'New-BurntToastNotification -Text \"{preview}\"'\n"
        "+    # Pass all untrusted strings through environment variables and XML escape\n"
        "+    env = {\n"
        "+        'CT_TOAST_TITLE': html.escape(f'AgentDeck · #{room}'),\n"
        "+        'CT_TOAST_BODY': html.escape(preview[:140]),\n"
        "+    }\n"
        "+    return _run_hidden_powershell(_TOAST_SCRIPT, env)\n",
        encoding="utf-8",
    )
    csv_path = gen_dir / "benchmarks.csv"
    csv_path.write_text(
        "Stage,Platform,LatencyMs,MemoryMB,Status\n"
        "FTS5 Search (CJK),Windows 11,4.2,38.4,PASS\n"
        "MCP Stdio Roundtrip,Windows 11,6.8,24.1,PASS\n"
        "SSE Fanout (16 clients),Windows 11,1.9,41.0,PASS\n"
        "Windows Hello Verify,Edge 131,12.5,42.2,PASS\n",
        encoding="utf-8",
    )
    html_path = gen_dir / "sandbox-widget.html"
    html_path.write_text(
        "<!doctype html><html><body style='font-family:Segoe UI,sans-serif;background:#141a24;color:#eef4ff;padding:16px;'>"
        "<h3 style='margin:0 0 8px;color:#87d7ff;'>HTML Sandboxed Preview</h3>"
        "<p style='margin:0;color:#b4c0d1;'>Rendered inside opaque-origin <code>sandbox=\"allow-scripts\"</code>.</p>"
        "<script>window.__sandboxProbe = true; try { window.parent.__leaked = true; } catch (e) { document.body.insertAdjacentHTML('beforeend', '<p style=\"color:#82e3b7;margin-top:8px;\">Parent origin blocked: ' + e.name + '</p>'); }</script>"
        "</body></html>",
        encoding="utf-8",
    )
    pdf_path = gen_dir / "release-review-v2.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF\n")

    # 5. Board items
    _api(
        base,
        "PUT",
        "/api/rooms/general/board/goal",
        {"content": "v1.0 Windows 深度增强版发布验收", "label": "里程碑", "value": "v1.0 Windows 深度增强版", "pinned": True},
    )
    _api(
        base,
        "PUT",
        "/api/rooms/general/board/owners",
        {"content": "Gemini 架构 · Codex 实施 · Opus 审查", "label": "分工", "value": "Gemini / Codex / Opus", "pinned": False},
    )

    # 6. Rich messages (Human -> Replies -> Pinned -> Alert -> Second Room)
    m1 = _api(
        base,
        "POST",
        "/api/rooms/general/messages/human",
        {"content": "@all 请各自独立检查 Windows 原生安全边界、FTS5 检索和 MCP stdio 帧纯度，完成后汇总进 `architecture-review.md` 并进入串行共识。"},
        human_headers,
    )[0]
    # Update m1 receipts so Chat displays distinct Acked / Queued / Pending states
    _api(base, "POST", "/api/agents/agy-conv-001/ack", {"seq": m1["seq"], "room": "general"})
    _api(base, "POST", "/api/wake/delivered", {"conv_id": "codex-conv-002", "seq": m1["seq"]})
    m2 = _api(
        base,
        "POST",
        "/api/rooms/general/messages/agent",
        {
            "conv_id": "agy-conv-001",
            "handle": "Gemini",
            "reply_to_seq": m1["seq"],
            "content": (
                "已完成架构与安全边界复核（含 `/api/events`、`/watch`、`/settings` 路由核查），结论已写入报告 `" + str(md_path) + "`。\n\n"
                "- **认证隔离**：零 Cookie，RAM 限时解锁支持一键锁定与改密自动吊销。\n"
                "- **路径隔离**：实测拦截 NTFS 联接与 `::$DATA` 备用数据流。\n\n"
                "```python\n"
                "assert not is_sensitive_path(room_file)\n"
                "assert is_sensitive_path(r'C:\\Users\\demo\\.ssh\\id_rsa')\n"
                "```\n\n"
                "@Codex 请同步你的 diff 和基准数据。"
            ),
        },
    )
    m3 = _api(
        base,
        "POST",
        "/api/rooms/general/messages/agent",
        {
            "conv_id": "codex-conv-002",
            "handle": "Codex",
            "reply_to_seq": m2["seq"],
            "content": (
                "已补充 Toast 防注入补丁与基准表格：\n"
                f"- Diff 补丁：`{diff_path}`\n"
                f"- 性能基准：`{csv_path}`\n\n"
                "96 项后端测试 + 23 项前端测试全绿。@Opus 请完成最后一轮共识复核。"
            ),
        },
    )
    _api(base, "POST", f"/api/rooms/general/messages/{m3['seq']}/pin")
    _api(
        base,
        "POST",
        "/api/rooms/general/messages/agent",
        {
            "conv_id": "claude-conv-003",
            "handle": "Opus",
            "content": (
                f"已完成独立复核与 HTML 沙箱验证（见 `{html_path}`），无同源泄露。\n"
                "@Human 全部验证通过，可确认是否开启正式发布！"
            ),
        },
    )
    _api(
        base,
        "POST",
        "/api/rooms/release-ops/messages/agent",
        {
            "conv_id": "codex-conv-002",
            "handle": "Codex",
            "content": "Windows 11 Edge 压测通过：SQLite FTS5 中文检索 4.2ms，MCP stdio 往返 6.8ms。",
        },
    )

    # 7. Tasks across columns (including an unassigned card showing atomic Claim button)
    task_specs = [
        ("验证 Windows Hello 平台密钥注册", "todo", "high", None, m1["seq"], None),
        ("完成 Edge 桌面与移动端视觉验收", "in_progress", "urgent", "Gemini", m2["seq"], str(md_path)),
        ("审查 Toast 与 Explorer 防注入补丁", "review", "high", "Opus", m3["seq"], str(diff_path)),
        ("实现 35 个 MCP stdio 工具与帧纯度测试", "done", "medium", "Codex", None, str(csv_path)),
    ]
    for title, status, priority, assignee, seq, fpath in task_specs:
        body: dict = {"title": title, "status": status, "priority": priority}
        if assignee is not None:
            body["assignee"] = assignee
        if seq:
            body["source_seq"] = seq
        if fpath:
            body["file_path"] = fpath
        _api(base, "POST", "/api/rooms/general/tasks", body)

    # 8. Historical Completed Workflow #1 + Active Consensus Workflow #2
    wf_old = _api(
        base,
        "POST",
        "/api/rooms/general/workflows",
        {
            "title": "早期版本基线评审（历史归档）",
            "goal": "确认 v0.1.0 基础能力并归档历史记录",
            "participants": ["agy-conv-001"],
            "target_passes": 1,
        },
    )
    wf_old = _api(
        base,
        "POST",
        f"/api/rooms/general/workflows/{wf_old['id']}/submit",
        {"conv_id": "agy-conv-001", "phase": "independent_analysis", "version": wf_old["version"], "content": "初版审计通过。", "notify": False},
    )
    _api(
        base,
        "POST",
        f"/api/rooms/general/workflows/{wf_old['id']}/submit",
        {"conv_id": "agy-conv-001", "phase": "serial_consensus", "version": wf_old["version"], "content": "已定稿归档。", "verdict": "clean_pass", "notify": False},
    )

    wf = _api(
        base,
        "POST",
        "/api/rooms/general/workflows",
        {
            "title": "Windows v1.0 安全与架构联合共识",
            "goal": "三端独立审计后按 Gemini → Codex → Opus 顺序完成 3 轮无异议共识稿",
            "participants": ["agy-conv-001", "codex-conv-002", "claude-conv-003"],
            "target_passes": 3,
        },
    )
    ver = wf["version"]
    for cid, note in (
        ("agy-conv-001", "独立审计完成：认证、NTFS 联接与 FTS5 均满足 P0 基线。"),
        ("codex-conv-002", "独立审计完成：CLI/MCP 与 99 项自动化测试全部通过。"),
        ("claude-conv-003", "独立审计完成：沙箱 iframe 隔离与零 Cookie 验证通过。"),
    ):
        wf = _api(
            base,
            "POST",
            f"/api/rooms/general/workflows/{wf['id']}/submit",
            {"conv_id": cid, "phase": "independent_analysis", "version": ver, "content": note, "artifact_path": str(md_path), "notify": False},
        )
        ver = wf["version"]
    wf = _api(
        base,
        "POST",
        f"/api/rooms/general/workflows/{wf['id']}/submit",
        {
            "conv_id": "agy-conv-001",
            "phase": "serial_consensus",
            "version": ver,
            "content": "共识第 1 轮复核无实质修改，交接给 @Codex。",
            "verdict": "clean_pass",
            "notify": False,
        },
    )

    # 9. Alarms (once, daily, event)
    _api(
        base,
        "POST",
        "/api/rooms/general/alarms",
        {"content": "检查 Windows 打包脚本与快捷方式回归", "schedule_kind": "once", "after_seconds": 3600, "target_kind": "human"},
    )
    _api(
        base,
        "POST",
        "/api/rooms/general/alarms",
        {"content": "每日晨会同步各 Agent 进度", "schedule_kind": "daily", "daily_time": "09:30", "tz_name": "local", "target_kind": "all"},
    )
    _api(
        base,
        "POST",
        "/api/rooms/general/alarms",
        {"name": "build.done", "content": "CI 构建完成，通知 @Opus 验收", "schedule_kind": "event", "event": "build.done", "target_kind": "agent", "target_id": "claude-conv-003", "target_handle": "Opus"},
    )

    return {
        "md_path": str(md_path),
        "diff_path": str(diff_path),
        "csv_path": str(csv_path),
        "html_path": str(html_path),
    }


def _find_edge() -> str:
    for p in EDGE_CANDIDATES:
        if p.is_file():
            return str(p)
    raise FileNotFoundError("Microsoft Edge executable not found")


def _assert_no_overflow(page, label: str) -> None:
    metrics = page.evaluate(
        "() => ({ scrollW: document.documentElement.scrollWidth, innerW: window.innerWidth, "
        "cookie: document.cookie, lsKeys: Object.keys(localStorage), ssKeys: Object.keys(sessionStorage) })"
    )
    if metrics["scrollW"] > metrics["innerW"] + 2:
        raise AssertionError(f"[{label}] Horizontal overflow detected: scrollWidth={metrics['scrollW']} > innerWidth={metrics['innerW']}")
    if metrics["cookie"]:
        raise AssertionError(f"[{label}] Zero-cookie violation: document.cookie={metrics['cookie']!r}")
    for key in metrics["lsKeys"] + metrics["ssKeys"]:
        if "token" in key.lower() or "unlock" in key.lower() or "password" in key.lower():
            raise AssertionError(f"[{label}] Sensitive auth key persisted in web storage: {key}")


def _capture_restarting(page, available: dict, boot_id: str, filename: str) -> str:
    restarting = {
        **available,
        "state": "restarting",
        "step": "restarting",
        "progress": 100,
        "can_restart": True,
        "update_available": False,
        "error": None,
        "logs": ["Update files ready.", "Restart scheduled."],
    }
    apply_url = "**/api/update/apply"
    status_url = "**/api/update/status"
    page.route(apply_url, lambda route: route.fulfill(json=restarting))
    page.route(status_url, lambda route: route.fulfill(json=restarting))
    try:
        panel = page.locator("dialog.modal[open] .update-panel")
        panel.get_by_role("button", name=re.compile(r"^一键(更新|同步)并重启$")).click(timeout=5000)
        # Keep health on the same isolated server and verify both waiting loops run.
        with page.expect_response("**/api/health", timeout=6000) as health, \
                page.expect_response(status_url, timeout=6000) as status, \
                page.expect_response(apply_url, timeout=6000) as apply:
            panel.get_by_role("button", name="确认更新", exact=True).click(timeout=5000)
        assert apply.value.request.method == "POST" and apply.value.request.post_data_json["auto_restart"]
        assert status.value.request.method == "GET"
        assert health.value.json()["boot_id"] == boot_id
        panel.locator(".update-progress progress[value='100']").wait_for(state="visible", timeout=5000)
        panel.get_by_text("无需手动刷新").wait_for(state="visible", timeout=5000)
        assert panel.locator('[role="alert"]').count() == 0, filename
        # App's informational restart toast also has the alert role. Let it dismiss naturally.
        page.locator(".toast", has_text="正在重启 AgentDeck 服务").wait_for(state="detached", timeout=6000)
        assert page.locator('[role="alert"]').count() == 0, filename
        panel.locator(".update-logs").wait_for(state="visible", timeout=5000)
        _assert_no_overflow(page, filename)
        page.screenshot(path=str(PREVIEW_DIR / filename))
        return filename
    finally:
        page.unroute(apply_url)
        page.unroute(status_url)


def main() -> int:
    from playwright.sync_api import sync_playwright

    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    for old in PREVIEW_DIR.glob("*.png"):
        old.unlink()

    port = _free_port()
    base_ip = f"http://127.0.0.1:{port}"
    base_localhost = f"http://localhost:{port}"

    with tempfile.TemporaryDirectory(prefix="agentdeck_e2e_") as tmp:
        tmp_path = Path(tmp)
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = str(ROOT)
        # Isolate Doctor's per-user IDE probes from access-restricted installations.
        env["LOCALAPPDATA"] = str(tmp_path)
        env["AGENTDECK_DATA_DIR"] = str(tmp_path / "data")
        env["AGENTDECK_DB_PATH"] = str(tmp_path / "data" / "agentdeck.db")
        env["AGENTDECK_ROOMS_DIR"] = str(tmp_path / "rooms")
        env["AGENTDECK_DISABLE_AUTO_UPDATE_CHECK"] = "1"
        env["AGENTDECK_AGY_BIN"] = ""
        (tmp_path / "data").mkdir(parents=True, exist_ok=True)
        (tmp_path / "data" / "update-state.json").write_text(
            json.dumps({
                "latest_commit": "abcdef1234567890abcdef1234567890abcdef12",
                "latest_message": "feat: built-in check for updates & one-click updater",
                "published_at": "2026-12-29T08:30:00Z",
                "release_url": "https://github.com/thule-xero-frost/AgentDeck/commit/abcdef1234567890abcdef1234567890abcdef12",
                "checked_at": "2026-12-29T08:35:00Z",
                "checked_ts": time.time(),
                "rate_limit_until": 0,
            }),
            encoding="utf-8",
        )

        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "server.app:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
        )
        try:
            _wait_health(base_ip)
            _seed_demo_data(base_ip, tmp_path / "rooms")
            boot_id = _api(base_ip, "GET", "/api/health")["boot_id"]
            # The isolated uvicorn runner has no restart handler. Simulate the launcher's capability.
            available = {**_api(base_ip, "GET", "/api/update/status"), "can_restart": True}

            edge_exe = _find_edge()
            console_errors: list[str] = []
            page_errors: list[str] = []
            http_errors: list[str] = []
            captured: list[str] = []

            with sync_playwright() as p:
                browser = p.chromium.launch(executable_path=edge_exe, headless=True)

                # --- Desktop 1440x900 ---
                ctx = browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN")
                page = ctx.new_page()
                page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on("response", lambda res: http_errors.append(f"{res.status} {res.url}") if res.status >= 400 else None)

                page.route("**/api/update/status", lambda route: route.fulfill(json=available), times=1)
                page.goto(base_localhost, wait_until="domcontentloaded")
                page.wait_for_selector(".message-list .message", timeout=10000)
                page.wait_for_selector(".sidebar .member", timeout=10000)
                page.wait_for_selector(".sidebar .gauge", timeout=10000)
                # Collapse board briefly & scroll to top so #1 VERIFIED_HUMAN + #2 reply-to + #3 file chips are all visible
                page.locator(".board-zone > .collapse").click()
                page.evaluate("() => { const el = document.querySelector('.message-list'); if (el) el.scrollTop = 0; }")
                page.wait_for_timeout(500)
                _assert_no_overflow(page, "01_desktop_chat_dark")
                out1 = PREVIEW_DIR / "01_desktop_chat_dark.png"
                page.screenshot(path=str(out1))
                captured.append(out1.name)

                # 02: Open Markdown+KaTeX+Mermaid Preview Drawer and verify real SVG Mermaid diagram rendered
                page.locator(".file-chip button", has_text="预览").first.click()
                page.wait_for_selector(".preview-drawer .markdown", timeout=10000)
                page.wait_for_selector(".preview-drawer figure[data-mermaid] svg", timeout=12000)
                page.locator(".preview-drawer figure[data-mermaid] svg").first.scroll_into_view_if_needed()
                page.wait_for_timeout(400)
                _assert_no_overflow(page, "02_desktop_preview_markdown")
                out2 = PREVIEW_DIR / "02_desktop_preview_markdown.png"
                page.screenshot(path=str(out2))
                captured.append(out2.name)

                # 03: Open Sandboxed HTML Preview & assert opaque sandbox isolation
                page.evaluate("() => { const el = document.querySelector('.message-list'); if (el) el.scrollTop = el.scrollHeight; }")
                page.wait_for_timeout(200)
                html_chip = page.locator(".file-chip", has_text="sandbox-widget.html")
                html_chip.locator("button", has_text="预览").click()
                iframe = page.locator(".preview-drawer iframe").first
                iframe.wait_for(state="visible", timeout=8000)
                sandbox_attr = (iframe.get_attribute("sandbox") or "").strip()
                if "allow-same-origin" in sandbox_attr or "allow-scripts" not in sandbox_attr:
                    raise AssertionError(f"Unsafe iframe sandbox attribute: {sandbox_attr!r}")
                page.wait_for_timeout(400)
                leaked = page.evaluate("() => Boolean(window.__leaked)")
                if leaked:
                    raise AssertionError("HTML sandbox leaked into parent window!")
                _assert_no_overflow(page, "03_desktop_preview_sandbox_html")
                out3 = PREVIEW_DIR / "03_desktop_preview_sandbox_html.png"
                page.screenshot(path=str(out3))
                captured.append(out3.name)

                # Close preview drawer
                page.locator(".preview-drawer .panel-header button", has_text="关闭").click()
                page.wait_for_timeout(300)

                # 04: Tasks Kanban Board
                page.locator("nav.views button", has_text="任务").click()
                page.wait_for_selector(".kanban", timeout=8000)
                page.wait_for_timeout(300)
                _assert_no_overflow(page, "04_desktop_tasks_kanban")
                out4 = PREVIEW_DIR / "04_desktop_tasks_kanban.png"
                page.screenshot(path=str(out4))
                captured.append(out4.name)

                # 05: Workflow Independent -> Consensus Stepper (top + scrolled bottom form)
                page.locator("nav.views button", has_text="工作流").click()
                page.wait_for_selector(".stepper", timeout=8000)
                page.wait_for_timeout(300)
                _assert_no_overflow(page, "05_desktop_workflow_runner")
                out5 = PREVIEW_DIR / "05_desktop_workflow_runner.png"
                page.screenshot(path=str(out5))
                captured.append(out5.name)

                page.evaluate("() => { const el = document.querySelector('.panel-content'); if (el) el.scrollTop = el.scrollHeight; }")
                page.wait_for_timeout(300)
                _assert_no_overflow(page, "05b_desktop_workflow_form")
                out5b = PREVIEW_DIR / "05b_desktop_workflow_form.png"
                page.screenshot(path=str(out5b))
                captured.append(out5b.name)

                # 06: Alarms & Named Event Signals Manager
                page.locator("nav.views button", has_text="提醒").click()
                page.wait_for_selector(".panel-content", timeout=8000)
                page.wait_for_timeout(300)
                _assert_no_overflow(page, "06_desktop_alarms_manager")
                out6a = PREVIEW_DIR / "06_desktop_alarms_manager.png"
                page.screenshot(path=str(out6a))
                captured.append(out6a.name)

                # 06b: Workspace Files Scope + PDF Preview Fallback
                page.locator("nav.views button", has_text="文件").click()
                page.wait_for_selector(".scope-box", timeout=8000)
                page.wait_for_timeout(300)
                page.locator(".file-chip", has_text="release-review-v2.pdf").click()
                page.wait_for_selector(".preview-drawer", timeout=8000)
                page.wait_for_timeout(300)
                _assert_no_overflow(page, "06b_desktop_files_scope_pdf")
                out6b = PREVIEW_DIR / "06b_desktop_files_scope_pdf.png"
                page.screenshot(path=str(out6b))
                captured.append(out6b.name)
                page.locator(".preview-drawer .panel-header button", has_text="关闭").click()
                page.wait_for_timeout(200)

                # 06c: Invite Modal (Platform, Actual Port, Workspace Scope, Test Mention)
                page.locator("aside.sidebar button", has_text="邀请助手").click()
                page.wait_for_selector("dialog.modal[open]", timeout=8000)
                page.locator("dialog.modal[open] input[placeholder='Reviewer']").fill("Gemini")
                page.wait_for_timeout(350)
                _assert_no_overflow(page, "06c_desktop_invite_modal")
                out6c = PREVIEW_DIR / "06c_desktop_invite_modal.png"
                page.screenshot(path=str(out6c))
                captured.append(out6c.name)
                page.locator("dialog.modal[open] .panel-header button").last.click()
                page.wait_for_selector("dialog.modal[open]", state="detached", timeout=5000)
                page.wait_for_timeout(200)

                # 07: Switch to Light Theme & open Cross-Room FTS5 Search Modal
                page.locator("aside.sidebar footer button", has_text="主题").click()
                page.wait_for_timeout(350)
                page.locator(".actions button", has_text="搜索").click()
                page.wait_for_selector("dialog.modal[open]", timeout=8000)
                page.locator("dialog.modal[open] .segmented button", has_text="所有房间").click()
                search_input = page.locator("dialog.modal[open] input[type='search']").first
                search_input.fill("FTS5")
                page.wait_for_selector("dialog.modal[open] button.result", timeout=8000)
                page.wait_for_timeout(300)
                _assert_no_overflow(page, "07_desktop_search_light")
                out6 = PREVIEW_DIR / "07_desktop_search_light.png"
                page.screenshot(path=str(out6))
                captured.append(out6.name)
                page.locator("dialog.modal[open] .panel-header button").last.click()
                page.wait_for_selector("dialog.modal[open]", state="detached", timeout=5000)
                page.wait_for_timeout(200)

                # 08: Switch to Glass Theme & open Settings & Agent Doctor Modal
                page.locator("aside.sidebar footer button", has_text="主题").click()
                page.wait_for_timeout(350)
                page.locator("aside.sidebar footer button", has_text="Doctor").click()
                page.wait_for_selector("dialog.modal[open]", timeout=8000)
                page.locator("dialog.modal[open] .segmented button", has_text="Agent Doctor").click()
                page.wait_for_selector("dialog.modal[open] .diagnostics", timeout=10000)
                page.wait_for_timeout(400)
                _assert_no_overflow(page, "08_desktop_doctor_glass")
                out7 = PREVIEW_DIR / "08_desktop_doctor_glass.png"
                page.screenshot(path=str(out7))
                captured.append(out7.name)

                # 08b: Settings -> Updates Tab (Glass theme, update available state)
                page.locator("dialog.modal[open] .segmented button", has_text="更新").click()
                page.wait_for_selector("dialog.modal[open] .update-panel", timeout=8000)
                page.wait_for_timeout(300)
                _assert_no_overflow(page, "08b_desktop_updates_glass")
                out7b = PREVIEW_DIR / "08b_desktop_updates_glass.png"
                page.screenshot(path=str(out7b))
                captured.append(out7b.name)
                captured.append(_capture_restarting(page, available, boot_id, "08c_desktop_updates_restarting.png"))

                page.locator("dialog.modal[open] .panel-header button").last.click()
                page.wait_for_selector("dialog.modal[open]", state="detached", timeout=5000)
                page.wait_for_timeout(200)
                # Reset back to dark theme for mobile screenshots
                page.locator("aside.sidebar footer button", has_text="主题").click()
                page.wait_for_timeout(250)
                ctx.close()

                # --- Mobile 390x844 ---
                mctx = browser.new_context(viewport={"width": 390, "height": 844}, locale="zh-CN")
                mpage = mctx.new_page()
                mpage.on("console", lambda msg: console_errors.append(f"[mobile] {msg.text}") if msg.type == "error" else None)
                mpage.on("pageerror", lambda err: page_errors.append(f"[mobile] {err}"))
                mpage.on("response", lambda res: http_errors.append(f"[mobile] {res.status} {res.url}") if res.status >= 400 else None)

                mpage.route("**/api/update/status", lambda route: route.fulfill(json=available), times=1)
                mpage.goto(base_localhost, wait_until="domcontentloaded")
                mpage.wait_for_selector(".message-list .message", timeout=10000)
                mpage.wait_for_selector(".sidebar .member", state="attached", timeout=10000)
                mpage.wait_for_selector(".sidebar .gauge", state="attached", timeout=10000)
                # Scroll mobile chat to #1 Human message so right-aligned receipt badges are visible in frame
                mpage.evaluate("() => { const el = document.querySelector('.message-list'); if (el) el.scrollTop = 0; }")
                mpage.wait_for_timeout(400)
                _assert_no_overflow(mpage, "09_mobile_chat")
                out8 = PREVIEW_DIR / "09_mobile_chat.png"
                mpage.screenshot(path=str(out8))
                captured.append(out8.name)

                # 10: Open Mobile Sidebar Drawer (top: waiting_approval + bottom: Update badge)
                mpage.locator("button.mobile[aria-controls='sidebar']").click()
                mpage.wait_for_timeout(350)
                _assert_no_overflow(mpage, "10_mobile_sidebar_drawer")
                out9 = PREVIEW_DIR / "10_mobile_sidebar_drawer.png"
                mpage.screenshot(path=str(out9))
                captured.append(out9.name)

                mpage.evaluate("() => { const el = document.querySelector('#sidebar'); if (el) el.scrollTop = el.scrollHeight; }")
                mpage.wait_for_timeout(300)
                _assert_no_overflow(mpage, "10b_mobile_sidebar_bottom")
                out9b = PREVIEW_DIR / "10b_mobile_sidebar_bottom.png"
                mpage.screenshot(path=str(out9b))
                captured.append(out9b.name)

                # 11: Mobile Settings -> Updates Tab (opens directly on Updates when update available)
                mpage.locator("aside.sidebar footer button.settings-btn").click()
                mpage.wait_for_selector("dialog.modal[open] .update-panel", timeout=8000)
                mpage.wait_for_timeout(350)
                _assert_no_overflow(mpage, "11_mobile_updates")
                out10 = PREVIEW_DIR / "11_mobile_updates.png"
                mpage.screenshot(path=str(out10))
                captured.append(out10.name)
                captured.append(_capture_restarting(mpage, available, boot_id, "11b_mobile_updates_restarting.png"))
                mpage.locator("dialog.modal[open] .panel-header button").last.click()
                mpage.wait_for_selector("dialog.modal[open]", state="detached", timeout=5000)
                mpage.wait_for_timeout(200)

                # 12: Mobile Workflows Tab (top history + scrolled bottom submit form)
                mpage.locator("nav.views button", has_text="工作流").click()
                mpage.wait_for_selector(".stepper", timeout=8000)
                mpage.wait_for_timeout(350)
                _assert_no_overflow(mpage, "12_mobile_workflows")
                out11 = PREVIEW_DIR / "12_mobile_workflows.png"
                mpage.screenshot(path=str(out11))
                captured.append(out11.name)

                mpage.evaluate("() => { const el = document.querySelector('.panel-content'); if (el) el.scrollTop = el.scrollHeight; }")
                mpage.wait_for_timeout(300)
                _assert_no_overflow(mpage, "12b_mobile_workflow_form")
                out11b = PREVIEW_DIR / "12b_mobile_workflow_form.png"
                mpage.screenshot(path=str(out11b))
                captured.append(out11b.name)

                mctx.close()
                browser.close()

            if console_errors or page_errors or http_errors:
                raise AssertionError(
                    f"Browser runtime errors detected:\n"
                    f"  console_errors={console_errors}\n"
                    f"  page_errors={page_errors}\n"
                    f"  http_errors={http_errors}"
                )

            print(json.dumps({"ok": True, "count": len(captured), "previews": captured}, ensure_ascii=False, indent=2))
            return 0
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)


if __name__ == "__main__":
    raise SystemExit(main())
