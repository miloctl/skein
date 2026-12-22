"""My Day: attention grouping and reasons, due-soon scoping, notice coalescing
and caps, the _ellipsize/_coalesce digest helpers, and the standup suggestion
derived from your own activity."""

from datetime import UTC, datetime


def _utc_today():
    return datetime.now(UTC).date()


def _notice_items(client):
    b = client.get("/api/briefing").json()
    return [a for a in b["attention"] if a["kind"] == "notification"]


def test_due_soon_excludes_other_peoples_tasks(fresh_db):
    # the roster rule on assignees (services/work.py): a task is assigned only to a teammate
    from app.services import users as _roster

    _roster.ensure_user("ava")
    _roster.ensure_user("bob")
    from app.services import briefing, work

    today = _utc_today().isoformat()
    work.create_task("mine", assignee="ava", due_date=today)
    work.create_task("unassigned", due_date=today)
    work.create_task("bobs", assignee="bob", due_date=today)

    titles = {t["title"] for t in briefing.my_day("ava")["your_work"]["due_soon"]}
    assert titles == {"mine", "unassigned"}


def test_an_unowned_crew_task_that_is_due_reaches_its_crew_alone(fresh_db):
    """The crew sees every other due task with no owner, so its own must not
    be missing. The title must not reach the rest of the roster."""
    from app.services import briefing, crews, scope, users, work

    for name in ("ava", "bob", "cass"):
        users.ensure_user(name)
    crew = crews.create_crew("Ops", actor="ava")["id"]
    crews.add_member(crew, "bob", actor="ava")
    today = _utc_today().isoformat()
    work.create_task("crew work", due_date=today, actor="ava", visibility=scope.CREW, crew_id=crew)

    def due(name):
        day = briefing.my_day(name, viewer=scope.Viewer(name, True))
        return [t["title"] for t in day["your_work"]["due_soon"]]

    assert (due("ava"), due("bob"), due("cass")) == (["crew work"], ["crew work"], [])


def test_attention_groups_and_reasons(client, fresh_db):
    client.post("/api/questions", json={"question": "who owns infra?", "assigned_to": "tester"})
    client.post("/api/blockers", json={"title": "stuck on vendor", "owner": "tester"})
    client.post("/api/promises", json={"promise": "beta date", "due_date": "2020-01-01"})
    b = client.get("/api/briefing").json()
    groups = {a["group"] for a in b["attention"]}
    assert {"unblock", "commit"} <= groups
    assert all(a["reason"] for a in b["attention"])
    overdue = [a for a in b["attention"] if a["group"] == "commit"]
    assert "OVERDUE" in overdue[0]["reason"]


def test_ellipsize_short_and_exact_strings_untouched():
    from app.services.briefing import _ellipsize

    assert _ellipsize("hello", 100) == "hello"
    exact = "x" * 100
    assert _ellipsize(exact, 100) == exact


def test_ellipsize_cuts_at_word_boundary():
    from app.services.briefing import _ellipsize

    text = ("word " * 40).strip()
    out = _ellipsize(text, 100)
    assert out.endswith("…") and len(out) <= 100
    assert set(out[:-1].split(" ")) == {"word"}  # never a partial word


def test_ellipsize_strips_dangling_separators():
    from app.services.briefing import _ellipsize

    text = "x" * 95 + " - trailing tail"
    assert _ellipsize(text, 100) == "x" * 95 + "…"


def test_ellipsize_single_long_word_hard_cuts():
    from app.services.briefing import _ellipsize

    assert _ellipsize("y" * 150, 100) == "y" * 99 + "…"


def test_coalesce_stacks_near_duplicates():
    from app.services.briefing import _coalesce

    n1 = {"id": 3, "message": "claude ingested notes: standup", "link": "/ingest"}
    n2 = {"id": 2, "message": "claude ingested notes: retro", "link": "/ingest"}
    n3 = {"id": 1, "message": "blocker resolved: CI", "link": "/dashboard"}
    assert _coalesce([n1, n2, n3]) == [(n1, 1), (n3, 0)]


