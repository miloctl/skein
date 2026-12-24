"""The unattended runner and its ceilings.

Nothing here tests that an agent does GOOD work - that is the model's job and
the review gate's. These pin the bounds, because the whole point of the
feature is a turn no human is watching."""

from typing import ClassVar

import pytest
from conftest import _SpendingModel

from app import config, db
from app.services import agent_runner, delegation, usage, work


def _delegated(agent="research-agent", sponsor="tester"):
    from app.services.users import ensure_user

    ensure_user(agent, kind="agent")
    ensure_user(sponsor, kind="human")
    task = work.create_task("chase the vendor", actor=sponsor)
    delegation.delegate_task(task["id"], agent=agent, sponsor=sponsor, actor=sponsor)
    return task["id"]


@pytest.fixture
def aged_delegation(monkeypatch):
    """Ages every delegation past the quiet window. A fresh delegation is not
    quiet (agent_runner.py::_delegated_at), and the tests that take this pin
    the nag itself."""
    monkeypatch.setattr(agent_runner, "_delegated_at", lambda _tid: "2000-01-01T00:00:00+00:00")


def test_off_by_default(fresh_db):
    """An operator turns this on deliberately. Shipping it enabled would wake
    agents on every deployment that upgraded."""
    assert config.AGENT_RUNNER == []
    assert agent_runner.run()["ran"] == 0


def test_an_agent_outside_the_allowlist_never_runs(fresh_db, monkeypatch):
    """The allowlist is the fleet. Discovered from open work instead, the
    runner grows one agent every time somebody delegates to a new name."""
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["planner-agent"])
    out = agent_runner.run_one("research-agent")
    assert out["ran"] is False
    assert "SKEIN_AGENT_RUNNER" in out["reason"]


def test_the_sweep_runs_with_no_model_at_all(fresh_db, monkeypatch, aged_delegation):
    """Keyless-first: the deterministic half is the whole feature on mock,
    and it must not need a provider to tell a sponsor their work is quiet."""
    task_id = _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "mock")

    out = agent_runner.run()
    assert out["sweep"]["swept"] == 1
    # the sponsor, not the team: a delegation has one accountable human
    note = db.query_one(
        "SELECT message FROM notifications WHERE \"user\" = 'tester' AND read_at IS NULL"
        " ORDER BY id DESC"
    )
    assert note and f"#{task_id}" in note["message"]
    # and the model half declined, without pretending it ran
    assert out["runs"][0]["ran"] is False
    assert "no model provider" in out["runs"][0]["reason"]


def test_the_daily_ceiling_refuses_the_next_run(fresh_db, monkeypatch):
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(config, "AGENT_DAILY_TOKENS", 1000)
    usage.record_chat_usage("t", "research-agent", "m", 900, 200)

    out = agent_runner.run_one("research-agent")
    assert out["ran"] is False
    assert "daily ceiling" in out["reason"]


def test_the_ceiling_counts_only_today_and_only_this_agent(fresh_db, monkeypatch):
    monkeypatch.setattr(config, "AGENT_DAILY_TOKENS", 1000)
    usage.record_chat_usage("t", "other-agent", "m", 5000, 5000)
    # a different agent's spend must not close this one's day
    usage.assert_within_budget("research-agent")

    db.execute(
        "INSERT INTO usage_log (thread_id, agent_name, model_id, input_tokens,"
        " output_tokens, cycles, latency_ms, created_at)"
        " VALUES ('t', 'research-agent', 'm', 5000, 5000, 1, 1, '2020-01-01T00:00:00+00:00')"
    )
    # yesterday's spend must not either - the ceiling is per day
    usage.assert_within_budget("research-agent")


def test_a_forbidden_agent_is_never_woken(fresh_db, monkeypatch):
    """The kill switch has to hold hardest where nobody is watching."""
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    delegation.set_authority("research-agent", "task", "forbidden", actor="tester")

    out = agent_runner.run_one("research-agent")
    assert out["ran"] is False
    assert "forbidden" in out["reason"]


