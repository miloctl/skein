"""Capacity: allocations, absences, window awareness, and the what-if projection."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest


def _utc_today():
    return datetime.now(UTC).date()


def test_listing_engagements_does_not_scale_queries_with_engagements(fresh_db, monkeypatch):
    """list_engagements ran one allocations lookup PER engagement, up to its
    200-row cap, against a table that carried no index at all. Counting queries
    rather than timing them: a reintroduced loop fails here on a 5-row fixture,
    where a timing assertion would need thousands of rows to be visible."""
    from app import db
    from app.services import engagements

    for i in range(5):
        e = engagements.create_engagement(f"eng-{i}", actor="ava")
        engagements.allocate("ava", e["id"], 20, actor="ava")

    seen: list[str] = []
    real = db.query
    monkeypatch.setattr(
        db, "query", lambda sql, params=(): (seen.append(sql), real(sql, params))[1]
    )
    out = engagements.list_engagements()

    assert len(out) == 5
    assert all(len(e["allocations"]) == 1 for e in out), "allocations must still be attached"
    allocation_reads = [s for s in seen if "FROM allocations" in s]
    assert len(allocation_reads) == 1, (
        f"{len(allocation_reads)} allocations queries for 5 engagements - the N+1 is back"
    )


def test_capacity_and_conflicts_ignore_out_of_window_allocations(fresh_db):
    from app.services import engagements, portfolio, users

    users.ensure_user("alice")
    a = engagements.create_engagement("Alpha")
    b = engagements.create_engagement("Beta")
    yesterday = (_utc_today() - timedelta(days=1)).isoformat()
    engagements.allocate("alice", a["id"], 80)
    engagements.allocate("alice", b["id"], 40, ends_on=yesterday)  # window closed

    cap = engagements.capacity()
    assert cap[0]["person"] == "alice" and cap[0]["total_percent"] == 80
    assert portfolio.allocation_conflicts() == []  # capacity and conflicts agree

    engagements.allocate("alice", b["id"], 40, starts_on=yesterday)  # covers today
    assert engagements.capacity()[0]["total_percent"] == 120
    assert portfolio.allocation_conflicts()[0]["person"] == "alice"


def test_a_private_engagement_takes_no_staffing_change_from_an_outsider(fresh_db):
    """Ids are sequential integers. A refusal that differs from the one for an
    absent row tells a caller which private engagements exist, and no refusal
    lets them delete its staffing."""
    from app.services import engagements, users

    for name in ("ava", "bo"):
        users.ensure_user(name)
    hidden = engagements.create_engagement("Quiet", actor="ava", visibility="private")["id"]
    staffed = engagements.allocate("ava", hidden, 50, actor="ava")["id"]

    with pytest.raises(fresh_db.NotFound, match=rf"^no engagement #{hidden}$"):
        engagements.allocate("bo", hidden, 50, actor="bo")
    with pytest.raises(fresh_db.NotFound, match=rf"^no allocation #{staffed}$"):
        engagements.deallocate(staffed, actor="bo")
    assert [r["id"] for r in fresh_db.query("SELECT id FROM allocations")] == [staffed]


def test_deallocate_removes_row_and_missing_id_404s(client):
    from app.services import engagements, users

    users.ensure_user("bo")
    users.ensure_user("cy")
    e = engagements.create_engagement("Gamma")
    aid = engagements.allocate("bo", e["id"], 50)["id"]
    engagements.allocate("cy", e["id"], 30)
    assert len(engagements.list_allocations(e["id"])) == 2

    out = client.delete(f"/api/allocations/{aid}").json()
    assert out["deleted"] is True
    left = engagements.list_allocations(e["id"])
    assert [r["person"] for r in left] == ["cy"]
    assert client.delete(f"/api/allocations/{aid}").status_code == 404

    with pytest.raises(ValueError, match="no allocation"):
        engagements.deallocate(9999)


def test_absences_shape_capacity_and_week_draft(client, fresh_db, pinned_clock):
    from datetime import timedelta

    from app.services import absences, engagements, users, weekly, work

    users.ensure_user("dana")
    e = engagements.create_engagement("Staffed", actor="mira")
    engagements.allocate("dana", e["id"], percent=80, actor="mira")
    # the clock capacity() and draft_plan read, held: a live one crosses into
    # the next week, and local date.today() drifts a day at the UTC boundary
    today = pinned_clock.date()
    # anchor to the week's Monday: run on a Friday, today-1..today+7 covers
    # too few weekdays of THIS week to trip the >= 3 skip threshold
    monday_anchor = today - timedelta(days=today.weekday())
    absences.add_absence(
        "dana",
        monday_anchor.isoformat(),
        (monday_anchor + timedelta(days=6)).isoformat(),
        actor="mira",
    )
    cap = client.get("/api/capacity").json()
    row = next(c for c in cap if c["person"] == "dana")
    # mira filed it: the window is dana's, the roster sees the dates only
    assert row["away"] == "away"
    # week draft skips someone away most of the week
    work.create_task(title="never plan me", assignee="dana", actor="mira")
    monday = today - timedelta(days=today.weekday())
    week = f"{monday.isocalendar().year}-W{monday.isocalendar().week:02d}"
    draft = weekly.draft_plan(week)
    assert all(i["assignee"] != "dana" for i in draft["items"])
    assert any(s["person"] == "dana" for s in draft["skipped_absent"])


def test_absence_validation_and_delete(client, fresh_db):
    from app.services import users

    users.ensure_user("dana")
    r = client.post(
        "/api/absences",
        json={"person": "dana", "starts_on": "2026-08-10", "ends_on": "2026-08-01"},
    )
    assert r.status_code == 400
    ok = client.post(
        "/api/absences",
        json={"person": "dana", "starts_on": "2026-08-01", "ends_on": "2026-08-10"},
    ).json()
    assert client.delete(f"/api/absences/{ok['id']}").json()["deleted"] is True
    assert client.delete(f"/api/absences/{ok['id']}").status_code == 404


def test_agent_absence_is_always_a_proposal(fresh_db, monkeypatch):
    import json as j

    from app import config
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.services import users
    from app.tools.portfolio import add_absence as absence_tool

    monkeypatch.setattr(config, "AGENT_REVIEW", False)
    users.ensure_user("scout", kind="agent")
    token = set_agent_identity("scout")
    try:
        out = j.loads(absence_tool(person="mira", starts_on="2026-08-10", ends_on="2026-08-12"))
    finally:
        reset_agent_identity(token)
    assert out.get("note") == "queued for human review"
    assert not fresh_db.query_one("SELECT id FROM absences")


def test_allocation_and_absence_refuse_team_and_ghosts(fresh_db):
    from app.services import absences, engagements, users

    users.ensure_user("mira")
    e = engagements.create_engagement("Ghosts")
    with pytest.raises(ValueError, match="not an active teammate"):
        engagements.allocate("team", e["id"], 50, actor="mira")
    with pytest.raises(ValueError, match="not an active teammate"):
        absences.add_absence("gohst", "2026-08-10", "2026-08-11", actor="mira")
    absences.add_absence("MIRA", "2026-08-10", "2026-08-11", actor="tester")
    row = fresh_db.query_one("SELECT person FROM absences")
    assert row["person"] == "mira"  # canonicalized


def test_allocation_conflicts(client):
    from app.services import users

    users.ensure_user("dana")
    e1 = client.post("/api/engagements", json={"name": "One"}).json()
    e2 = client.post("/api/engagements", json={"name": "Two"}).json()
    client.post(f"/api/engagements/{e1['id']}/allocate", json={"person": "dana", "percent": 80})
    client.post(f"/api/engagements/{e2['id']}/allocate", json={"person": "dana", "percent": 50})
    conflicts = client.get("/api/portfolio/conflicts").json()
    assert conflicts[0]["person"] == "dana"
    assert conflicts[0]["total_percent"] == 130


def test_what_if_projection(client):
    from app.services import users

    users.ensure_user("dana")
    users.ensure_user("lee")
    e = client.post("/api/engagements", json={"name": "Busy"}).json()
    client.post(f"/api/engagements/{e['id']}/allocate", json={"person": "dana", "percent": 80})
    req = client.post("/api/intake", json={"title": "new ask"}).json()
    out = client.post(
        f"/api/intake/{req['id']}/what-if", json={"people": ["dana", "lee"], "percent": 50}
    ).json()
    dana = next(p for p in out["projection"] if p["person"] == "dana")
    assert dana["projected_percent"] == 130 and dana["overcommitted"]
    lee = next(p for p in out["projection"] if p["person"] == "lee")
    assert lee["projected_percent"] == 50 and not lee["overcommitted"]
    assert client.post("/api/intake/999999/what-if", json={"people": ["x"]}).status_code == 404


def test_what_if_ignores_expired_allocations(client):
    from app.services import users

    # allocate refuses a name that is not on the roster, and a refused
    # allocation reads as 0% whether or not what-if filters by date
    users.ensure_user("zoe")

    def allocate(name, **window):
        e = client.post("/api/engagements", json={"name": name}).json()
        r = client.post(
            f"/api/engagements/{e['id']}/allocate",
            json={"person": "zoe", "percent": 80, **window},
        )
        assert r.status_code == 200, r.text

    def current():
        req = client.post("/api/intake", json={"title": "new"}).json()
        out = client.post(
            f"/api/intake/{req['id']}/what-if", json={"people": ["zoe"], "percent": 50}
        ).json()
        return out["projection"][0]

    allocate("Old", starts_on="2025-01-01", ends_on="2025-06-30")
    zoe = current()
    assert zoe["current_percent"] == 0 and not zoe["overcommitted"]
    allocate("Live")
    zoe = current()
    assert zoe["current_percent"] == 80 and zoe["overcommitted"]


def _viewer(name):
    from app.services import scope

    return scope.Viewer(name, True)


def test_what_if_answers_whoever_can_read_the_request(fresh_db):
    """The intake list shows a crew request to its crew, so what-if must find
    it for them. For everybody else it does not exist."""
    from app.services import crews, intake, portfolio, users

    for name in ("ava", "bob"):
        users.ensure_user(name)
    crew = crews.create_crew("Platform", actor="ava")["id"]
    request = intake.submit_request("Quiet ask", actor="ava", visibility="crew", crew_id=crew)["id"]
    assert portfolio.what_if(request, ["ava"], viewer=_viewer("ava"))["request"]["id"] == request
    with pytest.raises(fresh_db.NotFound):
        portfolio.what_if(request, ["ava"], viewer=_viewer("bob"))


def test_what_if_shows_the_nearest_window_and_hides_what_kind_it_is(fresh_db):
    """If only hidden PTO showed as "away", the word would say which hidden
    windows are PTO. A later window must not cover the one that comes first."""
    from app.services import absences, intake, portfolio, users

    for name in ("ava", "bob"):
        users.ensure_user(name)
    near, far = ((fresh_db.today() + timedelta(days=n)).isoformat() for n in (3, 30))
    for day in (far, near):
        absences.add_absence("ava", day, day, "focus", actor="ava", dates_shared=True)
        absences.add_absence("bob", day, day, "pto", actor="bob", visibility="workspace")
    request = intake.submit_request("Need hands", actor="bob")["id"]
    shown = [
        p["upcoming_absence"] for p in portfolio.what_if(request, ["ava", "bob"])["projection"]
    ]
    assert shown == [f"away {near}..{near}", f"pto {near}..{near}"]


def test_time_away_reaches_the_team_as_far_as_its_person_chose(client, fresh_db, monkeypatch):
    """A private window's dates reached capacity, planning, the weekly draft
    and staffing what-ifs although nobody chose to share them."""
    from datetime import timedelta

    from conftest import _strong, _turn

    from app import config, db
    from app.services import absences, intake, portfolio, users, weekly, work
    from app.tools.portfolio import add_absence as absence_tool

    for name in ("ava", "bob", "cy", "mira"):
        users.ensure_user(name)
    monday = db.today() - timedelta(days=db.today().weekday())
    window = {"starts_on": monday.isoformat(), "ends_on": (monday + timedelta(days=6)).isoformat()}
    headers = {name: _strong(client, name) for name in ("ava", "bob", "cy")}
    for name, extra in (
        ("ava", {}),
        ("bob", {"share_dates": True}),
        ("cy", {"visibility": "workspace"}),
    ):
        body = {"person": name, **window, "note": f"ZZ{name}ZZ", **extra}
        assert client.post("/api/absences", json=body, headers=headers[name]).status_code == 200
        work.create_task(title=f"work for {name}", assignee=name, actor="mira")
    # a teammate's window takes no tier from the form: it is theirs, with
    # the dates shared, and they are told (absences.add_absence)
    body = {"person": "mira", **window}
    teammate = client.post("/api/absences", json=body, headers=headers["ava"]).json()
    assert fresh_db.query_one(
        "SELECT visibility, dates_shared FROM absences WHERE id = ?", (teammate["id"],)
    ) == {"visibility": "private", "dates_shared": True}

    assert absences.away_today() == {"bob": "away", "cy": "pto", "mira": "away"}
    week = f"{monday.isocalendar().year}-W{monday.isocalendar().week:02d}"
    skipped = {s["person"] for s in weekly.draft_plan(week)["skipped_absent"]}
    assert skipped == {"bob", "cy", "mira"}
    away = {a["person"]: a["kind"] for a in portfolio.capacity_ahead(1, _viewer("dana"))[0]["away"]}
    assert away == {"bob": "away", "cy": "pto", "mira": "away"}
    request = intake.submit_request("Need hands", actor="mira")
    projection = {
        p["person"]: p["upcoming_absence"]
        for p in portfolio.what_if(request["id"], ["ava", "bob", "cy"], 20)["projection"]
    }
    assert projection["ava"] == "" and projection["bob"].startswith("away ")
    assert projection["cy"].startswith("pto ")
    assert "ZZavaZZ" not in client.get("/api/absences", headers=headers["bob"]).text

    # only the person away widens a window, and never twice to the same place
    mine = fresh_db.query_one("SELECT id FROM absences WHERE person = 'ava'")["id"]
    share = f"/api/absences/{mine}/share"
    assert (
        client.post(share, json={"team_sees": "dates"}, headers=headers["bob"]).status_code == 404
    )
    assert (
        client.post(share, json={"team_sees": "dates"}, headers=headers["ava"]).status_code == 200
    )
    assert (
        client.post(share, json={"team_sees": "dates"}, headers=headers["ava"]).status_code == 400
    )
    assert absences.away_today()["ava"] == "away"
    assert (
        client.post(share, json={"team_sees": "details"}, headers=headers["ava"]).status_code == 200
    )
    assert absences.away_today()["ava"] == "pto"

    # the agent tool files the requester's own window at the narrowest tier
    monkeypatch.setattr(config, "AGENT_REVIEW", True)
    with _turn("bob"):
        filed = json.loads(absence_tool(person="bob", **window, kind="focus"))
    approved = client.post(f"/api/review/{filed['id']}/approve", json={}, headers=headers["bob"])
    assert approved.status_code == 200
    row = fresh_db.query_one("SELECT visibility, dates_shared FROM absences WHERE kind = 'focus'")
    assert row == {"visibility": "private", "dates_shared": False}


def test_an_agents_only_me_window_is_its_persons_to_judge(client, fresh_db, monkeypatch):
    """Under separated duties, approver groups or a weak requester, an "only
    me" window went to the team review: nobody could approve it, and every
    teammate's notice quoted its kind and dates."""
    from conftest import _strong, _turn

    from app import config
    from app.extensions import PolicyDecision, PolicyEffect
    from app.extensions.policy import PolicyEngine, reset_policy_engine, set_policy_engine
    from app.services import review, users
    from app.tools.portfolio import add_absence as absence_tool

    monkeypatch.setattr(config, "AGENT_REVIEW", True)
    monkeypatch.setattr(config, "REVIEW_SEPARATION", True)
    for name in ("ava", "bob"):
        users.ensure_user(name)
    window = {"starts_on": "2026-10-05", "ends_on": "2026-10-09"}

    def filed(person, strong=True, **args):
        with _turn("ava", strong=strong):
            return json.loads(absence_tool(person=person, kind="focus", **window, **args))

    engine = set_policy_engine(
        PolicyEngine(
            (lambda request: PolicyDecision(PolicyEffect.REVIEW, approver_groups=("leads",)),)
        )
    )
    try:
        own = filed("ava")
    finally:
        reset_policy_engine(engine)
    row = fresh_db.query_one("SELECT * FROM pending_changes WHERE id = ?", (own["id"],))
    assert (row["review_visibility"], row["review_owner"]) == ("private", "ava")
    assert "focus" not in json.dumps(fresh_db.query("SELECT message FROM notifications"))
    approved = client.post(
        f"/api/review/{own['id']}/approve", json={}, headers=_strong(client, "ava")
    )
    assert approved.status_code == 200
    # a teammate's window is theirs with the dates shared; "only me" for it
    # is refused here, not left pending forever at apply
    assert "error" in filed("bob", team_sees="nothing")
    teammate = filed("bob")
    assert "error" not in teammate, teammate
    payload = json.loads(
        fresh_db.query_one("SELECT payload FROM pending_changes WHERE id = ?", (teammate["id"],))[
            "payload"
        ]
    )
    assert (payload["visibility"], payload.get("dates_shared")) == ("private", True)
    # a weak requester reads no private row
    weak = filed("ava", strong=False)
    assert (
        json.loads(
            fresh_db.query_one("SELECT payload FROM pending_changes WHERE id = ?", (weak["id"],))[
                "payload"
            ]
        )["visibility"]
        == "workspace"
    )
    # a workspace review of a private window (another producer, or one filed
    # before the gate routed these) quotes its summary to nobody
    review.propose_change(
        "absence",
        "create",
        {"person": "ava", **window, "kind": "oncall", "visibility": "private"},
        summary="ZZNOTICEZZ",
        actor="scout",
        requested_by="ava",
    )
    assert "ZZNOTICEZZ" not in json.dumps(fresh_db.query("SELECT message FROM notifications"))
    # a proposal filed before the tool named a tier keeps the roster default
    legacy = review.propose_change(
        "absence",
        "create",
        {"person": "ava", **window, "kind": "pto"},
        actor="scout",
        requested_by="ava",
    )
    monkeypatch.setattr(config, "REVIEW_SEPARATION", False)
    client.post(f"/api/review/{legacy['id']}/approve", json={}, headers=_strong(client, "bob"))
    assert (
        fresh_db.query_one("SELECT visibility FROM absences WHERE kind = 'pto'")["visibility"]
        == "workspace"
    )


