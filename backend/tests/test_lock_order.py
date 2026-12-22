"""Two transactions that lock the same rows in opposite orders deadlock.

PostgreSQL detects the cycle and aborts one side, which answers 503
(db.BUSY_ERRORS) - so the failure is a refused request, never a hang, and a
test that races two transactions is a flaky test. These pin the ORDER
instead: the statement order inside one transaction is its lock order.
"""

import re

import pytest

from app import db
from app.services import retention, users, work


def _row_locks(monkeypatch) -> list[tuple[str, int]]:
    """(table, id) for every row-locking SELECT, first acquisition only.
    db.query_one goes through db.query, so one spy sees both."""
    taken: list[tuple[str, int]] = []
    lock = re.compile(r"FROM (\w+) WHERE id = \?.* FOR (?:UPDATE|SHARE|KEY SHARE)$")
    real = db.query

    def spy(sql, params=()):
        m = lock.search(sql)
        if m and (m.group(1), params[0]) not in taken:
            taken.append((m.group(1), params[0]))
        return real(sql, params)

    monkeypatch.setattr(db, "query", spy)
    return taken


def test_a_week_plan_holds_its_tasks_in_id_order_and_no_parent(client, monkeypatch):
    """Two plans that name the same tasks in different orders must not each
    hold one task and wait for the other. A plan moves no link, so it holds
    no parent (work.hold_task_parents)."""
    ma = work.create_milestone("A", project="Apollo", actor="tester")["id"]
    mb = work.create_milestone("B", project="Apollo", actor="tester")["id"]
    ta = work.create_task("ta", milestone_id=ma, actor="tester")["id"]
    tb = work.create_task("tb", milestone_id=mb, actor="tester")["id"]
    taken = _row_locks(monkeypatch)
    r = client.post("/api/week/plan", json={"task_ids": [tb, ta]})
    assert r.status_code == 200, r.text
    assert taken == [("tasks", ta), ("tasks", tb)], taken


def test_an_approved_weekly_plan_holds_its_tasks_in_id_order(fresh_db, monkeypatch):
    """An approved proposal applies through weekly.apply_plan with nothing
    held, so it takes the same order as the direct plan it can cross."""
    from app.services import review, scope, weekly

    ta = work.create_task("ta", actor="tester")["id"]
    tb = work.create_task("tb", actor="tester")["id"]
    change = review.propose_change(
        "weekly_plan",
        "create",
        {"week": weekly.current_week(), "task_ids": [tb, ta]},
        actor="scheduler",
    )
    taken = _row_locks(monkeypatch)
    review.approve_change(change["id"], actor="ava", strong=True, viewer=scope.Viewer("ava", True))
    assert [row for row in taken if row[0] == "tasks"] == [("tasks", ta), ("tasks", tb)], taken


def test_a_task_update_holds_a_parent_only_when_it_moves_a_link(client, monkeypatch):
    """An atomic PATCH /api/milestones holds its milestone while it waits for
    a second worker thread. A task update that holds that milestone for a
    priority change fills the pool behind it, and every REST request in the
    process waits for lock_timeout."""
    ma = work.create_milestone("A", project="Apollo", actor="tester")["id"]
    mb = work.create_milestone("B", project="Apollo", actor="tester")["id"]
    task = work.create_task("t", milestone_id=ma, actor="tester")["id"]
    taken = _row_locks(monkeypatch)
    r = client.patch(f"/api/tasks/{task}", json={"priority": "high"})
    assert r.status_code == 200, r.text
    assert [row for row in taken if row[0] != "tasks"] == [], taken
    r = client.patch(f"/api/tasks/{task}", json={"milestone_id": mb})
    assert r.status_code == 200, r.text
    assert ("milestones", mb) in taken, taken


def test_a_task_create_holds_its_engagement_before_its_milestone(fresh_db, monkeypatch):
    """update_engagement holds the engagement and then writes its milestones.
    A create that holds the milestone first meets the engagement in its
    insert's foreign key check, and each waits on the other."""
    from app.services import engagements

    eng = engagements.create_engagement("Atlas", actor="tester")["id"]
    ms = work.create_milestone("Gate", project="Atlas", actor="tester")["id"]
    taken = _row_locks(monkeypatch)
    work.create_task("t", milestone_id=ms, engagement_id=eng, actor="tester")
    parents = [row for row in taken if row[0] in ("engagements", "milestones")]
    assert parents == [("engagements", eng), ("milestones", ms)], taken


