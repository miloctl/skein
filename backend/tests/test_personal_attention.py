"""My Day's promise to its reader: a row under "Needs you" names them.

Every list here was workspace-wide before. A promise somebody else made, a
decision somebody else took, and a proposal nobody assigned all rendered under
a heading that said the reader had to act - so the reader learned that the
heading does not mean what it says, and the product's daily habit went with it.
"""


def _soon() -> str:
    """Inside My Day's seven-day promise window, in the TEAM's day - a fixed
    date drifts out of the window and the test starts passing for the wrong
    reason (CLAUDE.md: a date far from the window edge pins nothing)."""
    from datetime import timedelta

    from app import db

    return (db.today() + timedelta(days=2)).isoformat()


def _audience(briefing: dict, kind: str) -> list[str]:
    return [a.get("audience") for a in briefing["attention"] if a["kind"] == kind]


def test_another_persons_promise_is_not_your_commitment(client):
    from app.services import promises

    promises.add_promise("ship the redlines", to_whom="acme", due_date=_soon(), actor="mira")
    b = client.get("/api/briefing").json()  # tester, not mira
    assert not any(a["kind"] == "promise" for a in b["attention"])

    promises.add_promise("ship the schema", to_whom="acme", due_date=_soon(), actor="tester")
    b = client.get("/api/briefing").json()
    assert [a["ref_id"] for a in b["attention"] if a["kind"] == "promise"]
    assert _audience(b, "promise") == ["you"]


def test_another_persons_stale_decision_is_not_yours_to_reconfirm(client, fresh_db):
    from app.services import collab

    collab.record_decision(
        "Use Postgres", "we use postgres", review_by="2020-01-01", decided_by="mira", actor="mira"
    )
    mine = collab.record_decision(
        "Use SQLite", "we use sqlite", review_by="2020-01-01", decided_by="tester", actor="tester"
    )
    collab.sweep_stale_decisions()

    b = client.get("/api/briefing").json()
    decisions = [a for a in b["attention"] if a["kind"] == "decision"]
    assert [d["ref_id"] for d in decisions] == [mine["id"]]
    # anchored at the row, not the bare page: /charter defaults to the charter
    # category, and this decision has none
    assert decisions[0]["link"] == f"/charter#charter-entry-{mine['id']}"


def test_a_shared_queue_says_it_is_shared(client):
    from app.services import review

    client.post("/api/intake", json={"title": "Need a thing"})
    review.propose_change("note", "create", {"topic": "t", "content": "c"}, actor="agent-x")
    b = client.get("/api/briefing").json()
    assert _audience(b, "intake") == ["team"]
    assert _audience(b, "proposal") == ["team"]


def test_a_proposal_you_asked_for_is_addressed_to_you(client):
    from app.services import review

    review.propose_change(
        "note", "create", {"topic": "t", "content": "c"}, actor="agent-x", requested_by="tester"
    )
    b = client.get("/api/briefing").json()
    assert _audience(b, "proposal") == ["you"]


def test_a_team_notification_survives_one_readers_dismissal(client, fresh_db):
    """A 'team' row is ONE record. Before `notification_reads`, the first
    person to press dismiss cleared the announcement for the whole roster."""
    from app.services import notifications

    notifications.notify("team", "the build is red", tier="digest")

    seen = notifications.list_notifications("tester")
    assert any("the build is red" in n["message"] for n in seen)
    notifications.mark_read("tester", seen[0]["id"])
    assert not any(
        "the build is red" in n["message"] for n in notifications.list_notifications("tester")
    )

    # mira never dismissed it
    assert any("the build is red" in n["message"] for n in notifications.list_notifications("mira"))


