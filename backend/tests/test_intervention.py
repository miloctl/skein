"""The manager's ranked queue: what it includes, what it orders first, and
what it refuses to show a reader who cannot open the row.

Composition only - every row restates one an engine already produced. The
value is the ORDER and the fact that one page carries all four engines
(services/intervention.py).
"""

import pytest

from app.services import intervention, scope


def _kinds(rows):
    return [r["kind"] for r in rows]


def _age(conn, blocker_id: int) -> None:
    """Push a blocker past its own escalation clock.

    `sweep_escalations` compares created_at against `escalate_after_hours`, so
    a freshly filed blocker never escalates however many times the sweep runs -
    a test that skipped this asserted on an empty list and passed for the wrong
    reason.
    """
    conn.execute(
        "UPDATE blockers SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?",
        (blocker_id,),
    )


def test_a_broken_commitment_outranks_an_untidy_one(client, fresh_db):
    from app.services import blockers, promises, work

    # untidy: a task due with nobody on it
    work.create_task("nobody owns this", due_date="2020-01-01", actor="tester")
    # broken: an escalated blocker
    b = blockers.raise_blocker("build is red", owner="tester", impact="critical", actor="tester")
    _age(fresh_db, b["id"])
    blockers.sweep_escalations()
    # broken: a promise past its date
    promises.add_promise("send the redlines", to_whom="acme", due_date="2020-01-01", actor="tester")

    rows = intervention.interventions(scope.Viewer("tester", True))
    kinds = _kinds(rows)
    assert "blocker_escalated" in kinds
    assert kinds.index("blocker_escalated") < kinds.index("work_unowned")
    assert kinds.index("promise_overdue") < kinds.index("work_unowned")
    assert any(r["entity_id"] == b["id"] for r in rows if r["entity"] == "blocker")


def test_system_findings_stay_out_of_the_meeting_queue(client, fresh_db, monkeypatch):
    """job_stale is severity high, so without the audience filter a stale cron
    outranks an overdue customer promise in the Monday running order. The rule
    still fires and still reaches Insights - it is only out of this queue."""
    from app import config
    from app.services.insights import list_findings, run_findings

    monkeypatch.setattr(config, "SCHEDULER_ENABLED", True)
    fresh_db.execute(
        "INSERT INTO job_outcomes (job, status, detail, duration_ms, created_at)"
        " VALUES ('daily-digest', 'ok', '', 0, '2020-01-01T00:00:00+00:00')"
    )
    result = run_findings(actor="tester")
    assert any(f["rule_id"] == "job_stale" for f in result["findings"])
    assert any(f["rule_id"] == "job_stale" for f in list_findings())

    # SYSTEM findings, not every finding. "No finding row at all" holds only
    # while every field guide card is inside its grace window: past it,
    # feature_unadopted fires. feature_unadopted is team-audience by classification
    # (services/intervention.py::_SYSTEM_AUDIENCE), so it belongs here - what
    # must not appear is the audience this test is named for.
    system_ids = {f["id"] for f in list_findings() if f["audience"] == "system"}
    assert system_ids
    rows = intervention.interventions(scope.Viewer("tester", True))
    assert not [r for r in rows if r["entity"] == "finding" and r["entity_id"] in system_ids]


def test_a_skipped_finding_does_not_spend_the_findings_budget(client, fresh_db, monkeypatch):
    """The [:30] budget must be spent on rows that can render. Sliced before
    the filters, thirty system findings emptied this arm - the same failure
    the disposition filter's comment already warns about, for a new filter."""
    # patched on insights, not intervention: the import is inside the
    # function body, so the name resolves there at call time
    from app.services import insights

    def flooded(weeks=4, limit=200):
        rows = [
            {
                "id": i,
                "rule_id": "job_stale",
                "subject": f"job-{i}",
                "severity": "high",
                "message": f"job {i} is stale",
                "receipt": {},
                "disposition": "",
            }
            for i in range(30)
        ]
        # promise_slip: in neither exclusion set and carries no recheck, so
        # only the budget decides whether it renders
        rows.append(
            {
                "id": 99,
                "rule_id": "promise_slip",
                "subject": "promise_slip",
                "severity": "medium",
                "message": "Commitment line slipping: kept 40% over 2 weeks",
                "receipt": {},
                "disposition": "",
            }
        )
        return rows

    monkeypatch.setattr(insights, "list_findings", flooded)
    rows = intervention.interventions(scope.Viewer("tester", True))
    assert any(
        r["kind"] == "finding_medium" and "Commitment line slipping" in r["title"] for r in rows
    )


