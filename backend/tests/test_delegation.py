"""The delegation work loop: claim, worklog, submit for acceptance, and the walls that stop an agent closing its own task."""

import pytest
from conftest import _ago, _delegated_task, _strong


def test_a_progress_note_moves_the_task(fresh_db):
    """A delegate that reports every day is working, not stalled. The stale
    readers (Needs a call, the flow metrics and the Monday nudge) key on
    tasks.updated_at, so a note that leaves it alone named a reporting agent
    idle a week after it claimed the task."""
    from app.services import delegation, intervention, portfolio, scope

    tid = _delegated_task(fresh_db)
    delegation.claim_task(tid, actor="scout")
    fresh_db.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (_ago(8), tid))
    viewer = scope.Viewer("mira", True)
    assert tid in {r["id"] for r in portfolio.flow_metrics()["stale_wip"]}

    delegation.report_progress(tid, "schema drafted, migrations next", actor="scout")

    assert tid not in {r["id"] for r in portfolio.flow_metrics()["stale_wip"]}
    stale = [r for r in intervention.interventions(viewer) if r["kind"] == "stale_wip"]
    assert tid not in {r["entity_id"] for r in stale}


def test_the_contract_travels_with_the_delegation(fresh_db, monkeypatch):
    """What done means and when to check in are stored at delegation, read in
    the agent inbox and the acceptance evidence, and cleared when a
    reassignment ends the delegation - the next delegate must not inherit a
    done-definition written for a different party. A malformed date is
    refused, not stored."""
    from app import config
    from app.services import delegation, review, scope, users, work

    monkeypatch.setattr(config, "AGENT_REVIEW", False)
    users.ensure_user("mira")
    t = work.create_task(title="probe the API", actor="mira")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        delegation.delegate_task(
            t["id"], "scout", "mira", check_in_at="Wednesday", actor="mira", mint_authorized=True
        )
    delegation.delegate_task(
        t["id"],
        "scout",
        "mira",
        acceptance_criteria="a runnable repro script",
        check_in_at="2026-09-01",
        actor="mira",
        mint_authorized=True,
    )

    inbox = delegation.agent_inbox("scout")
    row = next(r for r in inbox["delegated_tasks"] if r["id"] == t["id"])
    assert row["acceptance_criteria"] == "a runnable repro script"
    assert str(row["check_in_at"]) == "2026-09-01"

    delegation.claim_task(t["id"], actor="scout")
    delegation.report_progress(t["id"], "repro written", actor="scout")
    proposal = delegation.submit_completion(t["id"], "done, see worklog", actor="scout")
    changes = review.list_changes(viewer=scope.Viewer("mira", True))
    mine = next(c for c in changes if c["id"] == proposal["proposal_id"])
    assert mine["evidence"]["acceptance_criteria"] == "a runnable repro script"

    # reassignment ends the delegation and takes the contract with it
    work.update_task(t["id"], assignee="mira", actor="mira")
    after = fresh_db.query_one(
        "SELECT delegated_agent, acceptance_criteria, check_in_at FROM tasks WHERE id = ?",
        (t["id"],),
    )
    assert after["delegated_agent"] == ""
    assert after["acceptance_criteria"] == ""
    assert after["check_in_at"] is None


def test_delegation_work_loop_end_to_end(client, fresh_db, monkeypatch):
    from app import config
    from app.services import delegation, users, work

    monkeypatch.setattr(config, "AGENT_REVIEW", False)  # loop must gate regardless
    users.ensure_user("mira")
    t = work.create_task(title="build the probe", actor="mira")
    delegation.delegate_task(t["id"], "scout", "mira", actor="mira", mint_authorized=True)
    delegation.claim_task(t["id"], actor="scout")
    assert fresh_db.query_one("SELECT status FROM tasks WHERE id = ?", (t["id"],))["status"] == (
        "in_progress"
    )
    delegation.report_progress(t["id"], "probe scaffolded, tests next", actor="scout")
    assert client.get(f"/api/tasks/{t['id']}/worklog").json()[0]["note"].startswith("probe")
    out = delegation.submit_completion(t["id"], "probe built and green", actor="scout")
    # still not done - the sponsor's verdict is the acceptance
    assert fresh_db.query_one("SELECT status FROM tasks WHERE id = ?", (t["id"],))["status"] == (
        "in_progress"
    )
    r = client.post(
        f"/api/review/{out['proposal_id']}/approve", json={}, headers=_strong(client, "mira")
    )
    assert r.json()["status"] == "approved"
    assert fresh_db.query_one("SELECT status FROM tasks WHERE id = ?", (t["id"],))["status"] == (
        "done"
    )
    task_events = fresh_db.query("SELECT event_type, payload FROM extension_outbox ORDER BY seq")
    assert [row["event_type"] for row in task_events] == [
        "skein.task.created",
        "skein.task.updated",
        "skein.task.updated",
        "skein.task.updated",
    ]
    assert '"delegated_agent"' in task_events[1]["payload"]
    assert '"status"' in task_events[2]["payload"]
    assert '"completed_at"' in task_events[3]["payload"]
    notes = [w["note"] for w in delegation.list_worklog(t["id"])]
    assert any(n.startswith("[accepted]") for n in notes)


