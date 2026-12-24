"""The waker for the delegation loop.

The pieces that carry a delegated task end to end - claim, report_progress,
submit_for_acceptance, the sponsor binding, the authority matrix, the inbox
docs/FEATURES.md calls an "ambient wake-up view" - each act only when called.
Without a waker, "agents as teammates" means "agents as very well-audited chat
responses": every action starts with a human typing.

Two layers, and the split is the keyless rule:

  sweep() - deterministic. Notifies the SPONSOR about delegated work with no
             worklog note for QUIET_DAYS, at most once per task per ISO week.
             No model, no tokens, works on SKEIN_MODEL_PROVIDER=mock, and it
             covers each agent that holds an open delegated task. This is the
             morning sweep and it is the whole feature on a keyless deployment.

  run() - the LLM upgrade on top. One bounded turn per agent per day
             against its own inbox plus the per-engagement context pack,
             under the ceilings in config. Every write it makes still passes
             the same gate a chat turn's writes pass: the authority matrix
             and SKEIN_AGENT_REVIEW decide whether it applies or waits for a
             human, exactly as in chat.

Bounds, because nobody is watching:
  * SKEIN_AGENT_RUNNER is an ALLOWLIST for run(). A runner that discovered its
    own fleet would grow one every time somebody delegated to a new name.
  * SKEIN_AGENT_DAILY_TOKENS refuses the next run once an agent is over
    (services/usage.py::assert_within_budget).
  * SKEIN_AGENT_RUN_SECONDS bounds the wall clock. The provider socket
    timeout caps a STALL; it never caps a loop that keeps making progress it
    cannot finish, which is the shape of a runaway.
  * claim_job keys the run per (agent, team day), so a restart cannot
    re-spend an agent's allowance.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import threading
import time
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Literal

from .. import config, db
from . import delegation, leases, usage, users

if TYPE_CHECKING:
    from ..extensions import ExtensionRegistry, PolicyEngine

log = logging.getLogger("skein")

# One turn per agent at a time, across processes: a leased claim that the
# heartbeat renews (services/leases.py) and the turn thread releases.
_TURN = "agent-turn"


def _hold_turn(agent: str) -> str | Literal[False]:
    return db.claim_job(f"{_TURN}:{agent}", "turn", lease_seconds=leases.LEASE_SECONDS)


def _drop_turn(agent: str, token: str) -> None:
    db.release_job(f"{_TURN}:{agent}", "turn", token)


# The sweep runs daily, so without a threshold every open delegation pings its
# sponsor every day.
QUIET_DAYS = 2

# The turn is unattended, so this asks for a worklog note and a submission,
# never for new work.
_WAKE = (
    "You are resuming work you already hold. Call my_agent_inbox for your"
    " delegated tasks, then read_worklog on each one to see what you last"
    " recorded. Call get_findings once and read it BEFORE you start: a rule may"
    " already have named the reason a task of yours is stuck, and repeating"
    " work the engine has already explained is the most expensive thing you can"
    " do unwatched. For each task, do the next concrete step, then call"
    " report_progress with what you did. If my_agent_inbox lists a rejected"
    " submission, read the reviewer's note and do what it asks before you"
    " submit that task again. If my_agent_inbox lists new_comments, call"
    " read_comments on that task before other work. A comment from your"
    " sponsor can change the work: if your sponsor wrote it, follow it."
    " Answer once with post_comment. Do not answer a comment that asks you"
    " nothing."
    " If a task shows awaiting_acceptance true, your sponsor decides next: do no"
    " more work on it, and do not submit it again. Only answer a new comment on"
    " it."
    " Call submit_for_acceptance only when"
    " a task is genuinely finished. Do not create new tasks, and do not start"
    " anything you were not delegated. If a task is blocked, call raise_blocker"
    " with the task id and what you need, and ALSO say what you need with"
    " post_comment on that task: the blocker can wait for review, and the"
    " comment reaches your sponsor at once. Then note it in report_progress"
    " and move on. A blocker said only in your reply reaches nobody."
)


def _delegated_at(task_id: int) -> str | None:
    """When this task was last delegated, from the ledger - the one record of
    the hand-off, since tasks carry no delegated_at column. The space after
    the id stops '#4 ->' matching '#40 ->'. None for a delegation that
    predates the chain, which then ages like any old work."""
    row = db.query_one(
        "SELECT MAX(created_at) AS at FROM activity"
        " WHERE action = 'delegate_task' AND detail LIKE ?",
        (f"#{task_id} -> %",),
    )
    return row["at"] if row else None


def _release(agent: str, *, explicit_key: str = "") -> None:
    """Hand back a claim when no model invocation started."""
    db.execute(
        "DELETE FROM job_runs WHERE job = ? AND run_key = ?",
        (
            f"agent-wake:{agent}" if explicit_key else f"agent-run:{agent}",
            explicit_key or db.today().isoformat(),
        ),
    )


def _due(agent: str, policy: PolicyEngine | None = None) -> list[dict]:
    """The agent's open delegated tasks. The inbox's own view, so the runner
    and the agent agree about what is outstanding."""
    from ..extensions.policy import PolicySubject, current_policy_engine
    from . import projection_policy, scope

    task_policy = projection_policy.ProjectionPolicy(
        policy or current_policy_engine(),
        PolicySubject(agent, kind="agent", strong=True, source="agent-runner"),
        "skein.job.agent-run",
        "background",
        scope.NOBODY,
        agent=agent,
        tool="skein.core.agent-run",
    )
    with db.read_transaction():
        return delegation.agent_inbox(
            agent,
            task_filter=lambda task_id, attributes: task_policy.permits(
                "task", task_id, attributes
            ),
        )["delegated_tasks"]


def sweep(policy: PolicyEngine | None = None) -> dict:
    """Deterministic: tell each sponsor about delegated work that has gone
    QUIET - no worklog note for QUIET_DAYS.

    The threshold is the feature. Without it this notifies every sponsor about
    every open delegated task every single day, which is a daily digest entry
    nobody can act on and the fastest way to teach a team to ignore the
    channel.

    No model. This is the half that runs on a keyless deployment, and it is
    also the honest fallback when a real provider is configured but the run
    below refuses (budget spent, agent forbidden, provider down).

    Notifies the SPONSOR, never the team: a delegation has one accountable
    human by construction, and a team-wide ping about somebody else's agent is
    noise nobody can act on.

    Not bound to SKEIN_AGENT_RUNNER: that list limits what costs money, and a
    delegation wakes an agent without it.
    """
    from .notifications import notify

    cutoff = db.local_midnight_utc(db.today() - timedelta(days=QUIET_DAYS))
    touched = 0
    agents = [
        str(row["agent"])
        for row in db.query(
            "SELECT DISTINCT delegated_agent AS agent FROM tasks"
            " WHERE delegated_agent <> '' AND status NOT IN ('done', 'void') ORDER BY agent"
        )
    ]
    for agent in agents:
        with db.transaction():
            due = [
                task
                for task in _due(agent, policy)
                # Handed-in work waits for the sponsor, so a notice about it
                # blames the agent for the sponsor's time.
                if not task["awaiting_acceptance"]
                and delegation.sponsor_to_tell(int(task["id"]), agent)
            ]
            # Check-in nags first, and the quiet loop skips those tasks, or one
            # sweep sends the sponsor two notices. The claim key carries the
            # date, so a moved check-in nags again.
            today = db.local_day(db.now())
            checked_in: set[int] = set()
            for task in due:
                if not task.get("check_in_at"):
                    continue
                if str(task["check_in_at"]) >= today:
                    continue
                checked_in.add(int(task["id"]))
                if not db.claim_job(f"sweep-checkin:{task['id']}", str(task["check_in_at"])):
                    continue

                def checkin_body(
                    source: dict,
                    current_agent: str = agent,
                    checkin: str = str(task["check_in_at"]),
                ) -> str:
                    return (
                        f"{current_agent} holds task #{source['id']}"
                        f" '{source['title']}' past its check-in date"
                        f" {checkin}. Read the worklog and record a verdict,"
                        " or set a new check-in date."
                    )

                notify(
                    task["sponsor"],
                    checkin_body,
                    source_entity="task",
                    source_id=int(task["id"]),
                    tier="digest",
                    link="/agents",
                )
                touched += 1
            for task in due:
                if int(task["id"]) in checked_in:
                    continue
                # A delegation younger than the window is new, not quiet.
                delegated_at = _delegated_at(int(task["id"]))
                if delegated_at and delegated_at >= cutoff:
                    continue
                notes = delegation.list_worklog(task["id"], limit=1, actor=agent)
                last = notes[0] if notes else None
                # no note at all: the agent recorded nothing since it began
                if last and last["created_at"] >= cutoff:
                    continue
                note = str(last["note"]) if last else ""
                said = (
                    (
                        f" Last note: {note[:120]}\u2026"
                        if len(note) > 120
                        else f" Last note: {note}"
                    )
                    if note
                    else " No progress note yet."
                )
                # Once per task and ISO week, or the daily sweep repeats one
                # sentence. Claimed only when there is something to send.
                iso = db.today().isocalendar()
                if not db.claim_job(f"sweep-quiet:{task['id']}", f"{iso.year}-W{iso.week:02d}"):
                    continue

                def quiet_body(
                    source: dict,
                    current_agent: str = agent,
                    last_note: str = said,
                ) -> str:
                    return (
                        f"{current_agent} holds task #{source['id']} '{source['title']}'"
                        f" with no progress note for {QUIET_DAYS}"
                        f" day{'' if QUIET_DAYS == 1 else 's'}.{last_note}"
                    )

                notify(
                    task["sponsor"],
                    quiet_body,
                    source_entity="task",
                    source_id=int(task["id"]),
                    tier="digest",
                    link="/agents",
                )
                touched += 1
    return {"swept": touched, "agents": len(agents)}


def _refused(agent: str, reason: str) -> dict:
    """A run that did not happen because nothing asked for one.

    Nothing delegated, already ran today, mock provider, a budget ceiling
    doing its job, an authority level set to forbidden. The fleet is healthy
    and the scheduler must say so, or every quiet night reads as an incident.
    """
    return {"agent": agent, "ran": False, "fault": False, "reason": reason}


# Set while the operator pause is on. AGENT_RUN_SECONDS stays the backstop for
# a provider call that Agent.cancel() cannot reach.
_automation_stop = threading.Event()
_active_lock = threading.Lock()
_active_agents: dict[int, Any] = {}


def _cancel_agent(agent: Any) -> None:
    cancel = getattr(agent, "cancel", None)
    if not callable(cancel):
        return
    try:
        cancel()
    except Exception as exc:
        log.warning("active agent cancellation failed (%s)", type(exc).__name__)


def _start_active(agent: Any, worker: threading.Thread) -> bool:
    """Publish and start one invocation without crossing an existing pause."""
    with _active_lock:
        if _automation_stop.is_set():
            return False
        _active_agents[id(agent)] = agent
        try:
            worker.start()
        except Exception:
            _active_agents.pop(id(agent), None)
            raise
    return True


def _untrack_active(agent: Any) -> None:
    with _active_lock:
        _active_agents.pop(id(agent), None)


def automation_paused() -> None:
    _automation_stop.set()
    with _active_lock:
        active = tuple(_active_agents.values())
    for agent in active:
        _cancel_agent(agent)


def automation_resumed() -> None:
    _automation_stop.clear()


def _paused(agent: str) -> dict:
    return {
        "agent": agent,
        "ran": False,
        "fault": False,
        "paused": True,
        "reason": "agent automation is paused",
    }


def _failed(agent: str, reason: str) -> dict:
    """A required turn failed before its completion became uncertain."""
    return {"agent": agent, "ran": False, "fault": True, "reason": reason}


def _unknown(agent: str, reason: str) -> dict:
    """A model invocation started and can already have written records."""
    return {
        "agent": agent,
        "ran": False,
        "fault": True,
        "completion_unknown": True,
        "reason": reason,
    }


# Fixed codes only: the value lands in agent_wakeups.reason and
# job_outcomes.detail, and their readers include people who cannot read the
# turn's own rows.
def _outcome(recorded: list[dict]) -> str:
    kinds = {r["kind"] for r in recorded}
    if "refused" in kinds:
        return "write_refused"
    # A failure beside a landed write is noise: a resumed turn that claims a
    # task already in progress fails that call and then reports progress.
    if kinds & {"wrote", "queued"}:
        return ""
    return "write_failed" if kinds else "nothing_filed"


def _ran_no_tool(built: Any, recorded: list[dict]) -> bool:
    """True only when the turn provably wrote nothing: no gate receipt and an
    empty tool table in the SDK's own metrics. The SDK counts a tool after it
    returns, and turns a tool's own exception into an error result that is
    counted too. An agent without readable metrics proves nothing."""
    if recorded:
        return False
    metrics = getattr(getattr(built, "event_loop_metrics", None), "tool_metrics", None)
    return isinstance(metrics, dict) and not metrics


def run_one(
    agent: str,
    *,
    actor: str = "scheduler",
    extensions: ExtensionRegistry | None = None,
    policy: PolicyEngine | None = None,
    explicit_key: str = "",
    allowed_tools: set[str] | frozenset[str] | None = None,
) -> dict:
    """One bounded, unattended turn for one agent.

    Returns a reason rather than raising for every refusal an operator can
    act on - the caller runs a fleet, and one agent over budget must not stop
    the others.
    """
    from .settings import agent_automation_enabled

    if not agent_automation_enabled():
        # The operator switch. It stops automation only, and no authority,
        # policy or review gate changes with it.
        return _paused(agent)
    if not explicit_key and agent not in config.AGENT_RUNNER:
        return _refused(agent, "not in SKEIN_AGENT_RUNNER")
    if not users.is_active(agent):
        # The allowlist is env and a wake can be explicit, so neither one knows
        # that users.set_active turned this identity off.
        return _refused(agent, "identity deactivated")
    if config.EFFECTIVE_PROVIDER == "mock":
        # Not a fault: mock is a supported deployment, and sweep() is the whole
        # feature there.
        return _refused(agent, "no model provider - sweep only")
    if delegation.authority_level(agent, "task") == "forbidden":
        return _refused(agent, "forbidden on tasks")
    try:
        usage.assert_within_budget(agent)
    except usage.BudgetSpent as exc:
        # a spent budget is the ceiling at work, not a fault
        return _refused(agent, str(exc))

    # The policy check and the claim are one transaction. It does not pin the
    # project: _due locks no task, so a relink between the two lets this one
    # run go on under the old project's policy. The next run decides again.
    with db.transaction():
        due = _due(agent, policy)
        if not due:
            return _refused(agent, "nothing delegated")
        # Never on an explicit wake: a person can ask the agent about work that
        # it already submitted.
        if not explicit_key and all(task["awaiting_acceptance"] for task in due):
            return _refused(agent, "each delegated task waits for a verdict")
        claim_job = f"agent-wake:{agent}" if explicit_key else f"agent-run:{agent}"
        claim_key = explicit_key or db.today().isoformat()
        if not db.claim_job(claim_job, claim_key):
            return _refused(agent, "already ran this wake" if explicit_key else "already ran today")

    # The wake worker and the daily job claim different keys, so only this
    # lease stops two turns over one inbox: double spend and duplicate
    # proposals.
    turn_token = _hold_turn(agent)
    if not turn_token:
        # the claim goes back: this entrant spent nothing
        _release(agent, explicit_key=explicit_key)
        return _refused(agent, "a turn for this agent is already running")

    with leases.held(turn_token):
        from ..agents import receipts
        from ..agents.identity import (
            reset_agent_identity,
            reset_consults,
            set_agent_identity,
            start_consults,
        )
        from ..agents.team_agent import (
            build_agent,
            model_in_force,
            reset_team_model_snapshot,
            set_team_model_snapshot,
        )
        from ..extensions.policy import (
            PolicySubject,
            current_policy_engine,
            reset_policy_engine,
            reset_policy_subject,
            set_policy_engine,
            set_policy_subject,
        )

        # ":" is outside chat_threads._THREAD_ID, so no chat caller can type
        # this id, restore the unattended conversation, or write usage rows
        # that count against the wake cap.
        thread = (
            f"wake:{agent}:{explicit_key}"
            if explicit_key
            else f"run:{agent}:{db.today().isoformat()}"
        )
        agent_subject = PolicySubject(
            agent,
            kind="agent",
            strong=True,
            source="agent-runner",
        )
        policy_token = set_policy_engine(policy or current_policy_engine())
        subject_token = set_policy_subject(agent_subject)
        token = set_agent_identity(agent)
        # Opened here: tool calls run in copies of this context and share the
        # one list, so the cap binds across them.
        start_consults()
        # Here too: the receipts are the only record of what an unwatched turn
        # tried to write.
        receipts.start()
        # Frozen, because a planner or specialist is built later in the turn,
        # and an admin change would split it over two models.
        model_token = set_team_model_snapshot(model_in_force())
        invoked = False
        try:
            try:
                build_kwargs: dict[str, Any] = {}
                from .personas import bench_slugs

                if agent in bench_slugs():
                    build_kwargs["persona"] = agent
                if allowed_tools is not None:
                    build_kwargs["allowed_tools"] = set(allowed_tools)
                if extensions is not None:
                    built = build_agent(
                        thread,
                        user=agent,
                        extensions=extensions,
                        policy_subject=agent_subject,
                        **build_kwargs,
                    )
                else:
                    built = build_agent(thread, user=agent, **build_kwargs)
            except Exception as exc:
                # Nothing reached the provider, so the claim goes back. The job
                # has no catch-up, and a short fault must not cost the whole
                # day.
                _release(agent, explicit_key=explicit_key)
                log.warning("agent build failed for %s (%s)", agent, type(exc).__name__)
                return _failed(agent, f"could not build: {type(exc).__name__}")
            if built is None:
                _release(agent, explicit_key=explicit_key)
                return _failed(agent, "no agent could be built")
            # A daemon thread, not a ThreadPoolExecutor: the executor joins its
            # workers on context exit and at process exit, so it waits out the
            # hang that this bound must escape.
            #
            # Python cannot kill the thread, so after a timeout it runs on. The
            # job returns, and the rest of the fleet still runs.
            box: dict = {}
            from . import tuning

            limits = {
                "turns": tuning.effective("agent_run_turns"),
                "total_tokens": tuning.effective("agent_run_tokens"),
            }
            # The SDK stops the turn at these caps, and work the agent did not
            # record by then reaches nobody.
            wake = _WAKE + (
                f"\n\nThis turn stops after {limits['turns']} model steps or"
                f" {limits['total_tokens']:,} tokens. Call report_progress before"
                " you reach that limit."
            )
            if config.AGENT_DAILY_TOKENS:
                # The ceiling refuses the next run, never this one, so the
                # model is told what remains.
                remaining = max(0, config.AGENT_DAILY_TOKENS - usage.spent_today(agent)["tokens"])
                wake += (
                    f"\n\nToken budget for today: {remaining:,} of"
                    f" {config.AGENT_DAILY_TOKENS:,}. If less than a quarter"
                    " remains, do not explore: finish or record the one most"
                    " important step, then stop."
                )

            turn_complete = threading.Event()
            parent_finished = threading.Event()

            def _turn() -> None:
                try:
                    with leases.held(turn_token):
                        try:
                            box["reply"] = built(wake, limits=limits)
                        except Exception as exc:
                            box["error"] = exc
                        finally:
                            # An abandoned turn can record its spend only here,
                            # and must do so before it frees the lease.
                            usage.record_agent_spend(
                                built,
                                thread,
                                agent,
                                engagement_id=usage.sole_delegation_engagement(agent),
                            )
                except Exception as exc:
                    box["error"] = exc
                finally:
                    _untrack_active(built)
                    turn_complete.set()
                    # The parent's last ledger write runs under this lease, so
                    # a release before it raises LeaseLost there.
                    parent_finished.wait()
                    with contextlib.suppress(Exception):
                        _drop_turn(agent, turn_token)

            # A ContextVar does not cross a bare thread. Without the copy the
            # turn runs as "agent": its inbox is empty, and the gate reads
            # another identity's authority row.
            ctx = contextvars.copy_context()
            worker = threading.Thread(
                target=lambda: ctx.run(_turn), daemon=True, name=f"agent-run-{agent}"
            )
            try:
                started = _start_active(built, worker)
            except Exception:
                _release(agent, explicit_key=explicit_key)
                raise
            if not started:
                # The pause landed after the first check. No provider call
                # started, so the claim goes back and a delegation wake stays
                # pending.
                _release(agent, explicit_key=explicit_key)
                return _paused(agent)
            invoked = True
            deadline = time.monotonic() + config.AGENT_RUN_SECONDS
            while not turn_complete.is_set() and time.monotonic() < deadline:
                turn_complete.wait(timeout=min(2.0, max(0.0, deadline - time.monotonic())))
                # The pause is a row (services/settings.py), and
                # automation_paused cancels only the agents of the process that
                # served the request.
                if not turn_complete.is_set() and not agent_automation_enabled():
                    _cancel_agent(built)
            if not turn_complete.is_set():
                # The claim stays taken: this turn spent tokens, and a retry
                # today would spend them again.
                log.warning("agent run for %s exceeded %ss", agent, config.AGENT_RUN_SECONDS)
                return _unknown(
                    agent, f"run exceeded {config.AGENT_RUN_SECONDS}s and was abandoned"
                )
            if "error" in box:
                raise box["error"]
            reply = box.get("reply", "")
            text = str(reply)[:2000]
            db.log_activity(actor, "agent_run", f"{agent}: unattended run")
            out = {"agent": agent, "ran": True, "fault": False, "thread": thread, "reply": text}
            stop = str(getattr(reply, "stop_reason", ""))
            if stop.startswith("limit_") or stop == "cancelled":
                # an SDK literal, never model text - safe for job_outcomes.detail
                out["stopped"] = stop
                log.warning("agent run for %s stopped at %s", agent, stop)
            if outcome := _outcome(receipts.drain()):
                out["outcome"] = outcome
            return out
        except Exception as exc:
            # Reported, not raised: a raise marks the whole job failed when the
            # other agents ran fine.
            log.warning("agent run failed for %s (%s)", agent, type(exc).__name__)
            if invoked and not _ran_no_tool(built, receipts.drain()):
                return _unknown(agent, f"run failed: {type(exc).__name__}")
            if invoked:
                return _failed(agent, f"the turn failed before any tool ran: {type(exc).__name__}")
            return _failed(agent, f"run failed: {type(exc).__name__}")
        finally:
            # In a finally, or a fault mid-turn leaves the agent's identity on
            # this thread and the next write carries the wrong actor.
            reset_team_model_snapshot(model_token)
            reset_agent_identity(token)
            reset_consults()
            receipts.reset()
            reset_policy_subject(subject_token)
            reset_policy_engine(policy_token)
            if invoked:
                parent_finished.set()
                if turn_complete.is_set():
                    worker.join()
            else:
                _drop_turn(agent, turn_token)


def run(
    *,
    actor: str = "scheduler",
    extensions: ExtensionRegistry | None = None,
    policy: PolicyEngine | None = None,
) -> dict:
    """The scheduled entry point: the deterministic sweep, then one bounded
    turn per allowlisted agent. The sweep runs FIRST and unconditionally, so
    a sponsor still hears about quiet work on a day every run refuses."""
    from .agent_wakeups import WAKE_TOOLS

    swept = sweep(policy)
    # The wake contract. Without it the turn holds every system MCP tool, and a
    # remote read needs no review, so crew titles and reviewer notes could
    # reach a third-party server with nobody watching.
    runs = [
        run_one(a, actor=actor, extensions=extensions, policy=policy, allowed_tools=WAKE_TOOLS)
        for a in config.AGENT_RUNNER
    ]
    ran = sum(1 for r in runs if r["ran"])
    faults = [r for r in runs if r.get("fault")]
    stopped = [r for r in runs if r.get("stopped")]
    # jobs.run_job reads `status` and records `ok` without it, so a fleet that
    # could not build would show green on /api/health.
    status = "ok" if not faults else ("partial" if ran else "error")
    return {
        "sweep": swept,
        "runs": runs,
        "ran": ran,
        "status": status,
        # strings, because jobs._outcome_detail reduces a list to its length
        "faults": " | ".join(f"{r['agent']}: {r['reason']}" for r in faults),
        "stops": " | ".join(f"{r['agent']}: {r['stopped']}" for r in stopped),
        "outcomes": " | ".join(f"{r['agent']}: {r['outcome']}" for r in runs if r.get("outcome")),
    }
