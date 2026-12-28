from __future__ import annotations

import asyncio
import json
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from server import config, db, schemas
from server.services import export_service as export, message_service as service


@pytest.fixture
def rooms(core, monkeypatch):
    monkeypatch.setattr(service, "broker", Mock())
    monkeypatch.setattr(service, "wakeups", Mock())
    monkeypatch.setattr(service.win_native, "send_toast_notification", Mock())
    with db.db_session(write=True) as conn:
        conn.execute("INSERT INTO rooms(slug,name) VALUES('second','第二间')")
        conn.executemany("INSERT INTO agents(conv_id,handle,platform) VALUES(?,?,?)", [
            ("c1", "Ada", "codex"), ("c2", "Bob", "other"), ("c3", "Outside", "codex"),
        ])
        conn.executemany("INSERT INTO room_members(room_id,conv_id,handle) VALUES(?,?,?)", [
            (1, "c1", "Alice"), (1, "c2", None), (2, "c3", None),
        ])


def agent(content, **kwargs):
    return service.create_message(1, sender_role="agent", sender_id="c1", sender_handle="Alice",
                                  content=content, **kwargs)


def test_split_reply_file_refs_and_history(rooms):
    first = agent("start")
    media, text = service.send_human_messages(
        1, "检查 D:/project/main.py#L2-L9 D:/project/.env.local @Bob",
        media_paths=["media/test.JPG", "media/演示.mp4"], reply_to_seq=first["seq"],
        file_refs=[{"path": "D:/project/main.py", "start_line": 2, "end_line": 9}],
    )
    assert media["seq"] < text["seq"] and media["kind"] == "media"
    assert [m["kind"] for m in media["media_items"]] == ["image", "video"]
    assert not media["mentions"] and not media["file_refs"]
    assert text["kind"] == "text" and text["media_items"] == []
    assert text["file_refs"] == [{"path": "D:/project/main.py", "start_line": 2, "end_line": 9}]
    for item in [media, text]:
        assert item["reply_to_seq"] == first["seq"]
        assert item["sender_role"] == "human"
        assert schemas.Message.model_validate(item).model_dump() == item
    assert service.list_messages(1, limit=2) == [media, text]
    assert service.list_messages(1, since=0, limit=1) == [first]
    assert service.list_messages(1, since=first["seq"], before=text["seq"]) == [media]
    assert service.send_human_messages(1, media_paths=["media/a.png"])[0]["kind"] == "media"
    assert agent("", media_paths=["media/b.png"], kind="media")["kind"] == "media"


def test_reject_invalid_and_cross_room_replies(rooms):
    first = agent("x" * 4000)
    assert len(first["content"]) == 4000
    for content in (" ", "x" * 4001, "x\x00y"):
        with pytest.raises(ValueError):
            agent(content)
    with pytest.raises(ValueError):
        service.send_human_messages(1, " " + "x" * 4000, media_paths=["a.png"])
    with pytest.raises(ValueError):
        service.send_human_messages(1, media_paths=["../outside.png"])
    for room, seq in [(1, 999), (2, first["seq"])]:
        with pytest.raises(ValueError, match="reply_to_seq"):
            service.send_human_messages(room, "bad", reply_to_seq=seq, media_paths=["a.png"])
    with db.db_session(write=True) as conn:
        conn.execute("UPDATE messages SET deleted_at=?", (db.now_iso(),))
    with pytest.raises(ValueError, match="reply_to_seq"):
        agent("bad", reply_to_seq=first["seq"])
    assert not service.list_messages(1) and not service.list_messages(2)
    assert not service.active_days()


