"""Direct Codex notifications and cancellable, coalesced room wakeups."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import OrderedDict
from contextlib import asynccontextmanager

from .. import db
from ..events import broker
from .codex_resume import resume_thread, stop_process, valid_thread_id
from .win_native import resolve_win_cli, subprocess_options

_COOLDOWN = 600
MAX_AUTO_RETRIES = 3
_recent: OrderedDict[tuple[str, str], float] = OrderedDict()
_locks: dict[str, tuple[asyncio.Lock, int]] = {}
_room_locks: dict[tuple[int, str, int], tuple[asyncio.Lock, int]] = {}


@asynccontextmanager
async def _serialize_room(conv_id: str, room_id: int):
    key = (id(asyncio.get_running_loop()), conv_id, room_id)
    if key not in _room_locks and len(_room_locks) >= 512:
        yield False
        return
    mutex, users = _room_locks.get(key, (asyncio.Lock(), 0))
    _room_locks[key] = (mutex, users + 1)
    try:
        async with mutex:
            yield True
    finally:
        _, users = _room_locks[key]
        if users == 1:
            del _room_locks[key]
        else:
            _room_locks[key] = (mutex, users - 1)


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
                        resume_on_failure: bool = False,
                        bypass_cooldown: bool = False) -> bool:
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
        if not bypass_cooldown and key in _recent:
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


def publish_acks(room_id: int, acks_map: dict[int, list[dict]]) -> None:
    if not acks_map:
        return
    updates = [{"seq": seq, "acks": acks} for seq, acks in sorted(acks_map.items())]
    broker.publish_sse({"type": "acks_updated", "room_id": room_id, "updates": updates}, room_id)


def _pending(conv_id: str, *, room_id: int | None = None, include_exhausted: bool = False) -> list:
    sql = (
        "SELECT a.seq, m.room_id, r.slug, a.retry_count, "
        "COALESCE(NULLIF(g.platform_session_ref,''),g.conv_id) AS thread "
        "FROM message_acks a JOIN messages m ON a.seq=m.seq JOIN rooms r ON r.id=m.room_id "
        "JOIN agents g ON g.conv_id=a.conv_id WHERE a.conv_id=? AND a.status='pending' "
        "AND lower(COALESCE(g.platform,g.provider,'codex'))='codex' "
        "AND m.deleted_at IS NULL AND r.archived_at IS NULL"
    )
    params: list = [conv_id]
    if room_id is not None:
        sql += " AND m.room_id=?"
        params.append(room_id)
    if not include_exhausted:
        sql += " AND COALESCE(a.retry_count, 0) < ?"
        params.append(MAX_AUTO_RETRIES)
    sql += " ORDER BY a.seq"
    with db.db_session() as conn:
        return conn.execute(sql, params).fetchall()


def _pending_rooms(conv_id: str, *, room_id: int | None = None,
                   include_exhausted: bool = False) -> list[int]:
    rows = _pending(conv_id, room_id=room_id, include_exhausted=include_exhausted)
    seen: list[int] = []
    for row in rows:
        rid = row["room_id"]
        if rid not in seen:
            seen.append(rid)
    return seen


def _mark_delivered(conv_id: str, seq: int) -> int:
    room_id = None
    acks_map: dict[int, list[dict]] = {}
    with db.db_session(write=True) as conn:
        changed = conn.execute(
            "UPDATE message_acks SET status='delivered', delivered_at=?, last_error=NULL, "
            "batch_max_seq=COALESCE(batch_max_seq, ?) "
            "WHERE conv_id=? AND seq=? AND status='pending'",
            (db.now_iso(), seq, conv_id, seq),
        ).rowcount
        if changed:
            row = conn.execute("SELECT room_id FROM messages WHERE seq=?", (seq,)).fetchone()
            if row:
                room_id = row["room_id"]
                acks_map = db.fetch_message_acks(conn, [seq])
    if room_id is not None and acks_map:
        publish_acks(room_id, acks_map)
    return changed


def _mark_batch_delivered(conv_id: str, room_id: int, max_seq: int) -> tuple[int, dict[int, list[dict]]]:
    with db.db_session(write=True) as conn:
        seqs = [
            row["seq"] for row in conn.execute(
                "SELECT a.seq FROM message_acks a JOIN messages m ON a.seq=m.seq "
                "WHERE a.conv_id=? AND m.room_id=? AND a.status='pending' AND a.seq<=?",
                (conv_id, room_id, max_seq),
            ).fetchall()
        ]
        if not seqs:
            return 0, {}
        now = db.now_iso()
        placeholders = ",".join("?" for _ in seqs)
        changed = conn.execute(
            "UPDATE message_acks SET status='delivered', delivered_at=?, batch_max_seq=?, "
            f"last_error=NULL WHERE conv_id=? AND status='pending' AND seq IN ({placeholders})",
            (now, max_seq, conv_id, *seqs),
        ).rowcount
        acks_map = db.fetch_message_acks(conn, seqs) if changed else {}
    return changed, acks_map


def _record_batch_failure(conv_id: str, room_id: int, max_seq: int,
                          error: str) -> dict[int, list[dict]]:
    with db.db_session(write=True) as conn:
        seqs = [
            row["seq"] for row in conn.execute(
                "SELECT a.seq FROM message_acks a JOIN messages m ON a.seq=m.seq "
                "WHERE a.conv_id=? AND m.room_id=? AND a.status='pending' AND a.seq<=?",
                (conv_id, room_id, max_seq),
            ).fetchall()
        ]
        if not seqs:
            return {}
        placeholders = ",".join("?" for _ in seqs)
        conn.execute(
            "UPDATE message_acks SET retry_count=COALESCE(retry_count,0)+1, last_error=?, "
            f"batch_max_seq=? WHERE conv_id=? AND status='pending' AND seq IN ({placeholders})",
            (error[:200], max_seq, conv_id, *seqs),
        )
        return db.fetch_message_acks(conn, seqs)


def _batch_prompt(slug: str, seqs: list[int]) -> str:
    min_seq, max_seq = seqs[0], seqs[-1]
    if len(seqs) == 1:
        return (
            f"AgentDeck: check pending message #{max_seq} in room {slug} "
            f"(if already acked through #{max_seq}, exit immediately)."
        )
    return (
        f"AgentDeck: {len(seqs)} pending messages (#{min_seq}-#{max_seq}) in room {slug}. "
        f"Read unread(order='oldest') or range, handle omitted pages, and ack through #{max_seq} "
        f"(if already acked through #{max_seq}, exit immediately)."
    )


async def _deliver_room(conv_id: str, room_id: int, *, resume_on_failure: bool = False,
                        force_retry: bool = False) -> int:
    delivered_total = 0
    bypass = force_retry
    async with _serialize_room(conv_id, room_id) as acquired:
        if not acquired:
            return 0
        for _ in range(8):
            rows = await asyncio.to_thread(
                _pending, conv_id, room_id=room_id, include_exhausted=bypass,
            )
            if not rows:
                break
            seqs = [r["seq"] for r in rows]
            max_seq = seqs[-1]
            slug = rows[0]["slug"]
            thread = rows[0]["thread"]
            prompt = _batch_prompt(slug, seqs)
            sent = await queue_message(
                thread, prompt, resume_on_failure=resume_on_failure, bypass_cooldown=bypass,
            )
            bypass = False
            if not sent:
                acks_map = await asyncio.to_thread(
                    _record_batch_failure, conv_id, room_id, max_seq, "delivery_failed",
                )
                publish_acks(room_id, acks_map)
                break
            marked, acks_map = await asyncio.to_thread(
                _mark_batch_delivered, conv_id, room_id, max_seq,
            )
            delivered_total += marked
            publish_acks(room_id, acks_map)
            # Only wake again if new mentions arrived past max_seq while _send was in flight.
            remaining = await asyncio.to_thread(_pending, conv_id, room_id=room_id)
            if not any(r["seq"] > max_seq for r in remaining):
                break
    return delivered_total


async def deliver_pending(conv_id: str, *, room_id: int | None = None,
                          resume_on_failure: bool = False,
                          force_retry: bool = False) -> int:
    """Wake the agent with one coalesced batch per room. Keep room contents out of argv."""
    rooms = await asyncio.to_thread(
        _pending_rooms, conv_id, room_id=room_id, include_exhausted=force_retry,
    )
    count = 0
    for rid in rooms:
        count += await _deliver_room(
            conv_id, rid, resume_on_failure=resume_on_failure, force_retry=force_retry,
        )
    return count


class Wakeups:
    """Batch notifications arriving within a delay on the server event loop."""

    def __init__(self, delay: float = 3, *, resume_on_failure: bool = False):
        self.delay = delay
        self.resume_on_failure = resume_on_failure
        self._waiting: dict[str, asyncio.Task] = {}
        self._active: dict[str, asyncio.Task] = {}
        self._dirty: set[str] = set()
        self._tasks: set[asyncio.Task] = set()

    def schedule(self, conv_id: str) -> asyncio.Task:
        if conv_id in self._active:
            self._dirty.add(conv_id)
            return self._active[conv_id]
        if conv_id not in self._waiting:
            task = asyncio.create_task(self._wake(conv_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            self._waiting[conv_id] = task
        return self._waiting[conv_id]

    async def _wake(self, conv_id: str) -> int:
        current = asyncio.current_task()
        try:
            await asyncio.sleep(self.delay)
        finally:
            if self._waiting.get(conv_id) is current:
                self._waiting.pop(conv_id, None)
        if current is not None:
            self._active[conv_id] = current
        try:
            total = await deliver_pending(conv_id, resume_on_failure=self.resume_on_failure)
            while conv_id in self._dirty:
                self._dirty.discard(conv_id)
                total += await deliver_pending(conv_id, resume_on_failure=self.resume_on_failure)
            return total
        finally:
            if self._active.get(conv_id) is current:
                self._active.pop(conv_id, None)
            self._dirty.discard(conv_id)

    def retry(self, conv_id: str, room_id: int) -> asyncio.Task:
        task = asyncio.create_task(
            deliver_pending(
                conv_id, room_id=room_id, resume_on_failure=self.resume_on_failure, force_retry=True,
            )
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._waiting.clear()
        self._active.clear()
        self._dirty.clear()