def test_an_agent_with_nothing_delegated_is_not_woken(fresh_db, monkeypatch):
    """A turn with no work is a turn that invents some."""
    from app.services.users import ensure_user

    ensure_user("research-agent", kind="agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    assert agent_runner.run_one("research-agent")["ran"] is False


def test_one_run_per_agent_per_day(fresh_db, monkeypatch):
    """A restart must not buy a second turn out of the day's allowance."""
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")

    calls = []

    def _fake_build(thread, user="", persona="", stateless=False):
        calls.append(thread)
        return lambda _msg, **_kw: "did a thing"

    monkeypatch.setattr("app.agents.team_agent.build_agent", _fake_build)
    assert agent_runner.run_one("research-agent")["ran"] is True
    second = agent_runner.run_one("research-agent")
    assert second["ran"] is False
    assert "already ran" in second["reason"]
    assert len(calls) == 1


def test_explicit_wake_bypasses_only_the_scheduled_allowlist(fresh_db, monkeypatch):
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", [])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    allowed = {"my_agent_inbox", "report_progress"}
    builds = []

    def _fake_build(thread, user="", **kwargs):
        builds.append((thread, user, kwargs.get("allowed_tools")))
        return lambda _msg, **_kw: "did a thing"

    monkeypatch.setattr("app.agents.team_agent.build_agent", _fake_build)
    first = agent_runner.run_one(
        "research-agent",
        explicit_key="1",
        allowed_tools=allowed,
    )
    assert first["ran"] is True
    assert builds == [("wake:research-agent:1", "research-agent", allowed)]

    second = agent_runner.run_one(
        "research-agent",
        explicit_key="1",
        allowed_tools=allowed,
    )
    assert second["ran"] is False
    assert "already ran" in second["reason"]


def test_explicit_wake_uses_the_stock_persona_prompt(fresh_db, monkeypatch):
    _delegated("backend-architect")
    monkeypatch.setattr(config, "AGENT_RUNNER", [])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    seen = []

    def _fake_build(_thread, user="", **kwargs):
        seen.append((user, kwargs.get("persona")))
        return lambda _message, **_kw: "did a thing"

    monkeypatch.setattr("app.agents.team_agent.build_agent", _fake_build)
    out = agent_runner.run_one(
        "backend-architect",
        explicit_key="1",
        allowed_tools={"my_agent_inbox"},
    )
    assert out["ran"] is True
    assert seen == [("backend-architect", "backend-architect")]


def test_the_pause_switch_refuses_runs_and_arms_the_cancel_signal(fresh_db, monkeypatch):
    """The operator stop: no redeploy, stops every unattended turn, and the
    same flag cancels a turn already in flight at the next loop boundary."""
    from app.services import settings

    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")

    settings.set_agent_automation(False, actor="admin")
    out = agent_runner.run_one("research-agent")
    assert out["ran"] is False
    assert "paused" in out["reason"]
    assert agent_runner._automation_stop.is_set()

    settings.set_agent_automation(True, actor="admin")
    assert not agent_runner._automation_stop.is_set()

    def _fake_build(thread, user="", persona="", stateless=False):
        return lambda _msg, **_kw: "did a thing"

    monkeypatch.setattr("app.agents.team_agent.build_agent", _fake_build)
    assert agent_runner.run_one("research-agent")["ran"] is True


def test_pause_calls_cancel_on_an_in_flight_agent(fresh_db, monkeypatch):
    import threading

    from app.extensions.policy import current_policy_engine
    from app.services import settings

    policy = current_policy_engine()
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    started = threading.Event()
    released = threading.Event()
    cancelled = threading.Event()
    outcome: dict = {}

    class Cancelled:
        stop_reason = "cancelled"

        def __str__(self):
            return "stopped after pause"

    class Cancellable:
        def __call__(self, _message, **_kwargs):
            started.set()
            assert released.wait(timeout=3)
            return Cancelled()

        def cancel(self):
            cancelled.set()
            released.set()

    monkeypatch.setattr("app.agents.team_agent.build_agent", lambda *_a, **_k: Cancellable())

    worker = threading.Thread(
        target=lambda: outcome.update(agent_runner.run_one("research-agent", policy=policy)),
        name="pause-cancellable-agent",
    )
    worker.start()
    assert started.wait(timeout=2)
    try:
        settings.set_agent_automation(False, actor="admin")
        assert cancelled.wait(timeout=2)
        worker.join(timeout=3)
        assert not worker.is_alive()
        assert outcome["ran"] is True
        assert outcome["stopped"] == "cancelled"
    finally:
        released.set()
        settings.set_agent_automation(True, actor="admin")
        worker.join(timeout=3)


def test_pause_during_agent_registration_does_not_start_or_consume_the_run(fresh_db, monkeypatch):
    from app.extensions.policy import current_policy_engine
    from app.services import settings

    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    invoked: list[bool] = []

    class NotStarted:
        def __call__(self, _message, **_kwargs):
            invoked.append(True)
            return "unexpected invocation"

    def pause_during_build(*_args, **_kwargs):
        settings.set_agent_automation(False, actor="admin")
        return NotStarted()

    monkeypatch.setattr("app.agents.team_agent.build_agent", pause_during_build)
    policy = current_policy_engine()
    try:
        result = agent_runner.run_one("research-agent", policy=policy)
        assert result["paused"] is True
        assert invoked == []

        settings.set_agent_automation(True, actor="admin")
        monkeypatch.setattr(
            "app.agents.team_agent.build_agent",
            lambda *_args, **_kwargs: lambda _message, **_state: "ran after resume",
        )
        assert agent_runner.run_one("research-agent", policy=policy)["ran"] is True
    finally:
        settings.set_agent_automation(True, actor="admin")


def test_pause_cancels_a_real_strands_turn():
    """The pause lands while the model answers: Strands ignores a cancel of an
    agent that is not running."""
    from strands import Agent

    class PausedModel(_SpendingModel):
        async def stream(self, *args, **kwargs):
            agent_runner.automation_paused()
            async for event in super().stream(*args, **kwargs):
                yield event

    built = Agent(model=PausedModel(), callback_handler=None)
    with agent_runner._active_lock:
        agent_runner._active_agents[id(built)] = built
    try:
        assert built("go").stop_reason == "cancelled"
    finally:
        agent_runner._untrack_active(built)
        agent_runner.automation_resumed()


def test_agent_automation_rest_roundtrip(client, fresh_db):
    from app.services.api_keys import create_key

    key = {"Authorization": f"Bearer {create_key('operator', 'test')['key']}"}
    assert client.get("/api/settings/agent-automation").json() == {"enabled": True}
    r = client.post("/api/settings/agent-automation", json={"enabled": False}, headers=key)
    assert r.status_code == 200 and r.json()["enabled"] is False
    r = client.post("/api/settings/agent-automation", json={"enabled": True}, headers=key)
    assert r.status_code == 200 and r.json()["enabled"] is True


def test_the_turn_carries_the_sdk_limits_and_names_a_limit_stop(fresh_db, monkeypatch):
    """The wall clock abandons; Limits stop cleanly at a turn boundary with a
    reason the run record can name. Both bounds ride every unattended turn."""
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    seen = {}

    class Capped:
        stop_reason = "limit_turns"

        def __str__(self):
            return "stopped mid-plan"

    def _fake_build(thread, user="", persona="", stateless=False):
        def agent(_msg, **kw):
            seen.update(kw)
            return Capped()

        return agent

    monkeypatch.setattr("app.agents.team_agent.build_agent", _fake_build)
    out = agent_runner.run_one("research-agent")
    assert seen["limits"] == {
        "turns": config.AGENT_RUN_TURNS,
        "total_tokens": config.AGENT_RUN_TOKENS,
    }
    assert out["stopped"] == "limit_turns"
    assert out["reply"] == "stopped mid-plan"


def test_a_second_concurrent_turn_for_one_agent_refuses(fresh_db, monkeypatch):
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", [])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    # the claim another process would hold for a turn in flight
    token = db.claim_job("agent-turn:research-agent", "turn", lease_seconds=60)
    assert token
    try:
        out = agent_runner.run_one(
            "research-agent",
            explicit_key="1",
            allowed_tools={"my_agent_inbox"},
        )
    finally:
        db.release_job("agent-turn:research-agent", "turn", token)
    assert out["ran"] is False
    assert "already running" in out["reason"]
    # the claim went back with the refusal, so the same wake key still works
    monkeypatch.setattr(
        "app.agents.team_agent.build_agent",
        lambda _thread, user="", **_k: lambda _msg, **_kw: "did a thing",
    )
    assert (
        agent_runner.run_one(
            "research-agent",
            explicit_key="1",
            allowed_tools={"my_agent_inbox"},
        )["ran"]
        is True
    )


def test_timeout_keeps_the_turn_lock_until_the_abandoned_thread_ends(fresh_db, monkeypatch):
    """Releasing at the wall clock let a re-pended wake run a second turn
    concurrently with the abandoned one - the lock's whole purpose. The
    abandoned thread also records its own spend: nobody else can."""
    import threading
    import time
    from types import SimpleNamespace

    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", [])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(config, "AGENT_RUN_SECONDS", 0)
    gate = threading.Event()

    def _fake_build(_thread, user="", **_kwargs):
        def turn(_message, **_kw):
            gate.wait(5)
            return "late"

        turn.model = None
        turn.event_loop_metrics = SimpleNamespace(
            accumulated_usage={"inputTokens": 40, "outputTokens": 2},
            accumulated_metrics={},
            cycle_count=1,
        )
        return turn

    monkeypatch.setattr("app.agents.team_agent.build_agent", _fake_build)
    out = agent_runner.run_one(
        "research-agent",
        explicit_key="1",
        allowed_tools={"my_agent_inbox"},
    )
    assert out["completion_unknown"] is True

    def held() -> bool:
        return (
            db.query_one("SELECT 1 FROM job_runs WHERE job = 'agent-turn:research-agent'")
            is not None
        )

    assert held()  # the abandoned thread still owns the turn

    gate.set()
    deadline = time.monotonic() + 5
    while held() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not held()
    assert usage.spent_today("research-agent")["tokens"] == 42


def test_a_pause_from_another_process_cancels_a_running_turn(fresh_db, monkeypatch):
    """automation_paused reaches only this process's agents. The runner polls
    the pause row while its turn runs, so a pause served elsewhere still stops it."""
    import threading
    import time

    from app.services import settings

    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", [])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(config, "AGENT_RUN_SECONDS", 10)
    gate = threading.Event()
    cancelled = []

    class Turn:
        def __call__(self, _message, **_kw):
            gate.wait(5)
            return "stopped"

    monkeypatch.setattr("app.agents.team_agent.build_agent", lambda *_a, **_k: Turn())
    monkeypatch.setattr(
        agent_runner, "_cancel_agent", lambda agent: (cancelled.append(agent), gate.set())
    )

    def pause_from_elsewhere():
        time.sleep(0.3)
        # the row alone, without automation_paused(): what another process's request writes
        db.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES (?, 'off', ?)"
            " ON CONFLICT (key) DO UPDATE SET value = 'off'",
            (settings.AGENT_AUTOMATION, db.now()),
        )

    threading.Thread(target=pause_from_elsewhere, daemon=True).start()
    out = agent_runner.run_one("research-agent", explicit_key="1", allowed_tools={"my_agent_inbox"})
    assert out["ran"] is True
    assert cancelled