def _submitted(fresh_db):
    """A claimed delegation with a pending completion and a settled wake."""
    from app.services import delegation

    tid = _delegated_task(fresh_db)
    delegation.claim_task(tid, actor="scout")
    pid = delegation.submit_completion(tid, "checklist drafted", actor="scout")["proposal_id"]
    fresh_db.execute("UPDATE agent_wakeups SET status = 'completed' WHERE agent = 'scout'")
    return tid, pid


def _wake(fresh_db):
    return fresh_db.query_one("SELECT * FROM agent_wakeups WHERE agent = 'scout'")


def test_a_rejected_completion_can_be_sent_back(client, fresh_db):
    """The reviewer's note waited in the agent inbox until somebody delegated
    something else. Sending it back queues one turn for the same agent, in
    the verdict's own transaction, and only when the reviewer asks."""
    tid, pid = _submitted(fresh_db)
    r = client.post(
        f"/api/review/{pid}/reject",
        json={"note": "target Postgres 17, see decision #41", "send_back": True},
        headers=_strong(client, "mira"),
    )
    assert r.status_code == 200, r.text
    assert r.json()["sent_back"] is True
    wake = _wake(fresh_db)
    assert (wake["status"], wake["trigger_task_id"], wake["requested_by"]) == (
        "pending",
        tid,
        "mira",
    )


def test_a_crew_task_sent_back_carries_its_note_to_the_agent(client, fresh_db):
    """The unattended inbox reads rejections at the workspace tier, so a crew
    task sent back woke an agent that could not read the note it woke for.
    The task itself was already in the agent's list: a rejected completion of
    that task shares its tier."""
    import json

    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.services import crews, delegation, users, work
    from app.tools.portfolio import my_agent_inbox

    users.ensure_user("ava")
    users.ensure_user("scout", kind="agent")
    crew = crews.create_crew("Alpha", actor="ava")["id"]
    t = work.create_task(title="crew work", actor="ava", visibility="crew", crew_id=crew)
    delegation.delegate_task(t["id"], "scout", "ava", actor="ava")
    delegation.claim_task(t["id"], actor="scout")
    pid = delegation.submit_completion(t["id"], "done", actor="scout")["proposal_id"]
    r = client.post(
        f"/api/review/{pid}/reject",
        json={"note": "use pg17", "send_back": True},
        headers=_strong(client, "ava"),
    )
    assert r.status_code == 200, r.text
    token = set_agent_identity("scout")
    try:
        inbox = json.loads(my_agent_inbox())
    finally:
        reset_agent_identity(token)
    assert [p["review_note"] for p in inbox["rejected_proposals"]] == ["use pg17"]


def test_a_plain_rejection_wakes_nobody(client, fresh_db):
    _tid, pid = _submitted(fresh_db)
    r = client.post(
        f"/api/review/{pid}/reject", json={"note": "not yet"}, headers=_strong(client, "mira")
    )
    assert r.status_code == 200, r.text
    assert _wake(fresh_db)["status"] == "completed"


def test_send_back_is_refused_where_it_cannot_run(client, fresh_db):
    """Each refusal leaves the proposal pending: the verdict and the wake
    land together or not at all."""
    from app.services import work

    tid, pid = _submitted(fresh_db)
    headers = _strong(client, "mira")
    r = client.post(
        f"/api/review/{pid}/reject", json={"note": "", "send_back": True}, headers=headers
    )
    assert r.status_code == 400
    work.update_task(tid, assignee="mira", actor="mira")  # ends the delegation
    r = client.post(
        f"/api/review/{pid}/reject", json={"note": "redo it", "send_back": True}, headers=headers
    )
    assert r.status_code == 400
    status = fresh_db.query_one("SELECT status FROM pending_changes WHERE id = ?", (pid,))
    assert status["status"] == "pending"
    assert _wake(fresh_db)["status"] == "completed"

    from app.services import review

    other = review.propose_change("task", "create", {"title": "draft"}, actor="scout")
    r = client.post(
        f"/api/review/{other['id']}/reject", json={"note": "no", "send_back": True}, headers=headers
    )
    assert r.status_code == 400


def test_claim_requires_the_delegated_agent(fresh_db):
    from app.services import delegation, users, work

    users.ensure_user("mira")
    t = work.create_task(title="x", actor="mira")
    delegation.delegate_task(t["id"], "scout", "mira", actor="mira", mint_authorized=True)
    try:
        delegation.claim_task(t["id"], actor="other-agent")
        raise AssertionError("claim by a non-delegate succeeded")
    except ValueError:
        pass


def test_worklog_writes_bound_to_the_loop(fresh_db):
    from app.services import delegation, users

    tid = _delegated_task(fresh_db)
    users.ensure_user("intruder", kind="agent")
    with pytest.raises(ValueError, match="delegate or sponsor"):
        delegation.report_progress(tid, "[accepted] looks done to me", actor="intruder")
    with pytest.raises(ValueError, match="2000"):
        delegation.report_progress(tid, "x" * 2001, actor="scout")
    # the sponsor may annotate; a done task's worklog is frozen
    delegation.report_progress(tid, "sponsor context", actor="mira")
    delegation.accept_completion(tid, "fine", actor="scout")
    with pytest.raises(ValueError, match="history"):
        delegation.report_progress(tid, "late addendum", actor="scout")


