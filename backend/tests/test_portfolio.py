"""Portfolio: engagement health with receipts, slip forecast, and the exec readout artifact."""

from datetime import UTC, datetime, timedelta

import pytest


def _days_ahead(days: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=days)).isoformat()


def _engagement_with_milestone(client, name="Apollo", due=""):
    client.post("/api/engagements", json={"name": name})
    m = client.post(
        "/api/milestones", json={"title": f"{name} m1", "project": name, "due_date": due}
    ).json()
    return m


def test_forecast_snapshot_idempotent_per_day(client, fresh_db):
    from app.services import adoption

    client.post("/api/engagements", json={"name": "Fx"})
    client.post("/api/milestones", json={"title": "m", "project": "Fx", "due_date": "2030-01-01"})
    adoption.snapshot_forecasts()
    adoption.snapshot_forecasts()
    rows = fresh_db.query("SELECT * FROM forecast_snapshots")
    assert len(rows) == 1
    assert rows[0]["due_date"] == "2030-01-01"


def test_engagement_health_receipts(client, fresh_db):
    m = _engagement_with_milestone(client, "Apollo", due="2026-01-01")
    health = client.get("/api/portfolio/health").json()
    apollo = next(h for h in health if h["name"] == "Apollo")
    assert apollo["health"] == "yellow"
    assert any("overdue" in r for r in apollo["receipts"])

    # escalated linked blocker turns it red
    t = client.post("/api/tasks", json={"title": "t", "milestone_id": m["id"]}).json()
    b = client.post("/api/blockers", json={"title": "vendor", "task_id": t["id"]}).json()
    fresh_db.execute("UPDATE blockers SET status = 'escalated' WHERE id = ?", (b["id"],))
    health = client.get("/api/portfolio/health").json()
    apollo = next(h for h in health if h["name"] == "Apollo")
    assert apollo["health"] == "red"
    assert any("escalated" in r for r in apollo["receipts"])


def test_health_green_when_clean(client):
    _engagement_with_milestone(client, "Zen", due=_days_ahead(30))
    health = client.get("/api/portfolio/health").json()
    zen = next(h for h in health if h["name"] == "Zen")
    assert zen["health"] == "green" and zen["receipts"] == []


def test_slip_forecast_uses_history(client, fresh_db):
    _engagement_with_milestone(client, "Hist", due=_days_ahead(10))
    done = client.post(
        "/api/milestones", json={"title": "old", "project": "Hist", "due_date": "2026-06-01"}
    ).json()
    client.patch(f"/api/milestones/{done['id']}", json={"status": "done"})
    fresh_db.execute(
        "UPDATE milestones SET completed_at = '2026-06-08T00:00:00' WHERE id = ?", (done["id"],)
    )
    out = client.get("/api/portfolio/forecast").json()
    assert out["basis"]["milestones_measured"] == 1
    assert out["basis"]["median_slip_days"] == 7.0
    f = out["forecasts"][0]
    assert f["forecast_date"] > f["due_date"]


def test_exec_readout_artifact(client):
    _engagement_with_milestone(client, "Read Me", due="2026-01-01")
    client.post(
        "/api/promises",
        json={"promise": "demo to CEO", "to_whom": "CEO", "due_date": _days_ahead(3)},
    )
    out = client.post("/api/portfolio/readout").json()
    assert "Exec readout" in out["markdown"]
    assert "Read Me" in out["markdown"]
    assert "demo to CEO" in out["markdown"]
    assert any(a["kind"] == "readout" for a in client.get("/api/artifacts").json())


def test_exec_readout_same_day_upserts_artifact(client):
    from pathlib import Path

    from app import db
    from app.services import artifact_files

    client.post("/api/portfolio/readout")
    client.post("/api/portfolio/readout")
    readouts = [a for a in client.get("/api/artifacts").json() if a["kind"] == "readout"]
    assert len(readouts) == 1
    row = db.query_one(
        "SELECT path, content_sha256 FROM artifacts WHERE id = ?", (readouts[0]["id"],)
    )
    assert row["content_sha256"] == artifact_files.content_sha256(Path(row["path"]).read_bytes())