def test_explicit_wake_marks_post_invocation_failure_unknown(fresh_db, monkeypatch):
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", [])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")

    def _fake_build(_thread, user="", **_kwargs):
        def fail(_message):
            raise RuntimeError("turn failed after it started")

        return fail

    monkeypatch.setattr("app.agents.team_agent.build_agent", _fake_build)
    out = agent_runner.run_one(
        "research-agent",
        explicit_key="1",
        allowed_tools={"my_agent_inbox"},
    )
    assert out["ran"] is False
    assert out["fault"] is True
    assert out["completion_unknown"] is True


class _Metrics:
    def __init__(self, tool_metrics):
        self.tool_metrics = tool_metrics


class _FailingAgent:
    """An agent whose provider call raises, with the SDK's own tool count."""

    def __init__(self, tool_metrics):
        self.event_loop_metrics = _Metrics(tool_metrics)

    def __call__(self, _message, **_kw):
        raise ConnectionError("the model provider hung up")


def test_a_failure_before_any_tool_ran_is_not_unknown(fresh_db, monkeypatch):
    """completion_unknown tells the sponsor the turn can have written records.
    With no receipt and no tool call in the SDK's metrics, nothing was
    written, and saying otherwise sent the sponsor to audit Inbox for rows
    that never existed. A turn that did call a tool keeps the unknown."""
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", [])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr("app.agents.team_agent.build_agent", lambda *_a, **_k: _FailingAgent({}))
    out = agent_runner.run_one("research-agent", explicit_key="1", allowed_tools={"my_agent_inbox"})
    assert out["fault"] is True
    assert "completion_unknown" not in out
    assert "before any tool ran" in out["reason"]

    monkeypatch.setattr(
        "app.agents.team_agent.build_agent",
        lambda *_a, **_k: _FailingAgent({"report_progress": object()}),
    )
    out = agent_runner.run_one("research-agent", explicit_key="2", allowed_tools={"my_agent_inbox"})
    assert out["completion_unknown"] is True


def test_a_turn_that_filed_nothing_says_so(fresh_db, monkeypatch):
    """The gate records every write it sees, but outside chat nobody drained
    the record, so a turn that did nothing and a turn that wrote read alike."""
    task_id = _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", [])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(
        "app.agents.team_agent.build_agent", lambda *_a, **_k: lambda _m, **_kw: "all good"
    )
    out = agent_runner.run_one("research-agent", explicit_key="1", allowed_tools={"my_agent_inbox"})
    assert out["outcome"] == "nothing_filed"

    def _reports(*_a, **_k):
        from app.tools.portfolio import claim_delegated_task

        return lambda _m, **_kw: claim_delegated_task(task_id)

    monkeypatch.setattr("app.agents.team_agent.build_agent", _reports)
    out = agent_runner.run_one("research-agent", explicit_key="2", allowed_tools={"my_agent_inbox"})
    assert out["ran"] is True
    assert "outcome" not in out


def test_a_write_that_landed_outranks_a_failed_one():
    """A resumed turn that calls claim on a task already in progress gets a
    failed receipt, then reports progress. That turn did its work, and the
    task panel must not lead with the failure. A refusal still names itself."""
    wrote = {"kind": "wrote"}
    failed = {"kind": "failed"}
    refused = {"kind": "refused"}
    assert agent_runner._outcome([failed, wrote]) == ""
    assert agent_runner._outcome([failed]) == "write_failed"
    assert agent_runner._outcome([refused, wrote]) == "write_refused"


def test_a_refused_write_is_named_in_the_outcome(fresh_db, monkeypatch):
    """The refusal happens on the worker thread. The receipt box must be
    opened in the context that thread copies, or the parent reads nothing and
    blames the agent for a write the gate stopped."""
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", [])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    delegation.set_authority("research-agent", "question", "forbidden", actor="tester")

    def _asks(*_a, **_k):
        from app.tools.collab import ask_question

        return lambda _m, **_kw: ask_question("what is the vendor SLA?", "research-agent")

    monkeypatch.setattr("app.agents.team_agent.build_agent", _asks)
    out = agent_runner.run_one("research-agent", explicit_key="1", allowed_tools={"my_agent_inbox"})
    assert out["outcome"] == "write_refused"
    assert db.query("SELECT id FROM questions") == []


def test_the_wake_names_the_per_run_limits(fresh_db, monkeypatch):
    """The SDK stops a turn at its step and token caps. A model that does not
    know the caps explores until the stop and records nothing."""
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    seen = []

    def _fake_build(*_a, **_k):
        return lambda message, **_kw: seen.append(message) or "ok"

    monkeypatch.setattr("app.agents.team_agent.build_agent", _fake_build)
    agent_runner.run_one("research-agent")
    assert f"{config.AGENT_RUN_TURNS} model steps" in seen[0]
    assert f"{config.AGENT_RUN_TOKENS:,} tokens" in seen[0]


