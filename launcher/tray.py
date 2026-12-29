"""Windows system tray launcher with Edge/Chrome PWA App Window mode."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any

from server import config
from server.services import update_service, win_native

DEFAULT_STARTUP_TIMEOUT = float(
    os.getenv("AGENTDECK_STARTUP_TIMEOUT")
    or os.getenv("CROSSTALK_STARTUP_TIMEOUT")
    or "90"
)

_BROWSER_CANDIDATES = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
)


def local_ui_url(port: int) -> str:
    """Always use http://localhost:<port>/ so Windows Hello WebAuthn works."""
    return f"http://localhost:{port}/"


def find_app_browser() -> str | None:
    """Locate Microsoft Edge or Google Chrome for standalone PWA --app mode."""
    for candidate in _BROWSER_CANDIDATES:
        if candidate.is_file():
            return str(candidate)
    for name in ("msedge", "msedge.exe", "chrome", "chrome.exe"):
        found = shutil.which(name)
        if found:
            return found
    return None


def build_app_window_command(port: int, browser: str | None = None) -> list[str] | None:
    exe = browser if browser is not None else find_app_browser()
    if not exe:
        return None
    return [exe, f"--app={local_ui_url(port)}"]


def open_web_ui(port: int, *, app_mode: bool = True) -> bool:
    url = local_ui_url(port)
    if app_mode:
        cmd = build_app_window_command(port)
        if cmd:
            kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                subprocess.Popen(cmd, **kwargs)
                return True
            except OSError:
                pass
    return bool(webbrowser.open(url))


