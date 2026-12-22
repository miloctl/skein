"""The work graph: relinking tasks and milestones, and the waiting_on dependency edges that surface in health and forecast."""

import json

import pytest


def test_milestone_relink_unlink_and_bad_id(client):
    from app import db
    from app.services import engagements, work

    e = engagements.create_engagement("Delta")
    m = work.create_milestone("orphaned milestone")  # project=default, no link

    assert (
        client.patch(f"/api/milestones/{m['id']}", json={"engagement_id": 9999}).status_code == 400
    )

    client.patch(f"/api/milestones/{m['id']}", json={"engagement_id": e["id"]})
    row = db.query_one("SELECT engagement_id FROM milestones WHERE id = ?", (m["id"],))
    assert row["engagement_id"] == e["id"]

    client.patch(f"/api/milestones/{m['id']}", json={"engagement_id": -1})
    row = db.query_one("SELECT engagement_id FROM milestones WHERE id = ?", (m["id"],))
    assert row["engagement_id"] is None


def test_task_relink_across_milestones(client):
    from app import db
    from app.services import work

    m1 = work.create_milestone("first home")
    m2 = work.create_milestone("second home")
    t = work.create_task("wandering task", milestone_id=m1["id"])

    assert client.patch(f"/api/tasks/{t['id']}", json={"milestone_id": 9999}).status_code == 400

    client.patch(f"/api/tasks/{t['id']}", json={"milestone_id": m2["id"]})
    row = db.query_one("SELECT milestone_id FROM tasks WHERE id = ?", (t["id"],))
    assert row["milestone_id"] == m2["id"]

    client.patch(f"/api/tasks/{t['id']}", json={"milestone_id": -1})
    row = db.query_one("SELECT milestone_id FROM tasks WHERE id = ?", (t["id"],))
    assert row["milestone_id"] is None


@pytest.mark.parametrize("parent_field", ["milestone_id", "engagement_id"])
def test_task_relink_accepts_same_crew_and_refuses_other_crew(fresh_db, parent_field):
    from app.services import crews, engagements, users, work

    users.ensure_user("ava")
    own = crews.create_crew("Platform", actor="ava")["id"]
    other = crews.create_crew("Delivery", actor="ava")["id"]
    create_parent = (
        work.create_milestone if parent_field == "milestone_id" else engagements.create_engagement
    )
    permitted = create_parent("Same crew", actor="ava", visibility="crew", crew_id=own)["id"]
    refused = create_parent("Other crew", actor="ava", visibility="crew", crew_id=other)["id"]
    task = work.create_task("Scoped task", actor="ava", visibility="crew", crew_id=own)["id"]

    try:
        work.update_task(task, actor="ava", **{parent_field: permitted})
    except ValueError as exc:
        pytest.fail(f"Same-crew parent update was refused: {exc}")
    before = fresh_db.query_row("SELECT * FROM tasks WHERE id = ?", (task,))
    assert before[parent_field] == permitted
    assert before["crew_id"] == own

    with pytest.raises(ValueError, match="cannot be visible to more people"):
        work.update_task(task, actor="ava", **{parent_field: refused})
    assert fresh_db.query_row("SELECT * FROM tasks WHERE id = ?", (task,)) == before


@pytest.mark.parametrize("visibility", ["crew", "private"])
def test_task_reassignment_refuses_a_recipient_who_cannot_read_it(fresh_db, visibility):
    from app.services import crews, users, work

    users.ensure_user("ava")
    users.ensure_user("bo")
    crew_id = crews.create_crew("Platform", actor="ava")["id"] if visibility == "crew" else None
    task = work.create_task(
        "Scoped assignment",
        actor="ava",
        assignee="ava",
        visibility=visibility,
        crew_id=crew_id,
    )["id"]
    before = fresh_db.query_row("SELECT * FROM tasks WHERE id = ?", (task,))

    with pytest.raises(ValueError):
        work.update_task(task, assignee="bo", actor="ava")
    assert fresh_db.query_row("SELECT * FROM tasks WHERE id = ?", (task,)) == before


@pytest.mark.parametrize(
    ("origin", "explicit_kind", "expected_kind"),
    [("human", "", "human"), ("agent_verified", "", "agent"), ("human", "service", "service")],
)
def test_task_update_outbox_preserves_actor_identity(
    fresh_db, origin, explicit_kind, expected_kind
):
    from app.services import users, work

    users.ensure_user("ava")
    task = work.create_task("Event subject", actor="ava", origin="human")["id"]
    work.update_task(
        task,
        title="Updated event subject",
        actor="ava",
        origin=origin,
        event_actor_kind=explicit_kind,
        correlation_id="task-update-identity",
    )

    events = fresh_db.query(
        "SELECT payload FROM extension_outbox WHERE event_type = 'skein.task.updated'"
    )
    assert len(events) == 1
    event = json.loads(events[0]["payload"])
    assert event["actor"] == {"name": "ava", "kind": expected_kind}
    assert event["origin"] == origin
    assert event["resource"] == {"type": "task", "id": str(task)}
    assert event["correlation_id"] == "task-update-identity"
    assert "title" in event["changes"]


