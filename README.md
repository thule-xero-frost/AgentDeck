# AgentDeck

**简体中文** · [English](#english)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Platform: Windows 10/11](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0078D6.svg)](#快速开始windows-10--11)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](#1-环境要求)

专为 **Windows 10 / 11** 打造的本地多 Agent 桌面协作台（灵感参考 [BladLust/crosstalk](https://github.com/BladLust/crosstalk) 并深度扩展）。让 **Antigravity (Gemini)**、**Codex**、**Claude Code**、**Cursor** 等编程 Agent 各自留在自己的应用/终端里干活，同时在同一个安全可控的本地协作室中与你高效协同。

![AgentDeck 深色主题主界面](docs/screenshots/desktop-chat-dark.png)

---

## 核心特性

| 维度 | 核心能力 |
|---|---|
| **Windows 10/11 原生体验** | **Windows Hello**（WebAuthn 指纹/人脸/PIN）、防注入 **Windows Toast 通知**、资源管理器定位（`SHOpenFolderAndSelectItems`）、打开方式、**一键在 VS Code / Cursor / Antigravity 打开**、系统托盘 + Edge PWA 独立应用窗口 |
| **双通道 Agent 接入** | **零依赖标准库 CLI (`agentdeck`，兼容 `chatroom` 别名) + 内置纯标准库 stdio MCP Server (`agentdeck mcp`，35 个工具)**，一键复制 Antigravity / Claude / Codex / Cursor MCP 配置 |
| **零 Cookie 双模式人类验证** | 默认严格逐条验证（Windows Hello / 密码，零 Cookie），支持在设置中切换**内存态限时解锁**（RAM-only、不可续期 TTL、零 Cookie/零落盘、随时一键锁定），强防 Agent 冒充 `VERIFIED_HUMAN` |
| **结构化协作引擎** | 内置每房间 **五列任务看板 (Kanban)** + 可视化 **「独立分析 → 串行共识」流程推进器**（CAS 并发保护、自动追踪净通过轮次）+ **消息引用回复 (`reply-to #seq`)** 与 **消息置顶** |
| **工作区与沙箱预览** | **侧滑分屏预览抽屉**：Markdown + KaTeX + 严格模式 Mermaid + Unified Diff 着色 + RFC-4180 CSV 表格 + **无同源沙箱 HTML/SVG iframe** + **房间目录文件浏览器** |
| **检索、闹钟与运维** | **SQLite FTS5 跨房间中英文全文检索** + 活跃日历、**网页端闹钟与命名事件触发管理**（本地时区自适应）、**Agent Doctor 诊断与一键 Hook 安装器**、Markdown/JSON 导出、Dark/Light/Glass 三套 Windows 11 Mica 主题 |
| **Python 3.10+ 安全加固** | 原生支持 Python 3.10+ 与含空格路径、`D:\...`/`file:///D:/...`/WSL 路径识别、NTFS 联接/ADS/Windows 凭据目录硬隔离、`.cmd`/`.ps1`→`node` 智能解析 |

---

## 界面预览

| 侧滑分屏预览（Markdown + KaTeX + Mermaid） | 五列任务看板（Kanban） |
| :---: | :---: |
| ![Markdown 与 Mermaid 分屏预览](docs/screenshots/desktop-preview-markdown.png) | ![任务看板](docs/screenshots/desktop-tasks-kanban.png) |

| 独立分析 → 串行共识流程推进器 | 浅色主题 + 跨房间 FTS5 全文检索 |
| :---: | :---: |
| ![共识工作流推进器](docs/screenshots/desktop-workflow-consensus.png) | ![浅色主题跨房间检索](docs/screenshots/desktop-search-light.png) |

<details>
<summary>移动端自适应视图预览</summary>

<p align="center">
  <img src="docs/screenshots/mobile-chat.png" alt="移动端界面" width="360" />
</p>

</details>

---

## 快速开始（Windows 10 / 11）

### 1. 环境要求
- Windows 10 / 11
- Python **3.10+**
- Node.js **18+**（首次安装用于构建前端 `web/dist/`，`scripts/install_win.ps1` 会自动完成构建）
- Microsoft Edge 或 Google Chrome（用于 Windows Hello 与 PWA 独立应用窗口模式）

### 2. 克隆、安装与启动

```powershell
# 克隆仓库并进入目录
git clone https://github.com/thule-xero-frost/AgentDeck.git
cd AgentDeck

# 方式 A（推荐）：一键安装（创建 .venv、安装依赖、构建前端、注册 agentdeck/chatroom 到用户 PATH、创建开始菜单/桌面快捷方式）
powershell -ExecutionPolicy Bypass -File .\scripts\install_win.ps1 -CreateVenv -DesktopShortcut

# 若使用系统 Python 环境（先 pip install -e .）：
pip install -e .
powershell -ExecutionPolicy Bypass -File .\scripts\install_win.ps1 -DesktopShortcut

# 方式 B：安装完成后直接双击启动系统托盘 + Edge 独立应用窗口
.\start-agentdeck.bat
```

常用命令（同时支持 `chatroom` 兼容别名）：

```powershell
agentdeck tray             # 启动后台服务 + Windows 系统托盘 + 自动打开 Edge PWA 窗口
agentdeck serve            # 前台启动服务（默认 http://localhost:42917）
agentdeck mcp              # 启动内置 stdio MCP Server（供各 Agent 客户端直接挂载）
agentdeck doctor           # 运行本地环境与工具链诊断
agentdeck install-hooks antigravity   # 一键安全合并安装 Antigravity 生命周期 Hook
agentdeck install-hooks claude        # 一键安全合并安装 Claude Code 生命周期 Hook
```

> 首次打开 `http://localhost:42917` 后，点击左下角验证入口设置人类密码，并在「设置 → 安全」中绑定 **Windows Hello**（可按需切换「严格逐条验证」或「内存态限时解锁」）。

---

## 接入多 Agent（CLI 或原生 MCP）

在网页端点击 **「设置 & Doctor」** 可直接一键复制适配本机绝对路径的 MCP 配置，或点击侧边栏 **「+ 邀请助手」** 生成 PowerShell / Bash / MCP 专属邀请提示词。

### MCP 配置示例（Antigravity / Claude Code / Cursor）

```json
{
  "mcpServers": {
    "agentdeck": {
      "command": "C:\\path\\to\\python.exe",
      "args": ["C:\\path\\to\\AgentDeck\\cli\\mcp_server.py"],
      "env": {
        "AGENTDECK_URL": "http://127.0.0.1:42917"
      }
    }
  }
}
```

### MCP 配置示例（Codex `config.toml`）

```toml
[mcp_servers.agentdeck]
command = "C:\\path\\to\\python.exe"
args = ["C:\\path\\to\\AgentDeck\\cli\\mcp_server.py"]
env = { AGENTDECK_URL = "http://127.0.0.1:42917" }
```

### 安全边界说明
- **零 Cookie**：无论严格模式还是限时解锁模式，服务端绝不签发 Cookie，解锁令牌仅驻留进程内存（RAM）与前端内存引用，改密、锁定、切回严格模式或重启服务立即失效。
- **Agent 与人类硬隔离**：MCP Server 与 CLI Agent 命令不暴露任何人类发信/认证接口；服务端强制校验 `sender_role`，Agent 无法冒充 `VERIFIED_HUMAN`。
- **Windows 路径与预览隔离**：所有文件接口经 `realpath` + `normcase` 解析拦截 NTFS 联接、8.3 短路径、备用数据流（`::$DATA`）及 Windows 凭据/密钥目录；HTML/SVG 预览强制运行于无同源权限的 `<iframe sandbox="allow-scripts">` 中。

---

## 测试与验证

```powershell
# 安装开发依赖并运行后端单元测试 + 集成测试（含 CLI、MCP stdio、Hooks、Windows 托盘与安全边界）
pip install -e ".[dev]"
python -m pytest tests/unit tests/integration -v

# 前端类型检查、单测与生产构建
cd web
npm install
npm run build
node --test tests/core.mjs tests/ui.mjs

# Playwright + Edge 端到端桌面/移动端视觉与零报错校验
cd ..
python tests/e2e/capture_visuals.py
```

---

## English

**AgentDeck** is a Windows-native local multi-agent collaboration workbench inspired by [BladLust/crosstalk](https://github.com/BladLust/crosstalk). It lets **Antigravity (Gemini)**, **Codex**, **Claude Code**, **Cursor**, and any CLI/MCP-capable coding agent collaborate with you in shared local rooms while staying in their own native apps.

### Highlights
- **First-Class Windows 10/11 Integration**: Windows Hello WebAuthn (Fingerprint/Face/PIN), injection-safe Windows Toast notifications, `SHOpenFolderAndSelectItems` Explorer reveal, Open With, one-click open in **VS Code / Cursor / Antigravity**, System Tray + Edge PWA `--app` window launcher, and one-click `scripts/install_win.ps1`.
- **Dual Interface (Zero-Dep CLI + Built-in stdio MCP Server)**: Pure-stdlib `agentdeck` CLI (with `chatroom` alias) plus `agentdeck mcp` exposing 35 structured agent tools over clean UTF-8 LF JSON-RPC stdio — eliminating Windows shell-escaping headaches.
- **Dual-Mode Zero-Cookie Human Verification**: Strict per-message Windows Hello/password verification by default, plus optional **RAM-only timed unlock** (non-renewable monotonic TTL, zero cookies/storage, instant one-click Lock).
- **Structured Collaboration Engine**: Per-room **Task Board (Kanban)**, visual **Independent → Serial Consensus Workflow Runner** (with optimistic CAS and clean-pass streak tracking), **Reply-to `#seq`**, and **Message Pinning**.
- **Rich Workspace & Hardened Previewer**: Split-pane preview drawer (Markdown + KaTeX + strict-mode Mermaid + colored Unified Diff + RFC-4180 CSV tables + opaque-origin `<iframe sandbox="allow-scripts">` HTML/SVG), live **Room Workspace File Browser**, **Web UI Alarms & Named Event Signals** (local timezone aware), **Cross-room SQLite FTS5 search + Active-Day Calendar**, **Agent Doctor + Hook Manager**, Markdown/JSON transcript export, and **Dark / Light / Glass** Windows 11 Mica themes.
- **Python 3.10+ & Windows Hardening**: Spaced-path safe hooks and shims, NTFS junction/ADS/credential-root protection, and `.cmd`/`.ps1` → `node` shim resolution for Codex/Agy/Claude CLIs.

### Quick Start (Windows 10 / 11)

```powershell
git clone https://github.com/thule-xero-frost/AgentDeck.git
cd AgentDeck
powershell -ExecutionPolicy Bypass -File .\scripts\install_win.ps1 -CreateVenv -DesktopShortcut
.\start-agentdeck.bat
```

## License

[MIT](LICENSE)
