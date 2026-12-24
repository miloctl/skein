"""Two transactions that lock the same rows in opposite orders deadlock.

PostgreSQL detects the cycle and aborts one side, which answers 503
(db.BUSY_ERRORS) - so the failure is a refused request, never a hang, and a
test that races two transactions is a flaky test. These pin the ORDER
instead: the statement order inside one transaction is its lock order.
"""

import re

import pytest
from conftest import _strong

from app import config, db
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


_CREW_CREATES = {
    "milestone": ("work", "create_milestone", {}),
    "task": ("work", "create_task", {}),
    "engagement": ("engagements", "create_engagement", {}),
    "lesson": ("engagements", "record_lesson", {}),
    "blocker": ("blockers", "raise_blocker", {}),
    "promise": ("promises", "add_promise", {"to_whom": "the board"}),
    "request": ("intake", "submit_request", {}),
}


@pytest.mark.parametrize("kind", _CREW_CREATES)
def test_a_crew_create_holds_its_crew_until_the_insert(fresh_db, monkeypatch, kind):
    """The hold lasts for one transaction. If the tier is resolved before the
    transaction opens, remove_member commits in between and a person who left
    still files a row into the crew."""
    import importlib

    from app.services import crews

    users.ensure_user("ava")
    crew = crews.create_crew("Ops", actor="ava")["id"]
    module, name, fields = _CREW_CREATES[kind]
    create = getattr(importlib.import_module(f"app.services.{module}"), name)
    taken = _row_locks(monkeypatch)
    create("Crew only", **fields, actor="ava", visibility="crew", crew_id=crew)
    assert ("crews", crew) in taken, taken


def test_a_blocker_holds_its_event_then_its_task_before_its_insert(fresh_db, monkeypatch):
    """schedule.link_item holds the event and then the task, so the opposite
    order deadlocks with it. The task's status decides whether the blocker
    moves it to Blocked: without the hold, a task that somebody finishes in
    between is reopened and loses its completed_at."""
    from app.services import blockers, schedule

    event = schedule.schedule_event("Sync", "2026-10-20T15:00", actor="tester")["id"]
    task = work.create_task("t", actor="tester")["id"]
    steps: list[str] = []
    step = re.compile(r"(INSERT INTO blockers)|FROM (\w+) .* FOR (?:UPDATE|KEY SHARE)$")
    real_query, real_execute = db.query, db.execute

    def spying(real):
        def spy(sql, params=()):
            if m := step.search(sql):
                steps.append(m.group(1) or m.group(2))
            return real(sql, params)

        return spy

    monkeypatch.setattr(db, "query", spying(real_query))
    monkeypatch.setattr(db, "execute", spying(real_execute))
    blockers.raise_blocker("Vendor key", task_id=task, event_id=event, actor="tester")
    assert steps[:3] == ["events", "tasks", "INSERT INTO blockers"], steps


def test_a_meeting_link_holds_the_event_then_the_row(fresh_db, monkeypatch):
    """review.approve_change holds a create's parents in that order, so a link
    that holds the task first deadlocks with it."""
    from app.services import schedule

    event = schedule.schedule_event("Sync", "2026-10-20T15:00", actor="tester")["id"]
    task = work.create_task("t", actor="tester")["id"]
    taken = _row_locks(monkeypatch)
    schedule.link_item(event, "task", task, actor="tester")
    assert taken == [("events", event), ("tasks", task)], taken


def test_an_event_edit_holds_the_event_before_it_reads_the_times(fresh_db, monkeypatch):
    """An edit of the start and an edit of the end each check the stored other
    half. Without the hold both pass, and the event ends before it starts."""
    from app.services import schedule

    event = schedule.schedule_event("Sync", "2026-10-20T15:00", actor="tester")["id"]
    taken = _row_locks(monkeypatch)
    schedule.update_event(event, ends_at="2026-10-20T16:00", actor="tester")
    assert taken == [("events", event)], taken