def test_split_failure_rolls_back_everything(rooms, monkeypatch):
    original = db.sync_message_fts

    def fail_second(conn, seq):
        original(conn, seq)
        if seq == 2:
            raise RuntimeError("index unavailable")

    monkeypatch.setattr(db, "sync_message_fts", fail_second)
    with pytest.raises(RuntimeError, match="index unavailable"):
        service.send_human_messages(1, "@all review", media_paths=["file.png"])
    with db.db_session() as conn:
        for table in ("messages", "messages_fts", "message_acks", "human_alerts"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    service.broker.publish_sse.assert_not_called()
    service.broker.notify_agent.assert_not_called()
    service.wakeups.schedule.assert_not_called()


def test_mentions_ack_sse_and_codex(rooms):
    async def scenario():
        result = service.send_human_messages(1, "@alice @ALICE @Outside @Unknown `@Bob`")[0]
        await asyncio.sleep(0)
        return result

    message = asyncio.run(scenario())
    assert message["mentions_meta"] == [{"conv_id": "c1", "handle": "Alice"}]
    service.wakeups.schedule.assert_called_once_with("c1")
    service.broker.notify_agent.assert_called_once_with("c1")
    service.broker.publish_sse.assert_called_once_with({"type": "message", "message": message}, 1)
    second = agent("@all @Bob @Alice")
    with db.db_session() as conn:
        acks = conn.execute(
            "SELECT seq,room_id,conv_id,target_handle,status FROM message_acks ORDER BY seq"
        ).fetchall()
    assert [tuple(row) for row in acks] == [
        (message["seq"], 1, "c1", "Alice", "pending"),
        (second["seq"], 1, "c2", "Bob", "pending"),
    ]


def test_human_alert_preferences(rooms):
    text = f"@{config.HUMAN_HANDLE} 请确认"
    first = agent(text)
    config.save_settings({"toast_enabled": False})
    second = agent(text)
    config.save_settings({"human_mention_alerts_enabled": False, "toast_enabled": True})
    agent(text)
    service.win_native.send_toast_notification.assert_called_once_with(
        config.DEFAULT_ROOM_SLUG, "Alice", text,
    )
    with db.db_session() as conn:
        rows = conn.execute("SELECT message_seq FROM human_alerts ORDER BY id")
        assert [r[0] for r in rows] == [first["seq"], second["seq"]]


def test_agent_identity_and_strict_payloads(rooms):
    for handle in ("all", config.HUMAN_HANDLE.swapcase(), "system", "VERIFIED_HUMAN", "Bob"):
        with pytest.raises(ValueError):
            service.create_message(1, sender_role="agent", sender_handle=handle,
                                   sender_id="c1", content="no")
    for fields in ({"reply_to_seq": True}, {"sender_role": "human"}, {"content": "x" * 4001},
                   {"password": "p", "credential": {}}, {"kind": "media"}):
        with pytest.raises(ValidationError):
            schemas.HumanMessage.model_validate({"content": "hello", **fields})
    with pytest.raises(ValidationError):
        schemas.SettingsUpdate(auth_mode="session_unlock")


def test_search_calendar_pin(rooms, monkeypatch):
    monkeypatch.setattr(db, "now_iso", lambda: "2026-05-01T01:00:00Z")
    first = agent("检查数据库SQLite WAL")
    second = service.send_human_messages(2, "数据库 backup")[0]
    monkeypatch.setattr(db, "now_iso", lambda: "2026-05-02T01:00:00Z")
    third = agent("wal report")
    hits = service.search_messages("数据库")
    assert [row["seq"] for row in hits] == [second["seq"], first["seq"]]
    assert [row["room_slug"] for row in hits] == ["second", config.DEFAULT_ROOM_SLUG]
    assert [r["seq"] for r in service.search_messages("WAL 检查", 1)] == [first["seq"]]
    assert len(service.search_messages("wal")) == 2
    assert service.search_messages("wal\x00report")[0]["seq"] == third["seq"]
    assert not service.search_messages("wal", 2)
    assert not service.search_messages('" * OR NOT :')
    assert service.active_days() == [
        {"date": "2026-05-01", "count": 2, "first_seq": first["seq"], "last_seq": second["seq"]},
        {"date": "2026-05-02", "count": 1, "first_seq": third["seq"], "last_seq": third["seq"]},
    ]
    assert service.active_days(2)[0]["count"] == 1
    with pytest.raises(LookupError):
        service.pin_message(2, first["seq"])
    pinned = service.pin_message(1, first["seq"])
    assert pinned["pinned"] and pinned["pinned_at"] and pinned["pinned_by"]
    assert service.list_messages(1, pinned_only=True) == [pinned]
    assert service.pin_message(1, first["seq"], False) == first
    assert not service.list_messages(1, pinned_only=True)


def test_export_snapshot_and_markdown(rooms):
    with db.db_session(write=True) as conn:
        conn.execute("INSERT INTO board_items(room_id,content,author_role,author_id,pinned) "
                     "VALUES(1,'Release Friday','agent','c1',1)")
        conn.execute("INSERT INTO room_tasks(room_id,title,creator_role,creator_id) "
                     "VALUES(1,'Review API','agent','c1')")
        conn.execute("INSERT INTO room_workflows(room_id,goal,participants) "
                     """VALUES(1,'Ship safely','["c1","c2"]')""")
    first = service.send_human_messages(1, "Review D:/src/main.py#L9")[0]
    reply = agent("正在检查", reply_to_seq=first["seq"], media_paths=["media/one two.png"])
    pinned = service.pin_message(1, reply["seq"])
    service.send_human_messages(2, "other room")
    data = json.loads(json.dumps(export.export_json(1)))
    assert data["messages"] == [first, pinned]
    assert data["board"][0]["pinned"] is True and data["tasks"][0]["title"] == "Review API"
    assert data["workflow"]["participants"] == ["c1", "c2"]
    assert [member["handle"] for member in data["members"]] == ["Alice", "Bob"]
    md = export.export_markdown(1)
    assert md.startswith("# " + config.DEFAULT_ROOM_SLUG)
    assert "other room" not in md
    for expected in ("VERIFIED_HUMAN", "@Alice", "正在检查", f"Reply to #{first['seq']}",
                     "file:///D:/src/main.py#L9", "media/one%20two.png", "**Pinned**",
                     "Release Friday", "Review API", "Ship safely"):
        assert expected in md