def test_coalesce_same_prefix_different_link_stays_separate():
    from app.services.briefing import _coalesce

    a = {"id": 2, "message": "ingested: a", "link": "/x"}
    b = {"id": 1, "message": "ingested: b", "link": "/y"}
    assert _coalesce([a, b]) == [(a, 0), (b, 0)]


def test_briefing_coalesces_and_resurfaces_on_dismiss(client):
    from app.services import notifications

    for suffix in ("standup", "retro", "planning"):
        notifications.notify("tester", f"agent ingested notes: {suffix}", link="/ingest")

    items = _notice_items(client)
    assert len(items) == 1
    assert items[0]["label"].endswith("(+2 similar)")
    assert items[0]["reason"] == "for you - dismiss when read"

    client.post("/api/notifications/read", json={"notification_id": items[0]["ref_id"]})
    items = _notice_items(client)
    assert len(items) == 1
    assert items[0]["label"].endswith("(+1 similar)")


def test_briefing_notice_cap_applies_after_coalescing(client):
    from app.services import notifications

    for i in range(6):
        notifications.notify("tester", f"distinct thing {i} happened", link=f"/l{i}")
    for suffix in ("a", "b", "c"):
        notifications.notify("tester", f"agent ingested notes: {suffix}", link="/ingest")

    items = _notice_items(client)
    assert len(items) == 5
    assert items[0]["label"].endswith("(+2 similar)")  # dupes consume one slot, not three
    assert sum("distinct thing" in i["label"] for i in items) == 4


def test_briefing_team_notification_reason_label(client):
    from app.services import notifications

    notifications.notify("team", "all hands moved to Friday", link="/")
    items = _notice_items(client)
    assert items[0]["reason"] == "for the whole team - dismiss when read"


def test_briefing_shows_a_pending_proposal_without_its_linked_notification(client, fresh_db):
    from app.services import notifications, review

    proposal = review.propose_change("task", "create", {"title": "one review row"}, actor="scout")
    notifications.notify("team", "deployment moved to Friday", link="/")

    briefing = client.get("/api/briefing").json()
    proposals = [item for item in briefing["attention"] if item["kind"] == "proposal"]
    notices = [item for item in briefing["attention"] if item["kind"] == "notification"]
    assert [item["ref_id"] for item in proposals] == [proposal["id"]]
    assert [item["label"] for item in notices] == ["deployment moved to Friday"]
    assert fresh_db.query_one(
        "SELECT pending_change_id FROM notifications WHERE message LIKE 'Review needed:%'"
    ) == {"pending_change_id": proposal["id"]}


def test_standup_suggestion_derives_from_activity(fresh_db):
    from app.services import briefing

    uuid = "123e4567-e89b-12d3-a456-426614174000"
    fresh_db.log_activity("dana", "create_task", "#12 ship the API")
    fresh_db.log_activity("dana", "capture", f"note {uuid}")
    fresh_db.log_activity("dana", "delete_chat", "old thread")  # housekeeping: excluded
    fresh_db.log_activity("dana", "request_key", "asked for a personal API key")  # excluded

    s = briefing.my_day("dana")["your_work"]["standup_suggestion"]
    assert s == "capture note …; create task #12 ship the API"


def test_standup_suggestion_empty_without_activity(fresh_db):
    from app.services import briefing

    assert briefing.my_day("ghost")["your_work"]["standup_suggestion"] == ""


def test_standup_suggestion_caps_at_three_items(fresh_db):
    from app.services import briefing

    for i in range(5):
        fresh_db.log_activity("dana", "capture", f"item {i}")
    s = briefing.my_day("dana")["your_work"]["standup_suggestion"]
    assert s.count(";") == 2
    assert s.startswith("capture item 4")


