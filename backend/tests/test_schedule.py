"""Calendar events: cancel deindexes, agent cancels are always proposals, and bad legacy rows never break the feed."""

import pytest
from conftest import _strong


def test_cancel_event_deindexes_and_404s_on_missing(client):
    from app.services import schedule, search

    e = schedule.schedule_event("Quarterly offsite kickoff", "2026-08-01T10:00")
    assert any(h["entity"] == "event" for h in search.search("offsite"))

    assert client.delete(f"/api/events/{e['id']}").json()["cancelled"] is True
    assert [h for h in search.search("offsite") if h["entity"] == "event"] == []
    assert client.delete(f"/api/events/{e['id']}").status_code == 404


def test_a_cancel_that_cannot_deindex_keeps_the_event(client, fresh_db, monkeypatch):
    """The row delete and the index delete are one transaction. Split, the
    text of a cancelled event stays in the search index and in every backup,
    and nobody can cancel it again."""
    from app.services import schedule, search

    eid = schedule.schedule_event("Quarterly offsite", "2026-08-01T10:00")["id"]

    def boom(*_a, **_k):
        raise RuntimeError("index backend down")

    monkeypatch.setattr(search, "deindex_record", boom)
    with pytest.raises(RuntimeError):
        schedule.cancel_event(eid, actor="tester")
    assert fresh_db.query_one("SELECT id FROM events WHERE id = ?", (eid,))


def test_event_cancel_is_always_a_proposal(client, fresh_db, monkeypatch):
    import json as j

    from app import config
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.services import schedule, users
    from app.tools.schedule import cancel_event as cancel_tool

    monkeypatch.setattr(config, "AGENT_REVIEW", False)  # ALWAYS_REVIEW must not care
    users.ensure_user("scout", kind="agent")
    e = schedule.schedule_event("standup sync", "2026-08-10T10:00")
    token = set_agent_identity("scout")
    try:
        out = j.loads(cancel_tool(event_id=e["id"]))
    finally:
        reset_agent_identity(token)
    assert out.get("note") == "queued for human review"
    assert fresh_db.query_one("SELECT id FROM events WHERE id = ?", (e["id"],))
    # the reviewer sees what would be destroyed
    diff = client.get(f"/api/review/{out['id']}/diff").json()["diff"]
    assert diff["current"]["title"] == "standup sync"
    r = client.post(f"/api/review/{out['id']}/approve", json={}, headers=_strong(client))
    assert r.json()["status"] == "approved"
    assert not fresh_db.query_one("SELECT id FROM events WHERE id = ?", (e["id"],))


def test_doomed_event_cancel_proposal_auto_rejects(client, fresh_db, monkeypatch):
    import json as j

    from app import config
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.services import schedule, users
    from app.tools.schedule import cancel_event as cancel_tool

    monkeypatch.setattr(config, "AGENT_REVIEW", True)
    users.ensure_user("scout", kind="agent")
    e = schedule.schedule_event("doomed", "2026-08-11T10:00")
    token = set_agent_identity("scout")
    try:
        out = j.loads(cancel_tool(event_id=e["id"]))
    finally:
        reset_agent_identity(token)
    schedule.cancel_event(e["id"], actor="mira")  # REST got there first
    r = client.post(f"/api/review/{out['id']}/approve", json={}, headers=_strong(client))
    assert r.status_code == 400 and "auto-rejected" in r.json()["detail"]
    row = fresh_db.query_one(
        "SELECT status, review_note FROM pending_changes WHERE id = ?", (out["id"],)
    )
    assert row["status"] == "rejected" and "target vanished" in row["review_note"]


def test_events_from_date_filter(client):
    client.post("/api/events", json={"title": "past sync", "starts_at": "2020-01-01T10:00"})
    client.post("/api/events", json={"title": "future sync", "starts_at": "2099-01-01T10:00"})
    all_titles = [e["title"] for e in client.get("/api/events").json()]
    assert {"past sync", "future sync"} <= set(all_titles)
    upcoming = [
        e["title"] for e in client.get("/api/events", params={"from_date": "2098-12-31"}).json()
    ]
    assert upcoming == ["future sync"]


def test_dates_are_validated_and_ics_survives_bad_legacy_rows(client, fresh_db):
    from app.services import engagements, promises, users, work

    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        work.create_task(title="t", due_date="soon")
    with pytest.raises(ValueError, match="real date"):
        work.create_milestone("m", due_date="2026-02-31")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        promises.add_promise("p", due_date="07/30/2026")
    users.ensure_user("mira")
    e = engagements.create_engagement("Dated")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        engagements.allocate("mira", e["id"], 50, starts_on="tomorrow")
    # clear sentinel still passes
    t = work.create_task(title="ok", due_date="2026-08-01")
    work.update_task(t["id"], due_date="-", actor="mira")
    # a bad date already in the DB (pre-validation rows) must not sink the feed
    fresh_db.execute(
        "INSERT INTO promises (promise, due_date, status, audience, created_by,"
        " created_at, updated_at) VALUES ('legacy', 'soon', 'open', 'external', 'mira', ?, ?)",
        (fresh_db.now(), fresh_db.now()),
    )
    feed = client.get("/api/calendar.ics").text
    assert "soon" not in feed and feed.rstrip().endswith("END:VCALENDAR")


