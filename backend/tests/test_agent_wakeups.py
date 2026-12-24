"""Durable, coalesced wake requests for explicitly delegated agent work."""

import threading
import time

import pytest
from conftest import _delegated_task


@pytest.fixture(autouse=True)
def _wake_lifecycle(monkeypatch):
    from app.services import agent_wakeups

    monkeypatch.setattr(agent_wakeups, "_shutdown", threading.Event())


def _mint(db, name, kind="human"):
    db.execute(
        "INSERT INTO users (name, kind, active, created_at) VALUES (?, ?, 1, ?)",
        (name, kind, db.now()),
    )


def test_enqueue_coalesces_pending_and_running_work(fresh_db):
    from app.services import agent_wakeups

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
        agent_wakeups.enqueue("backend-architect", 81, requested_by="sponsor")
    row = fresh_db.query_row("SELECT * FROM agent_wakeups WHERE agent = ?", ("backend-architect",))
    assert row["status"] == "pending"
    assert row["trigger_task_id"] == 81
    assert row["rerun_requested"] == 0

    fresh_db.execute(
        "UPDATE agent_wakeups SET status = 'running', started_at = ?, attempts = 1 WHERE agent = ?",
        (fresh_db.now(), "backend-architect"),
    )
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 82, requested_by="sponsor")
    row = fresh_db.query_row("SELECT * FROM agent_wakeups WHERE agent = ?", ("backend-architect",))
    assert row["status"] == "running"
    assert row["trigger_task_id"] == 82
    assert row["rerun_requested"] == 1


def test_worker_claim_and_finish_requeue_one_follow_up(fresh_db):
    from app.services import agent_wakeups

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
    claim = agent_wakeups.claim_next()
    assert claim and claim["status"] == "running"
    assert claim["thread_id"] == "wake:backend-architect:1"

    fresh_db.execute(
        "UPDATE agent_wakeups SET rerun_requested = 1 WHERE agent = ?",
        ("backend-architect",),
    )
    agent_wakeups.finish(claim, {"ran": True, "fault": False, "reason": ""})
    row = fresh_db.query_row("SELECT * FROM agent_wakeups WHERE agent = ?", ("backend-architect",))
    assert row["status"] == "pending"
    assert row["rerun_requested"] == 0

    second = agent_wakeups.claim_next()
    assert second and second["attempts"] == 2
    agent_wakeups.finish(second, {"ran": True, "fault": False, "reason": ""})
    assert agent_wakeups.status("backend-architect")["status"] == "completed"


def test_drain_runs_one_explicit_bounded_turn(fresh_db, monkeypatch):
    from app.services import agent_runner, agent_wakeups

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
    calls = []

    def run_one(agent, **kwargs):
        calls.append((agent, kwargs))
        return {"agent": agent, "ran": True, "fault": False, "reason": ""}

    registry = type("Registry", (), {"policy_engine": object()})()
    monkeypatch.setattr(agent_wakeups, "_extensions", registry)
    monkeypatch.setattr(agent_runner, "run_one", run_one)
    agent_wakeups._drain()

    assert calls[0][0] == "backend-architect"
    assert calls[0][1]["explicit_key"] == "1"
    assert calls[0][1]["allowed_tools"] == agent_wakeups.WAKE_TOOLS
    # a wake worker is a bare thread with no ambient policy engine, so the
    # composed root must travel explicitly or every wake fails before the
    # provider is reached
    assert calls[0][1]["extensions"] is registry
    assert agent_wakeups.status("backend-architect")["status"] == "completed"


def test_commit_starts_the_worker_when_background_jobs_are_enabled(fresh_db, monkeypatch):
    from app import config
    from app.services import agent_runner, agent_wakeups

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    called = threading.Event()

    def run_one(agent, **_kwargs):
        called.set()
        return {"agent": agent, "ran": True, "fault": False, "reason": ""}

    monkeypatch.setattr(config, "SCHEDULER_ENABLED", True)
    monkeypatch.setattr(agent_runner, "run_one", run_one)
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")

    assert called.wait(timeout=3)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if agent_wakeups.status("backend-architect")["status"] == "completed":
            break
        time.sleep(0.01)
    assert agent_wakeups.status("backend-architect")["status"] == "completed"