def test_readout_excludes_team_promises(client, fresh_db):
    from app.services.readout import exec_readout

    client.post(
        "/api/promises",
        json={"promise": "team-only promise", "audience": "team", "due_date": "2026-07-30"},
    )
    md = exec_readout(actor="tester")["markdown"]
    assert "team-only promise" not in md


def test_a_readout_compares_with_the_day_of_the_last_one(client, fresh_db, monkeypatch):
    """The last readout covered the 5th on the team's clock, which is the 6th
    in UTC. Compared with the UTC day or with yesterday, a change on the 6th
    does not show."""
    from datetime import date
    from zoneinfo import ZoneInfo

    from app import config
    from app.services import portfolio
    from app.services.readout import exec_readout

    monkeypatch.setattr(config, "TZ", ZoneInfo("America/New_York"))
    monkeypatch.setattr(fresh_db, "today", lambda: date(2026, 8, 12))
    _engagement_with_milestone(client, "Atlas", due="2026-01-01")
    [now] = portfolio.engagement_health()
    assert now["health"] != "green"
    for day, health in (("2026-08-05", "green"), ("2026-08-06", now["health"])):
        fresh_db.execute(
            "INSERT INTO health_snapshots (day, engagement_id, health, status, created_at)"
            " VALUES (?, ?, ?, '', ?)",
            (day, now["id"], health, fresh_db.now()),
        )
    exec_readout(actor="tester")
    fresh_db.execute(
        "UPDATE artifacts SET title = 'Exec readout 2026-08-05',"
        " created_at = '2026-08-06T01:00:00+00:00' WHERE kind = 'readout'"
    )
    md = exec_readout(actor="tester")["markdown"]
    assert "## What changed since 2026-08-05" in md
    assert f"'Atlas'**: green → {now['health']}" in md
    # A second readout replaces the first of the same day. Compared with that
    # one, it says that nothing changed.
    fresh_db.execute(
        "UPDATE artifacts SET created_at = '2026-08-12T14:00:00+00:00'"
        " WHERE title = 'Exec readout 2026-08-12'"
    )
    assert exec_readout(actor="tester")["markdown"] == md


def test_a_first_readout_claims_no_change(client):
    """An engagement with no snapshot is new to the comparison. A heading with
    nothing under it is a verdict in a document built to be forwarded."""
    from app.services.readout import exec_readout

    _engagement_with_milestone(client, "Atlas", due="2026-01-01")
    md = exec_readout(actor="tester")["markdown"]
    assert "Atlas" in md and "What changed" not in md


def test_a_readout_dates_shipped_work_on_the_team_day(client, fresh_db, monkeypatch):
    """closed_at is UTC. A close in the evening west of UTC reads as the next
    day in a document that leaves the team."""
    from datetime import date
    from zoneinfo import ZoneInfo

    from app import config
    from app.services import engagements
    from app.services.readout import exec_readout

    monkeypatch.setattr(config, "TZ", ZoneInfo("America/New_York"))
    monkeypatch.setattr(fresh_db, "today", lambda: date(2026, 8, 12))
    eid = engagements.create_engagement("Atlas", actor="tester")["id"]
    fresh_db.execute(
        "UPDATE engagements SET status = 'closed', closed_at = '2026-08-12T02:00:00+00:00'"
        " WHERE id = ?",
        (eid,),
    )
    assert "- 'Atlas' (2026-08-11)" in exec_readout(actor="tester")["markdown"]


def test_a_readout_names_nobody_beside_stale_work(client, fresh_db):
    """The markdown is built to be forwarded, and a name beside stale work
    judges a person in front of readers outside the team."""
    from app.services import engagements, portfolio, users, work
    from app.services.readout import exec_readout
    from app.services.slas import STALE_WIP_DAYS

    users.ensure_user("ava")
    eid = engagements.create_engagement("Atlas", actor="tester")["id"]
    tid = work.create_task("old wip", assignee="ava", engagement_id=eid, actor="tester")["id"]
    work.update_task(tid, status="in_progress", actor="tester")
    old = (datetime.now(UTC) - timedelta(days=STALE_WIP_DAYS + 2)).isoformat(timespec="seconds")
    fresh_db.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (old, tid))
    assert "(@ava)" in str(portfolio.engagement_health()[0]["receipts"])
    md = exec_readout(actor="tester")["markdown"]
    assert "old wip" in md and "ava" not in md


