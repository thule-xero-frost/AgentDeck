"""Direct Codex notifications and cancellable, coalesced room wakeups."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import OrderedDict
from contextlib import asynccontextmanager

from .. import db
from .codex_resume import resume_thread, stop_process, valid_thread_id
from .win_native import resolve_win_cli, subprocess_options

_COOLDOWN = 600
_recent: OrderedDict[tuple[str, str], float] = OrderedDict()
_locks: dict[str, tuple[asyncio.Lock, int]] = {}


@asynccontextmanager
async def _serialize(thread_id: str):
    # The server's event loop owns this map. Never evict an active lock.
    if thread_id not in _locks and len(_locks) >= 256:
        yield False
        return
    mutex, users = _locks.get(thread_id, (asyncio.Lock(), 0))
    _locks[thread_id] = (mutex, users + 1)
    try:
        async with mutex:
            yield True
    finally:
        _, users = _locks[thread_id]
        if users == 1:
            del _locks[thread_id]
        else:
            _locks[thread_id] = (mutex, users - 1)


async def _send(thread_id: str, message: str, timeout: float) -> bool:
    cmd = resolve_win_cli("codex")
    if not cmd:
        return False
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, "queue", "--thread", thread_id, "--message", message,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL, **subprocess_options(cmd),
        )
        return await asyncio.wait_for(proc.wait(), timeout) == 0
    except (asyncio.TimeoutError, TimeoutError):
        return False
    except (OSError, ValueError):
        return False
    finally:
        if proc is not None and proc.returncode is None:
            await stop_process(proc)


async def queue_message(thread_id: str, message: str, *, timeout: float = 15,
                        resume_on_failure: bool = False) -> bool:
    """Return true only for a new successful delivery. Failures remain retryable."""
    if not valid_thread_id(thread_id) or not message or "\x00" in message:
        return False
    thread_id = thread_id.lower()
    key = (thread_id, hashlib.sha256(message.encode(encoding="utf-8")).hexdigest())
    async with _serialize(thread_id) as acquired:
        if not acquired:
            return False
        now = time.monotonic()
        while _recent and next(iter(_recent.values())) <= now:
            _recent.popitem(last=False)
        if key in _recent:
            return False
        sent = await _send(thread_id, message, timeout)
        if not sent and resume_on_failure:
            sent = await resume_thread(thread_id, message)
        if sent:
            _recent[key] = time.monotonic() + _COOLDOWN
            if len(_recent) > 4096:
                _recent.popitem(last=False)
        return sent


async def queue_alarm(thread_id: str, alarm_id: int, message: str) -> bool:
    return await queue_message(thread_id, f"AgentDeck alarm #{alarm_id}: {message}")


def _pending(conv_id: str) -> list:
    with db.db_session() as conn:
        return conn.execute(
            "SELECT a.seq, r.slug, COALESCE(NULLIF(g.platform_session_ref,''),g.conv_id) AS thread "
            "FROM message_acks a JOIN messages m ON a.seq=m.seq JOIN rooms r ON r.id=m.room_id "
            "JOIN agents g ON g.conv_id=a.conv_id WHERE a.conv_id=? AND a.status='pending' "
            "AND lower(COALESCE(g.platform,g.provider,'codex'))='codex' "
            "AND m.deleted_at IS NULL AND r.archived_at IS NULL ORDER BY a.seq", (conv_id,)
        ).fetchall()


def _mark_delivered(conv_id: str, seq: int) -> int:
    with db.db_session(write=True) as conn:
        return conn.execute(
            "UPDATE message_acks SET status='delivered', delivered_at=? "
            "WHERE conv_id=? AND seq=? AND status='pending'", (db.now_iso(), conv_id, seq)
        ).rowcount


async def deliver_pending(conv_id: str, *, resume_on_failure: bool = False) -> int:
    """Wake the agent by reference. Keep room contents out of the process list."""
    count = 0
    for row in await asyncio.to_thread(_pending, conv_id):
        message = f"AgentDeck: check pending message #{row['seq']} in room {row['slug']}."
        if await queue_message(row["thread"], message, resume_on_failure=resume_on_failure):
            count += await asyncio.to_thread(_mark_delivered, conv_id, row["seq"])
    return count


class Wakeups:
    """Batch notifications arriving within a delay on the server event loop."""

    def __init__(self, delay: float = 3, *, resume_on_failure: bool = False):
        self.delay = delay
        self.resume_on_failure = resume_on_failure
        self._waiting: dict[str, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()

    def schedule(self, conv_id: str) -> asyncio.Task:
        if conv_id not in self._waiting:
            task = asyncio.create_task(self._wake(conv_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            self._waiting[conv_id] = task
        return self._waiting[conv_id]

    async def _wake(self, conv_id: str) -> int:
        try:
            await asyncio.sleep(self.delay)
        finally:
            self._waiting.pop(conv_id, None)
        return await deliver_pending(conv_id, resume_on_failure=self.resume_on_failure)

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._waiting.clear()