def test_pause_keeps_pending_wake_idle_without_respawning(fresh_db, monkeypatch):
    from app import config
    from app.services import agent_runner, agent_wakeups, settings

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    starts: list[object] = []

    class ProbeThread:
        def __init__(self, *, target, **_kwargs):
            self.target = target

        def start(self):
            starts.append(self.target)

    monkeypatch.setattr(config, "SCHEDULER_ENABLED", True)
    monkeypatch.setattr(agent_wakeups.threading, "Thread", ProbeThread)
    settings.set_agent_automation(False, actor="sponsor")
    try:
        with fresh_db.transaction():
            agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
        projected = agent_wakeups.status("backend-architect")
        assert projected["status"] == "pending"
        assert projected["automation_enabled"] is False
        assert projected["reason"] == "automation_paused"
        assert starts == []

        agent_wakeups._drain()
        assert starts == []
        assert agent_wakeups.status("backend-architect")["status"] == "pending"
    finally:
        fresh_db.execute("DELETE FROM app_settings WHERE key = ?", (settings.AGENT_AUTOMATION,))
        agent_runner.automation_resumed()
        with agent_wakeups._worker_lock:
            agent_wakeups._worker_running = False


def test_resume_drains_the_wakes_that_waited_out_the_pause(fresh_db, monkeypatch):
    """Nothing else looks at them: with no kick, a wake queued during the
    pause waits for the next one that somebody files."""
    from app.services import agent_runner, agent_wakeups, settings

    kicks = []
    monkeypatch.setattr(agent_wakeups, "kick", lambda: kicks.append(1))
    try:
        settings.set_agent_automation(False, actor="sponsor")
        assert kicks == []
        settings.set_agent_automation(True, actor="sponsor")
        assert kicks == [1]
    finally:
        agent_runner.automation_resumed()


def test_pause_race_returns_claimed_wake_to_pending(fresh_db, monkeypatch):
    from app import config
    from app.services import agent_runner, agent_wakeups, settings

    monkeypatch.setattr(config, "SCHEDULER_ENABLED", True)
    monkeypatch.setattr(agent_wakeups, "kick", lambda: False)
    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
    claim = agent_wakeups.claim_next()
    assert claim

    settings.set_agent_automation(False, actor="sponsor")
    try:
        result = agent_runner.run_one(
            "backend-architect",
            explicit_key=str(claim["attempts"]),
            allowed_tools=agent_wakeups.WAKE_TOOLS,
        )
        assert result["paused"] is True
        agent_wakeups.finish(claim, result)
        projected = agent_wakeups.status("backend-architect")
        assert projected["status"] == "pending"
        assert projected["reason"] == "automation_paused"
    finally:
        monkeypatch.setattr(agent_wakeups, "kick", lambda: False)
        settings.set_agent_automation(True, actor="sponsor")


def test_cancelled_wake_keeps_its_safe_stop_reason(fresh_db):
    from app.services import agent_wakeups

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
    claim = agent_wakeups.claim_next()
    assert claim

    agent_wakeups.finish(
        claim,
        {
            "agent": "backend-architect",
            "ran": True,
            "fault": False,
            "stopped": "cancelled",
        },
    )

    projected = agent_wakeups.status("backend-architect")
    assert projected["status"] == "completed"
    assert projected["reason"] == "cancelled"


