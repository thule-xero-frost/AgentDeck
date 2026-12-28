"""Windows system tray launcher with Edge/Chrome PWA App Window mode."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from server import config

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
    """Generate a crisp Windows 11-style Crosstalk chat bubble icon via Pillow."""
    from PIL import Image, ImageDraw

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


class ManagedServer:
    """Runs Uvicorn in a background thread with restart & clean shutdown support."""

    def __init__(self, host: str = "127.0.0.1", port: int = 42917) -> None:
        self.host = host
        self.port = port
        self._lock = threading.Lock()
        self._server: Any = None
        self._thread: threading.Thread | None = None

    def start(self, startup_timeout: float = 12.0) -> None:
        import uvicorn

        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            if sys.stdout is None:
                sys.stdout = open(os.devnull, "w", encoding="utf-8")
            if sys.stderr is None:
                sys.stderr = open(os.devnull, "w", encoding="utf-8")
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
            worker = threading.Thread(target=server.run, name="crosstalk-uvicorn", daemon=True)
            self._server = server
            self._thread = worker
            worker.start()

        deadline = time.monotonic() + startup_timeout
        while not server.started:
            if not worker.is_alive():
                raise RuntimeError(f"Crosstalk server failed to start on {self.host}:{self.port}")
            if time.monotonic() > deadline:
                raise TimeoutError(f"Timed out waiting for Crosstalk server on {self.host}:{self.port}")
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


def run_tray(host: str = "127.0.0.1", port: int = 42917, *, open_on_start: bool = True) -> None:
    """Start local Crosstalk server and attach a Windows system tray icon."""
    managed = ManagedServer(host=host, port=port)
    managed.start()
    url = local_ui_url(port)

    if open_on_start:
        open_web_ui(port, app_mode=True)

    try:
        import pystray
    except Exception:
        print(f"Crosstalk Win running at {url} (tray unavailable; press Ctrl+C to stop)", flush=True)
        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            return
        finally:
            managed.stop()

    def on_open_app(icon: Any, item: Any) -> None:
        open_web_ui(port, app_mode=True)

    def on_open_browser(icon: Any, item: Any) -> None:
        open_web_ui(port, app_mode=False)

    def on_copy_url(icon: Any, item: Any) -> None:
        copy_to_clipboard(url)

    def on_open_rooms(icon: Any, item: Any) -> None:
        _open_rooms_folder()

    def on_restart(icon: Any, item: Any) -> None:
        threading.Thread(target=managed.restart, daemon=True).start()

    def on_quit(icon: Any, item: Any) -> None:
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Open Crosstalk (App Window)", on_open_app, default=True),
        pystray.MenuItem("Open in Default Browser", on_open_browser),
        pystray.MenuItem(f"Copy URL ({url})", on_copy_url),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Open Rooms Workspace", on_open_rooms),
        pystray.MenuItem("Windows Toast Notifications", _toggle_toast, checked=_is_toast_enabled),
        pystray.MenuItem("Restart Local Server", on_restart),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit Crosstalk Win", on_quit),
    )
    icon = pystray.Icon(
        "CrosstalkWin",
        create_tray_icon_image(64),
        f"Crosstalk Win ({url})",
        menu,
    )
    try:
        icon.run()
    finally:
        managed.stop()


if __name__ == "__main__":
    default_port = int(os.getenv("CROSSTALK_PORT") or os.getenv("CHATROOM_PORT") or "42917")
    run_tray(port=default_port)