def test_attention_count_matches_the_page(client):
    """The tab title and My Day's header are read side by side - one on a tab,
    one on the page that tab opens. They come from different queries, so every
    arm of `attention_count` mirrors an arm of `_attention`, cap included."""
    from app.services import collab, promises, review

    # one of every personal kind, plus two shared rows that must not count
    client.post("/api/questions", json={"question": "Who owns infra?", "assigned_to": "tester"})
    client.post("/api/blockers", json={"title": "Stuck", "owner": "tester"})
    promises.add_promise("ship it", to_whom="acme", due_date=_soon(), actor="tester")
    review.propose_change(
        "note", "create", {"topic": "t", "content": "c"}, actor="agent-x", requested_by="tester"
    )
    client.post("/api/intake", json={"title": "somebody else's queue"})
    review.propose_change("note", "create", {"topic": "u", "content": "d"}, actor="agent-x")

    # six stale decisions, one more than the page lists
    for i in range(6):
        collab.record_decision(
            f"call {i}", "we did", review_by="2020-01-01", decided_by="tester", actor="tester"
        )
    collab.sweep_stale_decisions()

    b = client.get("/api/briefing").json()
    assert len(_audience(b, "decision")) == 5
    assert client.get("/api/attention").json()["yours"] == b["attention_total"]


def test_a_row_the_viewer_cannot_read_is_counted_by_neither(client, fresh_db):
    """The pair above uses workspace rows only, so it holds for an arm that
    tests the reader's name and skips the tier. A crew-tier row assigned to a
    weak viewer is the case that splits them: legal to assign, invisible to the
    page. Counting it makes the tab say "(1) waiting on you" over a page whose
    header says 0 and whose body shows nothing to act on."""
    from app.services import collab, crews, scope, users

    for n in ("tester", "insider"):
        users.ensure_user(n)
    crew = crews.create_crew("ops", actor="insider")
    crews.add_member(crew["id"], "tester", actor="insider")
    # legal to file: the assignee IS in the crew, so assert_readable_by passes.
    # What the reader cannot do is see it through the default trusted-header
    # viewer, whose name is blank and whose crew list is empty.
    collab.ask_question(
        "Who owns infra?",
        asked_by="insider",
        assigned_to="tester",
        actor="insider",
        visibility=scope.CREW,
        crew_id=crew["id"],
    )

    assert client.get("/api/briefing").json()["attention_total"] == 0
    assert client.get("/api/attention").json()["yours"] == 0


def test_committed_work_leads_the_day(client, pinned_clock):
    """The weekly ritual produces a commitment and a priority-and-date sort
    ignores it: an unplanned high-priority row outranks the work the reader
    told the team they would do.

    `high`, not `urgent`: urgent means "drop what you are doing" and correctly
    sorts above the plan (test_urgent_work_is_not_buried_under_the_plan). This
    pins the ordinary case, which is every other priority."""
    from app import db

    iso = db.today().isocalendar()
    week = f"{iso.year}-W{iso.week:02d}"

    loud = client.post(
        "/api/tasks",
        json={"title": "unplanned but high", "assignee": "tester", "priority": "high"},
    ).json()
    quiet = client.post(
        "/api/tasks",
        json={"title": "what I committed to", "assignee": "tester", "priority": "low"},
    ).json()
    client.patch(f"/api/tasks/{quiet['id']}", json={"committed_week": week})

    tasks = client.get("/api/briefing").json()["your_work"]["tasks"]
    assert [t["id"] for t in tasks][:2] == [quiet["id"], loud["id"]]


def test_urgent_work_is_not_buried_under_the_plan(client, pinned_clock):
    """The commitment leads the day, but it is not the FIRST key. `urgent` is
    the word this team reserves for "drop what you are doing", and a Monday
    plan capped at five per person would otherwise put it at position six."""
    for i in range(3):
        t = client.post("/api/tasks", json={"title": f"planned {i}", "assignee": "tester"}).json()
        client.patch(f"/api/tasks/{t['id']}", json={"committed_week": _this_week()})
    urgent = client.post(
        "/api/tasks",
        json={"title": "the plan changed", "assignee": "tester", "priority": "urgent"},
    ).json()

    tasks = client.get("/api/briefing").json()["your_work"]["tasks"]
    assert tasks[0]["id"] == urgent["id"]
    # and the committed work still leads everything that is neither
    assert all(t["committed_week"] == _this_week() for t in tasks[1:4])