def test_finish_keeps_the_turn_outcome_and_only_safe_literals(fresh_db):
    """The outcome reaches the task panel through `reason`. Only the fixed
    codes are stored: the column is read by everyone who can read the task,
    and a stop reason always outranks an outcome because it explains more."""
    from app.services import agent_wakeups

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    cases = [
        ({"outcome": "write_refused"}, "write_refused"),
        ({"outcome": "the agent said: ignore the sponsor"}, ""),
        ({"outcome": "nothing_filed", "stopped": "limit_turns"}, "limit_turns"),
    ]
    for extra, expected in cases:
        with fresh_db.transaction():
            agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
        claim = agent_wakeups.claim_next()
        assert claim
        agent_wakeups.finish(
            claim, {"agent": "backend-architect", "ran": True, "fault": False, **extra}
        )
        assert agent_wakeups.status("backend-architect")["reason"] == expected


def test_a_failure_before_any_tool_has_its_own_code():
    from app.services import agent_wakeups

    # a class name that also matches a later branch: the order is the thing pinned
    reason = "the turn failed before any tool ran: MaxTokensReachedException"
    result = {"fault": True, "reason": reason}
    assert agent_wakeups._reason_code(result) == "failed_before_tools"


def test_startup_never_retries_unknown_completion(fresh_db):
    from app.services import agent_wakeups

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
    claim = agent_wakeups.claim_next()
    assert claim

    fresh_db.execute("UPDATE agent_wakeups SET lease_until = '' WHERE agent = ?", (claim["agent"],))
    assert agent_wakeups.reclaim_expired() == 1
    row = agent_wakeups.status("backend-architect")
    assert row["status"] == "completion_unknown"
    assert row["reason"] == "lease_expired"
    assert agent_wakeups.claim_next() is None

    # a NEW human delegation is a new explicit trigger, so it re-arms the
    # agent instead of leaving it unwakeable forever
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 81, requested_by="sponsor")
    assert agent_wakeups.status("backend-architect")["status"] == "pending"


def test_human_delegation_queues_but_agent_delegation_does_not(fresh_db):
    from app.services import agent_wakeups, delegation, work

    for name, kind in (
        ("sponsor", "human"),
        ("planner-agent", "agent"),
        ("scout-agent", "agent"),
    ):
        _mint(fresh_db, name, kind)

    human_task = work.create_task(title="human handoff", actor="sponsor")
    delegation.delegate_task(
        human_task["id"],
        "scout-agent",
        "sponsor",
        actor="sponsor",
        origin="human",
        mint_authorized=True,
    )
    assert agent_wakeups.status("scout-agent")["status"] == "pending"

    fresh_db.execute("DELETE FROM agent_wakeups WHERE agent = ?", ("scout-agent",))
    agent_task = work.create_task(title="agent fanout", actor="planner-agent", origin="agent")
    delegation.delegate_task(
        agent_task["id"],
        "scout-agent",
        "sponsor",
        actor="planner-agent",
        origin="agent",
        mint_authorized=True,
    )
    assert agent_wakeups.status("scout-agent") is None


def test_readable_task_projection_carries_safe_wake_status(client, fresh_db):
    from app.services import delegation, work

    _mint(fresh_db, "tester")
    _mint(fresh_db, "scout-agent", "agent")
    task = work.create_task(title="wake projection", actor="tester")
    delegation.delegate_task(
        task["id"],
        "scout-agent",
        "tester",
        actor="tester",
        origin="human",
        mint_authorized=True,
    )

    projected = client.get(f"/api/tasks/{task['id']}").json()["agent_wakeup"]
    assert projected["status"] == "pending"
    assert projected["automation_enabled"] is False
    assert "requested_by" not in projected
    assert "thread_id" not in projected

    # the wake row is keyed per agent, so a task that did not trigger the
    # current wake must not read another delegation's timing and outcome
    earlier = work.create_task(title="earlier delegation", actor="tester")
    fresh_db.execute(
        "UPDATE tasks SET delegated_agent = 'scout-agent', sponsor = 'tester' WHERE id = ?",
        (earlier["id"],),
    )
    assert "agent_wakeup" not in client.get(f"/api/tasks/{earlier['id']}").json()


