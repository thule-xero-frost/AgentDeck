"""Durable alarm scheduling and post-commit wakeups."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException

from .. import config, db
from ..events import broker
from . import codex_queue, message_service, win_native

UTC = timezone.utc
log = logging.getLogger(__name__)
CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
# A short grace covers normal dispatch jitter. Longer gaps are missed wakes.
GRACE_SECONDS = 2.0


def _now():
    return datetime.now(UTC)


def _zone(name):
    local = datetime.now().astimezone().tzinfo or UTC
    if name == "local":
        return local
    if name == "UTC":
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        # Windows might have no IANA database. Don't silently reinterpret typos
        # when the database is available.
        try:
            ZoneInfo("UTC")
        except (ZoneInfoNotFoundError, ValueError, OSError):
            return local
        raise ValueError("Unknown timezone")


def _utc(value, zone=UTC):
    parsed = db.parse_iso(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(UTC)


def _next_clock(spec, name, now):
    if not CLOCK.fullmatch(spec):
        raise ValueError("Expected HH:MM")
    zone = _zone(name)
    # For local time, ask Windows for the offset on the candidate date (DST).
    day = now.astimezone(None if name == "local" else zone).date()
    hour, minute = map(int, spec.split(":"))
    candidate = datetime.combine(day, datetime.min.time()).replace(hour=hour, minute=minute)
    if name != "local":
        candidate = candidate.replace(tzinfo=zone)
    if candidate.astimezone(UTC) <= now:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)


def _schedule(body, old, now):
    name = body.tz_name or old.get("tz_name") or config.load_settings()["default_timezone"]
    zone = _zone(name)
    kinds = [kind for kind, value in (
        ("once", body.after_seconds), ("once", body.at), ("interval", body.every_seconds),
        ("daily", body.daily_time), ("event", body.event),
    ) if value is not None]
    if len(kinds) > 1:
        raise ValueError("Choose a single schedule")
    kind = kinds[0] if kinds else body.schedule_kind or old.get("schedule_kind")
    if not kind and body.name:
        kind = "event"
    if not kind or (body.schedule_kind and kind != body.schedule_kind):
        raise ValueError("Missing or conflicting schedule")
    if kind != "event" and (body.timeout_at or body.timeout_seconds):
        raise ValueError("Only event alarms have timeouts")
    if kind == "once" and body.count and body.count != 1:
        raise ValueError("One-time alarms cannot repeat")
    if old and not kinds and kind == old["schedule_kind"]:
        changes = {}
        if body.count:
            changes["remaining"] = body.count
        if body.tz_name and CLOCK.fullmatch(old.get("local_spec") or ""):
            changes["next_run_at"] = _next_clock(old["local_spec"], name, now).isoformat()
        if not (body.timeout_at or body.timeout_seconds):
            return changes

    spec = None
    due = None
    remaining = body.count
    if kind == "event":
        if body.timeout_seconds and body.timeout_at:
            raise ValueError("Choose a single event timeout")
        if not (body.event or body.name or old.get("name")):
            raise ValueError("An event name is required")
        if body.event and body.name and body.name != body.event:
            raise ValueError("Conflicting event names")
        if body.timeout_seconds:
            spec = "timeout_seconds"
            due = now + timedelta(seconds=body.timeout_seconds)
        elif body.timeout_at:
            due = _utc(body.timeout_at, zone)
        if due:
            remaining = remaining or 1
    elif kind == "daily" and body.daily_time:
        spec = body.daily_time
        due = _next_clock(spec, name, now)
    elif kind == "interval" and body.every_seconds:
        due = now + timedelta(seconds=body.every_seconds)
    elif kind == "once" and (body.after_seconds or body.at):
        remaining = 1
        if body.after_seconds:
            spec = "after_seconds"
            due = now + timedelta(seconds=body.after_seconds)
        elif CLOCK.fullmatch(body.at):
            spec = body.at
            due = _next_clock(spec, name, now)
        else:
            due = _utc(body.at, zone)
    else:
        raise ValueError("Incomplete schedule")
    stamp = due.isoformat() if due else None
    return dict(schedule_kind=kind, period=body.every_seconds, local_spec=spec, tz_name=name,
                remaining=remaining, next_run_at=stamp, timeout_at=stamp if kind == "event" else None,
                state=body.state or "active")


def get(conn, alarm_id):
    row = conn.execute("SELECT * FROM alarms WHERE id=?", (alarm_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Alarm not found")
    return dict(row)


def _check_member(conn, room_id, conv_id):
    if conv_id and not conn.execute(
        "SELECT 1 FROM room_members WHERE room_id=? AND conv_id=?", (room_id, conv_id)
    ).fetchone():
        raise HTTPException(403, "Not a room member")


def _target(conn, room_id, body, old):
    kind = body.target_kind
    if body.target_id or body.target_handle:
        kind = kind or "agent"
        if kind != "agent":
            raise HTTPException(400, "Only agent targets accept a member identity")
    kind = kind or old.get("target_kind", "room")
    if kind != "agent":
        return dict(target_kind=kind, target_id=None, target_handle=None)
    target_id = body.target_id or (None if body.target_handle else old.get("target_id"))
    for member in message_service._members(conn, room_id):
        if target_id and member["conv_id"] != target_id:
            continue
        if body.target_handle and body.target_handle.casefold() != member["handle"].casefold():
            continue
        if target_id or body.target_handle:
            return dict(target_kind=kind, target_id=member["conv_id"], target_handle=member["handle"])
    raise HTTPException(400, "Unknown agent target for this room")


def save(body, *, room_id=None, alarm_id=None):
    with db.db_session(write=True) as conn:
        old = get(conn, alarm_id) if alarm_id else {}
        room_id = room_id or old["room_id"]
        now = _now()
        fields = body.model_dump(exclude_unset=True, include={"name", "content", "tz_name", "state"})
        if body.event:
            fields["name"] = body.event
        try:
            fields.update(_schedule(body, old, now))
        except (ValueError, OverflowError, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc
        if not old or body.target_kind or body.target_id or body.target_handle:
            fields.update(_target(conn, room_id, body, old))
        fields["updated_at"] = now.isoformat()
        if old:
            if fields.get("state") == "active" and "next_run_at" not in fields and old["remaining"] == 0:
                raise HTTPException(400, "A new schedule is required")
            columns = ",".join(f"{key}=?" for key in fields)
            conn.execute(f"UPDATE alarms SET {columns} WHERE id=?", (*fields.values(), alarm_id))
        else:
            actor = body.conv_id or body.creator_id
            role = body.creator_role or ("agent" if actor and actor != config.HUMAN_HANDLE else "human")
            if body.conv_id and body.creator_id and body.conv_id != body.creator_id:
                raise HTTPException(400, "Conflicting creator identities")
            if role == "agent":
                if not actor:
                    raise HTTPException(400, "Missing creator id")
                _check_member(conn, room_id, actor)
            elif body.conv_id or actor not in (None, config.HUMAN_HANDLE):
                raise HTTPException(400, "Invalid human identity")
            fields.update(creator_role=role, creator_id=actor or config.HUMAN_HANDLE,
                          created_at=fields["updated_at"], room_id=room_id)
            alarm_id = conn.execute(
                f"INSERT INTO alarms({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
                tuple(fields.values()),
            ).lastrowid
        return get(conn, alarm_id)


def _advance(conn, alarm, now, *, missed, signal, lateness):
    kind = alarm["schedule_kind"]
    remaining = alarm["remaining"]
    due = None
    elapsed = 1
    if kind == "interval":
        period = alarm["period"]
        # Anchor the next occurrence to the original cadence. Using monotonic
        # lateness here also keeps subsequent periods correct after a clock reset.
        elapsed = int(lateness // period) + 1
        due = now + timedelta(seconds=elapsed * period - lateness)
    elif kind == "daily":
        due = _next_clock(alarm["local_spec"], alarm["tz_name"], now)
        if missed:
            zone = _zone(alarm["tz_name"]) if alarm["tz_name"] != "local" else None
            start = _utc(alarm["next_run_at"]).astimezone(zone)
            elapsed = (due.astimezone(zone).date() - start.date()).days
    elif signal and alarm["timeout_at"]:
        due = _utc(alarm["timeout_at"])
    if remaining is not None:
        remaining = max(0, remaining - elapsed)
    finished = remaining == 0 or kind == "once" or (kind == "event" and not signal)
    state = ("missed" if missed else "completed") if finished else "active"
    conn.execute(
        "UPDATE alarms SET state=?,next_run_at=?,remaining=?,updated_at=? WHERE id=?",
        (state, due.isoformat() if due and not finished else None, remaining,
         now.isoformat(), alarm["id"]),
    )


def _run(conn, alarm, now, *, signal=False, missed=False, lateness=0):
    """Commit the run, chat entry, inboxes and next occurrence as one unit."""
    room_id = alarm["room_id"]
    room = conn.execute("SELECT * FROM rooms WHERE id=?", (room_id,)).fetchone()
    targets = []
    kind = alarm["target_kind"]
    if kind in ("agent", "all"):
        targets = [m for m in message_service._members(conn, room_id)
                   if kind == "all" or m["conv_id"] == alarm["target_id"]]
    missed = missed or bool(room["archived_at"]) or (kind == "agent" and not targets)
    stamp = now.isoformat()
    scheduled = stamp if signal else alarm["next_run_at"]
    cursor = conn.execute(
        "INSERT INTO alarm_runs(alarm_id,scheduled_at,state,fired_at) VALUES(?,?,?,?) "
        "ON CONFLICT(alarm_id,scheduled_at) DO NOTHING",
        (alarm["id"], scheduled, "missed" if missed else "fired", None if missed else stamp),
    )
    if signal and not cursor.rowcount:
        return None
    _advance(conn, alarm, now, missed=missed, signal=signal, lateness=lateness)
    if missed or not cursor.rowcount:
        return None

    run_id = cursor.lastrowid
    human = kind in ("human", "all")
    handles = [m["handle"] for m in targets]
    if human:
        handles.append(config.HUMAN_HANDLE)
    message = message_service._insert(
        conn, room_id, "agent", "system", "System", content=alarm["content"], media=[],
        reply_to_seq=None, refs=[], handles=handles, targets=targets, alert=False,
    )
    seq = message["seq"]
    conn.execute("UPDATE alarm_runs SET message_seq=? WHERE id=?", (seq, run_id))
    conn.executemany(
        "INSERT INTO alarm_signals(run_id,target_id,target_handle,created_at) VALUES(?,?,?,?)",
        ((run_id, m["conv_id"], m["handle"], stamp) for m in targets),
    )
    if human:
        conn.execute(
            "INSERT INTO human_alerts(room_id,message_seq,run_id,kind,content,created_at) "
            "VALUES(?,?,?,'alarm',?,?)", (room_id, seq, run_id, alarm["content"], stamp),
        )
    threads = dict(conn.execute(
        "SELECT a.conv_id,COALESCE(NULLIF(a.platform_session_ref,''),a.conv_id) "
        "FROM agents a JOIN alarm_signals s ON a.conv_id=s.target_id WHERE s.run_id=? "
        "AND lower(COALESCE(a.platform,a.provider,'codex'))='codex'", (run_id,)
    ))
    return dict(message=message, room=room, targets=targets, threads=threads, human=human,
                alarm_id=alarm["id"], run_id=run_id)


def trigger(room_id, body):
    deliveries = []
    with db.db_session(write=True) as conn:
        _check_member(conn, room_id, body.conv_id)
        rows = conn.execute(
            "SELECT * FROM alarms WHERE room_id=? AND schedule_kind='event' "
            "AND state='active' AND name=? ORDER BY id", (room_id, body.name),
        ).fetchall()
        for alarm in rows:
            now = _now()
            if alarm["timeout_at"] and _utc(alarm["timeout_at"]) <= now:
                continue
            if body.event_id and not conn.execute(
                "INSERT INTO alarm_event_dedup(alarm_id,event_key) VALUES(?,?) "
                "ON CONFLICT DO NOTHING", (alarm["id"], body.event_id),
            ).rowcount:
                continue
            delivery = _run(conn, alarm, now, signal=True)
            if delivery:
                deliveries.append(delivery)
    return deliveries


def _recover():
    with db.db_session(write=True) as conn:
        conn.execute(
            "UPDATE alarm_runs SET state='missed',error='Interrupted by restart' "
            "WHERE state='sending'"
        )


async def _queue(conv_id, thread, alarm_id, slug, seq):
    # Refer to the durable message to keep its contents out of process arguments.
    if await codex_queue.queue_alarm(thread, alarm_id, f"Check message #{seq} in room {slug}."):
        await asyncio.to_thread(codex_queue._mark_delivered, conv_id, seq)


class AlarmScheduler:
    """One timer loop. SQLite remains authoritative across patches and restarts."""

    def __init__(self):
        self._worker = None
        self._closing = False
        self._changed = asyncio.Event()
        self._pending = set()
        self._deadlines = {}
        self._last_tick = None

    async def start(self):
        if self._worker is None:
            self._closing = False
            self._last_tick = None
            self._deadlines.clear()
            await asyncio.to_thread(_recover)
            await asyncio.to_thread(self._tick, True)
            self._worker = asyncio.create_task(self._loop())

    def changed(self, alarm):
        self._changed.set()
        broker.publish_sse({"type": "alarm_updated", "alarm": alarm}, alarm["room_id"])

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self._pending.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task):
        self._pending.discard(task)
        if not task.cancelled() and task.exception():
            log.error("Alarm notification failed", exc_info=task.exception())

    def notify(self, delivery):
        room = delivery["room"]
        room_id = room["id"]
        message = delivery["message"]
        seq = message["seq"]
        broker.publish_sse({"type": "message", "message": message}, room_id)
        for target in delivery["targets"]:
            conv_id = target["conv_id"]
            broker.notify_agent(conv_id)
            thread = delivery["threads"].get(conv_id)
            if thread:
                self._spawn(_queue(conv_id, thread, delivery["alarm_id"], room["slug"], seq))
        if delivery["human"]:
            broker.publish_sse({"type": "human_alert", "seq": seq}, room_id)
            if config.load_settings()["toast_enabled"]:
                self._spawn(asyncio.to_thread(win_native.send_toast_notification, room["name"],
                                              "System", message["content"][:200]))

    def _tick(self, restart=False):
        now, mono = _now(), time.monotonic()
        gap = (now - self._last_tick).total_seconds() if self._last_tick else 0
        self._last_tick = now
        with db.db_session() as conn:
            rows = conn.execute(
                "SELECT * FROM alarms WHERE state='active' AND next_run_at IS NOT NULL"
            ).fetchall()
        deadlines = {}
        due = []
        wait = 1.0
        for row in rows:
            key = (row["id"], row["next_run_at"])
            wall = (_utc(row["next_run_at"]) - now).total_seconds()
            delay = wall
            if row["schedule_kind"] == "interval" or row["local_spec"] in (
                "after_seconds", "timeout_seconds"
            ):
                deadline = self._deadlines.get(key, mono + wall)
                delay = deadline - mono
                deadlines[key] = deadline
            # Some monotonic clocks stop during suspend. Only use the wall
            # clock to skip overdue wakes, never to fire a relative timer early.
            if gap > GRACE_SECONDS and wall < -GRACE_SECONDS:
                delay = min(wall, delay)
            if delay <= 0:
                missed = restart or delay < -GRACE_SECONDS
                due.append((row, missed, -delay))
            else:
                wait = min(wait, delay)
        self._deadlines = deadlines
        deliveries = []
        for row, missed, lateness in due:
            if self._closing:
                break
            with db.db_session(write=True) as conn:
                current = conn.execute(
                    "SELECT * FROM alarms WHERE id=? AND state='active' AND next_run_at=?",
                    (row["id"], row["next_run_at"]),
                ).fetchone()
                if current:
                    delivery = _run(conn, current, now, missed=missed, lateness=lateness)
                    if delivery:
                        deliveries.append(delivery)
        return deliveries, 0 if due else wait

    async def _loop(self):
        while not self._closing:
            self._changed.clear()
            try:
                deliveries, delay = await asyncio.to_thread(self._tick)
                for delivery in deliveries:
                    self.notify(delivery)
            except Exception:
                log.exception("Alarm tick failed")
                delay = 1
            if delay and not self._closing:
                try:
                    await asyncio.wait_for(self._changed.wait(), delay)
                except (asyncio.TimeoutError, TimeoutError):
                    pass

    async def close(self):
        self._closing = True
        self._changed.set()
        if self._worker:
            # Let a short in-flight SQLite transaction finish before teardown.
            if not (await asyncio.wait({self._worker}, timeout=0.5))[0]:
                self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        tasks = list(self._pending)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