# the team zone: input is team wall time, storage is UTC, output is local


def _team_zone(monkeypatch, name):
    from zoneinfo import ZoneInfo

    from app import config

    monkeypatch.setattr(config, "TZ", ZoneInfo(name))


def test_a_start_without_an_offset_is_team_wall_time(client, fresh_db, monkeypatch):
    """The dashboard's datetime-local field, playbook rituals, and the agent
    tool all send a naive time and mean the team's clock. Stored as typed, it
    read as UTC everywhere that converts (the day window, the outcome ask)."""
    from app.services import schedule

    _team_zone(monkeypatch, "America/New_York")
    naive = schedule.schedule_event("Standup", "2026-09-23T09:00")
    offset = schedule.schedule_event("Review", "2026-09-23T09:00-04:00")
    assert naive["starts_at"] == offset["starts_at"] == "2026-09-23T13:00"


def test_event_rows_carry_the_team_wall_time(client, fresh_db, monkeypatch):
    from app.services import schedule

    _team_zone(monkeypatch, "America/New_York")
    schedule.schedule_event("Standup", "2026-09-23T09:00", "2026-09-23T09:30")
    schedule.schedule_event("Offsite", "2026-09-24")
    rows = {r["title"]: r for r in client.get("/api/events").json()}
    assert rows["Standup"]["starts_local"] == "2026-09-23T09:00"
    assert rows["Standup"]["ends_local"] == "2026-09-23T09:30"
    assert rows["Offsite"]["starts_local"] == "2026-09-24"


def test_the_digest_prints_event_times_on_the_team_clock(client, fresh_db, monkeypatch):
    from datetime import UTC, datetime, time
    from zoneinfo import ZoneInfo

    from app import db
    from app.services import digest, schedule

    _team_zone(monkeypatch, "America/New_York")
    # The offset comes from the zone for today: a fixed -04:00 is 08:00 on the
    # team clock from November to March, and the test fails all winter.
    start = datetime.combine(db.today(), time(9), ZoneInfo("America/New_York"))
    stored = start.astimezone(UTC).strftime("%H:%M")
    schedule.schedule_event("Standup", start.isoformat())
    text = digest.build_digest()
    line = next(x for x in text.splitlines() if "Standup" in x)
    # printed raw, the team reads a 09:00 meeting at its stored UTC hour
    assert "09:00" in line and stored not in line


@pytest.mark.parametrize("zone", ["UTC", "America/Los_Angeles", "Asia/Tokyo"])
def test_an_all_day_event_is_listed_on_its_own_day_only(client, fresh_db, monkeypatch, zone):
    """A date-only row sorts before every timestamp of its own day, so a
    window of timestamps dropped it at and west of UTC, and in the west it
    admitted tomorrow's all-day event instead."""
    from datetime import timedelta

    from app import db
    from app.services import schedule

    _team_zone(monkeypatch, zone)
    today = db.today()
    schedule.schedule_event("Offsite today", today.isoformat())
    schedule.schedule_event("Offsite tomorrow", (today + timedelta(days=1)).isoformat())
    schedule.schedule_event("Offsite yesterday", (today - timedelta(days=1)).isoformat())
    assert [e["title"] for e in schedule.team_day_events(today)] == ["Offsite today"]


def test_the_ics_feed_marks_timed_events_as_utc_and_stamps_them(client, fresh_db, monkeypatch):
    """A time without Z is floating: every calendar client shows it at that
    wall time in ITS OWN zone, so two readers see one meeting at two hours."""
    from datetime import UTC, datetime, time, timedelta
    from zoneinfo import ZoneInfo

    from app.services import schedule

    _team_zone(monkeypatch, "America/New_York")
    # The feed drops an event more than ICS_LOOKBACK_DAYS old.
    day = fresh_db.today() + timedelta(days=1)
    schedule.schedule_event("Standup", f"{day}T09:00")
    starts = datetime.combine(day, time(9), ZoneInfo("America/New_York")).astimezone(UTC)
    body = client.get("/api/calendar.ics").text
    assert f"DTSTART:{starts:%Y%m%dT%H%M%SZ}" in body
    events = body.split("BEGIN:VEVENT")[1:]
    assert events and all("DTSTAMP:" in e for e in events)