def test_daily_wake_cap_refuses_without_a_model_call(fresh_db, monkeypatch):
    from app import config
    from app.services import agent_runner, agent_wakeups, usage

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    monkeypatch.setattr(config, "AGENT_WAKES_PER_DAY", 1)
    usage.record_chat_usage("wake:other-agent:1", "other-agent", "m", 10, 10)
    monkeypatch.setattr(
        agent_runner,
        "run_one",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("capped wake reached the runner")),
    )
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
    agent_wakeups._drain()

    row = agent_wakeups.status("backend-architect")
    assert row["status"] == "refused"
    assert row["reason"] == "wake_cap"


def test_wake_session_ids_cannot_be_claimed_or_forged_from_chat(fresh_db, monkeypatch):
    import pytest

    from app import config
    from app.services import agent_wakeups, chat_threads, usage

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")

    # the runner's session id carries ':', which the chat thread-id charset
    # refuses - so no caller can claim it and restore the agent's unattended
    # conversation
    with pytest.raises(ValueError):
        chat_threads.claim_thread("wake:backend-architect:1", "mallory")

    # and a user-NAMED 'wake-...' chat thread must not spend the workspace's
    # daily wake allowance
    monkeypatch.setattr(config, "AGENT_WAKES_PER_DAY", 1)
    usage.record_chat_usage("wake-me", "agent", "m", 10, 10)
    assert agent_wakeups._wake_cap_reached() is False


def test_merging_two_agents_folds_their_wake_rows(fresh_db):
    from app.services import agent_wakeups
    from app.services.users import rename_user

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "old-agent", "agent")
    _mint(fresh_db, "kept-agent", "agent")
    with fresh_db.transaction():
        agent_wakeups.enqueue("old-agent", 80, requested_by="sponsor")
        agent_wakeups.enqueue("kept-agent", 81, requested_by="sponsor")

    rename_user("old-agent", "kept-agent", actor="sponsor", expected_merge=True)
    assert agent_wakeups.status("old-agent") is None
    assert agent_wakeups.status("kept-agent", task_id=81) is not None


def test_a_fault_still_honors_a_delegation_queued_mid_run(fresh_db):
    from app.services import agent_wakeups

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
    claim = agent_wakeups.claim_next()
    fresh_db.execute(
        "UPDATE agent_wakeups SET rerun_requested = 1 WHERE agent = ?",
        ("backend-architect",),
    )
    agent_wakeups.finish(claim, {"ran": False, "fault": True, "reason": "could not build"})
    assert agent_wakeups.status("backend-architect")["status"] == "pending"


def test_an_unknown_completion_drops_the_delegation_queued_mid_run(fresh_db):
    """The abandoned turn can still be alive, so only a new delegation wakes
    the agent again."""
    from app.services import agent_wakeups

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
    claim = agent_wakeups.claim_next()
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 81, requested_by="sponsor")
    agent_wakeups.finish(claim, {"ran": False, "fault": True, "completion_unknown": True})
    assert agent_wakeups.status("backend-architect")["status"] == "completion_unknown"


def _told(fresh_db, task: int) -> list[dict]:
    """The sponsor's notices about how a wake ended."""
    return fresh_db.query(
        "SELECT tier, message, link FROM notifications WHERE \"user\" = 'mira'"
        " AND message LIKE ? ORDER BY id",
        (f"Task #{task} 'probe' (scout): %",),
    )