def test_the_wake_names_the_remaining_budget_when_a_ceiling_is_set(fresh_db, monkeypatch):
    """The ceiling refuses the NEXT run, never this one mid-turn - so the
    model must be told what remains and told to converge near the limit."""
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(config, "AGENT_DAILY_TOKENS", 50_000)
    from app.services import usage

    usage.record_chat_usage("runner", "research-agent", "m", 5_000, 7_500)
    usage.record_chat_usage("other", "planner-agent", "m", 20_000, 20_000)
    original_now = usage.db.now
    monkeypatch.setattr(usage.db, "now", lambda: "2000-01-01T00:00:00+00:00")
    usage.record_chat_usage("old", "research-agent", "m", 10_000, 10_000)
    monkeypatch.setattr(usage.db, "now", original_now)

    seen = []

    def _fake_build(thread, user="", persona="", stateless=False):
        return lambda msg, **_kw: seen.append(msg) or "did a thing"

    monkeypatch.setattr("app.agents.team_agent.build_agent", _fake_build)
    assert agent_runner.run_one("research-agent")["ran"] is True
    assert "Token budget for today: 37,500 of 50,000" in seen[0]
    assert "do not explore" in seen[0]

    # no ceiling: no budget sentence - a claim about a bound that is off
    monkeypatch.setattr(config, "AGENT_DAILY_TOKENS", 0)
    fresh_db.execute("DELETE FROM job_runs WHERE job LIKE 'agent-run:%'")
    seen.clear()
    assert agent_runner.run_one("research-agent")["ran"] is True
    assert "Token budget" not in seen[0]


def test_one_agent_failing_does_not_stop_the_fleet(fresh_db, monkeypatch):
    """run() is a scheduled job. A raise marks the whole sweep failed on
    /health when the other agents ran fine."""
    _delegated("research-agent")
    _delegated("planner-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent", "planner-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")

    def _explode(thread, user="", persona="", stateless=False, **_kw):
        if "research-agent" in thread:
            raise RuntimeError("provider exploded")
        return lambda _msg, **_kw: "fine"

    monkeypatch.setattr("app.agents.team_agent.build_agent", _explode)
    out = agent_runner.run()
    reasons = {r["agent"]: r for r in out["runs"]}
    assert reasons["research-agent"]["ran"] is False
    # a build failure spends nothing and says so; either wording is a refusal
    # that leaves the rest of the fleet alone, which is what this pins
    assert "could not build" in reasons["research-agent"]["reason"]
    assert reasons["planner-agent"]["ran"] is True


def test_the_identity_is_restored_after_a_failure(fresh_db, monkeypatch):
    """Left set, the next write on this thread carries the agent's name."""
    from app.agents.identity import agent_identity

    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")

    def _explode(thread, user="", persona="", stateless=False, **_kw):
        raise RuntimeError("boom")

    monkeypatch.setattr("app.agents.team_agent.build_agent", _explode)
    before = agent_identity()
    agent_runner.run_one("research-agent")
    assert agent_identity() == before


def test_a_finished_run_leaves_no_receipt_box_on_its_thread(fresh_db, monkeypatch):
    """The scheduler reuses the thread, so an open box collects the gate
    writes of the next job."""
    from app.agents import receipts

    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(
        "app.agents.team_agent.build_agent", lambda *_a, **_k: lambda _msg, **_kw: "ok"
    )
    assert agent_runner.run_one("research-agent")["ran"] is True
    receipts.record("wrote", "note")
    assert receipts.drain() == []


def test_a_daily_run_session_cannot_be_typed_in_chat(fresh_db, monkeypatch):
    """A caller who claims the id restores the agent's unattended conversation."""
    from app.services import chat_threads

    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(
        "app.agents.team_agent.build_agent", lambda *_a, **_k: lambda _msg, **_kw: "ok"
    )
    thread = agent_runner.run_one("research-agent")["thread"]
    with pytest.raises(ValueError, match="invalid thread id"):
        chat_threads.claim_thread(thread, "mallory")


def test_the_wake_prompt_does_not_ask_for_new_work(fresh_db):
    """An open-ended prompt is how an unwatched agent invents a project
    nobody asked for. The turn resumes work it already holds."""
    assert "Do not create new tasks" in agent_runner._WAKE
    assert "read_worklog" in agent_runner._WAKE  # continuity, not a cold start
    # a task sent back with a rejection note resumes on that note
    assert "rejected submission" in agent_runner._WAKE


def test_an_unattended_write_still_passes_the_gate(fresh_db, monkeypatch):
    """Behavioral, not a source grep: the earlier version asserted that two
    strings were absent from the module, which passes on an empty file.

    The turn runs under the agent's own identity now, so a write it makes is
    evaluated against that agent's authority row - at `review` it must QUEUE,
    not apply."""
    from app.services.users import ensure_user

    task_id = _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(config, "AGENT_REVIEW", True)
    ensure_user("research-agent", kind="agent")
    delegation.set_authority("research-agent", "question", "review", actor="tester")

    def _writes(thread, user="", persona="", stateless=False):
        from app.tools.collab import ask_question

        return lambda _msg, **_kw: ask_question("what is the vendor SLA?", "research-agent")

    monkeypatch.setattr("app.agents.team_agent.build_agent", _writes)
    assert agent_runner.run_one("research-agent")["ran"] is True

    # queued as a proposal, and NOT written straight to notes
    pending = db.query("SELECT proposed_by FROM pending_changes WHERE status = 'pending'")
    assert [p["proposed_by"] for p in pending] == ["research-agent"]
    assert db.query("SELECT id FROM questions") == []
    assert task_id  # the delegation the run was woken for


def test_the_sweep_notifies_once_per_task_per_week(fresh_db, monkeypatch, aged_delegation):
    """The threshold decides WHETHER a task is quiet; it does not bound the
    repeat. The sweep runs daily, so without a weekly claim a task quiet for a
    month sends the same sponsor the same sentence twenty-eight times - which
    is how a team learns to filter the channel."""
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])

    assert agent_runner.sweep()["swept"] == 1
    assert agent_runner.sweep()["swept"] == 0  # same day
    # and again tomorrow, still inside the same ISO week
    assert agent_runner.sweep()["swept"] == 0

    sent = db.query(
        "SELECT id FROM notifications WHERE \"user\" = 'tester' AND message LIKE '%no progress note%'"
    )
    assert len(sent) == 1


def test_a_task_with_a_recent_note_is_not_quiet(fresh_db, monkeypatch, aged_delegation):
    """QUIET_DAYS is the threshold. A note inside the window means the work is
    moving, and a sponsor pinged about moving work stops reading."""
    task_id = _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    delegation.claim_task(task_id, actor="research-agent")
    delegation.report_progress(task_id, "vendor replied", actor="research-agent")

    assert agent_runner.sweep()["swept"] == 0


