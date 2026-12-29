"""P1 collaboration regression tests: blind workflows, completion guards, handoff dedup, atomic task claim."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from server import config
from server.app import create_app
from server.events import broker
from server.services import quota_service, win_native

ROOM = f"/api/rooms/{config.DEFAULT_ROOM_SLUG}"
TASKS = ROOM + "/tasks"
WORKFLOWS = ROOM + "/workflows"


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def client(core, monkeypatch):
    monkeypatch.setattr(quota_service, "get_codex_quota", Mock(return_value={}))
    monkeypatch.setattr(quota_service, "get_agy_quota", Mock(return_value={}))
    monkeypatch.setattr(win_native, "send_toast_notification", Mock(return_value=True))
    with TestClient(
        create_app(),
        base_url="http://localhost:42917",
        headers={"Origin": "http://localhost:42917"},
    ) as session:
        ok(session.post(ROOM + "/join", json={"conv_id": "a", "handle": "Alice", "platform": "claude"}))
        ok(session.post(ROOM + "/join", json={"conv_id": "b", "handle": "Bob", "platform": "codex"}))
        yield session


def test_p1_blind_independent_isolation_across_list_get_sse_and_export(client, monkeypatch):
    events = Mock()
    monkeypatch.setattr(broker, "publish_sse", events)

    wf = ok(client.post(WORKFLOWS, json={
        "title": "Blind Audit", "goal": "Compare designs", "participants": ["a", "b"], "target_passes": 1,
    }))
    assert wf["blind_independent"] is True and wf["submissions_hidden"] is True

    secret = "ALICE_PRIVATE_ANALYSIS_SECRET_991"
    secret_file = "alice_hidden.md"
    after_a = ok(client.post(f"{WORKFLOWS}/{wf['id']}/submit", json={
        "conv_id": "a", "version": wf["version"], "phase": "independent_analysis",
        "content": secret, "artifact_path": secret_file,
    }))
    assert after_a["phase"] == "independent_analysis"
    assert after_a["submissions_hidden"] is True
    assert after_a["submissions"][0]["hidden"] is True
    assert after_a["submissions"][0]["content"] == ""
    assert after_a["submissions"][0]["artifact_path"] is None

    # List, detail, SSE broadcast, and JSON export must ALL hide Alice's text/artifact before Bob submits.
    listed = ok(client.get(WORKFLOWS))[0]
    detail = ok(client.get(f"{WORKFLOWS}/{wf['id']}"))
    exported = ok(client.get(ROOM + "/export?format=json"))
    sse_payloads = [c.args[0] for c in events.call_args_list if c.args[0].get("type") == "workflow_updated"]
    for snapshot in (listed, detail, exported["workflows"][0], sse_payloads[-1]["workflow"]):
        assert secret not in str(snapshot)
        assert secret_file not in str(snapshot)

    # Once Bob submits, both drafts are revealed together!
    after_b = ok(client.post(f"{WORKFLOWS}/{wf['id']}/submit", json={
        "conv_id": "b", "version": after_a["version"], "phase": "independent_analysis",
        "content": "Bob independent take",
    }))
    assert after_b["phase"] == "serial_consensus"
    assert after_b["submissions_hidden"] is False
    texts = {s["conv_id"]: s["content"] for s in after_b["submissions"]}
    assert texts == {"a": secret, "b": "Bob independent take"}
    artifacts = {s["conv_id"]: s["artifact_path"] for s in after_b["submissions"]}
    assert artifacts["a"] == secret_file


def test_p1_blank_completion_rejected_vote_only_allowed_and_handoff_default_once(client):
    wf = ok(client.post(WORKFLOWS, json={
        "title": "Strict Deliverable", "goal": "Must produce output", "participants": ["a", "b"], "target_passes": 1,
    }))
    wf = ok(client.post(f"{WORKFLOWS}/{wf['id']}/submit", json={
        "conv_id": "a", "version": wf["version"], "content": "A draft",
    }))
    # Moving from independent to consensus triggers ONE default handoff notification to Alice!
    wf = ok(client.post(f"{WORKFLOWS}/{wf['id']}/submit", json={
        "conv_id": "b", "version": wf["version"], "content": "B draft",
    }))
    assert wf["phase"] == "serial_consensus" and wf["current_turn"] == "a"
    handoff_msgs = [m for m in ok(client.get(ROOM + "/messages")) if m["sender_handle"] == "System"]
    assert len(handoff_msgs) == 1 and handoff_msgs[0]["content"].startswith("@Alice")

    # Blank clean_pass cannot finalize when consensus, accessible file, and cited message are all empty!
    blank = client.post(f"{WORKFLOWS}/{wf['id']}/submit", json={
        "conv_id": "a", "version": wf["version"], "verdict": "clean_pass",
    })
    assert blank.status_code == 400
    assert ok(client.get(f"{WORKFLOWS}/{wf['id']}"))["phase"] == "serial_consensus"

    # Nonexistent consensus_file also cannot finalize.
    ok(client.patch(f"{WORKFLOWS}/{wf['id']}", json={
        "version": wf["version"], "consensus_file": "missing_report.md",
    }))
    wf = ok(client.get(f"{WORKFLOWS}/{wf['id']}"))
    assert client.post(f"{WORKFLOWS}/{wf['id']}/submit", json={
        "conv_id": "a", "version": wf["version"], "verdict": "clean_pass",
    }).status_code == 400

    # Creating the consensus file in the room workspace satisfies completion!
    ws = config.ensure_room_workspace(config.DEFAULT_ROOM_SLUG)
    (ws / "final_report.md").write_text("# Agreed\n", encoding="utf-8")
    done = ok(client.post(f"{WORKFLOWS}/{wf['id']}/submit", json={
        "conv_id": "a", "version": wf["version"], "verdict": "clean_pass", "artifact_path": "final_report.md",
    }))
    assert done["phase"] == "completed" and done["consensus_file"] == "final_report.md"
    # Completion notified initiator (@Human) with workflow link and artifact!
    alerts = ok(client.get("/api/alerts"))
    assert alerts and f"#workflow-{wf['id']}" in alerts[0]["content"] and "final_report.md" in alerts[0]["content"]

    # Explicit allow_vote_only=True allows completing without text/file/message.
    vote = ok(client.post(WORKFLOWS, json={
        "title": "Vote Flow", "goal": "Approve release", "participants": ["a"],
        "target_passes": 1, "allow_vote_only": True,
    }))
    vote = ok(client.post(f"{WORKFLOWS}/{vote['id']}/submit", json={
        "conv_id": "a", "version": vote["version"], "content": "ok", "notify": False,
    }))
    vote_done = ok(client.post(f"{WORKFLOWS}/{vote['id']}/submit", json={
        "conv_id": "a", "version": vote["version"], "verdict": "clean_pass", "notify": False,
    }))
    assert vote_done["phase"] == "completed"


def test_p1_patch_substantive_edit_resets_clean_passes(client):
    wf = ok(client.post(WORKFLOWS, json={
        "title": "Two Pass", "goal": "Review twice", "participants": ["a", "b"], "target_passes": 2,
    }))
    wf = ok(client.post(f"{WORKFLOWS}/{wf['id']}/submit", json={"conv_id": "a", "version": wf["version"], "content": "a"}))
    wf = ok(client.post(f"{WORKFLOWS}/{wf['id']}/submit", json={"conv_id": "b", "version": wf["version"], "content": "b"}))
    wf = ok(client.post(f"{WORKFLOWS}/{wf['id']}/submit", json={
        "conv_id": "a", "version": wf["version"], "verdict": "clean_pass", "content": "Draft v1",
    }))
    assert wf["clean_passes"] == 1
    # Modifying consensus via PATCH resets clean_passes back to 0!
    patched = ok(client.patch(f"{WORKFLOWS}/{wf['id']}", json={
        "version": wf["version"], "consensus": "Draft v2 completely rewritten",
    }))
    assert patched["clean_passes"] == 0

    # Replacing an existing consensus_file via _submit also resets clean_passes!
    ws = config.ensure_room_workspace(config.DEFAULT_ROOM_SLUG)
    (ws / "v1.md").write_text("v1", encoding="utf-8")
    (ws / "v2.md").write_text("v2", encoding="utf-8")
    s1 = ok(client.post(f"{WORKFLOWS}/{wf['id']}/submit", json={
        "conv_id": "b", "version": patched["version"], "verdict": "clean_pass", "artifact_path": "v1.md",
    }))
    assert s1["clean_passes"] == 1 and s1["consensus_file"] == "v1.md"
    s2 = ok(client.post(f"{WORKFLOWS}/{wf['id']}/submit", json={
        "conv_id": "a", "version": s1["version"], "verdict": "clean_pass", "artifact_path": "v2.md",
    }))
    assert s2["clean_passes"] == 0 and s2["consensus_file"] == "v2.md" and s2["phase"] == "serial_consensus"


def test_p1_task_atomic_claim_and_optimistic_version_lock(client):
    task = ok(client.post(TASKS, json={"title": "Audit security", "priority": "high"}))
    assert task["version"] == 1 and task["assignee"] is None

    # Alice and Bob race to claim the exact same unassigned card -> strictly one 200 and one 409!
    barrier = Barrier(2)

    def race_claim(conv_id: str):
        barrier.wait(timeout=5)
        return client.post(f"{TASKS}/{task['id']}/claim", json={"conv_id": conv_id, "version": task["version"]})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(race_claim, ["a", "b"]))
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = next(r.json() for r in results if r.status_code == 200)
    loser = next(r.json() for r in results if r.status_code == 409)
    assert winner["assignee_id"] in ("a", "b")
    assert winner["assignee"] in ("Alice", "Bob")
    assert winner["status"] == "in_progress"
    assert winner["version"] == 2
    assert loser["detail"]["task"]["assignee_id"] == winner["assignee_id"]
    assert loser["detail"]["task"]["version"] == 2

    # Winner completes the card (v2 -> v3).
    completed = ok(client.patch(f"{TASKS}/{task['id']}", json={"version": 2, "status": "done"}))
    assert completed["status"] == "done" and completed["version"] == 3

    # Stale client editing description from v2 cannot overwrite status='done' (409 + latest task returned!).
    stale = client.patch(f"{TASKS}/{task['id']}", json={
        "version": 2, "description": "Old window note", "status": "in_progress",
    })
    assert stale.status_code == 409
    assert stale.json()["detail"]["task"]["status"] == "done"
    assert stale.json()["detail"]["task"]["version"] == 3
    assert ok(client.get(TASKS))[0]["status"] == "done"

    # PATCH changing only assignee syncs assignee_id (or clears it for free-text owners).
    reassigned = ok(client.patch(f"{TASKS}/{task['id']}", json={"version": 3, "assignee": "Bob"}))
    assert reassigned["assignee"] == "Bob" and reassigned["assignee_id"] == "b"
    legacy_owner = ok(client.patch(f"{TASKS}/{task['id']}", json={"version": 4, "assignee": "ExternalQA"}))
    assert legacy_owner["assignee"] == "ExternalQA" and legacy_owner["assignee_id"] is None