def test_time_away_filed_for_a_teammate_is_theirs_with_the_dates_shared(fresh_db):
    """A window about someone else landed at the workspace tier with no
    choice by the person away, who was not told. Now it is theirs, planning
    still counts the dates, and they hear about it."""
    from app.services import absences, users

    for name in ("mira", "lead"):
        users.ensure_user(name)
    out = absences.add_absence("mira", "2026-08-10", "2026-08-11", note="dentist", actor="lead")
    row = fresh_db.query_one(
        "SELECT visibility, dates_shared FROM absences WHERE id = ?", (out["id"],)
    )
    assert row == {"visibility": "private", "dates_shared": True}
    told = fresh_db.query_one("SELECT message FROM notifications WHERE \"user\" = 'mira'")
    assert "lead recorded time away for you" in told["message"]
    assert absences.weekday_overlap("mira", date(2026, 8, 10))


def test_a_hidden_kind_counts_as_a_day_away(fresh_db):
    """The week draft shows who it skipped. If only a hidden PTO day counted,
    the skip tells the team which hidden windows are PTO."""
    from app.services import absences, users

    monday = date(2026, 8, 10)
    for name in ("ava", "bo"):
        users.ensure_user(name)
    day = monday.isoformat()
    absences.add_absence("ava", day, day, "focus", actor="ava", dates_shared=True)
    absences.add_absence("bo", day, day, "focus", actor="bo", visibility="workspace")
    assert absences.weekday_overlap("ava", monday) == 1
    assert absences.weekday_overlap("bo", monday) == 0