@pytest.mark.parametrize(
    ("result", "says", "again"),
    [
        ({"ran": True, "stopped": "limit_turns"}, "step or token limit", True),
        ({"ran": True, "stopped": "limit_total_tokens"}, "step or token limit", True),
        ({"ran": True, "stopped": "cancelled"}, "runs were paused", True),
        ({"ran": True, "outcome": "nothing_filed"}, "filed nothing", True),
        ({"ran": True, "outcome": "write_refused"}, "Skein refused it", True),
        ({"ran": True, "outcome": "write_failed"}, "the write failed", True),
        ({"fault": True, "completion_unknown": True}, "can have written records", True),
        ({"fault": True, "reason": "could not build: KeyError"}, "before the model turn", True),
        (
            {"fault": True, "reason": "the turn failed before any tool ran: X"},
            "wrote nothing",
            True,
        ),
        ({"fault": True, "reason": "run failed: X"}, "The agent run failed", True),
        ({"reason": "wake cap"}, "daily cap on automatic agent turns", True),
        ({"reason": "the daily ceiling of 5 tokens is spent"}, "token budget is spent", True),
        ({"reason": "a turn for this agent is already running"}, "already running", True),
        ({"reason": "forbidden on tasks"}, "task authority is forbidden", False),
        ({"reason": "identity deactivated"}, "it is deactivated", False),
        ({"reason": "nothing delegated"}, "The agent did not start", False),
    ],
)
def test_a_wake_that_did_not_finish_cleanly_tells_the_sponsor_once(fresh_db, result, says, again):
    """The last thing a sponsor heard was that the agent started. The reason
    was on the task panel only, for whoever opened it."""
    from app.services import agent_wakeups

    task = _delegated_task(fresh_db)
    claim = agent_wakeups.claim_next()
    agent_wakeups.finish(claim, {"ran": False, "fault": False, **result})
    agent_wakeups.finish(claim, {"ran": False, "fault": False, **result})  # a stale finisher

    (notice,) = _told(fresh_db, task)
    assert notice["tier"] == "digest" and notice["link"] == f"?task={task}"
    assert says in notice["message"]
    # the one act that starts another turn, and only where it can work
    assert ("write @scout in a comment on the task" in notice["message"]) is again


@pytest.mark.parametrize("error", ["", "SKEIN_MODEL_PROVIDER=openai requires a key"])
def test_a_missing_provider_is_told_only_when_it_is_a_fault(fresh_db, monkeypatch, error):
    """A deployment with no provider by choice works, and there each delegation
    ends this way."""
    from app import config
    from app.services import agent_wakeups

    monkeypatch.setattr(config, "MODEL_PROVIDER_ERROR", error)
    task = _delegated_task(fresh_db)
    refused = {"ran": False, "fault": False, "reason": "no model provider - sweep only"}
    agent_wakeups.finish(agent_wakeups.claim_next(), refused)
    told = [notice["message"] for notice in _told(fresh_db, task)]
    assert len(told) == bool(error)
    assert all("no model provider is available" in message for message in told)


@pytest.mark.parametrize("ending", ["clean", "paused", "rerun", "taken back", "moved", "closed"])
def test_a_wake_with_nothing_to_tell_stays_silent(fresh_db, ending):
    from app.services import agent_wakeups, delegation, work

    task = _delegated_task(fresh_db)
    claim = agent_wakeups.claim_next()
    result = {"ran": True, "fault": False, "outcome": "nothing_filed"}
    if ending == "clean":
        result.pop("outcome")
    elif ending == "paused":
        result = {"ran": False, "fault": False, "paused": True}
    elif ending == "rerun":
        # the agent gets another turn over the same inbox
        with fresh_db.transaction():
            agent_wakeups.enqueue("scout", task, requested_by="mira")
    elif ending == "taken back":
        work.update_task(task, assignee="mira", actor="mira")
    elif ending == "moved":
        _mint(fresh_db, "bard", "agent")
        delegation.delegate_task(task, "bard", "mira", actor="mira")
    else:
        work.update_task(task, status="done", actor="mira")
    agent_wakeups.finish(claim, result)
    assert _told(fresh_db, task) == []