@pytest.mark.parametrize("door", ["tool", "mcp"])
def test_an_agents_health_reply_names_nobody_beside_stale_work(client, fresh_db, door):
    """An agent's reply is text that somebody pastes elsewhere, and
    get_flow_metrics already leaves the names out for that reason."""
    from app import mcp_server
    from app.services import engagements, users, work
    from app.services.slas import STALE_WIP_DAYS
    from app.tools.portfolio import get_portfolio_health

    users.ensure_user("ava")
    eid = engagements.create_engagement("Atlas", actor="tester")["id"]
    tid = work.create_task("old wip", assignee="ava", engagement_id=eid, actor="tester")["id"]
    work.update_task(tid, status="in_progress", actor="tester")
    old = (datetime.now(UTC) - timedelta(days=STALE_WIP_DAYS + 2)).isoformat(timespec="seconds")
    fresh_db.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (old, tid))
    reply = get_portfolio_health() if door == "tool" else mcp_server.portfolio_health()
    assert "old wip" in reply and "ava" not in reply


def test_health_red_on_two_overdue_with_stale_and_silence_receipts(client, fresh_db):
    from datetime import datetime, timedelta

    from app.services import portfolio
    from app.services.slas import SILENCE_DAYS, STALE_WIP_DAYS

    client.post("/api/engagements", json={"name": "Slow"})
    m = None
    for title in ("m1", "m2"):
        m = client.post(
            "/api/milestones", json={"title": title, "project": "Slow", "due_date": "2020-01-01"}
        ).json()
    t = client.post("/api/tasks", json={"title": "old wip", "milestone_id": m["id"]}).json()
    client.patch(f"/api/tasks/{t['id']}", json={"status": "in_progress"})
    ancient = (datetime.now(UTC) - timedelta(days=max(STALE_WIP_DAYS, SILENCE_DAYS) + 1)).isoformat(
        timespec="seconds"
    )
    fresh_db.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (ancient, t["id"]))

    [h] = [e for e in portfolio.engagement_health() if e["name"] == "Slow"]
    assert h["health"] == "red"  # two overdue milestones make red without any blocker
    receipts = " ".join(h["receipts"])
    assert "overdue since 2020-01-01" in receipts
    assert f"in progress >{STALE_WIP_DAYS}d" in receipts
    assert "no task activity since" in receipts


def test_health_reads_only_the_tasks_of_open_engagements(fresh_db, monkeypatch):
    """Finished engagements keep their tasks for good, so a read of every task
    costs more each month. A task counts by its own link or by its milestone."""
    from app.services import engagements, portfolio, work

    open_id = engagements.create_engagement("Atlas")["id"]
    closed_id = engagements.create_engagement("Archive")["id"]
    milestone = work.create_milestone("Cutover", project="Atlas")["id"]
    expected = []
    for title, link in (
        ("own link", {"engagement_id": open_id}),
        ("by milestone", {"milestone_id": milestone}),
        ("finished engagement", {"engagement_id": closed_id}),
        ("no engagement", {}),
    ):
        blocking = work.create_task(f"before {title}", **link)["id"]
        task = work.create_task(title, **link)["id"]
        work.update_task(task, waiting_on=f"task:{blocking}")
        expected.append(f"task #{task} '{title}' waiting on task #{blocking}")
    engagements.update_engagement(closed_id, status="closed", conclusion="achieved")
    by_milestone = fresh_db.query_row("SELECT * FROM tasks WHERE title = 'by milestone'")
    assert (by_milestone["engagement_id"], by_milestone["milestone_id"]) == (None, milestone)

    read = []
    real = fresh_db.query

    def query(sql, params=()):
        rows = real(sql, params)
        if "FROM tasks t LEFT JOIN milestones m" in sql:
            read.append(len(rows))
        return rows

    monkeypatch.setattr(fresh_db, "query", query)
    [atlas] = portfolio.engagement_health()
    assert atlas["receipts"] == expected[:2]
    assert read == [4]


def test_wait_satisfied_queries_cover_every_waiting_on_type():
    from app.services import portfolio, work

    # a type added to work.WAITING_ON_TYPES without a satisfied-query in
    # portfolio._WAIT_SATISFIED KeyErrors _satisfied_targets and 500s /portfolio
    assert set(portfolio._WAIT_SATISFIED) == set(work.WAITING_ON_TYPES)