def test_a_missed_check_in_nags_the_sponsor_once_per_date(fresh_db, monkeypatch):
    """The contract's second promise: a check-in date that passed with the
    task still open reaches the sponsor - even when the work is NOT quiet,
    because notes every day with no verdict sought is its own failure. Once
    per (task, date): moving the date re-arms the nag."""
    from app.services.users import ensure_user

    ensure_user("research-agent", kind="agent")
    ensure_user("tester", kind="human")
    task = work.create_task("chase the vendor", actor="tester")
    delegation.delegate_task(
        task["id"],
        agent="research-agent",
        sponsor="tester",
        acceptance_criteria="vendor confirms in writing",
        check_in_at="2020-01-01",
        actor="tester",
    )
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    # a note today keeps the task out of the QUIET nag - the check-in nag
    # must fire anyway
    delegation.claim_task(task["id"], actor="research-agent")
    delegation.report_progress(task["id"], "still chasing", actor="research-agent")

    assert agent_runner.sweep()["swept"] == 1
    assert agent_runner.sweep()["swept"] == 0  # same date, claimed

    sent = db.query(
        "SELECT message FROM notifications WHERE \"user\" = 'tester'"
        " AND message LIKE '%past its check-in date%'"
    )
    assert len(sent) == 1
    assert "2020-01-01" in sent[0]["message"]

    delegation.delegate_task(
        task["id"],
        agent="research-agent",
        sponsor="tester",
        check_in_at="2020-02-02",
        actor="tester",
    )
    assert agent_runner.sweep()["swept"] == 1


def test_a_cut_note_in_a_nag_shows_that_it_is_cut(fresh_db, monkeypatch, aged_delegation):
    """The sponsor reads a cut note with no mark as the whole note."""
    task_id = _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    delegation.claim_task(task_id, actor="research-agent")
    delegation.report_progress(task_id, "v" * 130, actor="research-agent")
    db.execute("UPDATE task_worklog SET created_at = '2000-01-01T00:00:00+00:00'")
    assert agent_runner.sweep()["swept"] == 1
    note = db.query_one("SELECT message FROM notifications WHERE message LIKE '%Last note%'")
    assert note and note["message"].endswith("v" * 120 + "\u2026")


def test_a_fresh_delegation_is_not_quiet(fresh_db, monkeypatch):
    """Delegated minutes ago with no note yet, the sweep claimed "no progress
    note for 2 days" - false as stated, and the first thing a sponsor read
    about their own fresh delegation was a nag. The quiet clock starts at the
    delegation, read from the ledger's own delegate_task row."""
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    assert agent_runner.sweep()["swept"] == 0


def test_past_check_in_nags_once_not_twice(fresh_db, monkeypatch, aged_delegation):
    """A task past its check-in AND quiet earned the sponsor two
    notifications in one sweep. The check-in nag already sends them to look;
    the quiet nag stands down for that task."""
    from app.services.users import ensure_user

    ensure_user("research-agent", kind="agent")
    ensure_user("tester", kind="human")
    task = work.create_task("chase the vendor", actor="tester")
    delegation.delegate_task(
        task["id"],
        agent="research-agent",
        sponsor="tester",
        check_in_at="2020-01-01",
        actor="tester",
    )
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    assert agent_runner.sweep()["swept"] == 1
    sent = db.query("SELECT message FROM notifications WHERE \"user\" = 'tester'")
    marker = f"task #{task['id']}"
    nags = [r["message"] for r in sent if marker in r["message"]]
    assert len([m for m in nags if "past its check-in" in m]) == 1
    assert not [m for m in nags if "no progress note" in m]


def test_a_future_check_in_stays_silent(fresh_db, monkeypatch):
    from app.services.users import ensure_user

    ensure_user("research-agent", kind="agent")
    ensure_user("tester", kind="human")
    task = work.create_task("chase the vendor", actor="tester")
    delegation.delegate_task(
        task["id"],
        agent="research-agent",
        sponsor="tester",
        check_in_at="2999-01-01",
        actor="tester",
    )
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    delegation.claim_task(task["id"], actor="research-agent")
    delegation.report_progress(task["id"], "on it", actor="research-agent")
    assert agent_runner.sweep()["swept"] == 0


def _told(sponsor="tester"):
    return [
        r["message"]
        for r in db.query(
            "SELECT message FROM notifications WHERE \"user\" = ? AND tier = 'digest' ORDER BY id",
            (sponsor,),
        )
        if "no progress note" in r["message"] or "past its check-in" in r["message"]
    ]


def test_the_sweep_covers_agents_outside_the_daily_list(fresh_db, aged_delegation):
    """The list limits what costs money. The sweep uses no model, and with it
    bound to the same empty list, no sponsor hears that their work stopped."""
    late = _delegated("scout")
    quiet = _delegated("research-agent")
    delegation.delegate_task(
        late, agent="scout", sponsor="tester", check_in_at="2020-01-01", actor="tester"
    )
    assert config.AGENT_RUNNER == []

    out = agent_runner.run()
    assert out["sweep"] == {"swept": 2, "agents": 2}
    assert out["runs"] == []  # no agent off the list buys a turn
    told = _told()
    assert len(told) == 2
    assert any(f"scout holds task #{late}" in m and "check-in" in m for m in told)
    assert any(f"research-agent holds task #{quiet}" in m for m in told)


def test_the_sweep_is_silent_while_the_sponsor_holds_the_verdict(fresh_db, aged_delegation):
    """The agent handed the work in, so each of the two notices blames it for
    the time the sponsor takes."""
    from app.services import review

    task_id = _delegated("research-agent")
    delegation.delegate_task(
        task_id,
        agent="research-agent",
        sponsor="tester",
        check_in_at="2020-01-01",
        actor="tester",
    )
    filed = delegation.submit_completion(task_id, "the vendor answered", actor="research-agent")
    assert agent_runner.sweep()["swept"] == 0
    assert _told() == []

    review.reject_change(filed["proposal_id"], "the date is missing", actor="tester")
    assert agent_runner.sweep()["swept"] == 1


def test_the_sweep_quotes_no_crew_task_to_a_sponsor_who_left(fresh_db, aged_delegation):
    """The notice carries the title and the last note, and only the crew was
    chosen to read them."""
    from app.services import crews
    from app.services.users import ensure_user

    for name in ("tester", "mira"):
        ensure_user(name)
    ensure_user("research-agent", kind="agent")
    crew = crews.create_crew("Ops", actor="mira")["id"]
    crews.add_member(crew, "tester", actor="mira")
    task = work.create_task("rotate the keys", actor="mira", visibility="crew", crew_id=crew)["id"]
    delegation.delegate_task(task, agent="research-agent", sponsor="tester", actor="mira")
    crews.remove_member(crew, "tester", actor="mira")

    assert agent_runner.sweep()["swept"] == 0
    assert _told() == []