def test_only_the_sponsor_closes_delegated_work(client, fresh_db):
    """Both halves of the guard, on the one transition that ends the loop.

    The agent half was complete and the human half did not exist, so any
    teammate who could reach PATCH /api/tasks/{id} closed delegated work with
    one field - no sponsor verdict, no reason on record, no override marking,
    and no trust signal for the agent that did the work.
    """
    from app.services import work

    tid = _delegated_task(fresh_db)
    with pytest.raises(ValueError, match="sponsor's verdict"):
        work.update_task(tid, status="done", actor="scout", origin="agent")

    # `tester` is the client fixture's identity and is NOT the sponsor: 403,
    # naming the sponsor and the path that puts a reason on record
    r = client.patch(f"/api/tasks/{tid}", json={"status": "done"})
    assert r.status_code == 403
    assert "sponsored by mira" in r.json()["detail"]

    # the sponsor's own hand is not blocked - the verdict is theirs either way,
    # and refusing them here would make the proposal the only way to close
    # work they already own
    ok = client.patch(f"/api/tasks/{tid}", json={"status": "done"}, headers={"X-User": "mira"})
    assert ok.status_code == 200


def test_the_sponsors_own_close_settles_the_acceptance_proposal(client, fresh_db):
    """The sponsor may close delegated work by hand, and an agent may have a
    completion proposal already waiting. Both are legal at once, and the
    proposal then asks a question that has been answered.

    Left pending, its apply raises on a task that is already done, and
    approve_change resets a failed apply to pending - so the verdict boomerangs
    on every click and the only exit is a rejection that lands on the agent's
    demotion streak for work the sponsor accepted.
    """
    from app import db
    from app.services import delegation

    tid = _delegated_task(fresh_db)
    delegation.claim_task(tid, actor="scout")
    out = delegation.submit_completion(tid, "shipped it", actor="scout")

    ok = client.patch(f"/api/tasks/{tid}", json={"status": "done"}, headers={"X-User": "mira"})
    assert ok.status_code == 200

    row = db.query_one("SELECT * FROM pending_changes WHERE id = ?", (out["proposal_id"],))
    # approved, not rejected: closing the task IS the acceptance, and a
    # rejection would be a false record of the verdict as well as a demotion
    assert row["status"] == "approved"
    assert row["reviewed_by"] == "mira"
    assert row["result_id"] == tid
    # and it does not sit in the queue asking again
    assert not db.query("SELECT id FROM pending_changes WHERE status = 'pending'")


def test_a_direct_close_under_a_typed_name_is_recorded_as_weak(client, fresh_db):
    from app.services import delegation

    tid = _delegated_task(fresh_db)
    delegation.claim_task(tid, actor="scout")
    delegation.submit_completion(tid, "shipped it", actor="scout")
    done = client.patch(f"/api/tasks/{tid}", json={"status": "done"}, headers={"X-User": "mira"})
    assert done.status_code == 200, done.text
    row = fresh_db.query_one(
        "SELECT reviewed_strong FROM pending_changes WHERE entity = 'task_completion'"
    )
    assert row["reviewed_strong"] == 0


def test_a_direct_close_records_how_well_the_sponsor_was_identified(client, fresh_db):
    """The settle stands in for a verdict, so it must record the verdict's
    STRENGTH rather than assume the weaker one.

    provenance.lineage reads `reviewed_strong` on approved rows and the panel
    turns a 0 into "Nobody used a personal API key for that verdict. This
    deployment identifies people by a self-asserted name." Hardcoded, that
    sentence is printed at a sponsor who used their key, about a deployment
    that requires one - a security surface stating the opposite of the truth.
    """
    from app import db
    from app.services import delegation, provenance, scope

    tid = _delegated_task(fresh_db)
    delegation.claim_task(tid, actor="scout")
    delegation.submit_completion(tid, "shipped it", actor="scout")

    # closed with a personal key, which is what _strong builds
    ok = client.patch(f"/api/tasks/{tid}", json={"status": "done"}, headers=_strong(client, "mira"))
    assert ok.status_code == 200

    row = db.query_one(
        "SELECT reviewed_strong FROM pending_changes WHERE entity = 'task_completion'"
        " AND entity_id = ?",
        (tid,),
    )
    assert row["reviewed_strong"] == 1
    chain = provenance.lineage("task", tid, scope.Viewer("mira", True))
    assert chain["verdict_is_weak"] is False


def test_an_acceptance_that_can_never_apply_settles_instead_of_boomeranging(client, fresh_db):
    """The close that did not come through the sponsor guard - a reassignment
    voids the delegation, so the proposal's apply can never succeed again.

    A plain ValueError there resets the row to pending, which puts it back in
    the queue with an "apply failed" note, and the next verdict does the same.
    """
    from app import db
    from app.services import delegation

    tid = _delegated_task(fresh_db)
    delegation.claim_task(tid, actor="scout")
    out = delegation.submit_completion(tid, "shipped it", actor="scout")
    # the sponsor reassigns, which clears the delegation the proposal names
    client.patch(f"/api/tasks/{tid}", json={"assignee": "mira"}, headers={"X-User": "mira"})

    # a note is required first: the reassignment orphaned the proposal, so
    # nobody sponsors it and review._sponsor_override demands a reason. That
    # refusal is not the boomerang - it leaves the row pending on purpose.
    refused = client.post(
        f"/api/review/{out['proposal_id']}/approve", json={}, headers=_strong(client, "mira")
    )
    assert refused.status_code == 400
    assert "needs a note" in refused.json()["detail"]

    r = client.post(
        f"/api/review/{out['proposal_id']}/approve",
        json={"note": "reassigned to a person, closing the agent's ask"},
        headers=_strong(client, "mira"),
    )
    assert r.status_code == 400
    row = db.query_one("SELECT * FROM pending_changes WHERE id = ?", (out["proposal_id"],))
    assert row["status"] == "rejected", "a pending reset here boomerangs forever"
    # and the settle must not read as a human judging the agent's work. Two
    # independent guards say so, because either alone would let it through:
    # the override marking (an orphaned delegation is nobody's verdict) and the
    # cleared strength (nobody judged this at all).
    assert row["reviewed_override"] == 1
    assert row["reviewed_strong"] == 0


