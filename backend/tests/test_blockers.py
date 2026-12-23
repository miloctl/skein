"""Blockers: raising, resolving, the escalation sweep, and the funeral."""

from datetime import UTC

import pytest

from app import db


def test_raise_blocker_bad_task_id_is_valueerror(fresh_db):
    from app.services import blockers

    with pytest.raises(ValueError, match="no task #999"):
        blockers.raise_blocker("stuck", task_id=999)


def test_resolve_blocker_unblocks_linked_task(fresh_db):
    from app.services import blockers, work

    t = work.create_task("build it")
    b = blockers.raise_blocker("stuck", task_id=t["id"])
    assert work.list_tasks(status="blocked")[0]["id"] == t["id"]
    blockers.resolve_blocker(b["id"])
    assert work.list_tasks()[0]["status"] == "in_progress"
    events = fresh_db.query("SELECT event_type, payload FROM extension_outbox ORDER BY seq")
    assert [row["event_type"] for row in events] == [
        "skein.task.created",
        "skein.task.updated",
        "skein.blocker.created",
        "skein.task.updated",
        "skein.blocker.updated",
    ]
    assert '"status"' in events[-1]["payload"]

    # services/scope.py::missing - one wording for the absent row and for the
    # row this caller may not read, so neither answers "does #999 exist"
    with pytest.raises(db.NotFound, match="no blocker #999"):
        blockers.resolve_blocker(999)


def test_blocker_funeral_after_three_days(fresh_db):
    from datetime import datetime, timedelta

    from app.services import blockers, notifications

    b = blockers.raise_blocker("ancient blocker", escalate_after_hours=999)
    old = (datetime.now(UTC) - timedelta(days=4)).isoformat(timespec="seconds")
    fresh_db.execute("UPDATE blockers SET created_at = ? WHERE id = ?", (old, b["id"]))
    blockers.resolve_blocker(b["id"])
    msgs = [n["message"] for n in notifications.list_notifications("team")]
    assert any("Here lies" in m for m in msgs)


def test_sweep_returns_post_flip_state(client):
    from app.services import collab

    client.post("/api/decisions", json={"title": "T", "decision": "D", "review_by": "2026-01-01"})
    swept = collab.sweep_stale_decisions()
    assert swept and all(d["status"] == "stale" for d in swept)


def test_blocker_relationship_cannot_publish_a_private_task_id(fresh_db):
    from app.services import blockers, scope, users, work

    users.ensure_user("mira")
    task_id = work.create_task(
        "Private blocked work",
        actor="mira",
        visibility=scope.PRIVATE,
    )["id"]

    with pytest.raises(ValueError, match="blocker cannot be visible to more people"):
        blockers.raise_blocker("Published blocker", task_id=task_id, actor="mira")

    blocker_id = blockers.raise_blocker("Legacy blocker", actor="mira")["id"]
    fresh_db.execute(
        "UPDATE blockers SET task_id = ? WHERE id = ?",
        (task_id, blocker_id),
    )
    assert blockers.list_blockers()[0]["task_id"] is None
    assert blockers.list_blockers(viewer=scope.Viewer("mira", True))[0]["task_id"] == task_id


def test_the_escalation_sweep_announces_the_state_it_changed(fresh_db):
    """The sweep owns the open-to-escalated transition. A subscriber tracking
    blocker state has no other way to learn it happened."""
    from app.services import blockers

    b = blockers.raise_blocker("stuck", escalate_after_hours=1)
    # raise_blocker reads 0 as "use the default", so age the row instead
    fresh_db.execute(
        "UPDATE blockers SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?",
        (b["id"],),
    )
    fresh_db.execute("DELETE FROM extension_outbox")

    blockers.sweep_escalations()

    events = fresh_db.query("SELECT event_type FROM extension_outbox")
    assert [row["event_type"] for row in events] == ["skein.blocker.updated"]
    assert (
        fresh_db.query_one("SELECT status FROM blockers WHERE id = ?", (b["id"],))["status"]
        == "escalated"
    )


