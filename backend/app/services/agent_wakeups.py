"""Durable first wake for work that a human delegated to an agent."""

from __future__ import annotations

import contextlib
import logging
import threading
from typing import TYPE_CHECKING

from .. import config, db
from . import leases

if TYPE_CHECKING:
    from ..extensions import ExtensionRegistry

log = logging.getLogger("skein")

# A wake worker is a bare thread, so the composed root is kept here. Without it
# current_policy_engine() raises, and every wake fails before the provider.
_extensions: ExtensionRegistry | None = None


def configure(extensions: ExtensionRegistry) -> None:
    global _extensions
    _extensions = extensions
    _shutdown.clear()


WAKE_TOOLS = frozenset(
    {
        "read_artifact",
        "list_milestones",
        "list_tasks",
        "list_questions",
        "list_decisions",
        "list_standups",
        "search_notes",
        "list_events",
        "list_blockers",
        "list_intake_requests",
        "list_engagements",
        "team_capacity",
        "list_playbooks",
        "search_workspace",
        "get_portfolio_health",
        "get_flow_metrics",
        "list_promises",
        "get_context_pack",
        "my_agent_inbox",
        "recall_memories",
        "claim_delegated_task",
        "report_progress",
        "read_worklog",
        "read_comments",
        "post_comment",
        "submit_for_acceptance",
        "get_attention",
        "get_findings",
        "list_absences",
        "field_guide",
        "raise_blocker",
    }
)

_worker_lock = threading.Lock()
_worker_running = False
_worker_thread: threading.Thread | None = None
_shutdown = threading.Event()
_SAFE_STOP_REASONS = frozenset({"cancelled", "limit_turns", "limit_total_tokens"})
# agent_runner._outcome's codes. Any other value is dropped, because the reason
# reaches every reader of the trigger task.
_SAFE_OUTCOMES = frozenset({"write_refused", "write_failed", "nothing_filed"})


def _kick_after_commit() -> None:
    kick()


def enqueue(agent: str, task_id: int, *, requested_by: str) -> dict:
    """Queue one agent wake inside the delegation transaction."""
    if not db.in_transaction():
        raise RuntimeError("agent wake enqueue needs the delegation transaction")
    now = db.now()
    row = db.query_row(
        "INSERT INTO agent_wakeups"
        " (agent, status, requested_by, trigger_task_id, requested_at)"
        " VALUES (?, 'pending', ?, ?, ?)"
        " ON CONFLICT (agent) DO UPDATE SET"
        # completion_unknown does not coalesce: a new delegation is a new
        # trigger, not a retry, and nothing else puts that row back to pending.
        " status = CASE"
        "   WHEN agent_wakeups.status = 'running' THEN 'running'"
        "   ELSE 'pending'"
        " END,"
        " requested_by = EXCLUDED.requested_by,"
        " trigger_task_id = EXCLUDED.trigger_task_id,"
        " requested_at = CASE"
        "   WHEN agent_wakeups.status IN ('pending', 'running')"
        "     THEN agent_wakeups.requested_at"
        "   ELSE EXCLUDED.requested_at"
        " END,"
        " started_at = CASE"
        "   WHEN agent_wakeups.status = 'running' THEN agent_wakeups.started_at"
        "   ELSE NULL"
        " END,"
        " finished_at = NULL,"
        " rerun_requested = CASE"
        "   WHEN agent_wakeups.status = 'running' THEN 1"
        "   ELSE 0"
        " END,"
        " thread_id = CASE"
        "   WHEN agent_wakeups.status = 'running' THEN agent_wakeups.thread_id"
        "   ELSE ''"
        " END,"
        " reason = CASE"
        "   WHEN agent_wakeups.status = 'running' THEN agent_wakeups.reason"
        "   ELSE ''"
        " END"
        " RETURNING *",
        (agent, requested_by, task_id, now),
    )
    db.on_commit(_kick_after_commit)
    return row


def claim_next() -> dict | None:
    """Claim the oldest pending agent. The row lock serializes workers."""
    with db.transaction():
        row = db.query_one(
            "SELECT * FROM agent_wakeups WHERE status = 'pending'"
            " ORDER BY requested_at, agent FOR UPDATE SKIP LOCKED LIMIT 1"
        )
        if not row:
            return None
        attempt = int(row["attempts"]) + 1
        thread_id = f"wake:{row['agent']}:{attempt}"
        now = db.now()
        return db.query_row(
            "UPDATE agent_wakeups SET status = 'running', started_at = ?,"
            " finished_at = NULL, attempts = ?, thread_id = ?, reason = '',"
            " lease_owner = ?, lease_until = ?, lease_token = ?"
            " WHERE agent = ? AND status = 'pending' RETURNING *",
            (
                now,
                attempt,
                thread_id,
                leases.PROCESS_ID,
                leases.until(),
                leases.new_token(),
                row["agent"],
            ),
        )