def test_the_daily_run_buys_no_turn_for_submitted_work(fresh_db, monkeypatch):
    """Nothing is left for the agent to do, so the turn spends tokens and
    files nothing. A person can still ask about the work, so an explicit wake
    runs."""
    first = _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(
        "app.agents.team_agent.build_agent", lambda *_a, **_k: lambda _msg, **_kw: "done"
    )
    delegation.submit_completion(first, "the vendor answered", actor="research-agent")
    inbox = delegation.agent_inbox("research-agent")["delegated_tasks"]
    assert [(t["id"], t["awaiting_acceptance"]) for t in inbox] == [(first, True)]

    out = agent_runner.run_one("research-agent")
    assert out["ran"] is False and "waits for a verdict" in out["reason"]
    assert agent_runner.run_one("research-agent", explicit_key="1")["ran"] is True

    second = _delegated("research-agent")
    inbox = delegation.agent_inbox("research-agent")["delegated_tasks"]
    assert {t["id"]: t["awaiting_acceptance"] for t in inbox} == {first: True, second: False}
    assert agent_runner.run_one("research-agent")["ran"] is True


def test_the_wake_leaves_submitted_work_alone():
    assert "awaiting_acceptance" in agent_runner._WAKE


def test_the_turn_runs_as_the_agent_it_woke(fresh_db, monkeypatch):
    """A ContextVar does NOT cross a bare threading.Thread.

    Without copy_context the turn ran as "agent" - the chat identity - so its
    inbox came back empty, every report_progress was refused, and the gate
    resolved authority against a row that is often promoted to autonomous.
    Every other stub in this file returns a lambda that reads no identity,
    which is exactly why none of them caught it.
    """
    from app.agents.identity import agent_identity

    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")

    seen = {}

    def _capture(thread, user="", persona="", stateless=False):
        # read INSIDE the turn, which is what runs in the worker thread
        return lambda _msg, **_kw: seen.setdefault("identity", agent_identity())

    monkeypatch.setattr("app.agents.team_agent.build_agent", _capture)
    assert agent_runner.run_one("research-agent")["ran"] is True
    assert seen["identity"] == "research-agent"


def test_an_unattended_turn_keeps_one_team_model_snapshot(fresh_db, monkeypatch):
    from app.agents import team_agent

    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    current = {"model": "old-pick"}
    seen = {}
    monkeypatch.setattr(team_agent, "_picked_model", lambda: current["model"])

    def build(thread, user="", persona="", stateless=False):
        seen["outer"] = team_agent.model_in_force()

        def turn(_message, **_kw):
            current["model"] = "new-pick"
            seen["nested"] = team_agent.model_in_force()
            return "done"

        return turn

    monkeypatch.setattr(team_agent, "build_agent", build)
    assert agent_runner.run_one("research-agent")["ran"] is True
    assert seen == {"outer": "old-pick", "nested": "old-pick"}
    assert team_agent.model_in_force() == "new-pick"


def test_the_runs_own_spend_reaches_usage_log(fresh_db, monkeypatch):
    """Both bounds written for the runner read usage_log, and build_agent
    returns a bare Agent that records nothing - so an unrecorded turn leaves
    the daily ceiling and the runaway rule reading zero forever."""
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")

    class _Metrics:
        # ClassVar, because ruff refuses a mutable class attribute - these
        # stand in for the strands metrics object usage.row_from_agent reads
        accumulated_usage: ClassVar[dict] = {"inputTokens": 1234, "outputTokens": 56}
        accumulated_metrics: ClassVar[dict] = {"latencyMs": 10}
        cycle_count = 3

    class _Agent:
        event_loop_metrics = _Metrics()
        model = None

        def __call__(self, _msg):
            return "done"

    monkeypatch.setattr(
        "app.agents.team_agent.build_agent",
        lambda thread, user="", persona="", stateless=False: _Agent(),
    )
    agent_runner.run_one("research-agent")

    row = db.query_one(
        "SELECT input_tokens, output_tokens, cycles FROM usage_log WHERE agent_name = ?",
        ("research-agent",),
    )
    assert row and row["input_tokens"] == 1234
    assert row["cycles"] == 3
    # and the ceiling can now see it
    assert usage.spent_today("research-agent")["tokens"] == 1290


def test_a_hanging_turn_is_abandoned_not_awaited_forever(fresh_db, monkeypatch):
    """The job runs at 05:30 and nobody looks until morning. A turn that never
    returns must not take the rest of the fleet with it.

    The hang is an Event this test RELEASES, never a bare sleep. run_one
    deliberately abandons the worker, so a sleep leaves a live thread running
    for the rest of its duration - and a late write from it lands in the
    shared worker database after fresh_db truncates it for the next test.
    Nothing in the CODE prevents that write: it is prevented only by this fake
    having no event_loop_metrics, and the fake in
    test_the_runs_own_spend_reaches_usage_log has them.
    """
    import threading
    import time

    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(config, "AGENT_RUN_SECONDS", 1)

    released = threading.Event()

    def _hang(thread, user="", persona="", stateless=False):
        return lambda _msg, **_kw: released.wait(30)

    monkeypatch.setattr("app.agents.team_agent.build_agent", _hang)
    try:
        started = time.monotonic()
        out = agent_runner.run_one("research-agent")
        # the bound is the point: a join() that waits out the hang is the bug
        assert time.monotonic() - started < 10
        assert out["ran"] is False
        assert "abandoned" in out["reason"]

        # the day's claim stays taken: the abandoned turn already spent tokens
        assert "already ran" in agent_runner.run_one("research-agent")["reason"]

        # the thread is still alive, which is what "abandoned" MEANS - a
        # future join() with no timeout would make this vanish and the test
        # above would still pass
        worker = next(
            (t for t in threading.enumerate() if t.name == "agent-run-research-agent"),
            None,
        )
        assert worker is not None and worker.is_alive()
    finally:
        # release the thread before the next test truncates and reuses the
        # worker database
        released.set()
        if worker := next(
            (t for t in threading.enumerate() if t.name == "agent-run-research-agent"),
            None,
        ):
            worker.join(timeout=5)
            assert not worker.is_alive()


def test_a_failure_that_spent_nothing_does_not_eat_the_day(fresh_db, monkeypatch):
    """catch_up is False and the cron runs once, so a 30-second provider blip
    at 05:30 would otherwise cost every agent its whole day."""
    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")

    def _blip(thread, user="", persona="", stateless=False):
        raise RuntimeError("provider unreachable")

    monkeypatch.setattr("app.agents.team_agent.build_agent", _blip)
    assert agent_runner.run_one("research-agent")["ran"] is False

    # the claim is back, so a retry can still run today
    monkeypatch.setattr(
        "app.agents.team_agent.build_agent",
        lambda thread, user="", persona="", stateless=False: lambda _m, **_kw: "ok",
    )
    assert agent_runner.run_one("research-agent")["ran"] is True


