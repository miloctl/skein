"""Personal records start at "only you", and their author widens them on
purpose (services/sharing.py). Never narrower."""

import json

import pytest
from conftest import _strong, _turn

from app import config, db
from app.agents import identity
from app.services import scope, search, users


def test_personal_records_start_private_and_their_author_shares_them(client, fresh_db):
    """Standups and captures start private, and their author can share a
    private row with the team without filing it again."""
    for name in ("ava", "bob"):
        users.ensure_user(name)
    ava, bob = _strong(client, "ava"), _strong(client, "bob")
    standup = client.post("/api/standups", json={"today": "ZZSTANDUPZZ"}, headers=ava).json()
    note = client.post("/api/capture", json={"text": "note: ZZNOTEZZ"}, headers=ava).json()
    # S608: the table names come from the literal tuple below
    rows = {
        table: fresh_db.query_one(f"SELECT visibility FROM {table} WHERE id = ?", (row_id,))  # noqa: S608
        for table, row_id in (("standups", standup["id"]), ("notes", note["id"]))
    }
    assert {row["visibility"] for row in rows.values()} == {"private"}

    def found(viewer):
        return [hit["entity"] for hit in search.search("ZZNOTEZZ", viewer=viewer)]

    assert found(scope.Viewer("bob", True)) == []
    share = f"/api/share/notes/{note['id']}"
    assert client.post(share, headers=bob).status_code == 404
    assert client.post(share, headers={"X-User": "ava"}).status_code in (401, 403)
    assert client.post("/api/share/memories/1", headers=ava).status_code == 404
    assert client.post(share, headers=ava).status_code == 200
    assert client.post(share, headers=ava).status_code == 400
    assert found(scope.Viewer("bob", True)) == ["note"]
    assert "ZZNOTEZZ" in client.get("/api/notes", headers=bob).text
    # the standup is its own row, and stays with its author until shared too
    assert "ZZSTANDUPZZ" not in client.get("/api/standups", headers=bob).text
    from app.services.fieldguide import PREDICATES

    assert PREDICATES["share_record"]("ava") and not PREDICATES["share_record"]("bob")


def test_an_agents_standup_starts_private_and_forks_no_unreadable_blocker(fresh_db, monkeypatch):
    """A private standup forks its blocker at the standup's tier, and an agent
    is the blocker's created_by: nobody could have read it."""
    from app.tools.collab import post_standup

    monkeypatch.setattr(config, "AGENT_REVIEW", False)
    for name in ("ava", "bob"):
        users.ensure_user(name)
    users.ensure_user("scout", kind="agent")
    token = identity.set_agent_identity("scout")
    try:
        # no requester (an unattended run): nobody asked for "only me"
        unattended = json.loads(post_standup(author="ava", today="ZZ0ZZ"))
        with _turn("ava"):
            private = json.loads(post_standup(author="ava", today="ZZ1ZZ", blockers="vendor"))
            shared = json.loads(
                post_standup(author="ava", today="ZZ2ZZ", blockers="vendor", share_with_team=True)
            )
            # a standup in somebody else's name is theirs: private to them,
            # never the roster's words put in their mouth
            other = json.loads(post_standup(author="bob", today="ZZ3ZZ"))
    finally:
        identity.reset_agent_identity(token)
    tiers = {
        row["id"]: row["visibility"]
        for row in fresh_db.query("SELECT id, visibility FROM standups")
    }
    assert tiers == {
        unattended["id"]: "workspace",
        private["id"]: "private",
        shared["id"]: "workspace",
        other["id"]: "private",
    }
    blockers = fresh_db.query("SELECT source, visibility FROM blockers")
    assert blockers == [{"source": f"standup:{shared['id']}", "visibility": "workspace"}]


def test_every_shareable_index_format_names_real_columns(fresh_db):
    """A column name that drifts from the schema fails only when somebody
    shares that kind, as a 500 after the row already went to the team."""
    from app.services.sharing import SHAREABLE

    for table, (_entity, text) in SHAREABLE.items():
        columns = fresh_db.query(
            "SELECT column_name FROM information_schema.columns WHERE table_name = ?", (table,)
        )
        row = {c["column_name"]: None for c in columns}
        title, body = text(row)
        assert isinstance(title, str) and isinstance(body, str), table


def test_a_shared_row_is_indexed_in_the_words_its_service_writes(fresh_db):
    """A share indexes the row itself, in a copy of each service's format. A
    copy that drifts leaves the shared row findable by other words."""
    from app.services import blockers, collab, intake, promises, work
    from app.services.sharing import SHAREABLE

    users.ensure_user("ava")
    work.create_task("t", "details", assignee="ava", actor="ava")
    collab.post_standup("ava", "y", "t", actor="ava")
    collab.save_note("topic", "content", author="ava", actor="ava")
    question = collab.ask_question("why?", "ava", actor="ava")
    collab.answer_question(question["id"], "because", actor="ava")
    collab.record_decision("title", "yes", "context", actor="ava")
    blockers.raise_blocker("stuck", "detail", owner="ava", actor="ava")
    promises.add_promise("ship it", "the client", actor="ava")
    intake.submit_request("ask", "detail", "ava", "general", actor="ava")
    for table, (entity, text) in SHAREABLE.items():
        row = db.query_row(f"SELECT * FROM {table}")  # noqa: S608 - table from SHAREABLE
        indexed = db.query_row("SELECT title, body FROM search_index WHERE entity = ?", (entity,))
        assert (indexed["title"], indexed["body"]) == text(row), table