def test_the_team_flow_numbers_count_only_what_the_team_can_see(client):
    """flow_metrics has no viewer - every caller is team-wide or egressing
    (the exec readout, the interrupt_load finding, the cockpit, the agent
    tool). Counting private work put rows the audience cannot find into a
    number presented to them as theirs."""
    from app import db
    from app.services import portfolio, work

    open_t = work.create_task("visible work", actor="ava")["id"]
    work.update_task(open_t, status="done", actor="ava")
    hidden = work.create_task("private work", actor="ava")["id"]
    work.update_task(hidden, status="done", actor="ava")
    db.execute("UPDATE tasks SET visibility = 'private' WHERE id = ?", (hidden,))

    flow = portfolio.flow_metrics()
    assert flow["cycle_time"]["tasks_done"] == 1


def test_a_void_task_is_not_open_work(client, fresh_db):
    """A voided task counted as open, so an engagement whose work is done or
    dropped stayed yellow for silence, in the daily health snapshot, the exec
    readout, and Needs a call."""
    m = _engagement_with_milestone(client, "Quiet", due=_days_ahead(30))
    done = client.post("/api/tasks", json={"title": "shipped", "milestone_id": m["id"]}).json()
    void = client.post("/api/tasks", json={"title": "dropped", "milestone_id": m["id"]}).json()
    client.patch(f"/api/tasks/{done['id']}", json={"status": "done"})
    client.patch(f"/api/tasks/{void['id']}", json={"status": "void"})
    fresh_db.execute("UPDATE tasks SET updated_at = '2026-01-01T00:00:00+00:00'")
    quiet = next(h for h in client.get("/api/portfolio/health").json() if h["name"] == "Quiet")
    assert quiet["health"] == "green", quiet["receipts"]


def test_a_wait_on_a_void_task_is_over(client, fresh_db):
    """Dropped work blocks nothing. Read as open, it keeps the engagement
    yellow until somebody clears the link by hand."""
    from app.services import portfolio, work

    m = _engagement_with_milestone(client, "Atlas", due=_days_ahead(30))
    dropped = work.create_task("dropped", actor="tester")["id"]
    waits = work.create_task("waits", milestone_id=m["id"], actor="tester")["id"]
    work.update_task(waits, waiting_on=f"task:{dropped}", actor="tester")
    assert "waiting on" in str(portfolio.engagement_health()[0]["receipts"])
    work.update_task(dropped, status="void", actor="tester")
    assert portfolio.engagement_health()[0]["receipts"] == []


def test_health_quotes_an_overdue_crew_milestone_to_its_crew_only(fresh_db):
    """Each receipt quotes a title, so it takes the reader's own tier: the crew
    sees why the engagement is yellow, and the readout, with no reader, does
    not name the row."""
    from app.services import crews, engagements, portfolio, scope, users, work

    for name in ("ava", "bo"):
        users.ensure_user(name)
    crew = crews.create_crew("Platform", actor="ava")["id"]
    engagements.create_engagement("Atlas", actor="ava")
    work.create_milestone(
        "crew cutover",
        project="Atlas",
        due_date="2026-01-01",
        actor="ava",
        visibility="crew",
        crew_id=crew,
    )
    for viewer, shown in (
        (scope.Viewer("ava", True), True),
        (scope.Viewer("bo", True), False),
        (scope.NOBODY, False),
    ):
        receipts = str(portfolio.engagement_health(viewer)[0]["receipts"])
        assert ("crew cutover" in receipts) is shown, viewer.name