def test_the_run_is_recorded_under_the_scheduler_not_the_agent(fresh_db, monkeypatch):
    """The actor on this row decides who can SEE it.

    `scheduler` is in activity.SYSTEM_ACTORS, and visible_actor_filter shows a
    system actor's rows to EVERY viewer. An edit that "improves" this row by
    passing the agent name instead would put one agent's turn in front of the
    whole team under that exemption - and the anti-surveillance rule is what
    buys the team's honest data entry. Nothing else enforces the choice.

    The row is also the only feed entry saying an unattended turn happened at
    all, so a rename that drops it out of the verb registry silently demotes
    it to the generic unregistered sentence.
    """
    from app.services import activity

    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(
        "app.agents.team_agent.build_agent",
        lambda thread, user="", persona="", stateless=False: lambda _m, **_kw: "done",
    )
    assert agent_runner.run_one("research-agent", actor="scheduler")["ran"] is True

    rows = db.query("SELECT actor, action, detail FROM activity WHERE action = 'agent_run'")
    assert len(rows) == 1
    assert rows[0]["actor"] == "scheduler"
    assert rows[0]["actor"] != "research-agent"
    assert "research-agent" in rows[0]["detail"]
    # registered, so the feed renders its own sentence rather than the
    # honest-but-generic fallback for an unknown action
    assert rows[0]["action"] in activity.VERBS