def test_a_new_routine_locks_its_owner_before_the_count(fresh_db, monkeypatch):
    """The cap is a read that decides an insert. Without the lock, two creates
    both see room and both take it."""
    from app.services import routines

    users.ensure_user("mira")
    steps: list[str] = []
    real_query, real_lock = db.query, db.name_lock

    def query_spy(sql, params=()):
        if "COUNT(*) AS n FROM routines" in sql:
            steps.append("count")
        return real_query(sql, params)

    def lock_spy(namespace, name):
        if namespace == db.LOCK_IDENTITY:
            steps.append(f"lock:{name}")
        real_lock(namespace, name)

    monkeypatch.setattr(db, "query", query_spy)
    monkeypatch.setattr(db, "name_lock", lock_spy)
    routines.create_routine({"title": "Sweep", "weekdays": "1", "at_time": "07:00"}, actor="mira")
    assert steps[:2] == ["lock:mira", "count"], steps


def test_a_routine_firing_claims_its_names_before_its_row(fresh_db, monkeypatch):
    """users.rename_user takes the identity lock, then rewrites routines. A
    firing that holds the routine first deadlocks with it."""
    from datetime import datetime

    from app.services import routines

    users.ensure_user("mira")
    made = routines.create_routine(
        {"title": "Sweep", "weekdays": "1", "at_time": "07:00"}, actor="mira"
    )
    order = _claims_and_writes(monkeypatch)
    assert routines.fire_due(made["id"], datetime.fromisoformat(made["next_at"])) == "fired"
    assert order[:2] == ["identity:mira", "routines"], order


@pytest.mark.parametrize("job", ["week_close", "week_open"])
def test_a_week_ritual_locks_its_week_before_the_claim(fresh_db, monkeypatch, job):
    """A repeat that reads the claim before the first report exists answers
    with no report, and two forced runs both insert one."""
    from app.services import rituals

    steps: list[str] = []
    real_claim, real_lock = db.claim_job, db.name_lock

    def claim_spy(name, run_key, **kwargs):
        steps.append(f"claim:{name}")
        return real_claim(name, run_key, **kwargs)

    def lock_spy(namespace, name):
        if namespace == db.LOCK_JOB:
            steps.append(f"lock:{name.split(':')[0]}")
        real_lock(namespace, name)

    monkeypatch.setattr(db, "claim_job", claim_spy)
    monkeypatch.setattr(db, "name_lock", lock_spy)
    getattr(rituals, job)(actor="tester")
    assert steps[:2] == [f"lock:{job}", f"claim:{job}"], steps


def test_a_pairing_locks_before_it_looks_for_an_open_pair(fresh_db, monkeypatch):
    """The read decides the insert. Without the lock, a double click passes the
    check twice, and the unique index turns the second one into a 500."""
    from app.services import pairings

    for name in ("ava", "bo"):
        users.ensure_user(name)
    steps: list[str] = []
    real_query, real_lock = db.query, db.name_lock

    def query_spy(sql, params=()):
        if "FROM one_on_one_pairs" in sql:
            steps.append("read")
        return real_query(sql, params)

    def lock_spy(namespace, name):
        if namespace == db.LOCK_PAIRING:
            steps.append("lock")
        real_lock(namespace, name)

    monkeypatch.setattr(db, "query", query_spy)
    monkeypatch.setattr(db, "name_lock", lock_spy)
    pairings.propose("bo", actor="ava", role="lead")
    assert steps[:2] == ["lock", "read"], steps