def test_adoption_findings_do_not_spend_the_findings_budget(client, fresh_db):
    """The findings arm keeps the first 30 listed findings. Listed newest-id
    first, the field guide's unadopted-card findings filled all 30 and the
    team's aging question never reached the meeting."""
    from conftest import _ago

    from app.services import insights

    q = client.post("/api/questions", json={"question": "who owns the rollback?"}).json()
    fresh_db.execute("UPDATE questions SET created_at = ? WHERE id = ?", (_ago(6), q["id"]))
    insights.run_findings()
    listed = insights.list_findings(limit=200)
    adoption = [f for f in listed if f["rule_id"] == "feature_unadopted"]
    assert len(adoption) >= 30, "enough field-guide cards are past grace to fill the arm"
    question = next(f for f in listed if f["rule_id"] == "question_aging")

    rows = intervention.interventions(scope.Viewer("tester", True), limit=100)
    assert question["id"] in [r["entity_id"] for r in rows]


def test_a_cleared_condition_leaves_the_queue_before_the_week_does(client, fresh_db):
    """Findings mint once per ISO week, so a review stall that settles on
    Tuesday sat in the Monday order until Sunday, naming proposals that no
    longer pend - and a manager who checks and finds nothing learns to
    distrust the queue. Cheaply-verifiable conditions are re-read at queue
    time; the finding itself stays on /insights as history."""
    from app.services import collab, insights, review, users

    users.ensure_user("tester")
    p = review.propose_change("task", "create", {"title": "stall bait"}, actor="agent-x")
    fresh_db.execute(
        "UPDATE pending_changes SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?",
        (p["id"],),
    )
    q = collab.ask_question("Is this stale?", asked_by="tester", actor="tester")
    fresh_db.execute(
        "UPDATE questions SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?",
        (q["id"],),
    )
    insights.run_findings(actor="tester")
    kinds = [r["kind"] for r in intervention.interventions(scope.Viewer("tester", True))]
    assert any(k.startswith("finding_") for k in kinds)

    review.reject_change(p["id"], "cleared", actor="tester")
    collab.answer_question(q["id"], "no longer", answered_by="tester", actor="tester")
    remaining = [
        r["title"]
        for r in intervention.interventions(scope.Viewer("tester", True))
        if r["kind"].startswith("finding_")
    ]
    assert not [t for t in remaining if "review queue is stalled" in t or "Is this stale" in t]
    assert any(f["rule_id"] == "review_stall" for f in insights.list_findings())


def test_every_row_states_the_next_move_and_its_receipt(client, fresh_db):
    from app.services import promises

    promises.add_promise("send it", to_whom="acme", due_date="2020-01-01", actor="tester")
    rows = intervention.interventions(scope.Viewer("tester", True))
    assert rows
    for r in rows:
        assert r["action"], f"{r['kind']} names no next move"
        assert r["receipts"], f"{r['kind']} carries no receipt"
        # the receipt names the row it is about, and the reference is resolved
        # so a reader can open it rather than hunting by id
        assert any(rc["refs"] for rc in r["receipts"])


def test_a_dispositioned_finding_is_not_asked_about_twice(client, fresh_db):
    from app.services import insights

    insights.run_findings()
    findings = insights.list_findings()
    if not findings:
        return  # a clean fixture files none; the disposition path is below
    fid = findings[0]["id"]
    before = len(
        [
            r
            for r in intervention.interventions(scope.Viewer("tester", True))
            if r["entity_id"] == fid
        ]
    )
    insights.disposition_finding(fid, "dismissed", actor="tester")
    after = [
        r for r in intervention.interventions(scope.Viewer("tester", True)) if r["entity_id"] == fid
    ]
    assert before >= len(after) and not after


def test_a_reader_outside_the_crew_sees_none_of_its_rows(client, fresh_db):
    """A queue assembled from rows the caller cannot open leaks both the row
    and the fact that it exists."""
    from app.services import blockers, crews, users

    for name in ("insider", "outsider"):
        users.ensure_user(name)
    crew = crews.create_crew("ops", actor="insider")
    b = blockers.raise_blocker(
        "crew-only outage",
        owner="insider",
        impact="critical",
        actor="insider",
        visibility=scope.CREW,
        crew_id=crew["id"],
    )
    _age(fresh_db, b["id"])
    blockers.sweep_escalations()

    inside = intervention.interventions(scope.Viewer("insider", True))
    outside = intervention.interventions(scope.Viewer("outsider", True))
    assert any("crew-only outage" in r["title"] for r in inside)
    assert not any("crew-only outage" in r["title"] for r in outside)


