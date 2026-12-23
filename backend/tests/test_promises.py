"""The promise ledger: lifecycle, audience, and the history guards on an edit."""


def test_promise_lifecycle_and_capture(client):
    c = client.post("/api/promises", json={"promise": "ship v1 to ops", "to_whom": "ops"}).json()
    assert c["status"] == "open"
    client.post(f"/api/promises/{c['id']}/status", json={"status": "kept"})
    r = client.post(f"/api/promises/{c['id']}/status", json={"status": "missed"})
    assert r.status_code == 400  # terminal

    cap = client.post(
        "/api/capture", json={"text": "promised: security review to legal by Friday"}
    ).json()
    assert cap["kind"] == "promise"
    assert any("security review" in x["promise"] for x in client.get("/api/promises").json())


def test_promise_audience(client, fresh_db):
    client.post(
        "/api/promises",
        json={"promise": "resolve the platform ownership question", "audience": "team"},
    )
    client.post("/api/promises", json={"promise": "beta to ops", "to_whom": "ops"})
    team = client.get("/api/promises?audience=team").json()
    assert len(team) == 1 and team[0]["audience"] == "team"
    assert len(client.get("/api/promises").json()) == 2
    r = client.post("/api/promises", json={"promise": "x", "audience": "bogus"})
    assert r.status_code == 400


def test_team_promises_dont_fire_external_rule(fresh_db):
    from app.services.insights import run_findings
    from app.services.promises import add_promise

    add_promise("promise to the team", due_date="2020-01-01", audience="team", actor="m")
    result = run_findings(actor="t")
    assert not any(f["rule_id"] == "promise_due" for f in result["findings"])
    add_promise("promise to ops", due_date="2020-01-01", audience="external", actor="m")
    result = run_findings(actor="t")
    assert any(f["rule_id"] == "promise_due" for f in result["findings"])


def test_blocker_and_promise_edits_guard_history(client):
    from app.services import blockers, promises

    b = blockers.raise_blocker(title="typo'd", owner="ava", actor="ava")
    assert blockers.edit_blocker(b["id"], title="fixed title", actor="ava")["updated"] == ["title"]
    blockers.resolve_blocker(b["id"], actor="ava")
    try:
        blockers.edit_blocker(b["id"], title="nope", actor="ava")
        raise AssertionError("resolved blocker was editable")
    except ValueError:
        pass

    c = promises.add_promise("shipp the thing", actor="ava")
    promises.edit_promise(c["id"], promise="ship the thing", actor="ava")
    promises.update_promise(c["id"], "kept", actor="ava")
    try:
        promises.edit_promise(c["id"], promise="rewrite history", actor="ava")
        raise AssertionError("settled promise was editable")
    except ValueError:
        pass


def test_a_given_promise_keeps_the_date_it_names(client, fresh_db):
    """`promised: the deck by 2026-10-20` recorded the date as text, so the
    ledger could not say the deck was late; awaiting: already read the tail."""
    r = client.post("/api/capture", json={"text": "promised: the deck by 2026-10-20"})
    assert r.status_code == 200
    row = fresh_db.query_one(
        "SELECT promise, due_date FROM promises WHERE id = ?", (r.json()["id"],)
    )
    assert (row["promise"], row["due_date"]) == ("the deck", "2026-10-20")
    bad = client.post("/api/capture", json={"text": "promised: the deck by 2026-02-30"})
    assert bad.status_code == 400
    assert "real date" in bad.json()["detail"]


def test_a_status_change_refuses_a_new_link(client, fresh_db):
    """The workplace rule reads engagement_id in the body as a new link, and
    the route ignores it."""
    from app.services import promises

    pid = promises.add_promise("ship it", "Dana", actor="tester")["id"]
    url = f"/api/promises/{pid}/status"
    assert client.post(url, json={"status": "kept", "engagement_id": 1}).status_code == 422
    assert client.post(url, json={"status": "kept"}).status_code == 200