def test_a_hidden_day_off_outranks_an_advisory_window(fresh_db):
    """The precedence reads the real kind. Compared as shown, the hidden PTO
    day loses to on call, and capacity counts a person who is away."""
    from app.services import absences, users

    users.ensure_user("ava")
    day = fresh_db.today().isoformat()
    absences.add_absence("ava", day, day, "oncall", actor="ava", visibility="workspace")
    absences.add_absence("ava", day, day, "pto", actor="ava", dates_shared=True)
    assert absences.away_today() == {"ava": "away"}


def test_listing_time_away_keeps_the_soonest_windows(fresh_db, monkeypatch):
    """docs/CORRECTIONS.md, "Listable is LIMITed": both branches cap the rows,
    and the cap drops the windows furthest out."""
    from datetime import timedelta

    from app import db
    from app.services import absences, users

    users.ensure_user("ava")
    monkeypatch.setattr(absences, "LIST_LIMIT", 2)
    today = db.today()
    for offset in (20, 3, 10):
        day = (today + timedelta(days=offset)).isoformat()
        absences.add_absence("ava", day, day, actor="ava", visibility="workspace")
    soonest = [(today + timedelta(days=n)).isoformat() for n in (3, 10)]
    assert [r["starts_on"] for r in absences.list_absences()] == soonest
    assert [r["starts_on"] for r in absences.list_absences("ava")] == soonest


def test_allocation_window_cannot_end_before_it_starts(client):
    """capacity() tests starts_on <= today <= ends_on, so a reversed window
    was an allocation that counted on no day and still listed as staffing."""
    client.post("/api/users/growth-interests", json={"interests": "x"}, headers={"X-User": "bo"})
    eid = client.post("/api/engagements", json={"name": "Window"}).json()["id"]
    r = client.post(
        f"/api/engagements/{eid}/allocate",
        json={"person": "bo", "percent": 10, "starts_on": "2026-12-01", "ends_on": "2026-11-01"},
    )
    assert r.status_code == 400
    assert "ends_on" in r.json()["detail"]
    assert client.get(f"/api/allocations?engagement_id={eid}").json() == []