def test_an_ancient_row_does_not_own_the_top_forever(client, fresh_db):
    """Age contributes, capped. Past the cap a thing is not getting more
    urgent, it is getting ignored - and one forgotten row from last quarter
    permanently at the top is how a ranked queue stops being read."""
    assert intervention._order("stale_wip", age=30) == intervention._order("stale_wip", age=3650)


def test_a_finding_receipt_with_stored_rows_names_counts_not_dicts():
    """review_stall stores its pending proposals whole. str() on that list
    printed a page of Python dicts into the meeting agenda - the receipt is
    the count, and the rows themselves stay on /insights. No rule judged the
    rows here, so their ids stay out."""
    from app.services.intervention import _finding_receipt

    line = _finding_receipt(
        {
            "message": "m",
            "receipt": {
                "pending": [{"id": 4, "summary": "run tool"}, {"id": 5}, {"id": 13}],
                "oldest_days": 5.3,
            },
        }
    )
    assert line == "pending: 3 rows, oldest days: 5.3"
    # task_abandoned stores its one task whole.
    task = {"message": "m", "receipt": {"task": {"id": 7, "title": "port the exporter"}}}
    assert _finding_receipt(task) == "task #7"


def _finding_row(rule_id: str) -> dict:
    from app.services import insights

    insights.run_findings()
    ids = {f["id"] for f in insights.list_findings() if f["rule_id"] == rule_id}
    rows = intervention.interventions(scope.Viewer("tester", True))
    return next(r for r in rows if r["entity"] == "finding" and r["entity_id"] in ids)


def test_a_finding_that_only_states_a_fact_never_repeats_it_as_the_action(client, fresh_db):
    """The message ends with the promise and its recipient. In the action slot
    that tells the reader nothing to do."""
    from app.services import promises

    pid = promises.add_promise("board demo", to_whom="CEO", due_date="2020-01-01", actor="tester")
    promises.update_promise(pid["id"], "missed", actor="tester")
    row = _finding_row("promise_missed")
    assert row["action"].startswith("Convert it to work"), row["action"]
    # the row that the rule stored, and not the message a second time
    assert row["receipts"][0]["message"] == f"promise #{pid['id']}"
    # `subject` holds "promise-1", which nobody can go and talk to
    assert row["owner"] == ""


def test_an_overdue_promise_is_one_row_that_only_the_team_can_owe(client, fresh_db):
    """The promise_due finding names the same promise, so it stays out. A
    promise the team received is late on the other side, and nobody here can
    settle it."""
    from app.services import insights, promises

    given = promises.add_promise("send it", to_whom="acme", due_date="2020-01-01", actor="tester")
    promises.add_promise(
        "send us the data", due_date="2020-01-01", direction="received", actor="tester"
    )
    insights.run_findings()
    assert "promise_due" in [f["rule_id"] for f in insights.list_findings()]
    rows = intervention.interventions(scope.Viewer("tester", True), limit=50)
    named = [r for r in rows if "send it" in r["title"] or "send us" in r["title"]]
    assert [(r["entity"], r["entity_id"]) for r in named] == [("promise", given["id"])]


def test_a_promise_due_soon_is_in_the_queue_until_it_is_settled(client, fresh_db):
    """The overdue arm lists only a promise past its date. With every
    promise_due finding out of the queue, one due this week is on no manager
    surface until it is late."""
    from datetime import timedelta

    from app import db
    from app.services import insights, promises

    soon = (db.today() + timedelta(days=3)).isoformat()
    pid = promises.add_promise("board demo", to_whom="acme", due_date=soon, actor="tester")["id"]
    insights.run_findings()

    def listed():
        return [
            r["condition"]
            for r in intervention.interventions(scope.Viewer("tester", True), limit=50)
            if "board demo" in r["title"]
        ]

    assert len(listed()) == 1
    promises.update_promise(pid, "kept", actor="tester")
    assert listed() == []


