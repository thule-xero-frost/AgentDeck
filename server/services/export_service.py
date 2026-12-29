"""Read a consistent room snapshot and render it without writing export files."""

from __future__ import annotations

import ntpath
from urllib.parse import quote

from .. import config, db
from . import workflow_service


def export_json(room_id: int) -> dict:
    with db.db_session() as conn:
        args = (room_id,)
        room = conn.execute("SELECT * FROM rooms WHERE id=?", args).fetchone()
        if room is None:
            raise LookupError("Room not found")
        members = conn.execute(
            "SELECT m.conv_id,COALESCE(NULLIF(m.handle,''),a.handle) AS handle,"
            "a.display_name,a.provider,a.model,m.joined_at "
            "FROM room_members m JOIN agents a USING(conv_id) WHERE m.room_id=? "
            "ORDER BY handle COLLATE NOCASE", args,
        )
        board = conn.execute(
            "SELECT * FROM board_items WHERE room_id=? ORDER BY pinned DESC,sort_order,id", args,
        )
        tasks = conn.execute(
            "SELECT * FROM room_tasks WHERE room_id=? ORDER BY sort_order,id", args,
        )
        wf_rows = conn.execute(
            "SELECT * FROM room_workflows WHERE room_id=? "
            "ORDER BY CASE WHEN status IN ('active', 'paused') AND phase != 'completed' "
            "THEN 0 ELSE 1 END, id DESC",
            args,
        ).fetchall()
        workflows = [workflow_service._serialize(conn, wf_row) for wf_row in wf_rows]
        msg_rows = conn.execute(
            "SELECT * FROM messages WHERE room_id=? AND deleted_at IS NULL ORDER BY seq", args,
        ).fetchall()
        acks_map = db.fetch_message_acks(conn, [row["seq"] for row in msg_rows])
        return {
            "room": dict(room),
            "members": [dict(row) for row in members],
            "board": [db.serialize_board(row) for row in board],
            "tasks": [db.serialize_task(row) for row in tasks],
            "workflow": db.serialize_workflow(wf_rows[0]) if wf_rows else None,
            "workflows": workflows,
            "messages": [db.serialize_message(row, acks_map.get(row["seq"], [])) for row in msg_rows],
        }


def _link(ref: dict) -> str:
    path = ref["path"]
    if config.is_sensitive_path(path):
        return ""
    target = quote(path.replace("\\", "/"), safe="/:")
    if ntpath.splitdrive(path)[0]:
        target = "file:///" + target
    elif path.startswith("/"):
        target = "file://" + target
    anchor = ""
    if ref.get("start_line"):
        anchor = f"#L{ref['start_line']}"
        if ref.get("end_line") and ref["end_line"] != ref["start_line"]:
            anchor += f"-L{ref['end_line']}"
    name = ntpath.basename(path).replace("[", r"\[").replace("]", r"\]")
    return f"[{name}{anchor}]({target}{anchor})"


def export_markdown(room_id: int) -> str:
    snapshot = export_json(room_id)
    room = snapshot["room"]
    lines = [f"# {room['name']} ({room['slug']})", ""]
    if room["description"]:
        lines.extend([room["description"], ""])
    members = ", ".join("@" + member["handle"] for member in snapshot["members"])
    lines.extend(["**Members** " + (members or "—"), "", "## Board", ""])
    for fact in snapshot["board"]:
        label = f"**{fact['label']}** " if fact["label"] else ""
        pin = "**Pinned** " if fact["pinned"] else ""
        lines.append(f"- {pin}{label}{fact['value'] or fact['content']}")
    lines.extend(["", "## Tasks", ""])
    for task in snapshot["tasks"]:
        owner = f" · {task['assignee']}" if task["assignee"] else ""
        lines.append(f"- [{task['status']}] {task['title']}{owner}")
        if task["description"]:
            lines.append("  " + task["description"])
    workflows = snapshot.get("workflows") or ([snapshot["workflow"]] if snapshot.get("workflow") else [])
    if workflows:
        lines.extend(["", "## Workflows" if len(workflows) > 1 else "## Workflow"])
        for wf in workflows:
            lines.extend([
                "", f"### #{wf['id']} · {wf['title'] or wf['goal']} · {wf['status']} · {wf['phase']}",
                "", wf["goal"],
            ])
            if wf["participants"]:
                lines.append("Participants · " + ", ".join(map(str, wf["participants"])))
            if wf.get("consensus_file"):
                lines.append("Consensus file · " + wf["consensus_file"])
            if wf["consensus"]:
                lines.extend(["", wf["consensus"]])

    lines.extend(["", "## Messages"])
    for msg in snapshot["messages"]:
        sender = "VERIFIED_HUMAN" if msg["sender_role"] == "human" else "@" + msg["sender_handle"]
        pin = " · **Pinned**" if msg["pinned"] else ""
        lines.extend(["", f"### #{msg['seq']} · {sender} · {msg['created_at']}{pin}", ""])
        if msg["reply_to_seq"]:
            lines.extend([f"Reply to #{msg['reply_to_seq']}", ""])
        if msg["kind"] != "media" or msg["content"] != "[media]":
            lines.extend("> " + line for line in msg["content"].splitlines())
        for ref in msg["media_items"] + msg["file_refs"]:
            link = _link(ref)
            if link:
                lines.extend(["", "- " + link])
    return "\n".join(lines).rstrip() + "\n"