def copy_to_clipboard(text: str) -> bool:
    """Copy Unicode text to Windows clipboard using Win32 CF_UNICODETEXT (no NUL truncation)."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
        user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p

        payload = (text + "\0").encode("utf-16-le")
        if not user32.OpenClipboard(None):
            return False
        hmem = None
        try:
            user32.EmptyClipboard()
            hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(payload))
            if not hmem:
                return False
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                return False
            try:
                ctypes.memmove(ptr, payload, len(payload))
            finally:
                kernel32.GlobalUnlock(hmem)
            if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
                return False
            hmem = None  # Ownership transferred to the Windows clipboard
            return True
        finally:
            if hmem:
                kernel32.GlobalFree(hmem)
            user32.CloseClipboard()
    except Exception:
        return False


def create_tray_icon_image(size: int = 64):
    """Load the high-DPI AgentDeck icon asset, falling back to a Pillow vector draw."""
    from PIL import Image, ImageDraw

    asset = Path(__file__).resolve().with_name("agentdeck.png")
    if asset.is_file():
        try:
            with Image.open(asset) as src:
                img = src.convert("RGBA")
                if img.size != (size, size):
                    img = img.resize((size, size), Image.Resampling.LANCZOS)
                return img
        except Exception:
            pass

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = max(2, size // 16)
    r = max(6, size // 5)
    # Rounded blue-teal Windows accent bubble
    draw.rounded_rectangle(
        (pad, pad + 2, size - pad, size - pad - size // 7),
        radius=r,
        fill=(14, 116, 214, 255),
        outline=(135, 215, 255, 255),
        width=max(1, size // 32),
    )
    # Chat tail
    tail_y = size - pad - size // 7 - 2
    draw.polygon(
        [(size // 5, tail_y), (size // 5, size - pad), (size // 2 - 2, tail_y)],
        fill=(14, 116, 214, 255),
    )
    # Three crisp agent nodes inside bubble
    dot_r = max(3, size // 13)
    cy = int((pad + 2 + tail_y) / 2)
    colors = [(255, 255, 255, 255), (130, 227, 183, 255), (156, 234, 255, 255)]
    for idx, frac in enumerate((0.30, 0.50, 0.70)):
        cx = int(size * frac)
        draw.ellipse((cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r), fill=colors[idx])
    return img


def is_headless_pythonw() -> bool:
    """True when launched via pythonw.exe without an attached console."""
    return Path(sys.executable).name.lower() == "pythonw.exe"


def is_server_alive(host: str = "127.0.0.1", port: int = 42917, timeout: float = 1.5) -> bool:
    """Check whether a local AgentDeck server is already healthy (bypassing system proxies)."""
    url = f"http://{host}:{port}/api/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def wait_for_pid_exit(pid: int, timeout: float = 20.0) -> bool:
    """Wait for a prior AgentDeck process to terminate before binding the port."""
    if type(pid) is not int or pid <= 0 or pid == os.getpid():
        return True
    if sys.platform == "win32":
        try:
            import ctypes

            SYNCHRONIZE = 0x00100000
            WAIT_OBJECT_0 = 0x00000000
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if not handle:
                return True
            try:
                res = kernel32.WaitForSingleObject(handle, max(100, int(timeout * 1000)))
                return res == WAIT_OBJECT_0
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return True
        time.sleep(0.1)
    return False


def build_tray_restart_command(
    host: str, port: int, *, wait_pid: int | None = None, open_on_start: bool = False
) -> list[str]:
    cmd = [
        sys.executable,
        str(config.PROJECT_ROOT / "cli" / "chatroom.py"),
        "tray",
        "--host",
        host,
        "--port",
        str(port),
    ]
    if not open_on_start:
        cmd.append("--no-open")
    target_pid = wait_pid if wait_pid is not None else os.getpid()
    if target_pid > 0:
        cmd.extend(["--wait-pid", str(target_pid)])
    return cmd


def spawn_tray_restart(
    host: str, port: int, *, wait_pid: int | None = None, open_on_start: bool = False
) -> subprocess.Popen:
    """Spawn a detached replacement tray process that waits for this PID to exit."""
    cmd = build_tray_restart_command(
        host, port, wait_pid=wait_pid, open_on_start=open_on_start
    )
    kwargs: dict[str, Any] = {
        "cwd": str(config.PROJECT_ROOT),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    return subprocess.Popen(cmd, **kwargs)


def _log_tray_error(exc: BaseException) -> Path:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_path = config.DATA_DIR / "tray.log"
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entry = f"[{stamp}] {type(exc).__name__}: {exc}\n{traceback.format_exc()}\n"
    try:
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(entry)
    except OSError:
        pass
    return log_path


def _show_error_dialog(title: str, message: str) -> None:
    if sys.platform != "win32" or not is_headless_pythonw():
        return
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
    except Exception:
        pass


class ManagedServer:
    """Runs Uvicorn in a background thread with restart & clean shutdown support."""

    def __init__(self, host: str = "127.0.0.1", port: int = 42917) -> None:
        self.host = host
        self.port = port
        self._lock = threading.Lock()
        self._server: Any = None
        self._thread: threading.Thread | None = None
        self._start_error: BaseException | None = None

    def start(self, startup_timeout: float = DEFAULT_STARTUP_TIMEOUT) -> None:
        import uvicorn

        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            if sys.stdout is None:
                sys.stdout = open(os.devnull, "w", encoding="utf-8")
            if sys.stderr is None:
                sys.stderr = open(os.devnull, "w", encoding="utf-8")
            self._start_error = None
            cfg = uvicorn.Config(
                "server.app:app",
                host=self.host,
                port=self.port,
                log_level="warning",
                log_config=None,
                use_colors=False,
                timeout_graceful_shutdown=2,
            )
            server = uvicorn.Server(cfg)
            server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

            def _serve() -> None:
                try:
                    server.run()
                except BaseException as exc:  # pragma: no cover - surfaced to start()
                    self._start_error = exc

            worker = threading.Thread(target=_serve, name="agentdeck-uvicorn", daemon=True)
            self._server = server
            self._thread = worker
            worker.start()

        deadline = time.monotonic() + startup_timeout
        while not server.started:
            if not worker.is_alive():
                err = self._start_error
                if err is not None:
                    raise RuntimeError(
                        f"AgentDeck server failed to start on {self.host}:{self.port}: {err}"
                    ) from err
                raise RuntimeError(f"AgentDeck server failed to start on {self.host}:{self.port}")
            if time.monotonic() > deadline:
                server.should_exit = True
                raise TimeoutError(
                    f"Timed out after {startup_timeout:.0f}s waiting for AgentDeck server on {self.host}:{self.port}"
                )
            time.sleep(0.05)

    def stop(self, timeout: float = 4.0) -> None:
        with self._lock:
            server = self._server
            worker = self._thread
            self._server = None
            self._thread = None
        if server is not None:
            server.should_exit = True
        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout)

    def restart(self) -> None:
        self.stop()
        self.start()


def _open_rooms_folder() -> None:
    rooms = config.ROOMS_DIR
    rooms.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        try:
            os.startfile(str(rooms))
            return
        except OSError:
            pass
    webbrowser.open(rooms.resolve().as_uri())


def _toggle_toast(_icon: Any = None, _item: Any = None) -> None:
    current = bool(config.load_settings().get("toast_enabled", True))
    config.save_settings({"toast_enabled": not current})


def _is_toast_enabled(_item: Any = None) -> bool:
    return bool(config.load_settings().get("toast_enabled", True))


def run_tray(
    host: str = "127.0.0.1",
    port: int = 42917,
    *,
    open_on_start: bool = True,
    wait_pid: int | None = None,
) -> None:
    """Start local AgentDeck server and attach a Windows system tray icon."""
    url = local_ui_url(port)

    if wait_pid:
        wait_for_pid_exit(wait_pid, timeout=20.0)
        port_deadline = time.monotonic() + 5.0
        while time.monotonic() < port_deadline and is_server_alive(host, port, timeout=0.4):
            time.sleep(0.15)

    # If AgentDeck is already running on this port, simply open/focus the UI window.
    if is_server_alive(host, port):
        if open_on_start:
            open_web_ui(port, app_mode=True)
        return

    managed = ManagedServer(host=host, port=port)
    restarting = threading.Event()

    def _notify_tray(title: str, body: str) -> None:
        try:
            win_native.send_toast_notification(title, "AgentDeck", body)
        except Exception:
            pass

    try:
        import pystray
    except Exception:
        stop_event = threading.Event()

        def _headless_restart() -> None:
            if restarting.is_set():
                return
            restarting.set()
            try:
                spawn_tray_restart(host, port, open_on_start=False)
            except Exception as exc:
                restarting.clear()
                _log_tray_error(exc)
                return
            stop_event.set()

        update_service.register_restart_handler("tray", _headless_restart)
        try:
            managed.start()
        except Exception as exc:
            update_service.register_restart_handler("external", None)
            log_path = _log_tray_error(exc)
            _show_error_dialog("AgentDeck 启动失败", f"{exc}\n\n日志文件：{log_path}")
            raise
        if open_on_start:
            open_web_ui(port, app_mode=True)
        print(f"AgentDeck running at {url} (tray unavailable; press Ctrl+C to stop)", flush=True)
        try:
            while not stop_event.is_set():
                stop_event.wait(0.5)
        except KeyboardInterrupt:
            return
        finally:
            update_service.register_restart_handler("external", None)
            managed.stop()
        return

    ready = threading.Event()
    icon_ref: list[Any] = []

    def _open_when_ready(app_mode: bool) -> None:
        if ready.wait(timeout=DEFAULT_STARTUP_TIMEOUT):
            open_web_ui(port, app_mode=app_mode)

    def _cold_restart() -> None:
        if restarting.is_set():
            return
        restarting.set()
        ready.clear()
        if icon_ref:
            icon_ref[0].title = f"AgentDeck (Restarting {url}...)"
        try:
            spawn_tray_restart(host, port, open_on_start=False)
        except Exception as exc:
            restarting.clear()
            ready.set()
            log_path = _log_tray_error(exc)
            _show_error_dialog("AgentDeck 重启失败", f"{exc}\n\n日志文件：{log_path}")
            return
        if icon_ref:
            icon_ref[0].stop()

    def on_open_app(icon: Any, item: Any) -> None:
        threading.Thread(target=_open_when_ready, args=(True,), daemon=True).start()

    def on_open_browser(icon: Any, item: Any) -> None:
        threading.Thread(target=_open_when_ready, args=(False,), daemon=True).start()

    def on_copy_url(icon: Any, item: Any) -> None:
        copy_to_clipboard(url)

    def on_open_rooms(icon: Any, item: Any) -> None:
        _open_rooms_folder()

    def on_check_updates(icon: Any, item: Any) -> None:
        def _do_check() -> None:
            status = update_service.check_for_updates(force=True)
            if status.get("update_available"):
                latest = status.get("latest_commit_short") or "new"
                msg = status.get("latest_message") or ""
                icon.title = f"AgentDeck ({url} · Update {latest})"
                _notify_tray("Update Available", f"New version {latest}: {msg}".strip())
            elif status.get("state") == "offline":
                _notify_tray("Update Check", "Network unavailable; cannot reach GitHub.")
            elif status.get("state") == "rate_limited":
                _notify_tray("Update Check", "GitHub API rate limit reached; retry later.")
            else:
                _notify_tray("Update Check", f"AgentDeck {status.get('current_version')} is up to date.")

        threading.Thread(target=_do_check, name="agentdeck-tray-check-update", daemon=True).start()

    def on_update_now(icon: Any, item: Any) -> None:
        def _do_update() -> None:
            try:
                icon.title = f"AgentDeck (Updating {url}...)"
                result = update_service.start_update(auto_restart=True, background=False)
                if result.get("state") == "error":
                    icon.title = f"AgentDeck ({url})"
                    _notify_tray("Update Failed", str(result.get("error") or "Update failed"))
            except update_service.UpdateConflictError:
                _notify_tray("Update In Progress", "An update is already running.")

        threading.Thread(target=_do_update, name="agentdeck-tray-update", daemon=True).start()

    def on_restart(icon: Any, item: Any) -> None:
        threading.Thread(target=_cold_restart, name="agentdeck-tray-restart", daemon=True).start()

    def on_quit(icon: Any, item: Any) -> None:
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Open AgentDeck (App Window)", on_open_app, default=True),
        pystray.MenuItem("Open in Default Browser", on_open_browser),
        pystray.MenuItem(f"Copy URL ({url})", on_copy_url),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Open Rooms Workspace", on_open_rooms),
        pystray.MenuItem("Windows Toast Notifications", _toggle_toast, checked=_is_toast_enabled),
        pystray.MenuItem("Check for Updates", on_check_updates),
        pystray.MenuItem("Update & Restart", on_update_now),
        pystray.MenuItem("Restart Local Server", on_restart),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit AgentDeck", on_quit),
    )
    icon = pystray.Icon(
        "AgentDeck",
        create_tray_icon_image(64),
        f"AgentDeck (Starting {url}...)",
        menu,
    )
    icon_ref.append(icon)
    update_service.register_restart_handler("tray", _cold_restart)

    def _setup(tray_icon: Any) -> None:
        tray_icon.visible = True
        try:
            managed.start()
        except Exception as exc:
            log_path = _log_tray_error(exc)
            print(f"agentdeck tray failed: {exc} (see {log_path})", file=sys.stderr, flush=True)
            _show_error_dialog("AgentDeck 启动失败", f"{exc}\n\n日志文件：{log_path}")
            tray_icon.stop()
            return
        ready.set()
        tray_icon.title = f"AgentDeck ({url})"
        if open_on_start:
            open_web_ui(port, app_mode=True)

    try:
        icon.run(setup=_setup)
    finally:
        update_service.register_restart_handler("external", None)
        managed.stop()


if __name__ == "__main__":
    default_port = int(
        os.getenv("AGENTDECK_PORT")
        or os.getenv("CROSSTALK_PORT")
        or os.getenv("CHATROOM_PORT")
        or "42917"
    )
    run_tray(port=default_port)
