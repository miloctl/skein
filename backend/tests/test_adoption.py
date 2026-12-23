"""Adoption telemetry: per-surface attribution, the anonymous exclusion, and the daily upsert."""


def test_adoption_excludes_deactivated_users(client, fresh_db):
    from app.services import adoption, users

    users.ensure_user("ghost")
    adoption.record_use("ghost", "api")
    adoption.record_use("tester", "api")
    users.ensure_user("tester")
    users.set_active("ghost", False, actor="tester")
    d = adoption.adoption()
    # no per-person list to inspect (it was the anti-surveillance leak); the
    # team COUNT proves the exclusion - two users touched the tool, the
    # deactivated one does not count
    assert "active_users" not in d
    assert d["weekly_active_users"] == 1


def test_adoption_records_by_surface(client, fresh_db):
    client.post("/api/capture", json={"text": "todo: from web"}, headers={"X-Client": "web"})
    client.post("/api/capture", json={"text": "todo: from cli"}, headers={"X-Client": "cli"})
    client.post("/api/capture", json={"text": "todo: no client header"})

    out = client.get("/api/adoption").json()
    surfaces = {r["surface"]: r["actions"] for r in out["by_surface"]}
    assert surfaces.get("web") == 1 and surfaces.get("cli") == 1
    assert surfaces.get("api") >= 1
    assert out["weekly_active_users"] == 1
    assert out["captures_in_window"] == 3
    assert out["non_web_share"] is not None


def test_adoption_ignores_anonymous(client, fresh_db):
    client.get("/api/briefing", headers={"X-User": ""})
    rows = fresh_db.query("SELECT * FROM tool_usage")
    assert all(r["user"] != "anonymous" for r in rows)


def test_adoption_upserts_daily_row(client, fresh_db):
    for _ in range(3):
        client.post("/api/standups", json={"yesterday": "a", "today": "b"})
    rows = fresh_db.query("SELECT * FROM tool_usage WHERE \"user\" = 'tester' AND surface = 'api'")
    assert len(rows) == 1 and rows[0]["actions"] == 3


def test_a_read_registers_the_person_without_counting_an_action(client, fresh_db):
    """One web page fans out into eight or more reads and one CLI invocation
    is one request, so counting reads made non_web_share a measure of how
    many cards a page renders. The row must still exist, or a teammate who
    only reads drops out of weekly_active_users."""
    from app.services import users

    users.ensure_user("tester")
    for _ in range(3):
        client.get("/api/briefing", headers={"X-Client": "web"})
    rows = fresh_db.query("SELECT * FROM tool_usage WHERE \"user\" = 'tester' AND surface = 'web'")
    assert len(rows) == 1 and rows[0]["actions"] == 0
    # the +0 row is what keeps a teammate who only reads in the reach count
    assert client.get("/api/adoption").json()["weekly_active_users"] == 1


def test_a_tally_that_fails_costs_neither_the_request_nor_the_other_tallies(fresh_db, monkeypatch):
    """The write shares the request's transaction. A failed statement aborts
    all of it, so without a savepoint the person's own change is lost."""
    from app.services import adoption, users

    monkeypatch.setattr(adoption, "FLUSH_SECONDS", 3600.0)
    adoption.record_use("cy", "web")  # arms the clock, so the next two are one batch
    adoption.record_use("ava", "web")
    adoption.record_use("bo", "web")
    fresh_db.execute(
        'INSERT INTO tool_usage (day, "user", surface, actions) VALUES (?, ?, ?, ?)',
        (fresh_db.today().isoformat(), "ava", "web", 2**63 - 1),
    )
    with fresh_db.transaction():
        adoption.flush()
        users.ensure_user("dana")
    assert fresh_db.query_one("SELECT 1 FROM users WHERE name = 'dana'")
    assert fresh_db.query_one("SELECT 1 FROM tool_usage WHERE \"user\" = 'bo'")


def test_record_use_buffers_between_flushes(fresh_db, monkeypatch):
    from app.services import adoption

    monkeypatch.setattr(adoption, "FLUSH_SECONDS", 3600.0)
    adoption.record_use("ava", "web")  # first call after reset flushes and arms the clock
    adoption.record_use("ava", "web")  # inside the window: buffered, not written
    assert fresh_db.query_row("SELECT SUM(actions) AS n FROM tool_usage")["n"] == 1
    adoption.flush()
    assert fresh_db.query_row("SELECT SUM(actions) AS n FROM tool_usage")["n"] == 2