def test_submit_completion_dedupes_pending(fresh_db):
    from app.services import delegation

    tid = _delegated_task(fresh_db)
    delegation.claim_task(tid, actor="scout")
    delegation.submit_completion(tid, "round one", actor="scout")
    with pytest.raises(ValueError, match="already awaits acceptance"):
        delegation.submit_completion(tid, "round one again", actor="scout")


def test_rejection_keeps_task_open_and_feeds_trust(client, fresh_db):
    from app.services import delegation

    tid = _delegated_task(fresh_db)
    delegation.claim_task(tid, actor="scout")
    out = delegation.submit_completion(tid, "done, trust me", actor="scout")
    r = client.post(
        f"/api/review/{out['proposal_id']}/reject",
        json={"note": "tests are red"},
        headers=_strong(client, "mira"),
    )
    assert r.json()["status"] == "rejected"
    assert fresh_db.query_one("SELECT status FROM tasks WHERE id = ?", (tid,))["status"] == (
        "in_progress"
    )
    row = next(
        s
        for s in delegation.trust_scores()
        if s["agent"] == "scout" and s["entity"] == "task_completion"
    )
    assert row["rejection_streak"] == 1
    # resubmission after the fix is open
    delegation.submit_completion(tid, "fixed and green", actor="scout")


def test_approved_rework_leaves_history_but_not_an_active_agent_correction(client, fresh_db):
    from app.services import delegation

    tid = _delegated_task(fresh_db)
    delegation.claim_task(tid, actor="scout")
    rejected = delegation.submit_completion(tid, "first attempt", actor="scout")["proposal_id"]
    client.post(
        f"/api/review/{rejected}/reject",
        json={"note": "the acceptance check failed"},
        headers=_strong(client, "mira"),
    )
    approved = delegation.submit_completion(tid, "corrected attempt", actor="scout")["proposal_id"]
    client.post(
        f"/api/review/{approved}/approve",
        json={},
        headers=_strong(client, "mira"),
    )

    assert delegation.agent_inbox("scout")["rejected_proposals"] == []
    history = fresh_db.query(
        "SELECT id, status FROM pending_changes WHERE id IN (?, ?) ORDER BY id",
        (rejected, approved),
    )
    assert history == [
        {"id": rejected, "status": "rejected"},
        {"id": approved, "status": "approved"},
    ]
    score = next(
        row
        for row in delegation.trust_scores()
        if row["agent"] == "scout" and row["entity"] == "task_completion"
    )
    assert score["approved"] == 1
    assert score["rejected"] == 1


def test_replacement_agent_completion_resolves_the_original_correction(client, fresh_db):
    from app.services import delegation

    tid = _delegated_task(fresh_db)
    delegation.claim_task(tid, actor="scout")
    rejected = delegation.submit_completion(tid, "first attempt", actor="scout")["proposal_id"]
    client.post(
        f"/api/review/{rejected}/reject",
        json={"note": "give this to a replacement"},
        headers=_strong(client, "mira"),
    )
    delegation.delegate_task(tid, "fixer", "mira", actor="mira", mint_authorized=True)
    replacement = delegation.submit_completion(tid, "replacement attempt", actor="fixer")[
        "proposal_id"
    ]
    client.post(
        f"/api/review/{replacement}/approve",
        json={},
        headers=_strong(client, "mira"),
    )

    assert delegation.agent_inbox("scout")["rejected_proposals"] == []


def test_agent_cannot_delegate_to_itself(fresh_db):
    from app.services import users, work

    users.ensure_user("mira")
    users.ensure_user("scout", kind="agent")
    t = work.create_task(title="mine now", actor="mira")
    from app.services import delegation

    with pytest.raises(ValueError, match="itself"):
        delegation.delegate_task(
            t["id"], "scout", "mira", actor="scout", origin="agent", mint_authorized=True
        )


def test_delegate_task_and_inbox(client, fresh_db):
    t = client.post(
        "/api/tasks",
        json={
            "title": "agent work",
            "description": "Read the evidence and write the result.",
            "due_date": "2026-08-31",
        },
    ).json()
    # a key: 'scribe' does not exist yet, and MINTING an agent identity takes
    # the scarce credential (routes/api.py::post_delegate)
    out = client.post(
        f"/api/tasks/{t['id']}/delegate",
        json={"agent": "scribe", "sponsor": "tester"},
        headers=_strong(),
    ).json()
    assert out["delegated_agent"] == "scribe"
    users = {u["name"]: u for u in client.get("/api/users").json()}
    assert users["scribe"]["kind"] == "agent"

    inbox = client.get("/api/agents/scribe/inbox").json()
    assert [x["id"] for x in inbox["delegated_tasks"]] == [t["id"]]
    assert inbox["delegated_tasks"][0]["description"] == "Read the evidence and write the result."
    assert inbox["delegated_tasks"][0]["due_date"] == "2026-08-31"

    mc = client.get("/api/agents").json()
    scribe = next(a for a in mc if a["agent"] == "scribe")
    assert scribe["open_tasks"] == 1
    assert scribe["identity_owner"] == "generic-agent" and scribe["delegatable"] is True