def test_a_task_create_probes_its_event_before_its_parents(fresh_db, monkeypatch):
    """An approval holds the event and then the engagement
    (review._approve_change_locked). A create that held the engagement first
    and probed the event after deadlocks with it."""
    from app.services import engagements, schedule

    eng = engagements.create_engagement("Atlas", actor="tester")["id"]
    event = schedule.schedule_event("Kickoff", "2026-10-20T15:00", actor="tester")["id"]
    taken = _row_locks(monkeypatch)
    work.create_task("t", engagement_id=eng, event_id=event, actor="tester")
    order = [row for row in taken if row[0] in ("events", "engagements")]
    assert order == [("events", event), ("engagements", eng)], taken


def test_a_public_crew_create_holds_its_crew_before_its_milestone(fresh_db, monkeypatch):
    """work.create_task takes the crew row (scope.resolve_write) before the
    parents, and a crew-tier create_engagement holds the crew and then the
    orphan milestones. With the milestone first, the public door deadlocks
    with that adoption."""
    from app.extensions import ExtensionRegistry, JobExecutionContext
    from app.extensions.policy import PolicySubject
    from app.public import CreateTaskCommand, WorkItems
    from app.public.work import _bind_execution_context
    from app.services import crews

    users.ensure_user("ava")
    crew = crews.create_crew("Ops", actor="ava")["id"]
    ms = work.create_milestone("Orphan", project="Apollo", actor="ava")["id"]
    items = WorkItems(ExtensionRegistry.build(()).policy_engine)
    subject = PolicySubject("atlas-sync", kind="service")
    execution = _bind_execution_context(
        items,
        JobExecutionContext(
            policy=items._policy,
            work_items=items,
            subject=subject,
            run_id="r1",
            namespace="atlas.workplace.sync",
        ),
        subject=subject,
        namespace="atlas.workplace.sync",
        receipt_namespace="job:atlas.workplace.sync",
        correlation_id="r1",
        actor="ava",
        actor_kind="human",
        read_name="ava",
        read_strong=True,
    )
    taken = _row_locks(monkeypatch)
    items.create_task(
        CreateTaskCommand(title="t", milestone_id=ms, visibility="crew", crew_id=crew),
        execution.command_context(project_type=""),
    )
    assert taken.index(("crews", crew)) < taken.index(("milestones", ms)), taken


def test_the_prune_writes_shared_tables_in_rename_order(fresh_db, monkeypatch):
    """retention.prune is one transaction, and so is a rename. For the tables
    both write, the prune follows users._ATTRIBUTION, the order a plain
    rename walks."""
    from datetime import UTC, datetime, timedelta

    from app.services import review

    # one settled proposal past the horizon, or the pending_changes write
    # never runs and the order cannot be seen
    change = review.propose_change(
        "standup", "create", {"author": "ava", "yesterday": "x"}, actor="scout", requested_by="ava"
    )
    review.reject_change(change["id"], actor="ava", viewer=review.scope.Viewer("ava", True))
    old = (datetime.now(UTC) - timedelta(days=retention.DERIVED_COPY_DAYS + 1)).isoformat()
    db.execute("UPDATE pending_changes SET reviewed_at = ? WHERE id = ?", (old, change["id"]))
    written = []
    statement = re.compile(r"^\s*(?:DELETE\s+FROM|UPDATE)\s+(\w+)", re.I)

    def spying(name):
        real = getattr(db, name)

        def spy(sql, *args, **kwargs):
            m = statement.match(sql)
            if m and (not written or written[-1] != m.group(1)):
                written.append(m.group(1))
            return real(sql, *args, **kwargs)

        monkeypatch.setattr(db, name, spy)

    for name in ("execute", "execute_rowcount", "query"):
        spying(name)
    retention.prune(actor="tester")
    rank = {table: i for i, table in enumerate(users._ATTRIBUTION)}
    shared = [table for table in written if table in rank]
    assert {"pending_changes", "notifications", "browser_sessions"} <= set(shared), written
    assert shared == sorted(shared, key=rank.__getitem__), shared


def _claims_and_writes(monkeypatch) -> list[str]:
    """Identity locks, row holds and row writes, in statement order."""
    order: list[str] = []
    row_lock = re.compile(r"FROM (\w+) WHERE id = \? FOR UPDATE$|^UPDATE (\w+) SET")

    def spying(name):
        real = getattr(db, name)

        def spy(sql, *args, **kwargs):
            if m := row_lock.search(sql):
                order.append(m.group(1) or m.group(2))
            return real(sql, *args, **kwargs)

        monkeypatch.setattr(db, name, spy)

    for name in ("execute", "execute_rowcount", "query"):
        spying(name)
    real_lock = db.name_lock

    def lock_spy(namespace, name):
        if namespace == db.LOCK_IDENTITY:
            order.append(f"identity:{name}")
        real_lock(namespace, name)

    monkeypatch.setattr(db, "name_lock", lock_spy)
    return order