def test_a_share_refuses_what_readers_would_still_hide(client, fresh_db):
    """A void task went back into search, and a task under a private
    milestone reported success while every reader still hid it."""
    from app.services import work

    users.ensure_user("ava")
    ava = _strong(client, "ava")
    void = work.create_task("ZZVOIDZZ", actor="ava", visibility="private")
    work.update_task(void["id"], status="void", actor="ava")
    assert client.post(f"/api/share/tasks/{void['id']}", headers=ava).status_code == 200
    assert not fresh_db.query("SELECT 1 FROM search_index WHERE title = 'ZZVOIDZZ'")
    milestone = work.create_milestone("Quiet", actor="ava", visibility="private")
    child = work.create_task(
        "ZZCHILDZZ", milestone_id=milestone["id"], actor="ava", visibility="private"
    )
    refused = client.post(f"/api/share/tasks/{child['id']}", headers=ava)
    assert refused.status_code == 400
    assert "Share that work with the team first" in refused.json()["detail"]


def test_a_strong_capture_that_asks_a_teammate_goes_to_the_roster(client, fresh_db):
    """A question assigned to a teammate cannot be private, so a keyed capture
    of one was refused, and the CLI outbox dropped it for good."""
    for name in ("ava", "bob"):
        users.ensure_user(name)
    out = client.post(
        "/api/capture", json={"text": "q: bob: when is the demo?"}, headers=_strong(client, "ava")
    )
    assert out.status_code == 200
    row = fresh_db.query_one("SELECT visibility FROM questions WHERE id = ?", (out.json()["id"],))
    assert row["visibility"] == "workspace"


def test_a_shared_chat_agent_can_file_standups_time_away_and_assignments(fresh_db):
    """The gate classified standups, time away and question assignments as
    nothing, so a shared chat, which writes workspace rows only, refused all
    three although its tool list offers them, with a reason that was false."""
    from app.services import collab
    from app.tools.collab import assign_question, post_standup
    from app.tools.portfolio import add_absence

    for name in ("mira", "bob"):
        users.ensure_user(name)
    question = collab.ask_question("which vendor?", "mira", actor="mira")
    window = {"starts_on": "2026-10-05", "ends_on": "2026-10-09"}
    with _turn("mira", shared_chat=True):
        results = {
            "standup": json.loads(post_standup(author="mira", today="ZZ1ZZ")),
            "absence": json.loads(add_absence(person="mira", kind="pto", **window)),
            "assign": json.loads(assign_question(question["id"], "bob")),
            "private window": json.loads(
                add_absence(person="mira", kind="focus", team_sees="nothing", **window)
            ),
        }
    for tool in ("standup", "absence", "assign"):
        assert results[tool].get("status") == "pending", (tool, results[tool])
    assert "shared chat" in results["private window"]["error"]


def test_a_share_holds_the_waiting_on_link_to_the_team_tier(client, fresh_db):
    """update_task holds a task's wait to scope.assert_relationship_contains,
    and share_with_team did not: a shared task named a crew blocker's type,
    id and state to the roster in portfolio.slip_forecast."""
    from app.services import crews, portfolio, sharing, work

    users.ensure_user("ava")
    crew = crews.create_crew("Platform", actor="ava")
    client.post("/api/engagements", json={"name": "Apollo"}, headers=_strong(client, "ava"))
    milestone = client.post(
        "/api/milestones",
        json={"title": "m1", "project": "Apollo", "due_date": "2030-01-01"},
        headers=_strong(client, "ava"),
    ).json()
    blocker = client.post(
        "/api/blockers",
        json={"title": "vendor", "visibility": "crew", "crew_id": crew["id"]},
        headers=_strong(client, "ava"),
    ).json()
    task = work.create_task(
        "waits", milestone_id=milestone["id"], actor="ava", visibility="crew", crew_id=crew["id"]
    )
    work.update_task(task["id"], waiting_on=f"blocker:{blocker['id']}", actor="ava")
    with pytest.raises(ValueError, match="fewer people can see"):
        sharing.share_with_team("tasks", task["id"], actor="ava")
    shared = client.post(f"/api/share/tasks/{task['id']}", headers=_strong(client, "ava"))
    assert shared.status_code == 400
    # a task shared before the check stays linked: the forecast still withholds it
    fresh_db.execute(
        "UPDATE tasks SET visibility = 'workspace', crew_id = NULL WHERE id = ?", (task["id"],)
    )
    waits = [w for f in portfolio.slip_forecast()["forecasts"] for w in f["waiting_on"]]
    assert waits == []
    fresh_db.execute(
        "UPDATE tasks SET visibility = 'crew', crew_id = ? WHERE id = ?", (crew["id"], task["id"])
    )
    work.update_task(task["id"], waiting_on="-", actor="ava")
    cleared = client.post(f"/api/share/tasks/{task['id']}", headers=_strong(client, "ava"))
    assert cleared.status_code == 200


def test_sharing_a_roster_row_someone_else_wrote_says_it_is_already_shared(client, fresh_db):
    """A workspace task bob wrote answered ava's share with "no task #N" - a
    row she can open, reported absent. Everyone can read it, so saying so
    reveals nothing; a private row of bob's stays "no task #N"."""
    for name in ("ava", "bob"):
        users.ensure_user(name)
    ava, bob = _strong(client, "ava"), _strong(client, "bob")
    shared = client.post("/api/tasks", json={"title": "roster"}, headers=bob).json()["id"]
    r = client.post(f"/api/share/tasks/{shared}", headers=ava)
    assert r.status_code == 400
    assert r.json()["detail"] == "Everyone on the roster already sees this."
    hidden = client.post(
        "/api/tasks", json={"title": "mine", "visibility": "private"}, headers=bob
    ).json()["id"]
    r = client.post(f"/api/share/tasks/{hidden}", headers=ava)
    assert r.status_code == 404
    assert r.json()["detail"] == f"no task #{hidden}"