def test_mission_control_marks_machine_owned_identities_not_delegatable(client):
    from app.services import users

    users.ensure_agent_identity("mcp-reader")
    users.claim_machine_identity("mcp-reader", "mcp")

    row = next(a for a in client.get("/api/agents").json() if a["agent"] == "mcp-reader")
    assert row["identity_owner"] == "mcp" and row["delegatable"] is False


def test_mission_control_reads_the_content_files_once_for_all_agents(client, fresh_db, monkeypatch):
    """One read of the persona folder costs about 20 ms, and the task panel
    loads this list. A read for each agent makes the panel wait a second."""
    from app.services import delegation, personas, users

    scans = []
    real = personas._persona_files
    monkeypatch.setattr(personas, "_persona_files", lambda: scans.append(1) or real())

    rows = delegation.mission_control()
    whole_bench = len(scans)
    assert sum(row["identity_owner"] == "content" for row in rows) > 20
    # the shared set answers as a lookup of one name does
    assert all(
        row["delegatable"]
        == users.is_delegatable_agent_identity(row["agent"], row["identity_owner"])
        for row in rows
    )

    fresh_db.execute(
        "UPDATE users SET active = 0 WHERE identity_owner = 'content' AND name <> 'code-reviewer'"
    )
    scans.clear()
    assert len(delegation.mission_control()) < len(rows)
    assert len(scans) == whole_bench


def test_a_name_that_cannot_do_the_work_is_not_a_delegate(client, fresh_db):
    """A flock is a group with no prompt of its own, so its turn runs a
    generic agent under the group's name. bosun holds the field guide only, so
    its turn can take nothing and hand in nothing."""
    from app.services import delegation, flocks, personas, users, work

    flag = {r["agent"]: r["delegatable"] for r in client.get("/api/agents").json()}
    groups = {f["slug"] for f in flocks.list_flocks()}
    assert groups and not any(flag[name] for name in groups)
    assert flag["bosun"] is False
    assert all(flag[name] for name in personas.bench_slugs() - {"bosun"})
    assert flag["agent"] is True

    users.ensure_user("mira")
    task = work.create_task("draft the runbook", actor="mira")["id"]
    for name in ("bosun", "shiproom"):
        with pytest.raises(ValueError, match="cannot be delegated to"):
            delegation.delegate_task(task, name, "mira", actor="mira")


@pytest.mark.parametrize(
    ("front", "pack", "expected"),
    [
        ("", "", True),
        ("tools: my_agent_inbox, claim_delegated_task, submit_for_acceptance", "", True),
        ("tools: claim_delegated_task, submit_for_acceptance", "", False),
        ("tools: my_agent_inbox, submit_for_acceptance", "", False),
        ("tools: my_agent_inbox, claim_delegated_task", "", False),
        # a pack default restricts each persona that has no line of its own
        ("", '{"defaults": {"tools": ["field_guide"]}}', False),
        # a file that does not parse still reserves its name, and no agent
        # can be built from it
        ("schema_version: 9", "", False),
    ],
)
def test_a_persona_file_decides_what_its_agent_can_hold(
    client, monkeypatch, tmp_path, front, pack, expected
):
    from app import config
    from app.services import users

    (tmp_path / "technical-writer.md").write_text(
        f"---\nname: Writer\ndescription: Writes the team's documents\n{front}\n---\nWrite."
    )
    if pack:
        (tmp_path / "pack.json").write_text(pack)
    monkeypatch.setattr(config, "PERSONAS_OVERLAY", tmp_path)
    assert users.is_delegatable_agent_identity("technical-writer", "content") is expected


def test_a_task_its_agent_can_no_longer_take_still_ends(client, fresh_db, monkeypatch, tmp_path):
    """Persona files are read live, so an edit can remove the tools of an
    agent that holds a task. The sponsor must be able to take that task back
    and give it to another agent."""
    from app import config
    from app.services import delegation, users, work

    users.ensure_user("mira")
    task = work.create_task("draft the runbook", actor="mira")["id"]
    delegation.delegate_task(task, "technical-writer", "mira", actor="mira")
    (tmp_path / "technical-writer.md").write_text(
        "---\nname: Writer\ndescription: Reads only\ntools: field_guide\n---\nRead."
    )
    monkeypatch.setattr(config, "PERSONAS_OVERLAY", tmp_path)
    assert not users.is_delegatable_agent_identity("technical-writer", "content")

    work.update_task(task, assignee="mira", actor="mira")
    delegation.delegate_task(task, "code-reviewer", "mira", actor="mira")
    row = fresh_db.query_row("SELECT delegated_agent, sponsor FROM tasks WHERE id = ?", (task,))
    assert row == {"delegated_agent": "code-reviewer", "sponsor": "mira"}


