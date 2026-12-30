"""Windows integration. Never pass caller arguments through a command shell."""

from __future__ import annotations

import ctypes
import html
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from .. import config

CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
_NPM_ENTRY = re.compile(
    r"""(?:%~dp0|%dp0%|\$(?:basedir|PSScriptRoot)|\$\{(?:basedir|PSScriptRoot)\})[\\/]*"""
    r"""(node_modules[\\/][\w.@/\\ -]+?\.[cm]?js)["']""", re.I
)
_IDES = {"code": "Code.exe", "cursor": "Cursor.exe", "antigravity": "Antigravity.exe"}


def _which(filename: str) -> str | None:
    # On Python 3.10 which() also tries the working directory, and can
    # append PATHEXT to an already complete filename such as codex.ps1.
    found = shutil.which(filename)
    if found and os.path.isabs(found) and (
            not Path(filename).suffix or Path(found).name.lower() == filename.lower()):
        return found
    if sys.platform == "win32" and Path(filename).suffix:
        for folder in os.get_exec_path():
            folder = folder.strip('"')
            candidate = Path(folder) / filename
            if candidate.is_absolute() and candidate.is_file():
                return str(candidate)
    return None


def resolve_win_cli(name: str) -> list[str]:
    """Return an argv prefix, or [] if no safe executable is available."""
    if not re.fullmatch(r"[\w-]+", name):
        return []
    if name == "agy":
        for var in ("AGENTDECK_AGY_BIN", "CROSSTALK_AGY_BIN", "CHATROOM_AGY_BIN"):
            if var in os.environ:
                override = os.environ[var].strip()
                if not override:
                    return []
                p = Path(override)
                if p.is_file():
                    return [str(p)]
                found_override = _which(override)
                if found_override:
                    return [found_override]
                return []
    for suffix in (".exe", "", ".cmd", ".ps1"):
        found = _which(name + suffix)
        if not found:
            continue
        path = Path(found)
        ext = path.suffix.lower()
        if ext == ".exe" or (not ext and sys.platform != "win32"):
            return [str(path)]
        if ext not in (".cmd", ".ps1"):
            continue
        try:
            with path.open(encoding="utf-8") as stream:
                shim = stream.read(65536)
        except (OSError, UnicodeError):
            continue
        if name in _IDES:
            for parent in list(path.parents)[:4]:
                exe = parent / _IDES[name]
                if exe.is_file():
                    return [str(exe)]
        entry = None
        for match in _NPM_ENTRY.finditer(shim):
            candidate = path.parent / match[1].replace("\\", "/")
            filename = candidate.name.lower()
            if ".." in candidate.parts or filename == "npm-prefix.js" or not candidate.is_file():
                continue
            if filename == f"{name.lower()}-cli.js":
                entry = candidate
                break
            if entry is None:
                entry = candidate
        if entry is None:
            continue
        local_node = path.with_name("node.exe")
        node = str(local_node) if local_node.is_file() else _which("node.exe")
        if node:
            return [node, str(entry)]
    if name == "agy" and os.environ.get("LOCALAPPDATA"):
        exe = Path(os.environ["LOCALAPPDATA"]) / "agy" / "bin" / "agy.exe"
        if exe.is_file():
            return [str(exe)]
    if name in _IDES:
        product = {"code": "Microsoft VS Code", "cursor": "Cursor", "antigravity": "Antigravity"}[name]
        for base, folder in (("LOCALAPPDATA", "Programs"), ("ProgramFiles", "")):
            if os.environ.get(base):
                exe = Path(os.environ[base]) / folder / product / _IDES[name]
                if exe.is_file():
                    return [str(exe)]
    return []


def subprocess_options(argv: list[str], **extra_env: str) -> dict:
    env = dict(os.environ, PYTHONUTF8="1", **extra_env)
    if argv and Path(argv[0]).name.lower() in ("node", "node.exe"):
        env["PATH"] = str(Path(argv[0]).parent) + os.pathsep + env.get("PATH", "")
    return {"creationflags": CREATE_NO_WINDOW, "env": env}


def _system(name: str) -> str:
    return str(Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / name)


def kill_process_tree(pid: int) -> bool:
    if sys.platform != "win32" or type(pid) is not int or pid <= 0 or pid == os.getpid():
        return False
    cmd = [_system("taskkill.exe"), "/PID", str(pid), "/T", "/F"]
    try:
        result = subprocess.run(cmd, **subprocess_options(cmd), timeout=5,
                                capture_output=True, encoding="utf-8", errors="replace")
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


_hello_lock = threading.Lock()
_hello_available = False
_hello_expires = 0.0
_hello_pending = False


def _probe_hello() -> None:
    global _hello_available, _hello_expires, _hello_pending
    available = ctypes.c_int()
    success = False
    try:
        probe = ctypes.windll.webauthn.WebAuthNIsUserVerifyingPlatformAuthenticatorAvailable
        success = probe(ctypes.byref(available)) == 0 and bool(available.value)
    except (AttributeError, OSError):
        pass
    finally:
        with _hello_lock:
            _hello_available = success
            _hello_expires = time.monotonic() + 60
            _hello_pending = False


def check_windows_hello_available() -> bool:
    """Return the last result immediately. Refresh a cold/stale cache off-thread."""
    global _hello_pending
    if sys.platform != "win32":
        return False
    with _hello_lock:
        if not _hello_pending and time.monotonic() >= _hello_expires:
            _hello_pending = True
            threading.Thread(target=_probe_hello, daemon=True).start()
        return _hello_available


_TOAST = """
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] > $null
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml('<toast><visual><binding template="ToastGeneric"><text>' +
    $env:CT_ROOM + ' / ' + $env:CT_SENDER + '</text><text>' + $env:CT_PREVIEW +
    '</text></binding></visual></toast>')
$toast = [Windows.UI.Notifications.ToastNotification]::new($doc)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('AgentDeck').Show($toast)
"""