def _reason_code(result: dict) -> str:
    reason = str(result.get("reason") or "").lower()
    # First: this reason ends in an exception class name, and
    # MaxTokensReachedException would match the budget test.
    if "before any tool ran" in reason:
        return "failed_before_tools"
    if "wake cap" in reason:
        return "wake_cap"
    if "already running" in reason:
        return "turn_in_progress"
    if "model provider" in reason or "mock" in reason:
        return "provider_unavailable"
    if "forbidden" in reason:
        return "authority_forbidden"
    if "deactivated" in reason:
        return "agent_unavailable"
    if "budget" in reason or "token" in reason:
        return "budget_spent"
    if "build" in reason or "no agent" in reason:
        return "build_failed"
    return "run_failed" if result.get("fault") else "run_refused"


_AGAIN = " To start another turn, write @{agent} in a comment on the task."
_TOMORROW = " To start a turn tomorrow, write @{agent} in a comment on the task."
_NOT_STARTED = "The agent did not start. Open Team → Agents for details."
# What the sponsor reads for each code that is not a clean finish, in the words
# of the task panel (frontend/components/task-peek.tsx).
_ENDED = {
    "cancelled": "The agent turn stopped when unattended runs were paused. Read the worklog"
    " before you start another turn." + _AGAIN,
    "limit_turns": "The agent turn stopped at its step or token limit. Read the worklog to see"
    " how far it got." + _AGAIN,
    "write_refused": "The agent tried to write a record, and Skein refused it. Check the agent's"
    " authority on Team → Agents and the visibility of the records it works on." + _AGAIN,
    "write_failed": "The agent tried to write a record and the write failed. Read the worklog"
    " before you start another turn." + _AGAIN,
    "nothing_filed": "The agent finished its turn and filed nothing." + _AGAIN,
    "completion_unknown": "The agent turn can have written records. Read the worklog and Inbox"
    " before you retry." + _AGAIN,
    "failed_before_tools": "The agent turn failed before it used a tool. It wrote nothing. Read"
    " the server status before you retry." + _AGAIN,
    "build_failed": "The agent failed before the model turn started. Read the server status"
    " before you retry." + _AGAIN,
    "run_failed": "The agent run failed. Read the server status before you retry." + _AGAIN,
    "wake_cap": "The agent did not start because the daily cap on automatic agent turns is"
    " reached." + _TOMORROW,
    "budget_spent": "The agent did not start because its daily token budget is spent." + _TOMORROW,
    "turn_in_progress": "The agent did not start because another turn for it was already"
    " running." + _AGAIN,
    "provider_unavailable": "The agent did not start because no model provider is available."
    " Assign the task to a person, or ask whoever runs the server to connect a provider.",
    "authority_forbidden": "The agent did not start because its task authority is forbidden."
    " Assign the task to a person, or ask an administrator to change the level on"
    " Team → Agents.",
    "agent_unavailable": "The agent did not start because it is deactivated. Assign the task to"
    " a person, or delegate it to another agent.",
}
_ENDED["limit_total_tokens"] = _ENDED["limit_turns"]
_ENDED["lease_expired"] = _ENDED["completion_unknown"]


def tell_sponsor(wake: dict) -> None:
    """One digest notice to the sponsor of the task that started this wake,
    when the wake ended without a clean finish. The caller settles the row in
    the same transaction, and a row settles once.

    Plain reads: delegate_task locks the task and then this row, so a task lock
    taken here deadlocks with it."""
    from . import delegation
    from .notifications import notify

    code, agent, task_id = str(wake["reason"]), str(wake["agent"]), int(wake["trigger_task_id"])
    # A deployment with no model provider by choice works. A provider that is set
    # and unusable is a fault (config.MODEL_PROVIDER_ERROR), and that is told.
    keyless = config.EFFECTIVE_PROVIDER == "mock" and not config.MODEL_PROVIDER_ERROR
    if not code or (code == "provider_unavailable" and keyless):
        return
    task = delegation.sponsor_to_tell(task_id, agent)
    # A turn that ran and handed the work in already reached the sponsor.
    if not task or (wake["status"] == "completed" and task["awaiting_acceptance"]):
        return
    ended = _ENDED.get(code, _NOT_STARTED).format(agent=agent)
    notify(
        task["sponsor"],
        lambda source: f"Task #{source['id']} '{source['title']}' ({agent}): {ended}",
        tier="digest",
        link=f"?task={task_id}",
        source_entity="task",
        source_id=task_id,
    )