def test_reassign_ends_delegation(client, fresh_db):
    # the roster rule on assignees (services/work.py): a task is assigned only to a teammate
    from app.services import users as _roster

    _roster.ensure_user("zoe")
    t = client.post("/api/tasks", json={"title": "work"}).json()
    client.post(
        f"/api/tasks/{t['id']}/delegate",
        json={"agent": "helper", "sponsor": "tester"},
        headers=_strong(),
    )
    client.patch(f"/api/tasks/{t['id']}", json={"assignee": "zoe"})
    row = fresh_db.query_one("SELECT * FROM tasks WHERE id = ?", (t["id"],))
    assert row["delegated_agent"] == "" and row["sponsor"] == ""
    mc = client.get("/api/agents").json()
    helper = next(a for a in mc if a["agent"] == "helper")
    assert helper["open_tasks"] == 0


def test_agent_inbox_unknown_agent_is_an_error(client):
    assert client.get("/api/agents/definitely-a-typo/inbox").status_code == 404


def test_agent_delegated_done_proposal_auto_rejects_not_wedges(client, fresh_db):
    """A generic task/done proposal on an agent's OWN delegated task can never
    be approved into success. It must settle as rejected, not reset to pending
    where it would clutter /review until a human rejects it by hand."""
    from app.services import review

    tid = _delegated_task(fresh_db)
    p = review.propose_change("task", "update", {"status": "done"}, entity_id=tid, actor="scout")
    with pytest.raises(ValueError, match="auto-rejected"):
        review.approve_change(p["id"], actor="mira")
    row = fresh_db.query_one("SELECT status FROM pending_changes WHERE id = ?", (p["id"],))
    assert row["status"] == "rejected"  # settled, not boomeranged to pending
    # and the task itself stayed open - the escape is still closed
    assert fresh_db.query_one("SELECT status FROM tasks WHERE id = ?", (tid,))["status"] != "done"


def test_the_trust_read_never_reports_a_human(client):
    """Humans are in `pending_changes` too - services/ingest.py files every
    pasted line under the person who pasted it - so an unfiltered read put one
    teammate's approval rate and rejection streak in front of the whole
    roster. The filter belongs in the service, not in a caller."""
    from app.services import delegation, review, users

    users.ensure_user("mira")
    users.ensure_user("scout", kind="agent")
    client.post(
        "/api/ingest",
        json={"text": "todo: ship it\ntodo: write it"},
        headers={"X-User": "mira"},
    )
    p = review.propose_change("task", "create", {"title": "from an agent"}, actor="scout")
    for row in review.list_changes("pending"):
        review.approve_change(row["id"], actor="ava")
    assert p

    rows = delegation.trust_scores()
    assert {r["agent"] for r in rows} == {"scout"}
    # and the route that renders it agrees
    served = client.get("/api/agents/trust").json()
    assert "mira" not in {r["agent"] for r in served}


def test_the_trust_read_scans_the_authority_proposals_once(client):
    """`promotion_blocked` reads every authority proposal, and that table is
    unindexed for this query (the index is on (proposed_by, entity)). Called
    per row it turned the Approvals page from 122 queries into 202 the moment
    agents started earning streaks - the N+1 this module removed from
    trust_scores, reintroduced one function over. The short-circuit hides it
    exactly while the trust program is not working.
    """
    from app import db
    from app.services import delegation, users

    for i in range(20):
        users.ensure_user(f"agent{i}", kind="agent")
        for entity in ("note", "task"):
            for _ in range(delegation.TRUST_STREAK):
                db.execute(
                    "INSERT INTO pending_changes (entity, entity_id, action, payload, summary,"
                    " proposed_by, origin, status, reviewed_by, reviewed_at, created_at,"
                    " reviewed_strong, reviewed_override) VALUES (?, 1, 'create', '{}', 's', ?,"
                    " 'agent', 'approved', 'ava', ?, ?, 1, 0)",
                    (entity, f"agent{i}", db.now(), db.now()),
                )

    seen = []
    real = db.query

    def counting(sql, params=()):
        seen.append(sql)
        return real(sql, params)

    db.query = counting
    try:
        rows = delegation.trust_scores()
    finally:
        db.query = real

    assert len(rows) == 40
    assert sum(1 for r in rows if r["suggestion"]) == 40, "every pair must be promotable here"
    scans = [s for s in seen if "entity = 'authority'" in s]
    assert len(scans) == 1, f"{len(scans)} scans for {len(rows)} pairs - the N+1 is back"


def test_reassignment_cannot_be_used_to_close_delegated_work(client, fresh_db):
    """Two writes end one delegation: closing the task, and reassigning it away
    from its agent (which clears delegated_agent and sponsor). Guarding only
    the first left the second as a two-call bypass of the whole loop."""
    from app.services import work

    tid = _delegated_task(fresh_db)
    r = client.patch(f"/api/tasks/{tid}", json={"assignee": "tester"})
    assert r.status_code == 403
    assert "sponsored by mira" in r.json()["detail"]
    # the delegation survived the refusal, so the acceptance path still exists
    assert fresh_db.query_one("SELECT sponsor FROM tasks WHERE id = ?", (tid,))["sponsor"] == "mira"

    # the sponsor may still end it - the verdict is theirs on either path
    work.update_task(tid, assignee="mira", actor="mira")
    assert fresh_db.query_one("SELECT sponsor FROM tasks WHERE id = ?", (tid,))["sponsor"] == ""