def send_toast_notification(room: str, sender: str, preview: str) -> bool:
    if sys.platform != "win32":
        return False
    cmd = [_system(r"WindowsPowerShell\v1.0\powershell.exe"), "-NoProfile",
           "-NonInteractive", "-Command", _TOAST]
    fields = {"CT_ROOM": room, "CT_SENDER": sender, "CT_PREVIEW": preview}
    escaped = {key: html.escape(re.sub(r"[\x00-\x08\x0b-\x1f]", "", value[:512]))
               for key, value in fields.items()}
    try:
        result = subprocess.run(cmd, **subprocess_options(cmd, **escaped), timeout=8,
                                capture_output=True, encoding="utf-8", errors="replace")
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _local_path(path: str | Path) -> str | None:
    if sys.platform != "win32" or config.is_sensitive_path(path):
        return None
    try:
        resolved = Path(path).expanduser().resolve(strict=True)
        if not config.is_sensitive_path(resolved):
            return str(resolved)
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _launch(cmd: list[str]) -> bool:
    try:
        proc = subprocess.Popen(cmd, **subprocess_options(cmd), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                encoding="utf-8")
    except OSError:
        return False
    threading.Thread(target=proc.wait, daemon=True).start()
    return True


_EXECUTABLE_EXTS = {
    ".exe", ".com", ".bat", ".cmd", ".ps1", ".psm1", ".psd1", ".vbs", ".vbe",
    ".vb", ".js", ".jse", ".wsf", ".wsh", ".msi", ".msp", ".msix", ".appx",
    ".scr", ".pif", ".lnk", ".url", ".hta", ".cpl", ".reg", ".inf", ".jar",
    ".appref-ms", ".msc", ".py", ".pyw", ".pyz", ".pyzw", ".sh", ".chm",
    ".sct", ".wsc",
}


def is_executable_file(path: str | Path) -> bool:
    ext = Path(path).suffix.lower()
    if not ext:
        return False
    if ext in _EXECUTABLE_EXTS:
        return True
    pathext = {
        e.strip().lower() for e in os.environ.get("PATHEXT", "").split(";") if e.strip()
    }
    return ext in pathext


def open_default(path: str | Path) -> bool:
    target = _local_path(path)
    if not target or is_executable_file(target):
        return False
    try:
        os.startfile(target)
        return True
    except OSError:
        return False


def open_with_dialog(path: str | Path) -> bool:
    target = _local_path(path)
    return bool(target and os.path.isfile(target) and _launch(
        [_system("rundll32.exe"), "shell32.dll,OpenAs_RunDLL", target]
    ))


def _select_item(target: str) -> bool:
    shell = ctypes.windll.shell32
    ole = ctypes.windll.ole32
    initialized = ole.CoInitializeEx(None, 2) >= 0
    pidl = ctypes.c_void_p()
    try:
        if shell.SHParseDisplayName(ctypes.c_wchar_p(target), None, ctypes.byref(pidl),
                                    0, None) != 0:
            return False
        # With zero child IDs the absolute PIDL denotes the item to select.
        return shell.SHOpenFolderAndSelectItems(pidl, 0, None, 0) == 0
    finally:
        if pidl:
            ole.CoTaskMemFree(pidl)
        if initialized:
            ole.CoUninitialize()


def reveal_in_explorer(path: str | Path) -> bool:
    target = _local_path(path)
    if not target:
        return False
    try:
        if _select_item(target):
            return True
    except (AttributeError, OSError):
        pass
    explorer = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "explorer.exe"
    # Explorer parses commas as switches even without a shell.
    if "," in target:
        return False
    return _launch([str(explorer), "/select,", target])


def open_in_ide(path: str | Path, preferred: str = "auto", line: int | None = None) -> bool:
    target = _local_path(path)
    if not target:
        return False
    for name in (_IDES if preferred == "auto" else [preferred]):
        if name in _IDES:
            cmd = resolve_win_cli(name)
            if not cmd:
                continue
            args = [*cmd, "--goto", f"{target}:{line}"] if line and line > 0 else [*cmd, target]
            if _launch(args):
                return True
    return False


def _hook_installed_status() -> dict[str, bool]:
    from hooks.antigravity import install_hooks as agy_hooks
    from hooks.claude import install_hooks as claude_hooks

    status_map = {
        "codex": (
            any((Path.home() / ".codex" / "hooks").glob("*agentdeck*"))
            or any((Path.home() / ".codex" / "hooks").glob("*crosstalk*"))
        ),
        "claude": False,
        "agy": False,
    }
    for key, mod in (("agy", agy_hooks), ("claude", claude_hooks)):
        try:
            info = mod.status()
            status_map[key] = bool(info.get("installed"))
        except Exception:
            status_map[key] = False
    return status_map


def run_doctor() -> dict:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE probe USING fts5(text)")
        fts5 = True
    except sqlite3.Error:
        fts5 = False
    finally:
        conn.close()
    tools = {name: resolve_win_cli(name) for name in ("codex", "claude", "agy", *_IDES)}
    for base in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        if os.environ.get(base):
            edge = Path(os.environ[base]) / "Microsoft/Edge/Application/msedge.exe"
            if edge.is_file():
                tools["msedge"] = [str(edge)]
                break
    tools.setdefault("msedge", resolve_win_cli("msedge"))
    hooks = _hook_installed_status()
    hello = check_windows_hello_available()
    return {"python": sys.version.split()[0], "sqlite_fts5": fts5, "windows_hello": hello,
            "hello_pending": _hello_pending, "tools": tools, "hooks": hooks}
