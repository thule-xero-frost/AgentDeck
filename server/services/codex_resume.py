"""One bounded Codex app-server stdio conversation per resumed turn."""

from __future__ import annotations

import asyncio
import json
import sys
from uuid import UUID

from .win_native import kill_process_tree, resolve_win_cli, subprocess_options


def valid_thread_id(value: str) -> bool:
    try:
        return isinstance(value, str) and str(UUID(value)) == value.lower()
    except ValueError:
        return False


async def stop_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        if sys.platform == "win32" and isinstance(proc.pid, int):
            await asyncio.to_thread(kill_process_tree, proc.pid)
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=3)
    except (asyncio.TimeoutError, TimeoutError):
        pass


async def _receive(reader: asyncio.StreamReader) -> dict:
    while True:
        line = await reader.readline()
        if not line:
            raise EOFError
        try:
            packet = json.loads(line.decode(encoding="utf-8"))
        except (ValueError, UnicodeError):
            continue
        if isinstance(packet, dict):
            return packet


async def _conversation(proc, thread_id: str, message: str) -> bool:
    async def send(packet: dict) -> None:
        proc.stdin.write((json.dumps(packet, ensure_ascii=False) + "\n").encode(encoding="utf-8"))
        await proc.stdin.drain()

    async def request(number: int, method: str, params: dict) -> dict:
        await send({"id": number, "method": method, "params": params})
        while True:
            packet = await _receive(proc.stdout)
            if packet.get("id") == number and "method" not in packet:
                if not isinstance(packet.get("result"), dict):
                    raise ValueError("Codex request failed")
                return packet["result"]

    await request(1, "initialize", {"clientInfo": {"name": "crosstalk", "version": "0.1.0"}})
    await send({"method": "initialized", "params": {}})
    await request(2, "thread/resume", {"threadId": thread_id})
    result = await request(3, "turn/start", {
        "threadId": thread_id, "input": [{"type": "text", "text": message}],
    })
    turn_id = result["turn"]["id"]
    while True:
        packet = await _receive(proc.stdout)
        if packet.get("method") == "turn/completed":
            params = packet["params"]
            if params["threadId"] == thread_id and params["turn"]["id"] == turn_id:
                return params["turn"]["status"] == "completed"


async def resume_thread(thread_id: str, message: str, *, timeout: float = 120) -> bool:
    if not valid_thread_id(thread_id) or not message:
        return False
    cmd = resolve_win_cli("codex")
    if not cmd:
        return False
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, "app-server", "--stdio", **subprocess_options(cmd),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024,
        )
        result = await asyncio.wait_for(_conversation(proc, thread_id, message), timeout)
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), timeout=3)
        return result
    except (asyncio.TimeoutError, TimeoutError):
        return False
    except (OSError, EOFError, ValueError, KeyError, TypeError):
        return False
    finally:
        if proc is not None and proc.returncode is None:
            await stop_process(proc)