def test_an_agent_proposed_reassignment_auto_rejects_instead_of_boomeranging(client, fresh_db):
    """approve_change applies as the PROPOSER, so an agent-filed reassignment
    of delegated work can never be approved into success. A plain refusal there
    resets the proposal to pending and returns on every future verdict."""
    from app.services import review

    tid = _delegated_task(fresh_db)
    p = review.propose_change("task", "update", {"assignee": "mira"}, entity_id=tid, actor="scout")
    with pytest.raises(ValueError, match="auto-rejected"):
        review.approve_change(p["id"], actor="mira", strong=True)
    settled = fresh_db.query_one("SELECT status FROM pending_changes WHERE id = ?", (p["id"],))
    assert settled["status"] == "rejected"


def test_closed_work_cannot_be_delegated(fresh_db):
    """A done task took a delegate: it reached agent_inbox as work to do, and
    submit_completion then refused it as already done. Void is the same wall."""
    from app.services import delegation, users, work

    users.ensure_user("mira")
    users.ensure_user("scout", kind="agent")
    for status in ("done", "void"):
        tid = work.create_task(title=f"closed {status}", actor="mira")["id"]
        work.update_task(tid, status=status, actor="mira")
        with pytest.raises(ValueError, match=status):
            delegation.delegate_task(tid, "scout", "mira", actor="mira")
        task = fresh_db.query_one("SELECT delegated_agent FROM tasks WHERE id = ?", (tid,))
        assert task["delegated_agent"] == ""


def test_a_private_task_cannot_be_delegated(fresh_db):
    """claim_task, report_progress and submit_completion check the delegate
    alone, so nothing after this refusal keeps a private task from an agent."""
    from app.services import delegation, users, work

    users.ensure_user("mira")
    users.ensure_user("scout", kind="agent")
    tid = work.create_task(title="my own errand", actor="mira", visibility="private")["id"]
    with pytest.raises(ValueError, match="private task has one reader"):
        delegation.delegate_task(tid, "scout", "mira", actor="mira")
    assert delegation.agent_inbox("scout")["delegated_tasks"] == []


def test_a_sponsor_must_be_able_to_read_the_task(fresh_db):
    """The sponsor's notice quotes the title, so a sponsor outside the crew
    would read a crew task."""
    from app.services import crews, delegation, users, work

    for name in ("ava", "mira"):
        users.ensure_user(name)
    users.ensure_user("scout", kind="agent")
    crew = crews.create_crew("Alpha", actor="ava")["id"]
    tid = work.create_task("crew work", actor="ava", visibility="crew", crew_id=crew)["id"]
    with pytest.raises(ValueError, match="sponsor"):
        delegation.delegate_task(tid, "scout", "mira", actor="ava")
    assert fresh_db.query("SELECT 1 FROM notifications WHERE \"user\" = 'mira'") == []


def test_a_task_an_agent_cannot_read_answers_like_an_absent_one(fresh_db):
    """Task ids are sequential, so "not delegated to you" on a hidden task
    tells the caller that the row exists."""
    from app import db
    from app.services import crews, delegation, users, work

    users.ensure_user("ava")
    for name in ("scout", "probe"):
        users.ensure_user(name, kind="agent")
    crew = crews.create_crew("Alpha", actor="ava")["id"]
    tid = work.create_task("crew work", actor="ava", visibility="crew", crew_id=crew)["id"]
    delegation.delegate_task(tid, "scout", "ava", actor="ava")
    for call in (
        lambda i: delegation.claim_task(i, actor="probe"),
        lambda i: delegation.report_progress(i, "hello", actor="probe"),
        lambda i: delegation.submit_completion(i, "done", actor="probe"),
        lambda i: delegation.list_worklog(i, actor="probe"),
    ):
        said = []
        for task_id in (tid, 999_999):
            with pytest.raises(db.NotFound) as refused:
                call(task_id)
            said.append(str(refused.value).replace(str(task_id), "N"))
        assert said[0] == said[1]


def test_a_note_from_a_crew_task_stays_with_the_crew_after_a_share(fresh_db):
    """A note keeps the tier it was written at, so the filter on the task
    does not cover it once the task is shared wider."""
    from app.services import crews, delegation, scope, sharing, users, work

    for name in ("ava", "bo"):
        users.ensure_user(name)
    users.ensure_user("scout", kind="agent")
    crew = crews.create_crew("Alpha", actor="ava")["id"]
    tid = work.create_task("Plan", actor="ava", visibility="crew", crew_id=crew)["id"]
    delegation.delegate_task(tid, "scout", "ava", actor="ava")
    delegation.report_progress(tid, "crew-only finding", actor="scout")
    sharing.share_with_team("tasks", tid, actor="ava")
    assert delegation.list_worklog(tid, viewer=scope.Viewer("bo", True)) == []
    assert len(delegation.list_worklog(tid, viewer=scope.Viewer("ava", True))) == 1


def test_a_sponsor_reads_the_crew_notes_their_own_crew_membership_opens(fresh_db):
    """The delegation adds to what a sponsor reads. In place of their own
    read, a share hid the crew's earlier notes from the sponsor on the
    Approvals card, and every other crew member still read them."""
    from app.services import crews, delegation, scope, sharing, users, work

    for name in ("ava", "bo"):
        users.ensure_user(name)
    users.ensure_user("scout", kind="agent")
    crew = crews.create_crew("Alpha", actor="ava")["id"]
    tid = work.create_task("Plan", actor="ava", visibility="crew", crew_id=crew)["id"]
    delegation.delegate_task(tid, "scout", "ava", actor="ava")
    delegation.report_progress(tid, "crew-only finding", actor="scout")
    sharing.share_with_team("tasks", tid, actor="ava")
    ava = scope.Viewer("ava", True)
    assert len(delegation.list_worklog(tid, viewer=ava, actor="ava")) == 1
    # the delegate alone holds no crew, so the door stays at the task's tier
    assert delegation.list_worklog(tid, actor="scout") == []


