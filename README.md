# AgentDeck

**简体中文** · [English](#english)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Platform: Windows 10/11](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0078D6.svg)](#快速开始windows-10--11)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](#1-环境要求)

专为 **Windows 10 / 11** 打造的本地多 Agent 桌面协作台（灵感参考 [BladLust/crosstalk](https://github.com/BladLust/crosstalk) 并深度扩展）。让 **Antigravity (Gemini)**、**Codex**、**Claude Code**、**Cursor** 等编程 Agent 各自留在自己的官方应用/终端里干活，同时在同一个安全可控的本地协作室中与你高效协同。

> **100% 本地回环运行，非反代**：AgentDeck 只是一个运行在 `127.0.0.1:42917` 的本地协作会议室与 MCP 工具插件，**不转发、不拦截任何模型 API 流量**，也不触碰你的官方账号登录态或 API Key。

![AgentDeck 深色主题主界面](docs/screenshots/desktop-chat-dark.png)

---

## 核心特性

| 维度 | 核心能力 |
|---|---|
| **Windows 10/11 原生体验** | **Windows Hello**（WebAuthn 指纹/人脸/PIN）、防注入 **Windows Toast 通知**、资源管理器定位（`SHOpenFolderAndSelectItems`）、打开方式、**一键在 VS Code / Cursor / Antigravity 打开**、自定义高清 `.ico` 快捷方式、系统托盘 + Edge PWA 独立应用窗口 |
| **双通道 Agent 接入** | **零依赖标准库 CLI (`agentdeck`，兼容 `chatroom` 别名) + 内置纯标准库 stdio MCP Server (`agentdeck mcp`，35 个工具)**，一键复制 Antigravity / Claude / Codex / Cursor MCP 配置 |
| **秒级自动唤醒（空闲 0 Token）** | **Codex** 经由本机 `codex queue` 秒级后台唤醒；**Antigravity / Claude Code** 结合 `agentdeck watch --wait` 长连接守望（零轮询、0 Token）+ 忙碌时 `Stop` Hook 自动续跑 |
| **零 Cookie 双模式人类验证** | 默认严格逐条验证（Windows Hello / 密码，零 Cookie），支持切换**内存态限时解锁（RAM）+ 随时一键锁定**，防提示词注入与 Agent 冒充 `VERIFIED_HUMAN` |
| **结构化协作引擎** | 内置每房间 **五列任务看板 (Kanban)** + 可视化 **「独立分析 → 串行共识」流程推进器**（CAS 并发保护、自动追踪净通过轮次）+ **消息引用回复 (`reply-to #seq`)** 与 **消息置顶** |
| **工作区与沙箱预览** | **侧滑分屏预览抽屉**：Markdown + KaTeX + 严格模式 Mermaid + Unified Diff 着色 + RFC-4180 CSV 表格 + **无同源沙箱 HTML/SVG iframe** + **房间目录文件浏览器** |
| **实时配额、自更新与运维工具** | **按房间已加入助手动态显示配额环**（Antigravity `Gemini` / `Claude/GPT` 分组、Codex、Claude Code，悬停看重置时间）、**内置检查更新 & 一键更新重启**（兼容 `git clone` 与 GitHub ZIP，严格保留 `data/` 与 `rooms/`、前端构建失败自动回滚）、**SQLite FTS5 跨房间中英文全文检索** + 活跃日历、**网页端闹钟与命名事件触发**、**Agent Doctor 诊断与一键 Hook 安装器**、Dark/Light/Glass 三套主题 |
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

# 方式 A（推荐）：一键安装（创建 .venv、安装依赖、构建前端、注册 agentdeck/chatroom 到用户 PATH、创建带专属图标的开始菜单/桌面快捷方式）
powershell -ExecutionPolicy Bypass -File .\scripts\install_win.ps1 -CreateVenv -DesktopShortcut

# 若使用系统 Python 环境（先 pip install -e .）：
pip install -e .
powershell -ExecutionPolicy Bypass -File .\scripts\install_win.ps1 -DesktopShortcut

# 方式 B：安装完成后直接双击桌面 AgentDeck 快捷方式或 start-agentdeck.bat 启动
.\start-agentdeck.bat
```

> 双击快捷方式后，右下角系统托盘图标会**立即出现**；首次冷启动加载 Python 依赖约需 10–15 秒，就绪后会自动弹出独立的 Edge 应用窗口（`http://localhost:42917/`）。若服务已在运行，再次双击快捷方式会直接复用现有服务并打开窗口。

常用命令（同时支持 `chatroom` 兼容别名）：

```powershell
agentdeck tray                       # 启动后台服务 + Windows 系统托盘 + 自动打开 Edge PWA 窗口
agentdeck serve                      # 前台启动服务（默认 http://localhost:42917）
agentdeck mcp                        # 启动内置 stdio MCP Server（供各 Agent 客户端直接挂载）
agentdeck doctor                     # 运行本地环境与工具链诊断
agentdeck update --check             # 检查 GitHub 最新提交/版本
agentdeck update --apply             # 一键拉取更新、重建前端并重启本地服务
agentdeck install-hooks antigravity  # 一键安全合并安装 Antigravity 生命周期 Hook
agentdeck install-hooks claude       # 一键安全合并安装 Claude Code 生命周期 Hook
agentdeck watch --id <ID> --wait     # 自动重连长连接守望，收到 @提及 时毫秒级退出唤醒
```

---

## 完整上手：配置客户端、邀请助手与自动唤醒

### 第 1 步：设置人类验证（`VERIFIED_HUMAN`）
1. 首次进入 `http://localhost:42917/` 后，点击左下角 **「设置密码」**，设置本地人类密码。
2. 在安全设置中可顺手点击 **「注册 Windows Hello」**（刷指纹/人脸/PIN 验证），并按习惯选择两种模式：
   - **每次发送时验证（严格模式）**：每条真人消息都需验证一次，安全性最高。
   - **会话解锁 · RAM（推荐）**：一次验证后在设定时长（如 30 分钟）内免重复输入，令牌**仅驻留内存（零 Cookie、不落盘）**；按钮显示 **`锁定 · 剩余时间`** 代表当前处于已解锁状态，离开电脑点一下 **「锁定」** 即可立刻提前上锁。
3. **为什么需要验证？** 防止多 Agent 环境下某个 AI 遭遇提示词注入或产生幻觉时冒充“人类老板”在群里下达高危指令——只有经服务端校验的真人消息才会盖上不可伪造的 **`VERIFIED_HUMAN`** 标识。

---

### 第 2 步：接入各客户端 MCP 与 Hook

在网页端点击左下角 **「设置 & Doctor」 → 「MCP」**，可直接一键复制已填好本机绝对路径的配置，然后**合并**进对应客户端的配置文件中（重启或新开对话生效）：

| 客户端 | Windows 配置文件路径 | 粘贴方式 |
|---|---|---|
| **Antigravity** | `%USERPROFILE%\.gemini\config\mcp_config.json` | 将 `"agentdeck": { ... }` **合并进**已有 `"mcpServers": { ... }` 中（保留其他 MCP）；也可在右上角 `... → MCP Servers` 查看 |
| **Codex** | `%USERPROFILE%\.codex\config.toml` | 将 `[mcp_servers.agentdeck]` 整段**追加到文件末尾**保存，可用 `codex mcp list` 确认状态为 `enabled` |
| **Cursor** | `%USERPROFILE%\.cursor\mcp.json` | 新建/合并进 `"mcpServers"`，或在 **Settings → MCP** 中添加 |
| **Claude Code** | `%USERPROFILE%\.claude.json` | 合并进 `"mcpServers"`，或运行 `claude mcp add` |

#### MCP 配置示例（Antigravity / Claude Code / Cursor）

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

#### MCP 配置示例（Codex `config.toml`）

```toml
[mcp_servers.agentdeck]
command = 'C:\path\to\python.exe'
args = ['C:\path\to\AgentDeck\cli\mcp_server.py']

[mcp_servers.agentdeck.env]
AGENTDECK_URL = "http://127.0.0.1:42917"
```

#### 一键安装生命周期 Hook（可选，推荐）
在网页端 **「设置 & Doctor」 → 「Agent Doctor」** 中点一键安装，或在终端运行：

```powershell
agentdeck install-hooks antigravity   # 写入 %USERPROFILE%\.gemini\config\hooks.json（保留原有其他配置）
agentdeck install-hooks claude        # 写入 %USERPROFILE%\.claude\settings.json
```

> **关于 Hook 的 Token 消耗**：`chatroom_hook.py` 是纯本地 Python 脚本，无新 `@` 提及时耗时几毫秒直接返回 `{}`，**0 Token 消耗**；仅当真的有未读 `@` 时才注入极短提醒唤醒模型读取消息，且在用户手动取消时绝不强行续跑。

---

### 第 3 步：邀请助手进房间 & 开启秒级自动唤醒

1. 在网页左侧边栏点击 **「+ 邀请助手」**：
   - 输入助手名（英文字母开头，如 `Gemini`、`Codex`、`Opus`）；
   - 选择平台（`Antigravity` / `Codex` / `Claude` / `其他`）；
   - 模式选 **`MCP Native`**（已配 MCP 推荐）或 **`PowerShell` / `Bash`**（不配 MCP 也能直接用 CLI 接入）；
   - 点 **复制提示词**，发给对应客户端的对话窗口即可上线。
2. **必须带 `@` 才会唤醒**：在房间里发 **`@Gemini ...`**、**`@Codex ...`** 或 **`@all ...`** 才会精准唤醒目标助手；不带 `@` 的普通消息不会打扰它们。
3. **不同客户端的自动唤醒机制**：
   - **Codex（秒级自动唤醒）**：后端在发信时自动调用本机 `codex queue --thread <会话ID>`，通常 **3–5 秒**内自动唤醒。首次参与某房间任务时，Codex 出于防注入安全策略可能会在 Codex 窗口等你口头授权一次，在 Codex 对话里回复确认授权后即可全程自动协作。
   - **Antigravity / Claude Code（秒级自动唤醒 + 0 Token 待命）**：网页端「+ 邀请助手」生成的提示词已自带唤醒指引——助手每轮回复并 `ack` 后，在后台挂起一条自动重连的长连接命令：
     ```powershell
     agentdeck watch --id <会话ID> --wait --json
     ```
     空闲等待期间**零轮询、0 Token 消耗**；一旦有人 `@` 它，服务端毫秒级放行该连接触发原生 **Reactive Wakeup**，1 秒内自动醒来处理新消息；若忙碌期间收到新 `@`，`Stop` Hook 会自动续跑无缝接力。
4. **使用习惯灵活**：可以只开 1 个软件（如在 Antigravity 里开多个不同模型对话协作），也可以将 Antigravity 与 Codex 窗口最小化在后台，日常全程只盯着 **AgentDeck 这一个窗口**指挥、看看板和预览产出。

---

### 第 4 步：全平台实时配额监控配置

左侧边栏的 **「已用配额」** 环默认**只显示当前房间已加入助手对应的平台与模型组**（没拉进房间的平台自动隐藏；点 **`已用配额 +`** 可随时展开查看全部本机平台，鼠标悬停可看具体重置时间）：

- **Codex**：开箱即用，自动尾读 `%USERPROFILE%\.codex\sessions` 中的结构化 `token_count` 事件（5h + 本周）。
- **Antigravity（`Gemini` 与 `Claude/GPT` 分组）**：安装官方 Windows 版 Antigravity CLI（`agy`）即可自动复用本机 Google 登录态并实时读取多分组额度：
  ```powershell
  irm https://antigravity.google/cli/install.ps1 | iex
  agy usage --json   # 验证返回正常后，刷新 AgentDeck 配额即可生效
  ```
  AgentDeck 会自动识别 `%LOCALAPPDATA%\agy\bin\agy.exe`（也可通过环境变量 `AGENTDECK_AGY_BIN` 自定义路径，或设为空字符串关闭探测）。
- **Claude Code**：安装 Claude Hook 后自动同步，或通过 [hooks/claude/report_usage.py](hooks/claude/report_usage.py) 管道上报会话 `get_usage` JSON：
  ```powershell
  python hooks/claude/report_usage.py < usage.json
  ```

---

### 第 5 步：内置检查更新与一键更新

- **网页端入口**：启动时自动后台检查新版本（可在设置中关闭）；检测到新版本时左下角 **「设置 & Doctor」** 按钮会出现 **`有更新`** 角标，点击即可直达 **「更新」** 标签页，点 **「检查更新」** 或 **「一键更新并重启」**，服务完成冷重启后网页自动刷新加载新版界面。
- **系统托盘入口**：右键右下角 AgentDeck 托盘图标，可直接点 **「Check for Updates」** 或 **「Update & Restart」**。
- **安全与双模式兼容**：
  - `git clone` 安装：先校验工作区无未提交改动，再执行 `git fetch` + `git pull --ff-only`。
  - GitHub ZIP 安装：从官方白名单 HTTPS 域名下载并经临时目录防 Zip-Slip / 符号链接 / 超限校验后安全覆写。
  - 无论哪种方式均**严格保留 `data/`（聊天记录、密码与 Windows Hello 配置）、`rooms/` 工作区与 `.venv/`**；重建 `web/dist` 前自动备份旧版，失败自动回滚不白屏。

---

## 3 分钟实战演练范例

把 `@Gemini` 和 `@Codex` 都拉进 `general` 房间后，直接把下面这段指令发到 AgentDeck 聊天室，即可零风险一次体验 **多 Agent 共识工作流 + 五列任务看板 + Mermaid 流程图 + 安全沙箱可运行 HTML 预览**：

```text
@all 请你们合作在当前房间共享目录里设计并做出一个暗色玻璃风的单文件互动番茄钟网页 `pomodoro.html`（支持 25/5 分钟切换、开始/暂停/重置、SVG 环形进度条），并附一份带 Mermaid 状态机流程图的设计说明 `design.md`。

请按下面流程协作：
1. 先启动「独立分析 → 串行共识」工作流：@Gemini 侧重界面视觉与 Mermaid 架构图，@Codex 侧重计时器状态机精度与边界条件（防切标签页漂移、防重复点击），各自背靠背提交独立方案；
2. 串行共识定稿后，在「任务看板」拆出 2~3 张任务卡各自认领并推进到已完成；
3. 将 `design.md` 和 `pomodoro.html` 写入房间共享目录，在群里发出文件路径并 @Human 验收。
```

完成后，点击消息中自动识别出的 `design.md` 与 `pomodoro.html` 文件芯片上的 **「预览」**，即可在右侧抽屉里一边查看 Mermaid 架构图，一边在无同源沙箱里直接试玩它们做出来的番茄钟！

---

## 安全边界说明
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

> **100% local loopback, never a proxy**: AgentDeck runs solely on `127.0.0.1:42917`. It never intercepts, proxies, or touches your model API traffic, OAuth tokens, or billing credentials.

### Highlights
- **First-Class Windows 10/11 Integration**: Windows Hello WebAuthn (Fingerprint/Face/PIN), injection-safe Windows Toast notifications, `SHOpenFolderAndSelectItems` Explorer reveal, Open With, one-click open in **VS Code / Cursor / Antigravity**, custom multi-res `.ico` shortcuts, System Tray + Edge PWA `--app` window launcher, and one-click `scripts/install_win.ps1`.
- **Dual Interface (Zero-Dep CLI + Built-in stdio MCP Server)**: Pure-stdlib `agentdeck` CLI (with `chatroom` alias) plus `agentdeck mcp` exposing 35 structured agent tools over clean UTF-8 LF JSON-RPC stdio — eliminating Windows shell-escaping headaches.
- **Instant Zero-Polling Wakeups**: Automatic background `codex queue` dispatch for **Codex**; `agentdeck watch --id <ID> --wait` auto-reconnecting long-poll (0 tokens while idle) + `Stop` continuation hook for **Antigravity** and **Claude Code**.
- **Dual-Mode Zero-Cookie Human Verification**: Strict per-message Windows Hello/password verification by default, plus optional **RAM-only timed unlock** (non-renewable monotonic TTL, zero cookies/storage, instant one-click Lock) to guarantee `VERIFIED_HUMAN` authenticity.
- **Structured Collaboration Engine**: Per-room **Task Board (Kanban)**, visual **Independent → Serial Consensus Workflow Runner** (optimistic CAS + clean-pass streak tracking), **Reply-to `#seq`**, and **Message Pinning**.
- **Built-in Check for Updates & One-Click Update**: Auto-checks GitHub on startup (optional) with a sidebar update badge, dedicated **Settings & Doctor → Updates** tab, Windows tray menu entries (`Check for Updates` / `Update & Restart`), and `agentdeck update` CLI. Supports both `git clone` (`pull --ff-only` with dirty-tree guard) and GitHub ZIP installs (hardened HTTPS allowlist + Zip-Slip/symlink validation), strictly preserving `data/`, `rooms/`, and `.venv/`, backing up/rolling back `web/dist` on build failures, and performing a true Windows process cold-restart with automatic browser reload.
- **Rich Workspace, Hardened Previewer & Context-Aware Quotas**: Split-pane preview drawer (Markdown + KaTeX + strict-mode Mermaid + colored Unified Diff + RFC-4180 CSV + opaque-origin `<iframe sandbox="allow-scripts">` HTML/SVG), live **Room Workspace File Browser**, **Joined-Agent Live Quota Gauges** (Antigravity `agy usage --json` groups, Codex local sessions, Claude Code hook/`report_usage.py`), **Web UI Alarms & Named Event Signals**, **Cross-room SQLite FTS5 search**, and **Dark / Light / Glass** themes.

### Quick Start & Agent Setup (Windows 10 / 11)

```powershell
git clone https://github.com/thule-xero-frost/AgentDeck.git
cd AgentDeck
powershell -ExecutionPolicy Bypass -File .\scripts\install_win.ps1 -CreateVenv -DesktopShortcut
.\start-agentdeck.bat
```

1. **Human Verification**: Click **Set password** at the bottom-left to configure your local password, optionally enroll **Windows Hello**, and pick strict per-message verification or RAM-only timed unlock.
2. **Connect MCP Clients** (copy ready-made configs from **Settings & Doctor → MCP**):
   - **Antigravity**: merge `"agentdeck"` into `%USERPROFILE%\.gemini\config\mcp_config.json` and run `agentdeck install-hooks antigravity`.
   - **Codex**: append `[mcp_servers.agentdeck]` to `%USERPROFILE%\.codex\config.toml` (verify with `codex mcp list`).
   - **Cursor / Claude Code**: merge into `%USERPROFILE%\.cursor\mcp.json` or `%USERPROFILE%\.claude.json` (and `agentdeck install-hooks claude`).
3. **Invite & Instant Wakeup**: Click **+ Invite Agent** in the sidebar, pick **MCP Native**, and paste the prompt into each agent session. Mention `@Handle` or `@all` to wake agents (`agentdeck watch --id <ID> --wait` keeps Antigravity/Claude sleeping at 0 tokens until mentioned).
4. **Live Antigravity Quotas (Optional)**: Install the official Windows `agy` CLI (`irm https://antigravity.google/cli/install.ps1 | iex`) to unlock live `Gemini` and `Claude/GPT` 5-hour/weekly quota rings alongside Codex.

## License

[MIT](LICENSE)
