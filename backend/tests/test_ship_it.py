"""The Ship It moment: recap composition, zero-stat omission, and the team notification."""

import pytest


@pytest.mark.parametrize("origin", ["agent", "agent_verified"])
def test_the_recap_note_carries_the_closers_origin(fresh_db, origin):
    """_ship_it and _experiment_lesson are called on adjacent lines from the
    same `if freshly_closed:` block. _ship_it hardcoded origin="human", so an
    engagement closed by the agent path wrote the lesson as agent_verified and
    the recap beside it as human, in one transaction - an auditor filtering
    notes by origin sees a machine-generated note attributed to a person."""
    from app.services import engagements

    # an experiment, so _experiment_lesson runs beside _ship_it and the two
    # notes written in one transaction must agree on who wrote them
    e = engagements.create_engagement(
        "Threaded", actor="ava", kind="experiment", timebox_end="2099-01-01"
    )
    engagements.update_engagement(
        e["id"], status="closed", conclusion="achieved", actor="scout", origin=origin
    )
    notes = fresh_db.query("SELECT topic, origin FROM notes WHERE topic LIKE 'shipped-%'")
    assert notes, "the close wrote no recap note"
    for n in notes:
        assert n["origin"] == origin, f"{n['topic']} recorded origin={n['origin']!r}"


def test_a_private_close_keeps_its_recap_and_lesson_private(fresh_db):
    """The recap and the experiment's lesson quote the engagement's name, and
    so does the notice to the team. Any one of them publishes a private
    engagement."""
    from app.services import engagements, users

    users.ensure_user("ava")
    eng = engagements.create_engagement(
        "Quiet probe",
        kind="experiment",
        timebox_end="2030-01-01",
        actor="ava",
        visibility="private",
    )
    engagements.update_engagement(eng["id"], status="closed", conclusion="achieved", actor="ava")
    rows = fresh_db.query("SELECT visibility FROM notes UNION ALL SELECT visibility FROM lessons")
    assert rows == [{"visibility": "private"}] * 2
    assert fresh_db.query("SELECT message FROM notifications WHERE \"user\" = 'team'") == []


def test_the_recap_counts_work_linked_only_through_a_milestone(fresh_db):
    """A task on a milestone can carry no engagement of its own, so a count
    by engagement_id alone leaves it out."""
    from app.services import engagements, work

    eng = engagements.create_engagement("Atlas", actor="ava")["id"]
    gate = work.create_milestone("Cutover", project="Atlas", actor="ava")["id"]
    task = work.create_task("wire the gate", milestone_id=gate, actor="ava")["id"]
    work.update_task(task, status="done", actor="ava")
    engagements.update_engagement(eng, status="closed", conclusion="achieved", actor="ava")
    recap = fresh_db.query_row("SELECT content FROM notes WHERE topic = 'shipped-Atlas'")
    assert "1 tasks done" in recap["content"]


def test_ship_it_counts_only_linked_blockers(client, fresh_db):

    e = client.post("/api/engagements", json={"name": "Scoped"}).json()
    m = client.post("/api/milestones", json={"title": "m", "project": "Scoped"}).json()
    t = client.post("/api/tasks", json={"title": "t", "milestone_id": m["id"]}).json()
    b = client.post("/api/blockers", json={"title": "ours", "task_id": t["id"]}).json()
    client.post(f"/api/blockers/{b['id']}/resolve", json={})
    other = client.post("/api/blockers", json={"title": "unrelated"}).json()
    client.post(f"/api/blockers/{other['id']}/resolve", json={})

    client.patch(f"/api/engagements/{e['id']}", json={"status": "closed", "conclusion": "achieved"})
    note = fresh_db.query_one("SELECT content FROM notes WHERE topic = 'shipped-Scoped'")
    assert "1 blockers survived" in note["content"]


def test_ship_it_recap_omits_zero_stats(fresh_db):
    from app.services import engagements

    e = engagements.create_engagement("Bare", actor="ava")
    engagements.update_engagement(e["id"], status="closed", conclusion="achieved", actor="ava")

    note = fresh_db.query_one("SELECT content FROM notes WHERE topic = 'shipped-Bare'")
    assert "Shipped: Bare" in note["content"]
    for phrase in ("0 milestones", "0 tasks done", "0 blockers survived"):
        assert phrase not in note["content"]
    assert "·" not in note["content"]  # no orphaned separators when every stat is zero
    msg = fresh_db.query_one(
        "SELECT message FROM notifications WHERE \"user\" = 'team' AND message LIKE '%Bare%shipped%'"
    )
    assert msg["message"] == f"Engagement #{e['id']} 'Bare' shipped. Open Skein for the recap."
    assert "·" not in msg["message"]


def test_ship_it_recap_omits_zero_day_duration(fresh_db):
    from app.services import engagements

    e = engagements.create_engagement("SameDay", actor="ava")
    engagements.update_engagement(e["id"], status="closed", conclusion="achieved", actor="ava")
    note = fresh_db.query_one("SELECT content FROM notes WHERE topic = 'shipped-SameDay'")
    assert "0 days" not in note["content"]


def test_ship_it_recap_single_stat_no_orphan_separators(client, fresh_db):

    e = client.post("/api/engagements", json={"name": "OneStat"}).json()
    client.post("/api/milestones", json={"title": "m1", "project": "OneStat"})
    client.patch(f"/api/engagements/{e['id']}", json={"status": "closed", "conclusion": "achieved"})

    content = fresh_db.query_one("SELECT content FROM notes WHERE topic = 'shipped-OneStat'")[
        "content"
    ]
    assert "1 milestones" in content
    assert "tasks done" not in content and "blockers survived" not in content
    assert content.count("·") == 1 and not content.rstrip().endswith("·")