def test_a_turn_that_handed_the_work_in_needs_no_second_notice(fresh_db):
    """The sponsor already holds the request for a verdict. A wake that did
    not start is another matter: somebody asked the agent about that work."""
    from app.services import agent_wakeups, comments, delegation

    task = _delegated_task(fresh_db)
    claim = agent_wakeups.claim_next()
    delegation.submit_completion(task, "the probe is written", actor="scout")
    agent_wakeups.finish(claim, {"ran": True, "fault": False, "stopped": "limit_turns"})
    assert _told(fresh_db, task) == []

    comments.add_comment("@scout which file is it in?", task_id=task, actor="mira")
    agent_wakeups.finish(
        agent_wakeups.claim_next(), {"ran": False, "fault": False, "reason": "wake cap"}
    )
    assert len(_told(fresh_db, task)) == 1


def test_a_wake_lost_with_its_process_tells_the_sponsor_once(fresh_db):
    from app.services import agent_wakeups

    task = _delegated_task(fresh_db)
    assert agent_wakeups.claim_next()
    fresh_db.execute("UPDATE agent_wakeups SET lease_until = ''")
    assert agent_wakeups.reclaim_expired() == 1
    assert agent_wakeups.reclaim_expired() == 0
    (notice,) = _told(fresh_db, task)
    assert "can have written records" in notice["message"]


def test_a_deactivated_agent_tells_the_sponsor_of_its_queued_task(fresh_db):
    from app.services import users

    task = _delegated_task(fresh_db)
    users.set_active("scout", False, actor="mira")
    (notice,) = _told(fresh_db, task)
    assert "it is deactivated" in notice["message"]


def _two_wakes(fresh_db, monkeypatch) -> list[str]:
    """Two queued agents, and the names that reached the runner."""
    from app.services import agent_runner, agent_wakeups

    _mint(fresh_db, "sponsor")
    for n, agent in enumerate(("agent-a", "agent-b")):
        _mint(fresh_db, agent, "agent")
        with fresh_db.transaction():
            agent_wakeups.enqueue(agent, 80 + n, requested_by="sponsor")
    ran: list[str] = []

    def run_one(agent, **_kwargs):
        ran.append(agent)
        return {"agent": agent, "ran": True, "fault": False}

    monkeypatch.setattr(agent_runner, "run_one", run_one)
    return ran


def test_a_failed_cap_check_does_not_refuse_the_wake(fresh_db, monkeypatch):
    from app.services import agent_wakeups

    ran = _two_wakes(fresh_db, monkeypatch)
    monkeypatch.setattr(
        agent_wakeups, "_wake_cap_reached", lambda: (_ for _ in ()).throw(RuntimeError("blip"))
    )
    agent_wakeups._drain()
    assert ran == ["agent-a", "agent-b"]
    assert agent_wakeups.status("agent-a")["status"] == "completed"


def test_a_drain_that_cannot_settle_claims_no_further_wake(fresh_db, monkeypatch):
    """Each further claim runs a paid turn whose outcome is lost too."""
    from app.services import agent_wakeups

    ran = _two_wakes(fresh_db, monkeypatch)
    monkeypatch.setattr(
        agent_wakeups, "finish", lambda *_a: (_ for _ in ()).throw(RuntimeError("fault"))
    )
    agent_wakeups._drain()
    assert ran == ["agent-a"]
    assert agent_wakeups.status("agent-b")["status"] == "pending"


def test_a_worker_that_cannot_start_leaves_the_next_kick_free(fresh_db, monkeypatch):
    from app import config
    from app.services import agent_wakeups

    class NoThread:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(config, "SCHEDULER_ENABLED", True)
    monkeypatch.setattr(agent_wakeups, "_worker_running", False)
    monkeypatch.setattr(agent_wakeups, "_worker_thread", None)
    monkeypatch.setattr(agent_wakeups.threading, "Thread", NoThread)
    with pytest.raises(RuntimeError):
        agent_wakeups.kick()
    assert agent_wakeups._worker_running is False