def _crew_blocker(owner: str = "") -> tuple[int, int]:
    """A blocker in a crew of ava and bo, old enough to escalate."""
    from app.services import blockers, crews, users

    for name in ("ava", "bo", "cass"):
        users.ensure_user(name)
    crew = crews.create_crew("Ops", actor="ava")["id"]
    crews.add_member(crew, "bo", actor="ava")
    bid = blockers.raise_blocker(
        "Quiet outage", owner=owner, actor="ava", visibility="crew", crew_id=crew
    )["id"]
    db.execute("UPDATE blockers SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (bid,))
    return crew, bid


def test_a_crew_blocker_cannot_be_handed_to_an_outsider(fresh_db):
    """The escalation notice quotes the title to whoever the owner field names."""
    from app.services import blockers

    _, bid = _crew_blocker()
    blockers.edit_blocker(bid, owner="bo", actor="ava")
    with pytest.raises(ValueError, match="owner"):
        blockers.edit_blocker(bid, owner="cass", actor="ava")
    row = fresh_db.query_row("SELECT owner FROM blockers WHERE id = ?", (bid,))
    assert row["owner"] == "bo"


def test_a_blocker_edit_takes_an_owner_from_the_roster(fresh_db):
    """A notice matches the owner's name exactly. A typo reads as an owned
    blocker that tells nobody when it escalates."""
    from app.services import blockers, users

    for name in ("ava", "bo"):
        users.ensure_user(name)
    bid = blockers.raise_blocker("Outage", owner="ava", actor="ava")["id"]
    with pytest.raises(ValueError, match="owner is not an active teammate"):
        blockers.edit_blocker(bid, owner="bbo", actor="ava")
    blockers.edit_blocker(bid, owner="Bo", actor="ava")

    def owner():
        return fresh_db.query_row("SELECT owner FROM blockers WHERE id = ?", (bid,))["owner"]

    assert owner() == "bo"
    blockers.edit_blocker(bid, owner="-", actor="ava")
    assert owner() == ""


def test_a_blocker_edit_can_repeat_an_owner_who_left_the_roster(fresh_db):
    """A client that sends the whole form back changes no owner, so it must
    not be refused for one."""
    from app.services import blockers, users

    for name in ("ava", "bo"):
        users.ensure_user(name)
    bid = blockers.raise_blocker("Outage", owner="bo", actor="ava")["id"]
    fresh_db.execute("UPDATE users SET active = 0 WHERE name = 'bo'")
    blockers.edit_blocker(bid, title="Outage in EU", owner="bo", actor="ava")
    row = fresh_db.query_row("SELECT title, owner FROM blockers WHERE id = ?", (bid,))
    assert (row["title"], row["owner"]) == ("Outage in EU", "bo")


@pytest.mark.parametrize("owner", ["", "bo"])
def test_a_crew_escalation_tells_no_one_outside_the_crew(fresh_db, owner):
    """The notice quotes the title. Without an owner the fallback is "team",
    the whole roster, and an owner can leave the crew after the blocker was
    raised. The blocker escalates in both cases."""
    from app.services import blockers, crews

    crew, bid = _crew_blocker(owner)
    crews.remove_member(crew, "bo", actor="ava")
    assert [b["id"] for b in blockers.sweep_escalations()] == [bid]
    assert fresh_db.query('SELECT "user" FROM notifications') == []


def test_a_waiter_who_left_the_crew_is_not_told_that_its_blocker_cleared(fresh_db):
    from app.services import blockers, crews, work

    crew, bid = _crew_blocker()
    task = work.create_task(
        "Quiet work", assignee="bo", actor="ava", visibility="crew", crew_id=crew
    )["id"]
    work.update_task(task, waiting_on=f"blocker:{bid}", actor="ava")
    fresh_db.execute("DELETE FROM notifications")
    crews.remove_member(crew, "bo", actor="ava")
    blockers.resolve_blocker(bid, actor="ava")
    assert fresh_db.query('SELECT "user" FROM notifications') == []


def test_edit_blocker_impact_moves_the_escalation_clock(client, fresh_db):
    """Impact was frozen at creation, so every web-filed blocker escalated at
    capture's default `medium` speed - and impact is the field that SETS the
    clock (DEFAULT_ESCALATION_HOURS)."""
    from app import db

    bid = client.post("/api/blockers", json={"title": "vendor stuck"}).json()["id"]
    out = client.patch(f"/api/blockers/{bid}", json={"impact": "critical"}).json()
    assert "impact" in out["updated"]
    row = db.query_one("SELECT impact, escalate_after_hours FROM blockers WHERE id = ?", (bid,))
    assert row["impact"] == "critical"
    assert row["escalate_after_hours"] == 2  # critical's default, not medium's 24


def test_edit_blocker_impact_keeps_a_custom_deadline(fresh_db):
    """A creator who set their own escalate_after_hours said something the
    impact default must not overwrite."""
    from app import db
    from app.services import blockers

    bid = blockers.raise_blocker("custom clock", escalate_after_hours=5, actor="tester")["id"]
    blockers.edit_blocker(bid, impact="critical", actor="tester")
    row = db.query_one("SELECT impact, escalate_after_hours FROM blockers WHERE id = ?", (bid,))
    assert row["impact"] == "critical" and row["escalate_after_hours"] == 5


def test_edit_blocker_refuses_an_unknown_impact(client, fresh_db):
    bid = client.post("/api/blockers", json={"title": "x"}).json()["id"]
    r = client.patch(f"/api/blockers/{bid}", json={"impact": "urgent"})
    assert r.status_code == 400
    assert "urgent" not in r.json()["detail"]  # errors never echo the rejected value


def test_a_task_stays_blocked_while_another_blocker_holds_it(fresh_db):
    from app.services import blockers, work

    t = work.create_task("build it")
    first = blockers.raise_blocker("vendor", task_id=t["id"])
    blockers.raise_blocker("legal", task_id=t["id"])
    blockers.resolve_blocker(first["id"])
    assert work.get_task(t["id"])["status"] == "blocked"


@pytest.mark.parametrize("status", ["done", "void"])
def test_a_blocker_on_a_finished_task_leaves_the_task_finished(fresh_db, status):
    """Flipping it to blocked cleared completed_at, so flow metrics lost the
    completion, and a void task came back into search."""
    from app.services import blockers, work

    t = work.create_task("shipped")
    work.update_task(t["id"], status=status)
    before = work.get_task(t["id"])
    blockers.raise_blocker("found late", task_id=t["id"])
    after = work.get_task(t["id"])
    assert (after["status"], after["completed_at"]) == (status, before["completed_at"])


def test_a_second_resolve_that_read_an_open_blocker_is_refused(fresh_db, monkeypatch):
    """The first read takes no lock. A resolve that lands after it must not
    get a second "Resolved:" line on top of the first."""
    from app.services import blockers

    b = blockers.raise_blocker("Vendor key", actor="tester")["id"]
    real = fresh_db.query_one
    landed = []

    def resolve_in_between(sql, params=()):
        row = real(sql, params)
        if sql == "SELECT * FROM blockers WHERE id = ?" and not landed:
            landed.append(b)
            blockers.resolve_blocker(b, "the key came", actor="bo")
        return row

    monkeypatch.setattr(fresh_db, "query_one", resolve_in_between)
    with pytest.raises(ValueError, match="already resolved"):
        blockers.resolve_blocker(b, "found another key", actor="ava")


def test_a_blocker_never_reopens_a_task_finished_meanwhile(fresh_db):
    """raise_blocker read the task with no lock and then set it Blocked. A
    task finished between the read and the write went back to Blocked and
    lost its completion time, which drops it from throughput and cycle time.
    The read now holds the row, so it waits for the finish and sees it."""
    import os
    import threading

    import psycopg

    from app.services import blockers, users, work

    users.ensure_user("ava")
    tid = work.create_task(title="migrate the billing tables", actor="ava")["id"]
    work.update_task(tid, status="in_progress", actor="ava")
    other = psycopg.connect(os.environ["SKEIN_DATABASE_URL"])
    worker = threading.Thread(
        target=lambda: blockers.raise_blocker("waiting on DBA access", task_id=tid, actor="ava")
    )
    try:
        other.execute(
            "UPDATE tasks SET status = 'done', completed_at = %s WHERE id = %s",
            (db.now(), tid),
        )
        worker.start()
        worker.join(1.0)  # the raise reaches the task while the finish is uncommitted
        other.commit()
    finally:
        other.close()
    worker.join(10)
    # the worker's own failure is swallowed by the thread, so the blocker
    # must exist, or a raise that errored out would pass this test
    assert fresh_db.query_one("SELECT 1 FROM blockers WHERE task_id = ?", (tid,))
    row = fresh_db.query_one("SELECT status, completed_at FROM tasks WHERE id = ?", (tid,))
    assert row["status"] == "done"
    assert row["completed_at"]