def test_a_finding_leaves_the_queue_of_a_person_who_cannot_read_its_record(client, fresh_db):
    """The finding was filed while the whole team could read the question, and
    it holds the text."""
    from app.services import collab, insights, users

    users.ensure_user("ava")
    asked = collab.ask_question("who signs the lease?", asked_by="ava", actor="ava")["id"]
    fresh_db.execute("UPDATE questions SET created_at = '2026-01-01T00:00:00+00:00'")
    insights.run_findings()
    assert "who signs the lease?" in client.get("/api/interventions?limit=50").text
    fresh_db.execute("UPDATE questions SET visibility = 'private' WHERE id = ?", (asked,))
    response = client.get("/api/interventions?limit=50")
    assert response.status_code == 200
    assert "who signs the lease?" not in response.text


@pytest.mark.parametrize("edit", ["due_date", "promise", "to_whom"])
def test_an_edited_promise_leaves_the_queue(client, fresh_db, edit):
    """The finding quotes the promise as it was filed, and it is filed at most
    once a week. After an edit it tells the manager the old promise."""
    from datetime import timedelta

    from app import db
    from app.services import insights, promises

    soon, later = ((db.today() + timedelta(days=n)).isoformat() for n in (3, 60))
    pid = promises.add_promise("board demo", to_whom="acme", due_date=soon, actor="tester")["id"]
    insights.run_findings()
    change = {"due_date": later, "promise": "the pricing page", "to_whom": "globex"}[edit]
    promises.edit_promise(pid, actor="tester", **{edit: change})
    rows = intervention.interventions(scope.Viewer("tester", True), limit=50)
    assert [r["title"] for r in rows if "board demo" in r["title"]] == []


def test_a_promise_that_goes_past_its_date_is_one_row(client, fresh_db, monkeypatch):
    """The finding from before the date stays stored, and the overdue arm now
    lists the same promise."""
    from datetime import timedelta

    from app import db
    from app.services import insights, promises

    soon = db.today() + timedelta(days=3)
    promises.add_promise("board demo", to_whom="acme", due_date=soon.isoformat(), actor="tester")
    insights.run_findings()
    monkeypatch.setattr(db, "today", lambda: soon + timedelta(days=1))
    rows = intervention.interventions(scope.Viewer("tester", True), limit=50)
    assert [r["entity"] for r in rows if "board demo" in r["title"]] == ["promise"]


def test_a_share_of_escalated_resolutions_reaches_the_queue(client, fresh_db):
    """The rule counts blockers that are already resolved, and the blocker arm
    lists open ones, so no other row states this finding."""
    from app import db
    from app.services import blockers, insights

    for i in range(6):
        blockers.raise_blocker(f"outage {i}", owner="tester", actor="tester")
    fresh_db.execute(
        "UPDATE blockers SET status = 'resolved', resolved_at = ?, escalated_at = ?",
        (db.now(), db.now()),
    )
    insights.run_findings()
    titles = [r["title"] for r in intervention.interventions(scope.Viewer("tester", True))]
    assert any("escalated before anyone cleared them" in t for t in titles)


def test_a_settled_review_stall_leaves_with_a_fresh_proposal_waiting(client, fresh_db):
    """One new proposal is not a stall. A recheck that counts any pending row
    keeps "older than 72h" in the queue after the team cleared the old ones."""
    from app.services import insights, review

    old = review.propose_change("task", "create", {"title": "old one"}, actor="agent-x")["id"]
    fresh_db.execute("UPDATE pending_changes SET created_at = '2020-01-01T00:00:00+00:00'")
    insights.run_findings()
    review.propose_change("task", "create", {"title": "new one"}, actor="agent-x")

    def stalled():
        rows = intervention.interventions(scope.Viewer("tester", True))
        return any("review queue is stalled" in r["title"] for r in rows)

    assert stalled()
    review.reject_change(old, "cleared", actor="tester")
    assert not stalled()


def test_a_task_in_two_arms_is_one_row(client, fresh_db):
    """Unassigned, due and not moved is both work with no owner and stale work.
    Twice in the list, it also gives React two rows with one key."""
    from app.services import work

    t = work.create_task("orphan", due_date="2020-01-01", actor="tester")["id"]
    work.update_task(t, status="in_progress", actor="tester")
    fresh_db.execute("UPDATE tasks SET updated_at = '2020-01-01T00:00:00+00:00'")
    rows = intervention.interventions(scope.Viewer("tester", True))
    assert _kinds([r for r in rows if r["entity"] == "task"]) == ["work_unowned"]