def test_unattended_turn_uses_composed_policy_and_registry(fresh_db, monkeypatch):
    """An allowed scheduler job must not replace per-tool workplace policy."""
    from app.extensions import (
        AppSettings,
        ExtensionRegistry,
        PolicyContribution,
        PolicyDecision,
        PolicyEffect,
        PolicyInput,
        PolicyResource,
        PolicySubject,
        SkeinModule,
    )
    from app.extensions.core import core_module
    from app.extensions.policy import current_policy_engine, current_policy_subject
    from app.main import _job_specs
    from app.tools._gate import gated_write

    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")

    def deny_agent_create(request):
        if request.action == "task.create" and request.subject.name == "research-agent":
            return PolicyDecision(PolicyEffect.DENY, ("unattended create denied",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.runner-policy", deny_agent_create),),
    )
    registry = ExtensionRegistry.build((core_module(), module))
    observed = {}

    def build(_thread, user="", **options):
        observed["extensions"] = options.get("extensions")
        observed["subject"] = options.get("policy_subject")
        observed["engine"] = current_policy_engine()

        def turn(_message, **_kw):
            observed["worker_subject"] = current_policy_subject()
            return gated_write(
                "task",
                "create",
                {"title": "must stay denied"},
                lambda: work.create_task("must stay denied", actor=user, origin="agent"),
            )

        return turn

    monkeypatch.setattr("app.agents.team_agent.build_agent", build)
    spec = next(
        item for item in _job_specs(registry, AppSettings.from_config()) if item.name == "agent-run"
    )
    result = spec.fn()

    assert result["runs"][0]["ran"] is True
    assert observed["extensions"] is registry
    assert (
        observed["engine"]
        .decide(
            PolicyInput(
                PolicySubject("research-agent", kind="agent"),
                "task.create",
                PolicyResource("task"),
                "agent_tool",
            )
        )
        .effect
        == PolicyEffect.DENY
    )
    assert observed["subject"] == PolicySubject(
        "research-agent", kind="agent", strong=True, source="agent-runner"
    )
    assert observed["worker_subject"] == observed["subject"]
    assert db.query_one("SELECT id FROM tasks WHERE title = 'must stay denied'") is None


def test_unattended_runner_does_not_wake_for_a_denied_delegated_project(
    fresh_db,
    monkeypatch,
):
    from app.extensions import PolicyDecision, PolicyEffect, PolicyEngine
    from app.services import crews, engagements, users

    users.ensure_user("sponsor")
    users.ensure_agent_identity("research-agent")
    crew_id = crews.create_crew("Runner policy crew", actor="sponsor")["id"]
    engagement_id = engagements.create_engagement(
        "Runner regulated project",
        project_class="regulated",
        actor="sponsor",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    task_id = work.create_task(
        "RUNNER REGULATED CANARY",
        engagement_id=engagement_id,
        actor="sponsor",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    delegation.delegate_task(task_id, "research-agent", "sponsor", actor="sponsor")
    notifications_before = db.query_one(
        "SELECT COUNT(*) AS n FROM notifications WHERE \"user\" = 'sponsor'"
    )["n"]
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(
        "app.agents.team_agent.build_agent",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("runner woke")),
    )

    def deny_regulated_runner(request):
        if request.action == "skein.job.agent-run" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated runner work is closed.",))
        return None

    result = agent_runner.run(policy=PolicyEngine((deny_regulated_runner,)))

    assert result["sweep"]["swept"] == 0
    assert result["runs"][0]["ran"] is False
    assert result["runs"][0]["reason"] == "nothing delegated"
    assert (
        db.query_one("SELECT COUNT(*) AS n FROM notifications WHERE \"user\" = 'sponsor'")["n"]
        == notifications_before
    )


def test_runner_sweep_serializes_policy_and_notification(fresh_db, monkeypatch, aged_delegation):
    from threading import Event, Thread
    from time import sleep

    from app.extensions import PolicyDecision, PolicyEffect, PolicyEngine
    from app.services import engagements, notifications

    standard = engagements.create_engagement("Runner standard", project_class="standard")["id"]
    regulated = engagements.create_engagement("Runner regulated", project_class="regulated")["id"]
    task_id = _delegated("research-agent", "sponsor")
    work.update_task(task_id, engagement_id=standard, actor="sponsor")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    policy_entered = Event()
    writer_attempted = Event()
    writer_done = Event()
    paused = {"value": False}

    def deny_regulated(request):
        if request.action != "skein.job.agent-run":
            return None
        if request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated runner work is closed.",))
        if request.resource.type == "task" and not paused["value"]:
            paused["value"] = True
            policy_entered.set()
            assert writer_attempted.wait(5)
            # The relink is allowed to COMMIT here. What the sweep guarantees
            # is that the decision and the work it authorizes come from ONE
            # read: agent_runner._due resolves each task's policy attributes
            # once, at the top, and the run acts on those. (Not a read
            # snapshot - sweep() wraps _due in db.transaction(), and
            # read_transaction joins an ambient one rather than raising its
            # isolation.) `swept == 1` at the bottom is that guarantee.
            sleep(0.05)
        return None

    def relink() -> None:
        assert policy_entered.wait(5)
        writer_attempted.set()
        fresh_db.execute(
            "UPDATE tasks SET engagement_id = ? WHERE id = ?",
            (regulated, task_id),
        )
        writer_done.set()

    original_notify = notifications.notify

    def observed_notify(*args, **kwargs):
        return original_notify(*args, **kwargs)

    monkeypatch.setattr(notifications, "notify", observed_notify)
    writer = Thread(target=relink)
    writer.start()
    result = agent_runner.sweep(PolicyEngine((deny_regulated,)))
    writer.join(5)

    assert result["swept"] == 1
    assert writer_done.is_set()
    assert fresh_db.query_one("SELECT engagement_id FROM tasks WHERE id = ?", (task_id,)) == {
        "engagement_id": regulated
    }


def test_runner_final_policy_check_and_daily_claim_share_one_transaction(fresh_db, monkeypatch):
    from threading import Event, Thread
    from time import sleep

    from app.extensions import PolicyDecision, PolicyEffect, PolicyEngine
    from app.services import engagements

    standard = engagements.create_engagement("Run claim standard", project_class="standard")["id"]
    regulated = engagements.create_engagement("Run claim regulated", project_class="regulated")[
        "id"
    ]
    task_id = _delegated("research-agent", "sponsor")
    work.update_task(task_id, engagement_id=standard, actor="sponsor")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    policy_entered = Event()
    writer_attempted = Event()
    writer_done = Event()
    build_called = Event()

    def deny_regulated(request):
        if request.action != "skein.job.agent-run":
            return None
        if request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated runner work is closed.",))
        if request.resource.type == "task" and not policy_entered.is_set():
            policy_entered.set()
            assert writer_attempted.wait(5)
            # As above: the relink may commit here. The run's consistency
            # comes from resolving the attributes once, not from holding the
            # writer off, and `ran is True` plus the daily claim below is what
            # that means.
            sleep(0.05)
        return None

    def relink() -> None:
        assert policy_entered.wait(5)
        writer_attempted.set()
        fresh_db.execute(
            "UPDATE tasks SET engagement_id = ? WHERE id = ?",
            (regulated, task_id),
        )
        writer_done.set()

    def build(_thread, **_options):
        assert writer_done.wait(5)
        build_called.set()
        return lambda _message, **_kw: "current inbox policy will filter the relinked task"

    monkeypatch.setattr("app.agents.team_agent.build_agent", build)
    writer = Thread(target=relink)
    writer.start()
    result = agent_runner.run_one(
        "research-agent",
        policy=PolicyEngine((deny_regulated,)),
    )
    writer.join(5)

    assert result["ran"] is True
    assert build_called.is_set()
    assert writer_done.is_set()
    assert fresh_db.query_one(
        "SELECT 1 AS claimed FROM job_runs WHERE job = ?",
        ("agent-run:research-agent",),
    ) == {"claimed": 1}


def test_a_deactivated_agent_gets_no_unattended_turn(fresh_db, monkeypatch):
    """The allowlist is env and a wake can be explicit, so neither notices
    that the roster switched the identity off. The runner built and ran the
    agent anyway."""
    from app.agents import team_agent
    from app.services import users

    _delegated()
    users.set_active("research-agent", False, actor="tester")
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "openai")
    monkeypatch.setattr(team_agent, "build_agent", lambda *a, **k: pytest.fail("built"))
    out = agent_runner.run_one("research-agent", explicit_key="1")
    assert out["ran"] is False and "deactivated" in out["reason"]


def test_the_consult_cap_binds_in_an_unattended_run(fresh_db, monkeypatch):
    """strands runs each tool call in its own task with a COPIED context. An
    unopened budget opened a fresh box in every copy, so the cap of 2 never
    bound, and a model fan-out ran as many specialist turns as it chose."""
    import contextvars

    from app.agents import identity, team_agent

    _delegated("research-agent")
    monkeypatch.setattr(config, "AGENT_RUNNER", ["research-agent"])
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    taken: list[bool] = []

    def build(thread, user="", persona="", stateless=False):
        def turn(_message, **_kw):
            for _ in range(4):
                taken.append(contextvars.copy_context().run(identity.take_consult))
            return "done"

        return turn

    monkeypatch.setattr(team_agent, "build_agent", build)
    assert agent_runner.run_one("research-agent")["ran"] is True
    assert taken == [True, True, False, False]


def test_an_unopened_consult_budget_refuses(fresh_db):
    """Fails closed: a caller that never opened a budget gets no consult."""
    from app.agents import identity

    identity.reset_consults()
    assert identity.take_consult() is False


def test_a_runs_sub_agent_spend_counts_toward_its_daily_ceiling(fresh_db, pinned_clock):
    """Consults and the planner record under their own names on the run's
    thread, so the daily ceiling read only the outer agent's rows."""
    from app import db
    from app.services import usage

    for name, thread in (
        ("research-agent", "run:research-agent:2026-09-23"),
        ("code-reviewer", "run:research-agent:2026-09-23"),
        ("planner", "wake:research-agent:k1"),
    ):
        fresh_db.execute(
            "INSERT INTO usage_log (thread_id, agent_name, model_id, input_tokens,"
            " output_tokens, cycles, latency_ms, created_at) VALUES (?, ?, 'm', 10, 0, 1, 5, ?)",
            (thread, name, db.now()),
        )
    assert usage.spent_today("research-agent")["tokens"] == 30


def test_the_daily_run_holds_only_the_wake_contract(fresh_db, monkeypatch):
    """Built without allowed_tools, an unattended daily turn held every
    system MCP tool, and a read-effect remote call needs no review: inbox crew
    titles and reviewer notes could reach a third-party server unwatched."""
    from app import config
    from app.services import agent_runner, users
    from app.services.agent_wakeups import WAKE_TOOLS

    users.ensure_user("scout", kind="agent")
    seen = []
    monkeypatch.setattr(config, "AGENT_RUNNER", ("scout",))
    monkeypatch.setattr(
        agent_runner, "run_one", lambda agent, **kw: seen.append(kw) or {"ran": False}
    )
    agent_runner.run()
    assert [kw.get("allowed_tools") for kw in seen] == [WAKE_TOOLS]


@pytest.mark.parametrize("check_in_at", ["", "2020-01-01"])
@pytest.mark.parametrize("change", ["handover", "submission", "new check-in"])
def test_the_sweep_acts_on_the_task_as_it_is_now(
    fresh_db, monkeypatch, aged_delegation, change, check_in_at
):
    """A person can hand the work over, or the agent can hand it in, after the
    sweep read its list. The first sponsor then hears about another person's
    work, and the check-in date is spent."""
    from app.services.users import ensure_user

    ensure_user("mira")
    task = _delegated("research-agent")

    def delegate(sponsor, date):
        delegation.delegate_task(
            task, agent="research-agent", sponsor=sponsor, check_in_at=date, actor="tester"
        )

    delegate("tester", check_in_at)
    listed = agent_runner._due("research-agent")
    if change == "handover":
        delegate("mira", check_in_at)
    elif change == "submission":
        delegation.submit_completion(task, "the vendor answered", actor="research-agent")
    else:
        delegate("tester", "2999-01-01")
    monkeypatch.setattr(agent_runner, "_due", lambda *_a: listed)
    agent_runner.sweep()

    assert len(_told("tester")) == (change == "new check-in")
    assert not any("check-in" in message for message in _told("tester"))
    assert len(_told("mira")) == (change == "handover")
    if change != "handover":
        assert db.query("SELECT 1 FROM job_runs WHERE job LIKE 'sweep-checkin:%'") == []