@pytest.mark.parametrize("ends_at", ["2026-09-23T09:00", "2026-09-23"])
def test_the_ics_feed_leaves_out_an_end_a_client_cannot_place(client, fresh_db, ends_at):
    """Rows older than the write check can hold an end before the start or of
    the other kind. A calendar client drops or misplaces that event."""
    from datetime import timedelta

    from app.services import schedule

    day = fresh_db.today() + timedelta(days=1)
    eid = schedule.schedule_event("legacy sync", f"{day}T10:00")["id"]
    fresh_db.execute(
        "UPDATE events SET ends_at = ? WHERE id = ?",
        (ends_at.replace("2026-09-23", day.isoformat()), eid),
    )
    body = client.get("/api/calendar.ics").text
    assert "SUMMARY:legacy sync" in body and "DTEND" not in body


def test_a_crew_event_stays_out_of_the_digest(fresh_db):
    """The digest goes to the whole roster, so its list of today's events
    carries workspace rows only."""
    from app.services import crews, digest, schedule, users

    users.ensure_user("ava")
    crew = crews.create_crew("Platform", actor="ava")["id"]
    today = fresh_db.today().isoformat()
    schedule.schedule_event("Team lunch", today, actor="ava")
    schedule.schedule_event("ZZCREWZZ", today, actor="ava", visibility="crew", crew_id=crew)
    text = digest.build_digest()
    assert "Team lunch" in text and "ZZCREWZZ" not in text


def test_the_ics_feed_keeps_upcoming_events_behind_a_long_history(client, fresh_db):
    from datetime import timedelta

    from app import db

    old = db.today() - timedelta(days=400)
    for i in range(510):
        db.execute(
            "INSERT INTO events (title, starts_at, origin, created_by, created_at, visibility)"
            " VALUES (?, ?, 'human', 'tester', ?, 'workspace')",
            (f"old {i}", (old + timedelta(hours=i)).isoformat(), db.now()),
        )
    client.post(
        "/api/events",
        json={
            "title": "Next week kickoff",
            "starts_at": (db.today() + timedelta(days=7)).isoformat(),
        },
    )
    assert "Next week kickoff" in client.get("/api/calendar.ics").text


@pytest.mark.parametrize(
    "starts, ends",
    [("2026-09-23T10:00", "2026-09-23T09:00"), ("2026-09-23", "2026-09-23T17:00")],
)
def test_an_end_before_the_start_or_of_another_kind_is_refused(client, fresh_db, starts, ends):
    r = client.post("/api/events", json={"title": "Bad", "starts_at": starts, "ends_at": ends})
    assert r.status_code == 400


def test_an_event_year_outside_four_digits_is_refused_so_the_list_keeps_answering(
    client, fresh_db, monkeypatch
):
    """strftime %Y does not zero-pad a year under 1000 on glibc, so a typo
    like 0026 stored as '26-10-20T15:00' - a value fromisoformat refuses, and
    every reader converts (db.local_wall). One such row made GET /api/events
    answer 400 for every person. At the other edge, astimezone overflows past
    year 9999 in any zone west of UTC, which was a 500."""
    r = client.post("/api/events", json={"title": "typo", "starts_at": "0026-10-20T15:00"})
    assert r.status_code == 400
    assert client.get("/api/events").status_code == 200
    _team_zone(monkeypatch, "America/New_York")
    r = client.post("/api/events", json={"title": "far", "starts_at": "9999-12-31T23:59"})
    assert r.status_code == 400
    assert client.get("/api/events").status_code == 200


@pytest.mark.parametrize(
    ("zone", "in_day", "before"),
    [
        ("America/Los_Angeles", "2026-10-01T00:30", "2026-09-30T18:00"),
        ("Asia/Tokyo", "2026-10-01T08:00", "2026-09-30T23:30"),
    ],
)
def test_from_date_is_a_day_on_the_teams_clock(fresh_db, monkeypatch, zone, in_day, before):
    """starts_at is UTC. Compared with the date as text, a list from 1 October
    loses that morning east of UTC, and shows the evening before west of it."""
    from app.services import schedule

    _team_zone(monkeypatch, zone)
    for title, start in (
        ("in", in_day),
        ("before", before),
        ("all day", "2026-10-01"),
        ("day before", "2026-09-30"),
    ):
        schedule.schedule_event(title, start, actor="ava")
    assert {e["title"] for e in schedule.list_events("2026-10-01")} == {"in", "all day"}
    # A time is on the team's clock too, as in starts_at. An event with no time
    # lasts the whole day, so it is not over yet.
    assert {e["title"] for e in schedule.list_events(in_day)} == {"in", "all day"}


def test_a_bad_time_part_on_from_date_is_refused(fresh_db):
    """The prefix check accepted any tail: "2026-10-01T99" compared as a
    string and answered [] as if nothing was planned."""
    from app.services import schedule

    with pytest.raises(ValueError, match="real date"):
        schedule.list_events(from_date="2026-10-01T99")
    assert schedule.list_events(from_date="2026-10-01T09:00") == []
    with pytest.raises(ValueError, match="offset"):
        schedule.list_events(from_date="2026-10-01T09:00+02:00")