def test_only_the_crew_sees_the_health_of_its_engagement(client, fresh_db):
    from app.services import crews, engagements, users, work

    for name in ("insider", "outsider"):
        users.ensure_user(name)
    crew = crews.create_crew("ops", actor="insider")["id"]
    eng = engagements.create_engagement("Quiet", actor="insider", visibility="crew", crew_id=crew)
    for title in ("m1", "m2"):
        work.create_milestone(
            title,
            project="Quiet",
            due_date="2020-01-01",
            actor="insider",
            visibility="crew",
            crew_id=crew,
        )
    [row] = intervention.interventions(scope.Viewer("insider", True))
    assert (row["kind"], row["link"]) == ("engagement_red", f"/engagement/{eng['id']}")
    assert intervention.interventions(scope.Viewer("outsider", True)) == []


def test_the_register_shows_the_blockers_that_waited_longest(client, fresh_db):
    """Ten blockers fit. If the newest came first, the one that nobody cleared
    for longest is the one the queue leaves out."""
    from app.services import blockers

    ids = [blockers.raise_blocker(f"b{i}", actor="tester")["id"] for i in range(11)]
    for day, bid in enumerate(ids, start=1):
        fresh_db.execute(
            "UPDATE blockers SET status = 'escalated', escalated_at = ? WHERE id = ?",
            (f"2020-01-{day:02d}T00:00:00+00:00", bid),
        )
    rows = intervention.interventions(scope.Viewer("tester", True), limit=50)
    shown = {r["entity_id"]: r["link"] for r in rows if r["entity"] == "blocker"}
    assert set(shown) == set(ids[:10])
    # the id that the row carries in app/dashboard/page.tsx
    assert shown[ids[0]] == f"/dashboard#blocker-{ids[0]}"


def test_the_reach_of_a_blocker_counts_only_work_the_reader_can_open(client, fresh_db):
    """A count of hidden tasks tells the reader that they exist."""
    from app.services import blockers, users, work

    for name in ("ava", "mira"):
        users.ensure_user(name)
    held = work.create_task("held", actor="ava")["id"]
    waiting = work.create_task("quiet", actor="ava", visibility="private")["id"]
    work.update_task(waiting, waiting_on=f"task:{held}", actor="ava")
    b = blockers.raise_blocker("stuck", owner="ava", task_id=held, actor="ava")["id"]
    _age(fresh_db, b)
    blockers.sweep_escalations()

    def receipt(name):
        [row] = intervention.interventions(scope.Viewer(name, True))
        return row["receipts"][0]["message"]

    assert receipt("ava").endswith("escalated, holding up 1 task")
    assert receipt("mira").endswith("escalated")


def test_age_and_stale_work_use_the_teams_day(client, fresh_db, monkeypatch):
    """Work from an evening in New York carries the next UTC date. Read as that
    date, it is a day younger than it is, and stale work stays hidden."""
    from datetime import date
    from zoneinfo import ZoneInfo

    from app import config
    from app.services import work

    monkeypatch.setattr(config, "TZ", ZoneInfo("America/New_York"))
    monkeypatch.setattr(fresh_db, "today", lambda: date(2026, 8, 12))
    assert intervention._age_days("2026-08-11T02:00:00+00:00") == 2
    # midnight in New York on 2026-08-05 is 04:00 UTC
    for title, stamp in (("stale", "2026-08-05T02:00:00"), ("fresh", "2026-08-05T05:00:00")):
        t = work.create_task(title, assignee="tester", actor="tester")["id"]
        work.update_task(t, status="in_progress", actor="tester")
        fresh_db.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (stamp + "+00:00", t))
    rows = intervention.interventions(scope.Viewer("tester", True))
    assert [r["title"] for r in rows if r["kind"] == "stale_wip"] == ["stale"]


def test_a_separator_in_a_meeting_title_does_not_cut_the_action(client, fresh_db):
    """The message quotes the title, so a title can hold the same separator
    that comes before the instruction."""
    from datetime import UTC, datetime, timedelta

    from app import db
    from app.services import schedule

    for week in range(schedule.OUTCOME_SILENT_WEEKS):
        start = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1 + 7 * week, hours=5)
        eid = schedule.schedule_event(
            "Sync - ops",
            start.isoformat(timespec="minutes"),
            ends_at=(start + timedelta(hours=1)).isoformat(timespec="minutes"),
            actor="tester",
        )["id"]
        before = (datetime.now(UTC) - timedelta(days=2 + 7 * week)).isoformat()
        db.execute("UPDATE events SET created_at = ? WHERE id = ?", (before, eid))
    row = _finding_row("meeting_no_outcome")
    assert row["action"] == "Record what came out of it, or cancel the series"