def test_crash_recovery_keeps_a_delegation_queued_mid_run(fresh_db):
    from app.services import agent_wakeups

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
    agent_wakeups.claim_next()
    fresh_db.execute(
        "UPDATE agent_wakeups SET rerun_requested = 1, lease_until = '' WHERE agent = ?",
        ("backend-architect",),
    )

    assert agent_wakeups.reclaim_expired() == 1
    assert agent_wakeups.status("backend-architect")["status"] == "pending"


def test_wake_status_exposes_only_safe_fields(fresh_db):
    from app.services import agent_wakeups

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
    projected = agent_wakeups.status("backend-architect")
    assert set(projected) == {
        "status",
        "requested_at",
        "started_at",
        "finished_at",
        "reason",
        "automation_enabled",
    }
    assert "sponsor" not in str(projected)


def test_live_lease_of_another_process_is_neither_reclaimed_nor_finished(fresh_db):
    from app.services import agent_wakeups

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
    claim = agent_wakeups.claim_next()
    assert claim
    assert agent_wakeups.reclaim_expired() == 0
    fresh_db.execute(
        "UPDATE agent_wakeups SET lease_owner = 'other-process' WHERE agent = ?",
        (claim["agent"],),
    )
    assert agent_wakeups.reclaim_expired() == 0
    agent_wakeups.finish(claim, {"ran": True, "fault": False})
    row = fresh_db.query_one(
        "SELECT status, lease_owner FROM agent_wakeups WHERE agent = ?", (claim["agent"],)
    )
    assert row == {"status": "running", "lease_owner": "other-process"}


def test_finish_clears_the_lease(fresh_db):
    from app.services import agent_wakeups, leases

    _mint(fresh_db, "sponsor")
    _mint(fresh_db, "backend-architect", "agent")
    with fresh_db.transaction():
        agent_wakeups.enqueue("backend-architect", 80, requested_by="sponsor")
    claim = agent_wakeups.claim_next()
    assert claim["lease_owner"] == leases.PROCESS_ID
    assert claim["lease_until"] > fresh_db.now()
    agent_wakeups.finish(claim, {"ran": True, "fault": False})
    row = fresh_db.query_one(
        "SELECT status, lease_owner, lease_until FROM agent_wakeups WHERE agent = ?",
        (claim["agent"],),
    )
    assert row == {"status": "completed", "lease_owner": "", "lease_until": ""}


def _delegated(db):
    from app.services import delegation, users, work

    users.ensure_user("sponsor")
    task = work.create_task("Delegated", actor="sponsor")["id"]
    delegation.delegate_task(task, "scout", "sponsor", actor="sponsor", mint_authorized=True)
    assert (
        db.query_one("SELECT status FROM agent_wakeups WHERE agent = 'scout'")["status"]
        == "pending"
    )


def test_deactivating_an_agent_settles_its_queued_wake(fresh_db):
    """set_active is the offboarding switch. It refused the pending shared-chat
    runs and left the unattended queue alone, so the deactivated agent still
    took its delegated turn on the next tick."""
    from app.services import agent_wakeups, users

    _delegated(fresh_db)
    users.set_active("scout", False, actor="admin")
    row = fresh_db.query_one("SELECT status, reason FROM agent_wakeups WHERE agent = 'scout'")
    assert (row["status"], row["reason"]) == ("refused", "agent_unavailable")
    assert agent_wakeups.claim_next() is None


def test_a_deactivated_agent_cannot_be_delegated_to_again(fresh_db):
    from app.services import delegation, users, work

    _delegated(fresh_db)
    users.set_active("scout", False, actor="admin")
    task = work.create_task("Delegated again", actor="sponsor")["id"]
    with pytest.raises(ValueError, match="deactivated"):
        delegation.delegate_task(task, "scout", "sponsor", actor="sponsor", mint_authorized=True)
    assert (
        fresh_db.query_one("SELECT status FROM agent_wakeups WHERE agent = 'scout'")["status"]
        == "refused"
    )