def test_waiting_on_validation_and_clear(client, fresh_db):
    from app.services import blockers, work

    t = work.create_task(title="build the thing", actor="m")
    b = blockers.raise_blocker("vendor key", actor="m")
    with pytest.raises(ValueError, match="waiting_on must look like"):
        work.update_task(t["id"], waiting_on="nonsense", actor="m")
    # str.isdigit accepts a superscript, and int() then refuses it
    with pytest.raises(ValueError, match="waiting_on must look like"):
        work.update_task(t["id"], waiting_on="task:\u00b2", actor="m")
    with pytest.raises(ValueError, match="no blocker #999"):
        work.update_task(t["id"], waiting_on="blocker:999", actor="m")
    with pytest.raises(ValueError, match="wait on itself"):
        work.update_task(t["id"], waiting_on=f"task:{t['id']}", actor="m")
    work.update_task(t["id"], waiting_on=f"blocker:{b['id']}", actor="m")
    row = fresh_db.query_row("SELECT * FROM tasks WHERE id = ?", (t["id"],))
    assert row["waiting_on_type"] == "blocker" and row["waiting_on_id"] == b["id"]
    work.update_task(t["id"], waiting_on="-", actor="m")
    row = fresh_db.query_row("SELECT * FROM tasks WHERE id = ?", (t["id"],))
    assert row["waiting_on_type"] is None


def test_waiting_on_surfaces_in_health_and_forecast(client, fresh_db):
    from app.services import blockers, engagements, work

    engagements.create_engagement("Comet", actor="m")
    m = work.create_milestone(title="M1", project="Comet", due_date="2099-01-01", actor="m")
    t = work.create_task(title="stuck task", milestone_id=m["id"], actor="m")
    b = blockers.raise_blocker("upstream", actor="m")
    work.update_task(t["id"], waiting_on=f"blocker:{b['id']}", actor="m")
    health = client.get("/api/portfolio/health").json()
    receipts = health[0]["receipts"]
    assert any("waiting on blocker" in r for r in receipts)
    forecast = client.get("/api/portfolio/forecast").json()
    assert forecast["forecasts"][0]["waiting_on"] == [f"blocker #{b['id']} (task #{t['id']})"]


def test_satisfied_waits_stop_yellowing(client, fresh_db):
    from app.services import blockers, engagements, work

    engagements.create_engagement("Nimbus", actor="m")
    m = work.create_milestone(title="M1", project="Nimbus", actor="m")
    t = work.create_task(title="stuck", milestone_id=m["id"], actor="m")
    b = blockers.raise_blocker("upstream", actor="m")
    work.update_task(t["id"], waiting_on=f"blocker:{b['id']}", actor="m")
    assert client.get("/api/portfolio/health").json()[0]["health"] == "yellow"
    blockers.resolve_blocker(b["id"], actor="m")
    health = client.get("/api/portfolio/health").json()[0]
    assert health["health"] == "green"  # dependency cleared → receipt gone
    assert not any("waiting" in r for r in health["receipts"])


def test_agent_tools_cover_waiting_on_and_charter_fields(fresh_db, monkeypatch):
    from app import config
    from app.services import blockers as blockers_svc
    from app.services import work as work_svc
    from app.tools import collab as tc
    from app.tools import work as tw

    monkeypatch.setattr(config, "AGENT_REVIEW", False)
    t = work_svc.create_task(title="agent task", actor="m")
    b = blockers_svc.raise_blocker("dep", actor="m")
    tw.update_task(t["id"], waiting_on=f"blocker:{b['id']}")
    row = fresh_db.query_row("SELECT waiting_on_type FROM tasks WHERE id = ?", (t["id"],))
    assert row["waiting_on_type"] == "blocker"
    tc.record_decision(
        "Charter via agent",
        "agents can draft charter entries",
        review_by="2099-01-01",
        category="charter",
    )
    assert len(fresh_db.query("SELECT * FROM decisions WHERE category = 'charter'")) == 1


def test_half_set_waiting_on_pair_is_refused_by_the_schema(fresh_db):
    """Both halves or neither: the service always writes the pair together,
    but a half-set pair from any other writer renders 'waiting on task
    #None' receipts and feeds NULL into the settled-target probe."""
    from app import db
    from app.services import work

    t = work.create_task(title="probe")
    for sets in ("waiting_on_type = 'task'", "waiting_on_id = 99"):
        with pytest.raises(db.IntegrityError):
            # S608: `sets` comes from the literal tuple above
            db.execute(f"UPDATE tasks SET {sets} WHERE id = ?", (t["id"],))  # noqa: S608


def test_waiting_on_a_question_clears_when_answered(client, fresh_db):
    from app.services import collab, portfolio, scope, work

    t = work.create_task(title="draft the SOW", actor="m")
    q = collab.ask_question("who signs the SOW?", asked_by="m", actor="m")
    work.update_task(t["id"], waiting_on=f"question:{q['id']}", actor="m")
    row = fresh_db.query_row("SELECT * FROM tasks WHERE id = ?", (t["id"],))
    assert row["waiting_on_type"] == "question" and row["waiting_on_id"] == q["id"]

    waits = [{"waiting_on_type": "question", "waiting_on_id": q["id"]}]
    assert portfolio._satisfied_targets(waits) == set()
    collab.answer_question(q["id"], "the sponsor signs", answered_by="m", actor="m")
    assert portfolio._satisfied_targets(waits) == {("question", q["id"])}

    viewer = scope.Viewer("m", True)
    peeked = work.get_task(t["id"], viewer)
    assert peeked["waiting_on_type"] == "question"
    assert peeked["waiting_on_id"] == q["id"]

    listed = next(row for row in work.list_tasks(viewer=viewer) if row["id"] == t["id"])
    assert listed["waiting_on_type"] == "question"
    assert listed["waiting_on_id"] == q["id"]

    from app import mcp_server
    from app.tools.work import list_tasks as tool_list_tasks

    for rows in (json.loads(tool_list_tasks()), json.loads(mcp_server.list_tasks())):
        projected = next(row for row in rows if row["id"] == t["id"])
        assert projected["waiting_on_type"] == "question"
        assert projected["waiting_on_id"] == q["id"]
