"""Thread-safe registry for SSE consumers and long-polling agents."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any


class EventBroker:
    """One event loop owns all queues and events. None ends an SSE stream."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: dict[asyncio.Queue, int | str | None] = {}
        self._waiters: dict[str, set[asyncio.Event]] = {}
        self._shutdown = False

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            if loop is not self._loop and (self._subscribers or self._waiters):
                raise RuntimeError("Cannot change loops with active subscribers")
            if loop.is_closed():
                raise RuntimeError("Cannot bind a closed loop")
            self._loop = loop

    def _dispatch(self, callback: Callable, *args: Any) -> None:
        # Called with the registry lock held. Never wait for the loop under this lock.
        loop = self._loop
        if loop is None:
            raise RuntimeError("Call bind_loop before registering consumers")
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            callback(*args)
        elif not loop.is_closed():
            try:
                loop.call_soon_threadsafe(callback, *args)
            except RuntimeError:
                if not loop.is_closed():
                    raise

    def subscribe_sse(self, room_id: int | str | None = None) -> asyncio.Queue:
        with self._lock:
            if self._loop is None or self._loop.is_closed():
                raise RuntimeError("Bind an open event loop first")
            queue = asyncio.Queue()
            if self._shutdown:
                self._dispatch(queue.put_nowait, None)
            else:
                self._subscribers[queue] = room_id
            return queue

    def unsubscribe_sse(self, queue: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers.pop(queue, None)

    def publish_sse(self, event: Any, room_id: int | str | None = None) -> None:
        if event is None:
            raise ValueError("None is reserved for shutdown")
        with self._lock:
            for queue, room in self._subscribers.items():
                if room is None or room_id is None or room == room_id:
                    self._dispatch(queue.put_nowait, event)

    def register_agent_waiter(
        self, conv_id: str, event: asyncio.Event | None = None
    ) -> asyncio.Event:
        with self._lock:
            if self._loop is None or self._loop.is_closed():
                raise RuntimeError("Bind an open event loop first")
            if event is None:
                event = asyncio.Event()
            if self._shutdown:
                self._dispatch(event.set)
            else:
                self._waiters.setdefault(conv_id, set()).add(event)
            return event

    def unregister_agent_waiter(self, conv_id: str, event: asyncio.Event) -> None:
        with self._lock:
            waiters = self._waiters.get(conv_id)
            if waiters:
                waiters.discard(event)
                if not waiters:
                    del self._waiters[conv_id]

    def notify_agent(self, conv_id: str) -> None:
        with self._lock:
            for event in self._waiters.get(conv_id, ()):
                self._dispatch(event.set)

    def is_agent_watch_online(self, conv_id: str) -> bool:
        with self._lock:
            return bool(self._waiters.get(conv_id))

    def current_agent_waiters(self, conv_id: str | None = None) -> int:
        with self._lock:
            if conv_id is not None:
                return len(self._waiters.get(conv_id, ()))
            return sum(map(len, self._waiters.values()))

    def subscriber_counts(self) -> dict[str, int]:
        with self._lock:
            return {"sse": len(self._subscribers), "agents": self.current_agent_waiters()}

    def begin_shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            for queue in self._subscribers:
                self._dispatch(queue.put_nowait, None)
            for waiters in self._waiters.values():
                for event in waiters:
                    self._dispatch(event.set)
            self._subscribers.clear()
            self._waiters.clear()

    def reset_shutdown(self) -> None:
        with self._lock:
            self._shutdown = False


broker = EventBroker()