@pytest.mark.parametrize("change", ["edit", "add", "remove"])
def test_a_crew_change_holds_the_crew_before_its_steward_check(fresh_db, monkeypatch, change):
    """The steward check and the one-steward floor are reads that decide a
    write. Without the hold, two changes each see the other's steward, and the
    crew ends with none."""
    from app.services import crews

    for name in ("ava", "bo"):
        users.ensure_user(name)
    crew = crews.create_crew("Ops", actor="ava")["id"]
    crews.add_member(crew, "bo", actor="ava")
    steps: list[str] = []
    real = db.query

    def spy(sql, params=()):
        if m := re.search(r"FROM (crews WHERE id = \? FOR UPDATE$|crew_members)", sql):
            steps.append(m.group(1).split()[0])
        return real(sql, params)

    monkeypatch.setattr(db, "query", spy)
    if change == "edit":
        crews.update_crew(crew, name="Platform", actor="ava")
    elif change == "add":
        crews.add_member(crew, "bo", role="steward", actor="ava")
    else:
        crews.remove_member(crew, "bo", actor="ava")
    assert steps[:2] == ["crews", "crew_members"], steps


@pytest.mark.parametrize("close", ["resolve", "escalate", "rest", "approve"])
def test_a_blocker_close_holds_its_task_before_the_blocker(client, monkeypatch, close):
    """Every task write holds the task first. Without the hold, two resolves
    of a task's last two blockers each see the other one open and the task
    stays Blocked, and an escalation notice can describe two projects."""
    from app.services import blockers, review

    task = work.create_task("t", actor="tester")["id"]
    bid = blockers.raise_blocker("Vendor key", task_id=task, actor="tester")["id"]
    db.execute("UPDATE blockers SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (bid,))
    change = review.propose_change(
        "blocker", "update", {"resolution": "fixed"}, entity_id=bid, actor="agent-x"
    )["id"]
    order = _claims_and_writes(monkeypatch)
    if close == "resolve":
        blockers.resolve_blocker(bid, actor="tester")
    elif close == "rest":
        r = client.post(f"/api/blockers/{bid}/resolve", json={"resolution": "fixed"})
        assert r.status_code == 200, r.text
    elif close == "approve":
        review.approve_change(change, actor="tester")
    else:
        assert blockers.sweep_escalations()
    held = [table for table in order if table in ("tasks", "blockers")]
    assert held[:2] == ["tasks", "blockers"], order


def test_the_escalation_sweep_holds_its_tasks_in_id_order(fresh_db, monkeypatch):
    """The sweep is one transaction over every due blocker. In the order of
    the blockers, it can hold one task and wait for a week plan that holds
    the other."""
    from app.services import blockers

    ta = work.create_task("ta", actor="tester")["id"]
    tb = work.create_task("tb", actor="tester")["id"]
    for task in (tb, ta):
        blockers.raise_blocker("Vendor key", task_id=task, actor="tester")
    db.execute("UPDATE blockers SET created_at = '2020-01-01T00:00:00+00:00'")
    taken = _row_locks(monkeypatch)
    assert len(blockers.sweep_escalations()) == 2
    assert [row for row in taken if row[0] == "tasks"] == [("tasks", ta), ("tasks", tb)]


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


@pytest.mark.parametrize("attached", [True, False])
def test_a_model_turn_holds_its_lease_before_the_session_lock(fresh_db, monkeypatch, attached):
    """A fenced session write holds the lease row first (leases.lock_fences),
    so the opposite order deadlocks with it. Without the session lock, a
    command bridge still writes while build_agent reads the history. Without
    the upload lock, a delete of a file misses the turn that reads it. A turn
    with no new file reads the earlier ones again from its session."""
    from app.services import chat_threads, uploads

    saved = uploads.save_upload("a.txt", b"x", owner="tester")
    steps: list[str] = []
    real_claim, real_lock = db.claim_job, db.name_lock

    def claim_spy(job, run_key, **kwargs):
        steps.append(job)
        return real_claim(job, run_key, **kwargs)

    def lock_spy(namespace, name):
        steps.append(f"{namespace}:{name}")
        real_lock(namespace, name)

    chat_threads.claim_thread("t", "tester")
    monkeypatch.setattr(db, "claim_job", claim_spy)
    monkeypatch.setattr(db, "name_lock", lock_spy)
    chat_threads.start_model_turn("t", "tester", [saved["id"]] if attached else [])
    assert steps == ["chat-turn:t", f"{db.LOCK_UPLOAD}:tester", f"{db.LOCK_SESSION}:t"], steps


def test_a_flock_trace_holds_its_chat(fresh_db, monkeypatch):
    """Without the hold, a delete that commits after the read leaves a trace
    that no later delete finds."""
    from app.services import chat_threads, flocks

    chat_threads.claim_thread("t", "tester")
    held = _row_locks(monkeypatch)
    assert flocks.record_trace("t", "tester", "delivery", [])
    assert held == [("chat_threads", "t")], held


def test_a_reasoning_pick_holds_its_chat(fresh_db, monkeypatch):
    """The chat's model decides whether the level is accepted. Without the
    hold, a /model after the read leaves a level the new model refuses."""
    from app.services import chat_threads

    chat_threads.claim_thread("t", "tester")
    held = _row_locks(monkeypatch)
    chat_threads.set_thread_reasoning("t", "tester", "")
    assert held == [("chat_threads", "t")], held


_ROOM_WRITES = {
    "add_agent": lambda ct, room, _i, _m: ct.add_shared_chat_agent(
        room, "mira", "growth-mentor", share_history=False
    ),
    "invite": lambda ct, room, _i, _m: ct.invite_to_shared_chat(
        room, "mira", "bo", share_history=True
    ),
    "accept": lambda ct, _r, invitation, _m: ct.accept_shared_chat_invitation(invitation, "dana"),
    "decline": lambda ct, _r, invitation, _m: ct.decline_shared_chat_invitation(invitation, "dana"),
    "revoke": lambda ct, room, invitation, _m: ct.revoke_shared_chat_invitation(
        room, "mira", invitation
    ),
    "post": lambda ct, room, _i, _m: ct.post_shared_message(room, "mira", "hello", "k2"),
    "delete": lambda ct, room, _i, message: ct.delete_shared_message(room, "mira", message),
    "role": lambda ct, room, _i, _m: ct.set_shared_member_role(room, "mira", "mira", "steward"),
    "archive": lambda ct, room, _i, _m: ct.set_shared_chat_archived(room, "mira", True),
}
_SECOND_NAME = {"add_agent": "growth-mentor", "invite": "bo"}


@pytest.mark.parametrize("write", _ROOM_WRITES)
def test_a_shared_room_write_claims_its_names_then_the_room(fresh_db, monkeypatch, write):
    """users.rename_user claims the name and then moves the memberships, so a
    write that holds the room first deadlocks with it. The room row is the
    lock every membership decision shares: without it, an accept lands in a
    room that an archive just closed."""
    from app.services import chat_threads

    for name in ("mira", "dana", "bo"):
        users.ensure_user(name)
    room = chat_threads.create_shared_chat("Launch", "mira")["id"]
    invitation = chat_threads.invite_to_shared_chat(room, "mira", "dana", share_history=True)["id"]
    message = chat_threads.post_shared_message(room, "mira", "first", "k1")["id"]
    order = _claims_and_writes(monkeypatch)
    _ROOM_WRITES[write](chat_threads, room, invitation, message)
    claimed = order[: order.index("chat_threads")]
    assert all(step.startswith("identity:") for step in claimed), order
    actor = "dana" if write in ("accept", "decline") else "mira"
    assert {f"identity:{n}" for n in (actor, _SECOND_NAME.get(write, actor))} <= set(claimed), order


def test_a_shared_turn_holds_the_room_before_it_claims_the_run(fresh_db, monkeypatch):
    """Removing a member and archiving the room hold the room row. A claim
    without it can pass on a membership that a removal is about to end, and
    the agent then reads a room for a person who is no longer in it."""
    from app.services import chat_threads, shared_chat_agents

    monkeypatch.setattr(shared_chat_agents, "kick", lambda: False)
    users.ensure_user("mira")
    room = chat_threads.create_shared_chat("Launch", "mira")["id"]
    chat_threads.add_shared_chat_agent(room, "mira", "growth-mentor", share_history=False)
    chat_threads.post_shared_message(
        room, "mira", "@growth-mentor look", "k1", invoke_agent="growth-mentor"
    )
    held: list[str] = []
    row_lock = re.compile(r"FROM (\w+) WHERE \w+ = \? FOR UPDATE$")
    real = db.query

    def spy(sql, params=()):
        if m := row_lock.search(sql):
            held.append(m.group(1))
        return real(sql, params)

    monkeypatch.setattr(db, "query", spy)
    assert shared_chat_agents.claim_next()["agent"] == "growth-mentor"
    assert held[:2] == ["chat_threads", "chat_agent_runs"], held


def _locks_and_reads(monkeypatch, locks: dict[int, str], *tables: str) -> list[str]:
    """The named locks and the reads of `tables`, first occurrence only, in
    statement order."""
    steps: list[str] = []
    read = re.compile(r"^SELECT .*? FROM (\w+)")
    real_query, real_lock = db.query, db.name_lock

    def note(step):
        if step not in steps:
            steps.append(step)

    def query_spy(sql, params=()):
        if (m := read.search(sql)) and m.group(1) in tables:
            note(m.group(1))
        return real_query(sql, params)

    def lock_spy(namespace, name):
        if namespace in locks:
            note(f"{locks[namespace]}:{name}")
        real_lock(namespace, name)

    monkeypatch.setattr(db, "query", query_spy)
    monkeypatch.setattr(db, "name_lock", lock_spy)
    return steps


def test_a_forge_event_holds_its_task_before_the_policy_judges_it(fresh_db, monkeypatch):
    """The rule reads the task's project type and tier. Without the hold, the
    task can move onto a regulated engagement between that read and the write."""
    from app.main import create_app
    from app.services import forge, policy_context

    tid = work.create_task("t", actor="ava")["id"]
    registry = create_app().state.skein_registry
    held = _row_locks(monkeypatch)
    judged: list[list[tuple[str, int]]] = []
    existing = policy_context.existing

    def spy(entity, entity_id):
        judged.append(list(held))
        return existing(entity, entity_id)

    monkeypatch.setattr(policy_context, "existing", spy)
    forge.apply_delivery(registry, "push", {"ref": f"refs/heads/task/{tid}-x"}, "d1", "0" * 64)
    assert judged[:1] == [[("tasks", tid)]], judged


@pytest.mark.parametrize("write", ["save", "restore"])
def test_a_document_write_holds_its_row(fresh_db, monkeypatch, write):
    """The head revision decides whether the base is current. Without the
    hold, two saves from one base both pass, and one fails on the duplicate
    revision in place of the answer that names the newer text."""
    from app.services import documents

    doc = documents.create_document("Plan", "# plan", actor="ava")["id"]
    documents.save_document(doc, "# plan b", 1, actor="ava")
    held = _row_locks(monkeypatch)
    if write == "save":
        documents.save_document(doc, "# plan c", 2, actor="ava")
    else:
        documents.restore_revision(doc, 1, 2, actor="ava")
    assert held[:1] == [("artifacts", doc)], held


@pytest.mark.parametrize("write", ["save", "delete"])
def test_an_upload_write_locks_its_owner_before_it_reads(fresh_db, monkeypatch, write):
    """The quota is a read that decides an insert. Without the lock, two
    uploads at once both see room and both take it."""
    from app.services import uploads

    saved = uploads.save_upload("a.txt", b"x", owner="ava")
    steps = _locks_and_reads(monkeypatch, {db.LOCK_UPLOAD: "upload"}, "artifacts")
    if write == "save":
        uploads.save_upload("b.txt", b"y", owner="ava")
    else:
        uploads.delete_upload(saved["id"], "ava")
    assert steps == ["upload:ava", "artifacts"], steps


def test_a_key_mint_locks_its_owner_before_the_active_check(fresh_db, monkeypatch):
    """users.set_active revokes every key under this lock. A check before it
    leaves a live key behind the revocation."""
    from app.services import api_keys

    users.ensure_user("ava")
    steps = _locks_and_reads(monkeypatch, {db.LOCK_IDENTITY: "identity"}, "users")
    api_keys.create_key("ava")
    assert steps == ["identity:ava", "users"], steps


def test_an_mcp_registration_locks_before_each_read_that_decides_it(fresh_db, monkeypatch):
    """users.set_active holds the identity lock, so an owner check before it
    stores a credential for an account that is off. The server lock covers
    the name and the count, or two requests pass the limit together."""
    from app.services import mcp_servers

    users.ensure_user("ava")
    monkeypatch.setattr(mcp_servers, "check_url", lambda url: None)
    locks = {db.LOCK_IDENTITY: "identity", db.LOCK_MCP_SERVER: "server"}
    steps = _locks_and_reads(monkeypatch, locks, "users", "mcp_servers")
    mcp_servers.add("ava", "jira", "https://jira.example/mcp", actor="ava")
    assert steps == ["identity:ava", "users", "server:ava", "mcp_servers"], steps


@pytest.mark.parametrize("door", ["resolve", "bind_existing"])
def test_an_oidc_bind_locks_the_subject_then_the_name_then_reads_it(fresh_db, monkeypatch, door):
    """A first sign-in and an operator's bind of one person deadlock if one of
    them claims the name first. A read before the name lock lets two subjects
    with one display name share an account."""
    from app.services import oidc_identities

    if door == "bind_existing":
        users.ensure_user("ava", kind="human")
    subject = oidc_identities._subject_key("https://idp.example", "sub-ava")
    locks = {db.LOCK_OIDC_IDENTITY: "subject", db.LOCK_IDENTITY: "identity"}
    steps = _locks_and_reads(monkeypatch, locks, "users")
    getattr(oidc_identities, door)("https://idp.example", "sub-ava", "ava")
    assert steps == [f"subject:{subject}", "identity:ava", "users"], steps


def test_a_rename_claims_both_names_in_sorted_order(fresh_db, monkeypatch):
    """Two opposing renames that each claim their own name first deadlock."""
    users.ensure_user("zoe", kind="human")
    order = _claims_and_writes(monkeypatch)
    users.rename_user("zoe", "abe", actor="ops")
    assert order[:2] == ["identity:abe", "identity:zoe"], order


def test_a_merge_request_claims_both_names_in_order_before_it_writes(fresh_db, monkeypatch):
    """Two accounts that ask to merge into each other deadlock if each claims
    its own name first. A rename that crosses the insert leaves a request for
    a released name."""
    from app.services import merges

    for name in ("abe", "zoe"):
        users.ensure_user(name)
    order = _claims_and_writes(monkeypatch)
    merges.request("abe", actor="zoe")
    assert order[:3] == ["identity:abe", "identity:zoe", "merge_requests"], order


def test_a_merge_confirm_claims_both_names_before_its_request(fresh_db, monkeypatch):
    """rename_user claims the names and then cancels the requests that name
    them. A confirm that holds the request first deadlocks with it."""
    from app.services import merges

    for name in ("abe", "zoe"):
        users.ensure_user(name)
    asked = merges.request("abe", actor="zoe")["id"]
    order = _claims_and_writes(monkeypatch)
    merges.confirm(asked, actor="abe")
    assert order[:3] == ["identity:abe", "identity:zoe", "merge_requests"], order


def test_a_share_holds_its_row_before_it_decides(fresh_db, monkeypatch):
    """The search text comes from this read. Unheld, an edit that lands before
    the write leaves the shared row findable by its old words."""
    from app.services import collab, sharing

    users.ensure_user("ava")
    note = collab.save_note("t", "c", author="ava", actor="ava", visibility="private")["id"]
    taken = _row_locks(monkeypatch)
    sharing.share_with_team("notes", note, actor="ava")
    assert taken[:1] == [("notes", note)], taken


@pytest.mark.parametrize("kind", ["task", "decision", "blocker"])
def test_a_comment_holds_its_parent_before_it_decides(fresh_db, monkeypatch, kind):
    """The parent's tier decides the comment's, and its delegate decides who
    can post with no review. Unheld, a share that commits before the insert
    leaves a comment that the thread's new readers never see."""
    from app.services import blockers, collab, comments

    users.ensure_user("ava")
    pid = {
        "task": lambda: work.create_task("t", actor="ava"),
        "decision": lambda: collab.record_decision("d", "d", actor="ava"),
        "blocker": lambda: blockers.raise_blocker("b", actor="ava"),
    }[kind]()["id"]
    taken = _row_locks(monkeypatch)
    comments.add_comment("hello", actor="ava", **{f"{kind}_id": pid})
    assert taken[:1] == [(f"{kind}s", pid)], taken


@pytest.mark.parametrize("write", ["comment", "comment edit", "share", "task edit", "chat link"])
def test_a_route_holds_the_row_before_the_policy_judges_it(client, monkeypatch, write):
    """The rule reads the row's project type and tier. Without the hold, the
    row can move to a regulated engagement between that read and the write."""
    from app.routes import api
    from app.services import comments, engagements

    users.ensure_user("tester")
    task = work.create_task("t", actor="tester")["id"]
    engagement = engagements.create_engagement("Atlas", actor="tester")["id"]
    comment = comments.add_comment("hello", actor="tester", task_id=task)["id"]
    headers = _strong(client)
    client.post("/api/chat", json={"thread_id": "held", "message": "/help"}, headers=headers)
    taken = _row_locks(monkeypatch)
    judged: list[list[tuple[str, int]]] = []
    real = api.decide

    def spy(*args, **kwargs):
        judged.append(list(taken))
        return real(*args, **kwargs)

    monkeypatch.setattr(api, "decide", spy)
    method, path, body, row = {
        "comment": ("POST", f"/api/tasks/{task}/comments", {"body": "x"}, ("tasks", task)),
        "comment edit": ("PATCH", f"/api/comments/{comment}", {"body": "x"}, ("tasks", task)),
        "share": ("POST", f"/api/share/tasks/{task}", {}, ("tasks", task)),
        "task edit": ("PATCH", f"/api/tasks/{task}", {"priority": "high"}, ("tasks", task)),
        "chat link": (
            "PATCH",
            "/api/chats/held",
            {"engagement_id": engagement},
            ("engagements", engagement),
        ),
    }[write]
    sent = client.request(method, path, json=body, headers=headers)
    assert judged, sent.text
    assert judged[0][:1] == [row], judged


@pytest.mark.parametrize("write", ["edit", "delete"])
def test_a_comment_change_holds_the_comment_before_it_decides(fresh_db, monkeypatch, write):
    """The author and the tombstone decide the write. Unheld, an edit that
    read the comment before a delete committed writes text into a tombstone,
    and fails on the table's own check."""
    from app.services import comments

    users.ensure_user("ava")
    task = work.create_task("t", actor="ava")["id"]
    cid = comments.add_comment("hello", actor="ava", task_id=task)["id"]
    taken = _row_locks(monkeypatch)
    if write == "edit":
        comments.edit_comment(cid, "goodbye", actor="ava")
    else:
        comments.delete_comment(cid, actor="ava")
    assert taken[:1] == [("comments", cid)], taken


def test_a_memory_share_holds_its_row_before_it_decides(fresh_db, monkeypatch):
    """Two shares of one memory both read "none waits". Unheld, both file a
    proposal, and the two approvals tell the team the same fact twice."""
    from app.services import memory

    for name in ("ava", "bo"):
        users.ensure_user(name)
    mid = memory.remember("reviews after lunch", user="ava", actor="ava")["id"]
    taken = _row_locks(monkeypatch)
    memory.propose_team_memory(actor="ava", memory_id=mid)
    assert taken[:1] == [("memories", mid)], taken


def test_a_handoff_claims_its_day_before_it_looks_for_the_row(fresh_db, monkeypatch):
    """One engagement has one handoff row per day. Unheld, two generators both
    find no row, and Reports lists the same handoff twice."""
    from app.services import engagements, handoff

    eng = engagements.create_engagement("Atlas", actor="tester")["id"]
    steps: list[str] = []
    real_query, real_lock = db.query, db.name_lock

    def query_spy(sql, params=()):
        if "FROM artifacts WHERE kind = 'handoff'" in sql:
            steps.append("read")
        return real_query(sql, params)

    def lock_spy(namespace, name):
        if namespace == db.LOCK_ARTIFACT:
            steps.append("lock")
        real_lock(namespace, name)

    monkeypatch.setattr(db, "query", query_spy)
    monkeypatch.setattr(db, "name_lock", lock_spy)
    handoff.generate_handoff(eng, actor="tester")
    assert steps == ["lock", "read"], steps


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


def test_a_strategy_change_locks_the_session_before_it_reads_it(fresh_db, monkeypatch):
    """A message that a command bridge writes between the read and the update
    makes the stored replay offset wrong."""
    from app.agents import session_log, team_agent
    from app.services import chat_threads

    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "anthropic")
    monkeypatch.setattr(config, "MODEL_PROVIDER_ERROR", "")
    chat_threads.claim_thread("t", "tester")
    session_log.log_exchange("t", "tester", "/briefing", "3 tasks")
    monkeypatch.setattr(config, "CONTEXT_STRATEGY", "summarize")
    manager = team_agent._conversation_manager()
    steps = _locks_and_reads(monkeypatch, {db.LOCK_SESSION: "session"}, "session_agents")
    team_agent._reconcile_session_strategy("t", manager)
    assert steps == ["session:t", "session_agents"], steps