def finish(claim: dict, result: dict) -> None:
    """Settle one claimed row. A stale finisher, or one whose lease another
    process reclaimed, writes nothing."""
    agent = str(claim["agent"])
    attempt = int(claim["attempts"])
    with db.transaction():
        row = db.query_one(
            "SELECT * FROM agent_wakeups WHERE agent = ? FOR UPDATE",
            (agent,),
        )
        if (
            not row
            or row["status"] != "running"
            or int(row["attempts"]) != attempt
            or row["lease_owner"] != leases.PROCESS_ID
            or row["lease_token"] != claim["lease_token"]
            or not db.query_one(
                "SELECT 1 WHERE NULLIF(?, '')::timestamptz > clock_timestamp()",
                (row["lease_until"],),
            )
        ):
            return
        now = db.now()
        db.execute(
            "UPDATE agent_wakeups SET lease_owner = '', lease_until = '', lease_token = '' WHERE agent = ?",
            (agent,),
        )
        if result.get("ran"):
            if row["rerun_requested"]:
                db.execute(
                    "UPDATE agent_wakeups SET status = 'pending', requested_at = ?,"
                    " started_at = NULL, finished_at = NULL, rerun_requested = 0,"
                    " thread_id = '', reason = '' WHERE agent = ?",
                    (now, agent),
                )
            else:
                stopped = str(result.get("stopped") or "")
                outcome = str(result.get("outcome") or "")
                if stopped in _SAFE_STOP_REASONS:
                    reason = stopped
                else:
                    reason = outcome if outcome in _SAFE_OUTCOMES else ""
                tell_sponsor(
                    db.query_row(
                        "UPDATE agent_wakeups SET status = 'completed', finished_at = ?,"
                        " rerun_requested = 0, reason = ? WHERE agent = ? RETURNING *",
                        (now, reason, agent),
                    )
                )
            return
        if result.get("paused"):
            # The pause landed after the claim and before any model call, so
            # the delegation goes back and waits for the resume.
            db.execute(
                "UPDATE agent_wakeups SET status = 'pending', started_at = NULL,"
                " finished_at = NULL, rerun_requested = 0, thread_id = '', reason = ''"
                " WHERE agent = ?",
                (agent,),
            )
            return
        if result.get("completion_unknown"):
            # A queued rerun ends here too: the abandoned turn can still be
            # alive, so only a new delegation wakes the agent again.
            status_value = "completion_unknown"
            reason = "completion_unknown"
        elif row["rerun_requested"]:
            # The rerun is a separate delegation that never got its turn, so
            # the failure of this turn does not answer it.
            db.execute(
                "UPDATE agent_wakeups SET status = 'pending', requested_at = ?,"
                " started_at = NULL, finished_at = NULL, rerun_requested = 0,"
                " thread_id = '', reason = '' WHERE agent = ?",
                (now, agent),
            )
            return
        else:
            status_value = "failed" if result.get("fault") else "refused"
            reason = _reason_code(result)
        tell_sponsor(
            db.query_row(
                "UPDATE agent_wakeups SET status = ?, finished_at = ?,"
                " rerun_requested = 0, reason = ? WHERE agent = ? RETURNING *",
                (status_value, now, reason, agent),
            )
        )


def reclaim_expired() -> int:
    """A running row whose lease lapsed has no live holder.

    A row with rerun_requested carries a delegation that arrived DURING the
    lost turn - a distinct explicit human request that never got its turn.
    Re-pending it is not a retry of the uncertain turn, so it goes back to
    pending instead of dying with the lease."""
    with db.transaction():
        now = db.now()
        recovered = db.execute_rowcount(
            "UPDATE agent_wakeups SET status = 'pending', requested_at = ?,"
            " started_at = NULL, finished_at = NULL, rerun_requested = 0,"
            " thread_id = '', reason = '', lease_owner = '', lease_until = '', lease_token = ''"
            " WHERE status = 'running' AND rerun_requested = 1"
            " AND COALESCE(NULLIF(lease_until, '')::timestamptz, '-infinity') <= clock_timestamp()",
            (now,),
        )
        lost = db.query(
            "UPDATE agent_wakeups SET status = 'completion_unknown',"
            " finished_at = ?, rerun_requested = 0, reason = 'lease_expired',"
            " lease_owner = '', lease_until = '', lease_token = ''"
            " WHERE status = 'running'"
            " AND COALESCE(NULLIF(lease_until, '')::timestamptz, '-infinity') <= clock_timestamp()"
            " RETURNING *",
            (now,),
        )
        for wake in lost:
            tell_sponsor(wake)
        return recovered + len(lost)