def test_health_ages_work_from_team_midnight(client, fresh_db, monkeypatch):
    """updated_at is a UTC instant. Compared with a bare date, work that has
    waited the full time in New York reads as fresh. Compared by its first ten
    characters, work from after the cutoff reads as silent."""
    from datetime import date, time
    from zoneinfo import ZoneInfo

    from app import config
    from app.services import portfolio, work
    from app.services.slas import SILENCE_DAYS, STALE_WIP_DAYS

    zone = ZoneInfo("America/New_York")
    monkeypatch.setattr(config, "TZ", zone)
    as_of = date(2026, 8, 20)
    m = _engagement_with_milestone(client, "Atlas", due="2026-12-01")
    tid = work.create_task("wip", milestone_id=m["id"], actor="tester")["id"]
    work.update_task(tid, status="in_progress", actor="tester")

    def receipts(days: int, hours: int) -> str:
        midnight = datetime.combine(as_of - timedelta(days=days), time(), zone)
        moved = (midnight + timedelta(hours=hours)).astimezone(UTC).isoformat(timespec="seconds")
        fresh_db.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (moved, tid))
        return " ".join(portfolio.engagement_health(as_of=as_of)[0]["receipts"])

    assert "in progress >" in receipts(STALE_WIP_DAYS, -2)
    assert "in progress >" not in receipts(STALE_WIP_DAYS, 1)
    day = (as_of - timedelta(days=SILENCE_DAYS + 1)).isoformat()
    assert f"no task activity since {day}" in receipts(SILENCE_DAYS, -2)
    assert "no task activity" not in receipts(SILENCE_DAYS, 1)


def test_the_flow_numbers_use_team_days(fresh_db, monkeypatch):
    """Sunday evening in New York is Monday in UTC. Counted there, a finished
    task moves to the next week's bar, unplanned work reads as carried over,
    and stale work reads as fresh."""
    from datetime import date
    from zoneinfo import ZoneInfo

    from app import config
    from app.services import portfolio, work

    monkeypatch.setattr(config, "TZ", ZoneInfo("America/New_York"))
    monkeypatch.setattr(fresh_db, "today", lambda: date(2026, 8, 12))
    done = work.create_task("sunday evening", actor="tester")["id"]
    work.update_task(done, status="done", actor="tester")
    fresh_db.execute(
        "UPDATE tasks SET created_at = '2026-08-05T15:00:00+00:00',"
        " completed_at = '2026-08-10T01:00:00+00:00' WHERE id = ?",
        (done,),
    )
    stale = work.create_task("old wip", actor="tester")["id"]
    work.update_task(stale, status="in_progress", actor="tester")
    # 22:00 on the 4th in New York, and the cutoff is midnight on the 5th
    fresh_db.execute(
        "UPDATE tasks SET updated_at = '2026-08-05T02:00:00+00:00' WHERE id = ?", (stale,)
    )

    flow = portfolio.flow_metrics()
    assert flow["throughput_by_week"] == {"2026-W32": 1}
    assert flow["interrupts"]["unplanned"] == 1
    assert flow["interrupts"]["carried_over"] == 0
    assert [t["id"] for t in flow["stale_wip"]] == [stale]


def test_the_forecast_names_no_scoped_milestone_and_no_scoped_wait(fresh_db):
    """Every teammate reads this list, and the daily job stores it. A private
    task can link to a workspace milestone, so its wait takes its own filter."""
    from app.services import blockers, engagements, portfolio, work

    engagements.create_engagement("Atlas", actor="ava")
    shown = work.create_milestone("open", project="Atlas", due_date="2030-01-01", actor="ava")["id"]
    work.create_milestone(
        "hidden", project="Atlas", due_date="2030-01-01", actor="ava", visibility="private"
    )
    blocker = blockers.raise_blocker("vendor", owner="ava", actor="ava")["id"]
    task = work.create_task("mine", milestone_id=shown, actor="ava", visibility="private")["id"]
    work.update_task(task, waiting_on=f"blocker:{blocker}", actor="ava")

    forecasts = portfolio.slip_forecast()["forecasts"]
    assert [(f["milestone_id"], f["waiting_on"]) for f in forecasts] == [(shown, [])]


def test_slip_counts_team_days(client, fresh_db, monkeypatch):
    """A milestone finished at 21:00 in New York on its due date is on time.
    date_trunc ran in UTC, where it was already the next day, so it counted
    one day late, and disagreed with the insights rule that uses local_day."""
    from zoneinfo import ZoneInfo

    from app import config
    from app.services import portfolio

    monkeypatch.setattr(config, "TZ", ZoneInfo("America/New_York"))
    m = _engagement_with_milestone(client, "OnTime", due="2026-09-10")
    fresh_db.execute(
        "UPDATE milestones SET status = 'done', completed_at = '2026-09-11T01:00:00+00:00'"
        " WHERE id = ?",
        (m["id"],),
    )
    assert portfolio.slip_forecast()["basis"]["median_slip_days"] == 0.0