def test_a_command_bridge_holds_its_chat(fresh_db, monkeypatch):
    """Unheld, a delete of the chat commits between the check and the write,
    and the session of a deleted chat stays in the database."""
    from app.agents import session_log
    from app.services import chat_threads

    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "anthropic")
    monkeypatch.setattr(config, "MODEL_PROVIDER_ERROR", "")
    chat_threads.claim_thread("t", "tester")
    taken = _row_locks(monkeypatch)
    session_log.log_exchange("t", "tester", "/briefing", "3 tasks")
    assert ("chat_threads", "t") in taken, taken


def test_the_morning_sweep_holds_the_task_before_its_claim(fresh_db, monkeypatch):
    """delegate_task holds the task first too. A claim taken before the task
    deadlocks with a second sweep that waits for the claim."""
    from app.services import agent_runner, delegation

    users.ensure_user("research-agent", kind="agent")
    users.ensure_user("tester")
    task = work.create_task("late", actor="tester")["id"]
    delegation.delegate_task(
        task, agent="research-agent", sponsor="tester", check_in_at="2020-01-01", actor="tester"
    )
    order: list[str] = []
    query, claim = db.query, db.claim_job

    def spy(sql, params=()):
        if "FROM tasks" in sql and "FOR UPDATE" in sql:
            order.append(f"task {params[0]}")
        return query(sql, params)

    monkeypatch.setattr(db, "query", spy)
    monkeypatch.setattr(db, "claim_job", lambda *a, **k: order.append("claim") or claim(*a, **k))
    assert agent_runner.sweep()["swept"] == 1
    assert order == [f"task {task}", "claim"]