def status(agent: str, *, task_id: int = 0) -> dict | None:
    """The safe projection of one agent's wake row.

    task_id scopes it to the delegation that wrote the row: the row is keyed
    per agent, so without the comparison a viewer of task A reads the timing
    and outcome of a wake triggered by task B they cannot read. An earlier
    coalesced task falls back to the legacy runner guidance instead.
    """
    row = db.query_one(
        "SELECT status, trigger_task_id, requested_at, started_at, finished_at, reason"
        " FROM agent_wakeups WHERE agent = ?",
        (agent,),
    )
    if not row or (task_id and int(row["trigger_task_id"]) != task_id):
        return None
    enabled = _automation_enabled()
    reason = row["reason"]
    if config.SCHEDULER_ENABLED and not enabled and row["status"] in {"pending", "running"}:
        reason = "automation_paused"
    return {
        "status": row["status"],
        "requested_at": row["requested_at"],
        "started_at": row["started_at"] or "",
        "finished_at": row["finished_at"] or "",
        "reason": reason,
        # one deployment bit on purpose: the task panel must know whether
        # anything will drain a queued wake
        "automation_enabled": enabled,
    }


def _has_pending() -> bool:
    return db.query_one("SELECT 1 FROM agent_wakeups WHERE status = 'pending' LIMIT 1") is not None


def _wake_cap_reached() -> bool:
    """Workspace-wide daily bound on delegation-triggered turns.

    Counted from usage_log wake threads: the per-agent token ceiling defaults
    to 0 and a strong caller can mint fresh agent names, so only an aggregate
    cap bounds the bill.

    shortcut: a turn that spends but fails to record its usage row slips the
    count, move to a dedicated wake counter when failed usage writes let wakes
    run past the cap.
    """
    if not config.AGENT_WAKES_PER_DAY:
        return False
    row = db.query_one(
        # ":" is outside the chat thread-id charset, so a chat that a person
        # named 'wake-...' does not spend the daily allowance
        "SELECT COUNT(*) AS n FROM usage_log WHERE thread_id LIKE 'wake:%' AND created_at >= ?",
        (db.local_midnight_utc(db.today()),),
    )
    return row is not None and int(row["n"]) >= config.AGENT_WAKES_PER_DAY


def _drain() -> None:
    global _worker_running
    try:
        from .agent_runner import run_one
        from .settings import agent_automation_enabled

        # Checked before the claim: run_one refuses while paused and finish
        # puts the row back, so this loop would claim the same row forever.
        while not _shutdown.is_set() and agent_automation_enabled() and (claim := claim_next()):
            with leases.tracked(str(claim["lease_token"]), table="agent_wakeups"):
                try:
                    # Its own guard, so a database fault here does not mark a
                    # turn that never started as completion_unknown. An error
                    # does not cap: a failing database refuses the turn itself.
                    capped = _wake_cap_reached()
                except Exception:
                    log.exception("wake cap check failed for %s", claim["agent"])
                    capped = False
                if capped:
                    finish(claim, {"ran": False, "fault": False, "reason": "wake cap"})
                    continue
                try:
                    result = run_one(
                        str(claim["agent"]),
                        actor="scheduler",
                        extensions=_extensions,
                        policy=_extensions.policy_engine if _extensions else None,
                        explicit_key=str(claim["attempts"]),
                        allowed_tools=WAKE_TOOLS,
                    )
                except Exception:
                    log.exception("agent wake worker failed for %s", claim["agent"])
                    result = {
                        "agent": claim["agent"],
                        "ran": False,
                        "fault": True,
                        "completion_unknown": True,
                        "reason": "worker failed",
                    }
                try:
                    finish(claim, result)
                except Exception:
                    # The row stays running until its lease lapses and
                    # reclaim_expired takes it. Stop here: each further claim
                    # runs a paid turn that this database cannot settle either.
                    log.exception("wake settle failed for %s", claim["agent"])
                    break
    finally:
        with _worker_lock:
            _worker_running = False
        # suppressed, so a database fault here cannot mask the loop's own
        # exception. The next lease sweep kicks again.
        with contextlib.suppress(Exception):
            if _has_pending():
                kick()


def _automation_enabled() -> bool:
    if not config.SCHEDULER_ENABLED:
        return False
    from .settings import agent_automation_enabled

    return agent_automation_enabled()


def kick() -> bool:
    """Start one process-local queue drain after a committed delegation."""
    global _worker_running, _worker_thread
    if _shutdown.is_set() or not _automation_enabled():
        return False
    with _worker_lock:
        if _worker_running:
            return False
        _worker_running = True
    try:
        _worker_thread = threading.Thread(target=_drain, daemon=True, name="agent-wake-worker")
        _worker_thread.start()
    except Exception:
        # A flag left True refuses every later kick until a restart.
        with _worker_lock:
            _worker_running = False
        raise
    return True


def recover_and_kick() -> dict:
    recovered = reclaim_expired()
    started = kick() if _has_pending() else False
    return {"recovered": recovered, "started": started}


def shutdown(timeout: float = 5.0) -> bool:
    _shutdown.set()
    if _worker_thread is not None:
        _worker_thread.join(timeout)
        return not _worker_thread.is_alive()
    return True