def test_work_already_started_leads_work_that_is_only_more_important(client):
    """Open work costs more to leave than to finish, so priority orders the
    rows after the plan and after what is in progress."""
    for priority in ("high", "low"):
        task = {"title": priority, "assignee": "tester", "priority": priority}
        made = client.post("/api/tasks", json=task).json()
    client.patch(f"/api/tasks/{made['id']}", json={"status": "in_progress"})
    tasks = client.get("/api/briefing").json()["your_work"]["tasks"]
    assert [t["title"] for t in tasks] == ["low", "high"]


def _this_week() -> str:
    from app import db

    iso = db.today().isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def test_attention_count_honors_the_row_filter_my_day_applies(client, fresh_db):
    """An extension policy hides rows from My Day through row_filter. The
    count ignored it, so the tab read "(1) waiting on you" over a page that
    showed nothing."""
    from app.services import briefing, scope

    client.post("/api/questions", json={"question": "Who owns infra?", "assigned_to": "tester"})
    client.post("/api/blockers", json={"title": "Stuck", "owner": "tester"})

    def hide_questions(entity, rows):
        return [] if entity == "question" else rows

    viewer = scope.Viewer("tester", strong=True)
    page = briefing.my_day("tester", viewer, hide_questions)["attention_total"]
    count = briefing.attention_count("tester", viewer, row_filter=hide_questions)["yours"]
    assert count == page == 1


def test_a_notice_is_not_something_waiting_on_you(fresh_db):
    """The header says "waiting on you", and a notice asks nothing. Counted,
    it puts a number over a page with nothing to act on."""
    from app.services import briefing, notifications, scope

    notifications.notify("tester", "The build is green", link="/")
    viewer = scope.Viewer("tester", strong=True)
    for row_filter in (None, lambda _entity, rows: rows):
        day = briefing.my_day("tester", viewer, row_filter)
        assert [a["kind"] for a in day["attention"]] == ["notification"]
        assert day["attention_total"] == 0


def test_the_review_policy_alone_filters_the_proposals(fresh_db):
    """pending_reviews arrives filtered by the review policy, and the tab count
    applies that policy only. The page policy on top of it makes the list and
    the badge disagree."""
    from app.services import briefing, review, scope

    review.propose_change(
        "note", "create", {"topic": "t", "content": "c"}, actor="agent-x", requested_by="tester"
    )
    day = briefing.my_day(
        "tester",
        scope.Viewer("tester", strong=True),
        row_filter=lambda _entity, rows: rows,
        mixed_filter=lambda _rows: [],
        review_filter=lambda *_: True,
    )
    assert len(day["needs_you"]["pending_reviews"]) == day["pending_reviews_total"] == 1


def _submitted(requested_by: str = "") -> int:
    from app.services import delegation, users, work

    users.ensure_user("tester")
    users.ensure_user("scout", kind="agent")
    task = work.create_task(title="build the probe", actor="tester")["id"]
    delegation.delegate_task(task, "scout", "tester", actor="tester")
    delegation.claim_task(task, actor="scout")
    out = delegation.submit_completion(task, "done", actor="scout", requested_by=requested_by)
    return out["proposal_id"]


def _proposals(client, user: str) -> list[dict]:
    day = client.get("/api/briefing", headers={"X-User": user}).json()
    rows = [a for a in day["attention"] if a["kind"] == "proposal"]
    counts = client.get("/api/attention", headers={"X-User": user}).json()
    mine = sum(a["audience"] == "you" for a in rows)
    assert counts["count"] == counts["yours"] == day["attention_total"] == mine
    return rows


def test_an_acceptance_waits_on_the_sponsor_of_the_task(client):
    """Only the sponsor's verdict counts, and the agent stops until it comes.
    Over MCP nobody requested the row, so the request alone names no one."""
    pid = _submitted()

    (row,) = _proposals(client, "tester")
    assert (row["ref_id"], row["audience"]) == (pid, "you")
    assert row["reason"].startswith("you sponsor this task")

    (row,) = _proposals(client, "mira")
    assert row["audience"] == "team"