def test_a_worklog_limit_from_a_model_is_clamped(fresh_db):
    """PostgreSQL refuses a negative LIMIT."""
    from app.services import delegation

    tid = _delegated_task(fresh_db)
    for n in range(51):
        delegation.report_progress(tid, f"note {n}", actor="scout")
    assert len(delegation.list_worklog(tid, limit=-1, actor="scout")) == 1
    assert len(delegation.list_worklog(tid, limit=10_000, actor="scout")) == 50


def test_an_acceptance_settles_the_sponsors_notice_and_quotes_no_crew_title(fresh_db):
    """The notice starts with the agent's name and links the task, so the
    review ping's own clear never matches it."""
    from app.services import crews, delegation, review, scope, users, work

    users.ensure_user("ava")
    users.ensure_user("scout", kind="agent")
    crew = crews.create_crew("Alpha", actor="ava")["id"]
    tid = work.create_task("Quiet launch", actor="ava", visibility="crew", crew_id=crew)["id"]
    delegation.delegate_task(tid, "scout", "ava", actor="ava")
    pid = delegation.submit_completion(tid, "drafted", actor="scout")["proposal_id"]
    row = fresh_db.query_one("SELECT summary FROM pending_changes WHERE id = ?", (pid,))
    assert "Quiet launch" not in row["summary"]
    unread = (
        "SELECT 1 FROM notifications WHERE \"user\" = 'ava' AND read_at IS NULL"
        " AND message LIKE 'scout submitted%'"
    )
    assert fresh_db.query(unread)
    review.approve_change(pid, actor="ava", strong=True, viewer=scope.Viewer("ava", True))
    assert fresh_db.query(unread) == []


def test_an_acceptance_of_a_closed_task_leaves_the_queue(fresh_db):
    """A done task can never be accepted, so a proposal that returned to
    pending would come back on every verdict."""
    from app.services import review, scope

    tid, pid = _submitted(fresh_db)
    fresh_db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))
    with pytest.raises(ValueError, match="auto-rejected"):
        review.approve_change(pid, actor="mira", strong=True, viewer=scope.Viewer("mira", True))
    row = fresh_db.query_one("SELECT status FROM pending_changes WHERE id = ?", (pid,))
    assert row["status"] == "rejected"


def test_the_rest_inbox_shows_an_outsider_no_crew_text(client, fresh_db):
    """Any signed-in person can name any agent in the URL. A rejected
    proposal's note and a notification both quote rows of a crew."""
    import json

    from app.services import crews, delegation, notifications, review, scope, users, work

    for name in ("ava", "bo"):
        users.ensure_user(name)
    users.ensure_user("scout", kind="agent")
    crew = crews.create_crew("Alpha", actor="ava")["id"]
    tid = work.create_task("Quiet launch", actor="ava", visibility="crew", crew_id=crew)["id"]
    delegation.delegate_task(tid, "scout", "ava", actor="ava")
    pid = delegation.submit_completion(tid, "drafted", actor="scout")["proposal_id"]
    ava = scope.Viewer("ava", True)
    review.reject_change(pid, "move the crew date", actor="ava", strong=True, viewer=ava)
    notifications.notify("scout", "Quiet launch slipped", tier="digest", link="/agents")

    assert len(delegation.agent_inbox("scout", ava)["rejected_proposals"]) == 1
    body = client.get("/api/agents/scout/inbox", headers=_strong(client, "bo")).json()
    assert body["rejected_proposals"] == []
    assert len(body["notifications"]) == 1
    assert "Quiet launch" not in json.dumps(body)


def test_a_new_agent_name_must_be_a_slug(fresh_db):
    """Every door that calls an agent takes a slug (routes/chat.py), so a row
    minted from free text could never be invoked - it only ever showed on the
    Authority card and in the context pack."""
    from app.services import delegation, users, work

    users.ensure_human_identity("ava")
    tid = work.create_task("t", actor="ava")["id"]
    with pytest.raises(ValueError, match="lowercase"):
        delegation.set_authority("Bo Sun!", "task", "review", actor="ava")
    with pytest.raises(ValueError, match="lowercase"):
        delegation.delegate_task(tid, "Bo Sun!", "ava", actor="ava", mint_authorized=True)
    assert fresh_db.query_one("SELECT 1 FROM users WHERE name = 'Bo Sun!'") is None
    assert delegation.set_authority("field-agent", "task", "review", actor="ava")


def test_a_typed_name_cannot_create_an_agent_identity(client, fresh_db):
    """Every door refuses the name of an agent, so a weak caller could take a
    teammate's name before they join."""
    from app.services import users, work

    users.ensure_user("scout", kind="agent")
    task = work.create_task("t", actor="mira")["id"]
    url, weak = f"/api/tasks/{task}/delegate", {"X-User": "mira"}
    sent = client.post(url, json={"agent": "newhire", "sponsor": "mira"}, headers=weak)
    assert sent.status_code == 403, sent.text
    assert fresh_db.query_one("SELECT 1 FROM users WHERE name = 'newhire'") is None
    users.ensure_user("mira")
    known = client.post(url, json={"agent": "scout", "sponsor": "mira"}, headers=weak)
    assert known.status_code == 200, known.text