@pytest.mark.parametrize("entity", ["delegation", "authority"])
def test_an_approval_claims_the_agent_name_before_any_row(fresh_db, monkeypatch, entity):
    """users.rename_user takes the identity lock, then rewrites the task and
    the proposal that name the agent. An approval that holds either row first
    and claims the name second deadlocks with it."""
    from app.services import review, scope

    users.ensure_user("ava", kind="human")
    users.ensure_agent_identity("scout")
    payload = {
        "delegation": {
            "task_id": work.create_task("t", actor="ava")["id"],
            "agent": "scout",
            "sponsor": "ava",
        },
        "authority": {"agent": "scout", "entity": "note", "level": "review"},
    }[entity]
    change = review.propose_change(entity, "create", payload, actor="scout", origin="agent")
    order = _claims_and_writes(monkeypatch)
    review.approve_change(
        change["id"],
        actor="ava",
        strong=True,
        viewer=scope.Viewer("ava", True),
        administrator=True,
    )
    assert "pending_changes" in order, order
    assert order[0] == "identity:scout", order


def test_a_delegation_claims_the_agent_name_then_holds_the_task(fresh_db, monkeypatch):
    """The same cycle as above, from the direct door. The hold comes before
    the read it protects: the event at the end carries the tier read here."""
    from app.services import delegation

    users.ensure_user("ava", kind="human")
    users.ensure_agent_identity("scout")
    tid = work.create_task("t", actor="ava")["id"]
    order = _claims_and_writes(monkeypatch)
    held = _row_locks(monkeypatch)
    delegation.delegate_task(tid, "scout", "ava", actor="ava")
    assert order[0] == "identity:scout", order
    assert ("tasks", tid) in held, held


def test_an_authority_change_claims_the_agent_name_first(fresh_db, monkeypatch):
    from app.services import delegation

    users.ensure_agent_identity("scout")
    order = _claims_and_writes(monkeypatch)
    delegation.set_authority("scout", "note", "forbidden", actor="ava")
    assert order[:1] == ["identity:scout"], order


def test_a_claim_holds_its_task_before_it_reads_the_status(fresh_db, monkeypatch):
    """Two workers that both read `todo` would both claim the task."""
    from conftest import _delegated_task

    from app.services import delegation

    tid = _delegated_task(fresh_db)
    held = _row_locks(monkeypatch)
    delegation.claim_task(tid, actor="scout")
    assert held[:1] == [("tasks", tid)], held


def test_a_send_back_holds_its_task(fresh_db, monkeypatch):
    """The delegate read decides the wake. Without the hold, a reassignment
    that lands before the enqueue wakes an agent that lost the task."""
    from conftest import _delegated_task

    from app.services import delegation, review, scope

    tid = _delegated_task(fresh_db)
    pid = delegation.submit_completion(tid, "done", actor="scout")["proposal_id"]
    held = _row_locks(monkeypatch)
    review.reject_change(
        pid,
        "use pg17",
        actor="mira",
        strong=True,
        viewer=scope.Viewer("mira", True),
        send_back=True,
    )
    assert ("tasks", tid) in held, held


def test_a_rename_claims_both_names_in_sorted_order(fresh_db, monkeypatch):
    """Two opposing renames that each claim their own name first deadlock."""
    users.ensure_user("zoe", kind="human")
    order = _claims_and_writes(monkeypatch)
    users.rename_user("zoe", "abe", actor="ops")
    assert order[:2] == ["identity:abe", "identity:zoe"], order


@pytest.mark.parametrize("claim", ["ensure_user", "claim_content_identity"])
def test_a_name_is_locked_before_the_read_that_decides_it(fresh_db, monkeypatch, claim):
    """No unique index covers the folded name, and an owner check is a read
    followed by a write. Without the lock, two callers both pass the read."""
    steps: list[str] = []
    real_query, real_lock = db.query, db.name_lock

    def query_spy(sql, params=()):
        if "FROM users" in sql:
            steps.append("read")
        return real_query(sql, params)

    def lock_spy(namespace, name):
        steps.append(f"lock:{name}")
        real_lock(namespace, name)

    if claim == "claim_content_identity":
        users.ensure_user("bard", kind="human")
        monkeypatch.setattr(users, "_content_machine_claims", lambda: {"bard": "bard"})
    monkeypatch.setattr(db, "query", query_spy)
    monkeypatch.setattr(db, "name_lock", lock_spy)
    if claim == "ensure_user":
        users.ensure_user("Mira")
        assert steps[:2] == ["lock:mira", "read"], steps
    else:
        with pytest.raises(ValueError, match="requires an agent row"):
            users.claim_content_identity("bard")
        assert steps[:2] == ["lock:bard", "read"], steps