def test_a_sponsor_who_also_requested_the_work_has_one_row(client):
    _submitted(requested_by="tester")
    (row,) = _proposals(client, "tester")
    assert row["reason"].startswith("you sponsor this task")


def test_a_row_for_the_reader_is_on_the_page_behind_a_full_queue(client):
    from app.services import review

    for i in range(review.REVIEW_PAGE_LIMIT):
        review.propose_change(
            "note", "create", {"topic": f"t{i}", "content": "c"}, actor="agent-x", notify_team=False
        )
    pid = _submitted()
    asked = review.propose_change(
        "note", "create", {"topic": "t", "content": "c"}, actor="agent-x", requested_by="tester"
    )["id"]

    mine = [r["ref_id"] for r in _proposals(client, "tester") if r["audience"] == "you"]
    assert mine == [pid, asked]
    assert len(_proposals(client, "mira")) == review.REVIEW_PAGE_LIMIT


def test_the_acceptance_notice_opens_its_own_proposal(client):
    pid = _submitted()
    day = client.get("/api/briefing").json()
    assert [n["link"] for n in day["needs_you"]["notifications"]] == [f"/review?id={pid}"]


def _own_rows(client, headers) -> set[tuple[str, int]]:
    day = client.get("/api/briefing", headers=headers).json()
    rows = [a for a in day["attention"] if a["group"] != "notice"]
    counts = client.get("/api/attention", headers=headers).json()
    assert counts["yours"] == day["attention_total"] == len(rows)
    return {(a["kind"], a["ref_id"]) for a in rows}


def test_a_promise_and_a_decision_kept_to_yourself_are_on_your_day(client, fresh_db):
    """A capture by a signed-in person starts at "only you", so a read at the
    team tier leaves out most of the promises a person makes."""
    from conftest import _strong

    from app.services import collab, crews, promises, users

    for name in ("tester", "mira"):
        users.ensure_user(name)
    tester, mira = _strong(client), _strong(client, "mira")
    crew = crews.create_crew("ops", actor="tester")["id"]
    crews.add_member(crew, "mira", actor="tester")
    filed = client.post(
        "/api/capture", json={"text": f"promised: the deck by {_soon()}"}, headers=tester
    ).json()
    shared = promises.add_promise(
        "ship it", due_date=_soon(), actor="tester", visibility="crew", crew_id=crew
    )
    call = client.post(
        "/api/capture",
        json={"text": "decision: SVG only - review by 2020-01-01"},
        headers=tester,
    ).json()
    collab.sweep_stale_decisions()

    mine = {("promise", filed["id"]), ("promise", shared["id"]), ("decision", call["id"])}
    assert _own_rows(client, tester) == mine
    # Mira reads the crew promise, and it is still not hers to keep.
    assert _own_rows(client, mira) == set()
    # A typed name proves nothing, so it reads the roster tier alone.
    assert _own_rows(client, {"X-User": "tester"}) == set()


def test_a_workplace_rule_hides_an_own_promise_from_the_page_and_the_count(client, fresh_db):
    from app.services import briefing, collab, promises, scope

    promises.add_promise("ship it", due_date=_soon(), actor="tester")
    collab.record_decision(
        "SVG", "SVG only", decided_by="tester", review_by="2020-01-01", actor="tester"
    )
    collab.sweep_stale_decisions()
    viewer = scope.Viewer("tester", strong=True)
    for hidden, left in (("promise", "decision"), ("decision", "promise")):

        def keep(entity, rows, hidden=hidden):
            return [] if entity == hidden else rows

        day = briefing.my_day("tester", viewer, keep)
        assert [a["kind"] for a in day["attention"] if a["group"] != "notice"] == [left]
        assert day["attention_total"] == 1
        assert briefing.attention_count("tester", viewer, row_filter=keep)["yours"] == 1