def test_your_work_lists_are_capped(fresh_db):
    """The dashboard home path. Unbounded, a team with thousands of stale
    overdue rows was served every one as SELECT * on every load, for every
    user. due_soon caps at 50, the task list at 200."""
    from app.services import briefing

    today = _utc_today().isoformat()
    for i in range(260):
        fresh_db.execute(
            "INSERT INTO tasks (title, assignee, due_date, created_at, updated_at)"
            " VALUES (?, 'ava', ?, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
            (f"t{i}", today if i < 55 else None),
        )
    work = briefing.my_day("ava")["your_work"]
    assert len(work["due_soon"]) == 50
    assert len(work["tasks"]) == 200


def test_the_due_soon_cap_drops_the_least_overdue(fresh_db):
    """The cap cuts from the end, so the oldest due date must come first, or
    the row that waited longest is the one the page does not show."""
    from app.services import briefing

    for i, due in enumerate([_utc_today().isoformat()] * 50 + ["2020-01-01"]):
        fresh_db.execute(
            "INSERT INTO tasks (title, assignee, due_date, created_at, updated_at)"
            " VALUES (?, 'ava', ?, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
            (f"t{i}", due),
        )
    assert briefing.my_day("ava")["your_work"]["due_soon"][0]["title"] == "t50"


def test_an_unproven_name_reads_no_private_row(fresh_db):
    """In trusted-header mode a caller types the name. Each of these lists
    selects by that name, so the viewer must decide what it returns."""
    from datetime import timedelta

    from app.services import blockers, briefing, schedule, scope, users, work

    users.ensure_user("ava")
    work.create_task(
        "ZZTASKZZ", assignee="ava", due_date="2020-01-01", actor="ava", visibility="private"
    )
    blockers.raise_blocker("ZZBLOCKERZZ", owner="ava", actor="ava", visibility="private")
    ran = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=8)
    met = schedule.schedule_event(
        "ZZMEETINGZZ", ran.isoformat(timespec="minutes"), actor="ava", visibility="private"
    )["id"]
    # on the calendar before it ran, or nobody is asked about it
    fresh_db.execute(
        "UPDATE events SET created_at = ? WHERE id = ?",
        ((ran - timedelta(days=1)).isoformat(), met),
    )
    # the activity rows are the actor's own writes, so they stay out of this
    fresh_db.execute("UPDATE activity SET actor = 'job' WHERE actor = 'ava'")

    mine = str(briefing.my_day("ava", scope.Viewer("ava", True)))
    typed = str(briefing.my_day("ava", scope.NOBODY))
    for secret in ("ZZTASKZZ", "ZZBLOCKERZZ", "ZZMEETINGZZ"):
        assert secret in mine
        assert secret not in typed


def test_the_standup_suggestion_starts_at_the_teams_yesterday(fresh_db, monkeypatch):
    """created_at is UTC. From a bare date, the suggestion in New York also
    offers what the person did on the evening before yesterday."""
    from datetime import date
    from zoneinfo import ZoneInfo

    from app import config
    from app.services import briefing

    monkeypatch.setattr(config, "TZ", ZoneInfo("America/New_York"))
    monkeypatch.setattr(fresh_db, "today", lambda: date(2026, 8, 12))
    for stamp, what in (("2026-08-11T02:00:00", "too old"), ("2026-08-11T05:00:00", "yesterday")):
        fresh_db.execute(
            "INSERT INTO activity (actor, action, detail, created_at)"
            " VALUES ('dana', 'capture', ?, ?)",
            (what, stamp + "+00:00"),
        )
    s = briefing.my_day("dana")["your_work"]["standup_suggestion"]
    assert s == "capture yesterday"


def test_due_soon_reads_the_assignee_index(fresh_db):
    """idx_tasks_assignee_due (001_baseline.sql) exists for this query shape;
    without it the plan is a sequential scan of tasks. The SQL here mirrors
    briefing.my_day's due_soon - if that query drifts, this still holds the
    index to its purpose."""
    plan = " ".join(
        # EXPLAIN returns one text column named "QUERY PLAN"
        r["QUERY PLAN"]
        for r in fresh_db.query(
            "EXPLAIN SELECT * FROM tasks WHERE status != 'done'"
            " AND due_date IS NOT NULL AND due_date <= ? AND assignee IN (?, '')"
            " ORDER BY due_date LIMIT 50",
            ("2026-01-01", "ava"),
        )
    )
    assert "idx_tasks_assignee_due" in plan
    assert "Seq Scan on tasks" not in plan


def test_an_owned_blockers_escalation_is_said_once(client, fresh_db):
    """A blocker the reader owns is already an attention row carrying the
    resolve control. Without the dedupe its escalation notice restates that
    row one section down and Team today restates it again - the same blocker
    rendered three times on one page."""
    from app import db
    from app.services import notifications

    bid = client.post("/api/blockers", json={"title": "stuck", "owner": "tester"}).json()["id"]
    db.execute("UPDATE blockers SET status = 'escalated' WHERE id = ?", (bid,))
    notifications.notify(
        "tester",
        lambda source: f"Blocker #{source['id']} escalated: {source['title']}",
        link="/",
        source_entity="blocker",
        source_id=bid,
    )

    b = client.get("/api/briefing").json()
    kinds = [(a["kind"], a["ref_id"]) for a in b["attention"]]
    assert ("blocker", bid) in kinds
    assert not any(k == "notification" for k, _ in kinds)
    assert all(e["owner"] != "tester" for e in b["team"]["escalated_blockers"])


def test_the_notice_stays_when_the_blocker_row_is_hidden(fresh_db):
    """The notice is dropped because the blocker row says the same. A reader
    who does not get the row must keep the notice, or nothing tells them."""
    from app.services import blockers, briefing, notifications, scope, users

    users.ensure_user("ava")
    bid = blockers.raise_blocker("stuck", owner="ava", actor="ava", visibility="private")["id"]
    notifications.notify(
        "ava",
        lambda source: f"Blocker #{source['id']} escalated",
        link="/",
        source_entity="blocker",
        source_id=bid,
    )
    shown = {
        viewer.name: [a["kind"] for a in briefing.my_day("ava", viewer)["attention"]]
        for viewer in (scope.Viewer("ava", True), scope.NOBODY)
    }
    assert shown == {"ava": ["blocker"], "": ["notification"]}


def test_someone_elses_escalated_blocker_stays_in_team_today(client, fresh_db):
    """The dedupe removes only the reader's own copy: for everyone else the
    Team today row is the one place they learn of the escalation."""
    from app import db

    client.post("/api/standups", json={"today": "x"}, headers={"X-User": "ava"})
    bid = client.post("/api/blockers", json={"title": "vendor", "owner": "ava"}).json()["id"]
    db.execute("UPDATE blockers SET status = 'escalated' WHERE id = ?", (bid,))

    b = client.get("/api/briefing").json()
    assert any(e["id"] == bid for e in b["team"]["escalated_blockers"])


def test_two_notices_about_one_source_row_show_as_one(client, fresh_db):
    """Delegation writes "you sponsor task #N" and the agent's claim writes
    "agent started on task #N" minutes later - one task, two notices, and the
    prefix-based coalesce cannot stack them. Newest wins; dismissing it
    surfaces the older one, like the coalesce resurface above."""
    from app.services import notifications, work

    tid = work.create_task("delegated work", actor="tester")["id"]

    def notice(msg):
        return notifications.notify(
            "tester",
            lambda source: msg,
            link="/agents",
            source_entity="task",
            source_id=tid,
        )["id"]

    older = notice("You sponsor task #1 'delegated work' delegated to agent.")
    newer = notice("agent started on task #1 'delegated work'.")

    items = _notice_items(client)
    assert [a["ref_id"] for a in items] == [newer]

    client.post("/api/notifications/read", json={"notification_id": newer})
    items = _notice_items(client)
    assert [a["ref_id"] for a in items] == [older]
