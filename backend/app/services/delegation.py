"""Agents as first-class teammates: task delegation with a human sponsor,
an authority matrix per (agent, entity), a mission-control view, and trust
scores computed from the review inbox - promotion is suggested, never automatic."""

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

from .. import config, db
from ..agents.identity import refuse_when_consultative
from . import scope
from .users import (
    delegatable_content,
    ensure_agent_identity,
    fold,
    is_active,
    is_agent,
    is_delegatable_agent_identity,
    refuse_ambiguous_identity,
)

LEVELS = ("autonomous", "notify", "review", "forbidden")

# Internal flows file these and no agent tool passes them to the gate, so a
# grant would do nothing. routes/api.py::get_agent_entities serves this set to
# the picker.
NO_AUTHORITY = frozenset({"authority", "task_completion", "weekly_plan"})
TRUST_STREAK = 5  # consecutive approvals before we suggest promotion

# A settled proposal is a routine verdict when it accepts a task a routine made
# (docs/intent/routines.md D11). trust_scores and review.season_readout must
# split on this one join, or the two surfaces disagree.
ROUTINE_JOIN = "LEFT JOIN tasks rt ON p.entity = 'task_completion' AND rt.id = p.entity_id"

# A column of a query on `tasks`: the work is handed in and the next act is the
# sponsor's.
_AWAITING = (
    "EXISTS (SELECT 1 FROM pending_changes p WHERE p.entity = 'task_completion'"
    " AND p.entity_id = tasks.id AND p.status = 'pending') AS awaiting_acceptance"
)


def delegate_task(
    task_id: int,
    agent: str,
    sponsor: str,
    *,
    acceptance_criteria: str = "",
    check_in_at: str = "",
    actor: str = "system",
    origin: str = "human",
    mint_authorized: bool = False,
) -> dict:
    if not agent.strip():
        raise ValueError("agent name is required")
    acceptance_criteria = acceptance_criteria.strip()
    # Checked here because the agent tool sets no cap, and Approvals renders
    # this text.
    if len(acceptance_criteria) > 1000:
        raise ValueError(
            "acceptance_criteria is longer than 1000 characters."
            " Write a shorter definition of done."
        )
    check_in_at = check_in_at.strip()
    if check_in_at:
        # A date, not a timestamp: the sweep compares it to the team's day.
        try:
            date.fromisoformat(check_in_at)
        except ValueError:
            raise ValueError("check_in_at must be a date shaped YYYY-MM-DD") from None
    sponsor = sponsor.strip()
    sponsor_row = db.query_one("SELECT kind FROM users WHERE name = ? AND active = 1", (sponsor,))
    if not sponsor_row or sponsor_row["kind"] != "human":
        raise ValueError(
            "sponsor must be an active human teammate - the sponsor"
            " receives the acceptance proposal, so a typo here means nobody does"
        )
    # agent_verified is a person's approval of the agent's own proposal.
    if agent.strip() == actor and origin != "agent_verified":
        raise ValueError("an agent cannot delegate a task to itself - propose it instead")
    if not is_active(agent):
        raise ValueError(
            f"'{agent.strip()}' is deactivated. Reactivate the agent on the roster"
            " before you delegate to it."
        )
    with db.transaction():
        # An unknown name MINTS an agent identity, and routes/deps.py then
        # refuses that name to a person. So it takes a strong caller, checked
        # here for REST, the agent tool and the review verdict alike.
        if not mint_authorized and not is_agent(agent.strip()):
            from . import wording

            raise ValueError(
                wording.strong_identity_required("Creating an agent identity")
                + " You can also delegate to an agent that already exists."
            )
        # Identity before the task row: users.rename_user locks in that order,
        # and the reverse deadlocks with it.
        row = ensure_agent_identity(agent)
        # A person's own `<name>-mcp` door is not a delegate: the party door in
        # list_worklog would show a crew task to a person outside the crew.
        if not is_delegatable_agent_identity(str(row["name"]), str(row["identity_owner"] or "")):
            raise ValueError(
                "That agent identity cannot be delegated to. Pick an agent from the roster."
            )
        # Held before the read, so the checks below and the event's visibility
        # describe the same row.
        from . import policy_context

        policy_context.hold_resource("task", task_id)
        task = db.query_one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if not task:
            raise scope.missing("tasks", task_id)
        scope.assert_editable("tasks", task, actor, verb="delegate")
        # A closed task with a delegate stays in agent_inbox as work nobody can
        # end.
        if task["status"] in ("done", "void"):
            raise ValueError(
                f"task #{task_id} is {task['status']} - set it back to todo before you delegate it"
            )
        # The only barrier: claim_task, report_progress, submit_completion and
        # accept_completion check `delegated_agent` alone, and agent_inbox
        # shows the title.
        if task["visibility"] == scope.PRIVATE:
            raise ValueError(
                "a private task has one reader, so it cannot be delegated."
                " Pick a crew, or make this task visible to everyone on the roster."
            )
        # The notice below quotes this title to the sponsor.
        scope.assert_readable_by(
            task["visibility"],
            task["crew_id"],
            sponsor,
            label="sponsor",
            author=task["created_by"],
        )
        db.execute(
            "UPDATE tasks SET delegated_agent = ?, sponsor = ?, assignee = ?,"
            " acceptance_criteria = ?, check_in_at = ?, updated_at = ?"
            " WHERE id = ?",
            (agent, sponsor, agent, acceptance_criteria, check_in_at or None, db.now(), task_id),
        )
        # review.season_readout reads the task id this detail starts with
        # (tests/test_routine_counts.py).
        db.log_activity(actor, "delegate_task", f"#{task_id} -> {agent} (sponsor: {sponsor})")
        from .work import _emit_task_event

        _emit_task_event(
            "skein.task.updated",
            task_id,
            actor=actor,
            origin=origin,
            visibility=task["visibility"],
            changes=("delegated_agent", "sponsor", "assignee"),
            correlation_id="",
            actor_kind="",
        )
        from .notifications import notify

        notify(
            sponsor,
            lambda source: (
                f"You sponsor task #{source['id']} '{source['title']}' delegated to {agent}."
            ),
            tier="digest",
            link="/agents",
            source_entity="task",
            source_id=task_id,
        )
        # An agent-origin delegation wakes nobody, or agents could start a
        # chain that no person asked for.
        if origin in ("human", "agent_verified"):
            from . import agent_wakeups

            agent_wakeups.enqueue(agent, task_id, requested_by=sponsor)
    return {"id": task_id, "delegated_agent": agent, "sponsor": sponsor}


def _check_not_forbidden(actor: str) -> None:
    """The delegation trio uses its sponsor grant, not matrix elevation.

    An expired matrix grant cannot cancel a human's task-specific delegation.
    The forbidden kill switch still stops the complete delegated loop.
    """
    if authority_level(actor, "task") == "forbidden":
        raise ValueError(f"'{actor}' is forbidden on tasks - ask a human to lift it")


def _assert_readable_or_missing(task: dict, actor: str, task_id: int) -> None:
    """A task that exists but is not this actor's answers like one that does
    not exist, UNLESS the actor could read it anyway.

    The informative refusals below ("not delegated to you", "written by its
    delegate or sponsor only") are worth keeping - they tell a legitimate
    caller what went wrong. They are also a 400 where an absent id gives a
    404, so on a row the caller cannot read the pair reports existence, and
    ids are sequential (services/scope.py::Viewer.for_actor names the attack).
    Readable, the message discloses nothing the caller could not already
    fetch. Unreadable, it is the only thing that says the row is there.
    """
    if not scope.can_read(
        task["visibility"],
        task["crew_id"],
        scope.Viewer.for_actor(actor),
        task.get("created_by", ""),
    ):
        raise scope.missing("tasks", task_id)


def claim_task(task_id: int, *, actor: str, origin: str = "agent") -> dict:
    """The agent picks up its delegated task: todo -> in_progress. Direct
    (not review-gated) - status motion on the agent's own delegation is
    reversible and the sponsor is told."""
    refuse_when_consultative("claim delegated tasks")
    _check_not_forbidden(actor)
    with db.transaction():
        # Locked before the read: the status decides the claim, so two workers
        # cannot both claim one task.
        task = db.query_one("SELECT * FROM tasks WHERE id = ? FOR UPDATE", (task_id,))
        if not task:
            raise scope.missing("tasks", task_id)
        if task["delegated_agent"] != actor:
            _assert_readable_or_missing(task, actor, task_id)
            raise ValueError(f"task #{task_id} is not delegated to '{actor}'")
        if task["status"] not in ("todo", "blocked"):
            raise ValueError(f"task #{task_id} is {task['status']} - nothing to claim")
        db.execute(
            "UPDATE tasks SET status = 'in_progress', updated_at = ? WHERE id = ?",
            (db.now(), task_id),
        )
        db.log_activity(
            actor, "claim_task", scope.detail(task["visibility"], f"#{task_id}", task["title"])
        )
        from .work import _emit_task_event

        _emit_task_event(
            "skein.task.updated",
            task_id,
            actor=actor,
            origin=origin,
            visibility=task["visibility"],
            changes=("status",),
            correlation_id="",
            actor_kind="",
        )
        if task["sponsor"]:
            from .notifications import notify

            notify(
                task["sponsor"],
                lambda source: f"{actor} started on task #{source['id']} '{source['title']}'.",
                tier="digest",
                link="/agents",
                source_entity="task",
                source_id=task_id,
            )
    return {"id": task_id, "status": "in_progress"}


def report_progress(task_id: int, note: str, *, actor: str, origin: str = "agent") -> dict:
    """Append a worklog entry - the agent's running account, readable by the
    sponsor before the acceptance verdict. Additive, so direct (like standups)
    - but only for the parties in the loop: the worklog is evidence the
    sponsor judges on, so nobody else may write into it."""
    note = note.strip()
    if not note:
        raise ValueError("the progress note is required")
    if len(note) > 2000:
        raise ValueError("keep progress notes under 2000 characters")
    refuse_when_consultative("write to a worklog")
    _check_not_forbidden(actor)
    # The note takes the task's tier, or it publishes what the task hides.
    task = db.query_one(
        "SELECT delegated_agent, sponsor, status, title, visibility, crew_id, created_by"
        " FROM tasks WHERE id = ?",
        (task_id,),
    )
    if not task:
        raise scope.missing("tasks", task_id)
    if actor not in (task["delegated_agent"], task["sponsor"]):
        _assert_readable_or_missing(task, actor, task_id)
        raise ValueError(f"task #{task_id}'s worklog is written by its delegate or sponsor only")
    if task["status"] == "done":
        raise ValueError(f"task #{task_id} is done - its worklog is history now")
    tier, cid = scope.inherit(task)
    now = db.now()
    # A note is the task moving: the stale-work rules read updated_at as "last
    # moved".
    db.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now, task_id))
    wid = db.execute(
        "INSERT INTO task_worklog (task_id, author, note, origin, created_at,"
        " visibility, crew_id) VALUES (?, ?, ?, ?, ?, ?, ?)"
        " RETURNING id",
        (task_id, actor, note, origin, now, tier, cid),
    )
    db.log_activity(actor, "report_progress", scope.detail(tier, f"task #{task_id}", note[:80]))
    return {"id": wid, "task_id": task_id}


def list_worklog(
    task_id: int, limit: int = 50, viewer: scope.Viewer = scope.NOBODY, *, actor: str = ""
) -> list[dict]:
    """The worklog on a task, for a reader who may see it.

    `actor` is the delegation door, and it exists because READ has to match
    WRITE. report_progress lets exactly two identities write here - the task's
    delegated_agent and its sponsor - and gates on those columns alone. With
    only the tier filter, an agent delegated a CREW task could write notes it
    could not read back, and got `no task #N` for a task it was working.

    An agent holds no crew membership (crews.add_member refuses agent
    identities), so no Viewer built from its name would ever reach that row.
    Passing an unfiltered `1 = 1` instead - the shape agent_inbox uses - would
    reach EVERY private worklog by walking sequential ids, so the door is the
    delegation itself, checked per task, and nothing wider.

    A private task cannot carry a delegate at all (delegate_task refuses one),
    so this door opens onto crew and workspace rows only."""
    # Clamped here because callers forward a limit that a model chose, and
    # PostgreSQL refuses a negative LIMIT.
    limit = max(1, min(int(limit or 50), 50))
    # A party to the delegation reads the log without the tier filter on the
    # task, because report_progress lets the same two write it. Checked per
    # task, so it opens no other task.
    party = None
    if actor:
        row = db.query_one(
            "SELECT delegated_agent, sponsor, visibility, crew_id FROM tasks WHERE id = ?",
            (task_id,),
        )
        party = row if row and actor in (row["delegated_agent"], row["sponsor"]) else None
    # Filtered like the worklog below, so a hidden task answers the same as an
    # absent one. Task ids are sequential.
    tfrag, tp = scope.visible_filter(viewer, "tasks")
    if not party and not db.query_one(
        f"SELECT id FROM tasks WHERE id = ? AND {tfrag}",  # noqa: S608 - scope.visible_filter emits only bound marks
        (task_id, *tp),
    ):
        raise scope.missing("tasks", task_id)
    # Filtered on the note's own tier, which can be narrower than the task's.
    frag, vp = scope.visible_filter(viewer, "task_worklog")
    if party:
        # Bounded by the task's current tier: a note written while the task was
        # a crew's stays the crew's after a share (comments.delegate_door).
        # Added to the reader's own filter, never in its place, or a sponsor
        # reads fewer notes than the rest of the crew.
        from .comments import delegate_door

        door, door_params = delegate_door(party)
        frag, vp = f"({door} OR {frag})", [*door_params, *vp]
    return db.query(
        f"SELECT * FROM task_worklog WHERE task_id = ? AND {frag}"  # noqa: S608 - scope.visible_filter emits only bound marks
        " ORDER BY id DESC LIMIT ?",
        (task_id, *vp, limit),
    )


def clear_acceptance_ping(task_id: int, agent: str) -> None:
    """Dismiss the sponsor's "submitted for your acceptance" notification.

    `review._clear_review_ping` cannot do it: it clears the rows linked by
    pending_change_id, or for older rows the prefix "Review needed:
    #<proposal>", and `submit_completion` files with notify_team=False, so
    neither kind is ever written for a task_completion. The sponsor's ping
    links the task instead and starts with the agent's name, which is why this
    takes the agent rather than the proposal.

    Without it the ping outlives its proposal, and following it lands the
    sponsor on a queue that no longer holds the row.
    """
    from .notifications import mark_read_matching

    mark_read_matching(f"{agent} submitted task #{task_id} ")


def accept_completion(
    task_id: int, summary: str = "", *, actor: str = "", origin: str = ""
) -> dict:
    """Registry apply target for task_completion proposals: the sponsor's
    approval IS the acceptance - mark done, close the loop."""
    task = db.query_one("SELECT * FROM tasks WHERE id = ?", (task_id,))
    if not task:
        raise scope.missing("tasks", task_id)
    # TerminalReject, not ValueError: neither condition can clear, and
    # approve_change returns a ValueError to pending, so the proposal would
    # come back on every verdict.
    if task["status"] == "done":
        raise db.TerminalReject(f"task #{task_id} is already done")
    # The acceptance must be for work the proposer still holds.
    if actor and task["delegated_agent"] != actor:
        raise db.TerminalReject(f"task #{task_id} is no longer delegated to '{actor}'")
    # completed_at too: the flow metrics filter on it, so without it delegated
    # work counts as zero.
    event_actor = actor or "agent"
    event_origin = origin or "agent_verified"
    with db.transaction():
        db.execute(
            "UPDATE tasks SET status = 'done', completed_at = ?, updated_at = ? WHERE id = ?",
            (db.now(), db.now(), task_id),
        )
        if summary:
            tier, cid = scope.inherit(task)
            db.execute(
                "INSERT INTO task_worklog (task_id, author, note, origin, created_at,"
                " visibility, crew_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    event_actor,
                    f"[accepted] {summary}",
                    event_origin,
                    db.now(),
                    tier,
                    cid,
                ),
            )
        db.log_activity(
            event_actor,
            "complete_task",
            scope.detail(task["visibility"], f"#{task_id}", task["title"]),
        )
        from .work import _emit_task_event

        _emit_task_event(
            "skein.task.updated",
            task_id,
            actor=event_actor,
            origin=event_origin,
            visibility=task["visibility"],
            changes=("status", "completed_at"),
            correlation_id="",
            actor_kind="",
        )
        clear_acceptance_ping(task_id, task["delegated_agent"] or actor)
    return {"id": task_id, "status": "done"}


def submit_completion(task_id: int, summary: str, *, actor: str, requested_by: str = "") -> dict:
    """File the acceptance proposal. ALWAYS a proposal (never direct) - the
    sponsor's verdict is the whole point of the loop, and every verdict is a
    labeled trust signal for this agent."""
    if not summary.strip():
        raise ValueError("say what was done - the sponsor reads this summary")
    # An agent asked only for an opinion must not interrupt the sponsor or take
    # the one pending slot.
    refuse_when_consultative("submit work for acceptance")
    _check_not_forbidden(actor)
    from .review import propose_change

    # One transaction: a proposal stored without its sponsor notice makes the
    # agent's retry stop at the duplicate check below, waiting for a verdict
    # nobody was asked for.
    with db.transaction():
        # Held first: the duplicate check and the sponsor's notice both depend
        # on this read.
        from . import policy_context

        policy_context.hold_resource("task", task_id)
        task = db.query_one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if not task:
            raise scope.missing("tasks", task_id)
        if task["delegated_agent"] != actor:
            _assert_readable_or_missing(task, actor, task_id)
            raise ValueError(f"task #{task_id} is not delegated to '{actor}'")
        if task["status"] == "done":
            raise ValueError(f"task #{task_id} is already done")
        dup = db.query_one(
            "SELECT id FROM pending_changes WHERE entity = 'task_completion'"
            " AND entity_id = ? AND status = 'pending'",
            (task_id,),
        )
        if dup:
            raise ValueError(
                f"task #{task_id} already awaits acceptance (proposal #{dup['id']})"
                " - wait for the sponsor's verdict"
            )
        p = propose_change(
            "task_completion",
            "update",
            {"summary": summary.strip()},
            # scope.detail keeps a crew task's title out of this stored text.
            summary=scope.detail(
                task["visibility"],
                f"accept task #{task_id}",
                f"'{task['title']}': {summary.strip()[:80]}",
            ),
            entity_id=task_id,
            actor=actor,
            origin="agent",
            notify_team=False,
            requested_by=requested_by,
        )
        # Lets the review card name a handover. Its own column, never
        # `payload`: those keys are the apply's arguments.
        db.execute(
            "UPDATE pending_changes SET sponsor_at_submission = ? WHERE id = ?",
            (task["sponsor"] or "", p["id"]),
        )
        if task["sponsor"]:
            from .notifications import notify

            notify(
                task["sponsor"],
                lambda source: (
                    f"{actor} submitted task #{source['id']} '{source['title']}' for your"
                    f" acceptance (proposal #{p['id']})."
                ),
                tier="immediate",
                link=f"/review?id={p['id']}",
                source_entity="task",
                source_id=task_id,
            )
    return {"proposal_id": p["id"], "task_id": task_id, "status": "pending"}


def set_authority(
    agent: str,
    entity: str,
    level: str,
    expected_current: str = "",
    *,
    actor: str = "system",
    origin: str = "human",
) -> dict:
    agent = agent.strip()
    with db.transaction():
        # Identity first: users.rename_user takes this lock and then moves
        # these rows.
        db.name_lock(db.LOCK_IDENTITY, fold(agent))
        # Then the pair, which can have no row to lock. Without it an approval
        # can overwrite a `forbidden` set after its stale check.
        db.name_lock(db.LOCK_AUTHORITY, f"{len(agent)}:{agent}{entity}")
        return _set_authority_locked(agent, entity, level, expected_current, actor, origin)


def _set_authority_locked(
    agent: str,
    entity: str,
    level: str,
    expected_current: str,
    actor: str,
    origin: str,
) -> dict:
    if not agent or agent == "anonymous":
        raise ValueError("agent name is required")
    if level not in LEVELS:
        raise ValueError(f"level must be one of {LEVELS}")
    # A filed proposal names the level it changes from, so it cannot undo what
    # a human set since.
    current = authority_level(agent, entity)
    if expected_current and current != expected_current:
        raise ValueError(
            f"{agent}/{entity} is now '{current}',"
            f" not '{expected_current}' - this proposal is stale. Re-run the review"
        )
    # An agent identity can hold an API key, so the actor's kind is checked.
    actor_row = db.query_one("SELECT kind FROM users WHERE name = ?", (actor,))
    if (actor_row and actor_row["kind"] == "agent") or actor == agent:
        raise ValueError("authority levels are set by humans, not by the agent itself")
    from ..tools._gate import ALWAYS_REVIEW
    from .lexicon import AUTHORITY_ONLY
    from .review import _registry

    known = set(_registry()) | {e for e, _action in AUTHORITY_ONLY}
    if entity not in known:
        raise ValueError(f"unknown entity - one of {sorted(known)}")
    # The picker hides these, but a direct POST reaches here.
    if entity in NO_AUTHORITY:
        raise ValueError(f"'{entity}' carries no authority level - no agent tool writes it")
    # extensions/policy.py::CorePolicy reviews these at every level short of
    # forbidden, so a stored `autonomous` would show a power the agent does not
    # have.
    if entity in ALWAYS_REVIEW and level in ("autonomous", "notify"):
        raise ValueError(f"'{entity}' always waits for a human - set it to 'review' or 'forbidden'")
    # An existing specialist, service or MCP agent keeps its identity owner.
    # Only a new name is reserved here.
    refuse_ambiguous_identity(agent)
    existing_agent = db.query_one("SELECT kind FROM users WHERE name = ?", (agent,))
    if existing_agent is None:
        ensure_agent_identity(agent)
    elif existing_agent["kind"] != "agent":
        raise ValueError(f"'{agent}' is already owned by a human identity")
    # After this date tools/_gate.py sends the grant's writes to review until a
    # human grants it again.
    review_by = None
    if level in ("autonomous", "notify"):
        from datetime import timedelta

        review_by = (db.today() + timedelta(days=90)).isoformat()
    db.execute(
        "INSERT INTO agent_authority (agent, entity, level, updated_by, updated_at, review_by)"
        " VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (agent, entity) DO UPDATE SET level = excluded.level,"
        " updated_by = excluded.updated_by, updated_at = excluded.updated_at,"
        " review_by = excluded.review_by",
        (agent, entity, level, actor, db.now(), review_by),
    )
    db.log_activity(actor, "set_authority", f"{agent}/{entity} -> {level}")
    return {"agent": agent, "entity": entity, "level": level, "review_by": review_by}


def _authority_status(row: dict | None) -> dict:
    if row is None:
        return {
            "level": "review",
            "effective_level": "review",
            "review_by": None,
            "review_expired": False,
        }
    level = row["level"]
    review_by = row["review_by"]
    if level in ("autonomous", "notify") and not review_by:
        review_by = (
            date.fromisoformat(db.local_day(row["updated_at"])) + timedelta(days=90)
        ).isoformat()
    expired = bool(
        review_by and level in ("autonomous", "notify") and review_by < db.today().isoformat()
    )
    return {
        **row,
        "review_by": review_by,
        "effective_level": "review" if expired else level,
        "review_expired": expired,
    }


def authority_status(agent: str, entity: str) -> dict:
    """Configured and effective authority from one date-aware resolver."""
    row = db.query_one(
        "SELECT * FROM agent_authority WHERE agent = ? AND entity = ?",
        (agent, entity),
    )
    return _authority_status(row)


def authority_level(agent: str, entity: str) -> str:
    """The configured level. Stale proposals compare against the stored grant."""
    return authority_status(agent, entity)["level"]


def authority_matrix(agent: str = "") -> list[dict]:
    sql = "SELECT * FROM agent_authority"
    if agent:
        rows = db.query(sql + " WHERE agent = ? ORDER BY entity", (agent,))
    else:
        rows = db.query(sql + " ORDER BY agent, entity")
    return [_authority_status(row) for row in rows]


def trust_blocked(remedy: bool = True) -> str:
    """Why no trust CAN accrue, or "" when it can. An empty trust card reads
    as "nobody has proposed anything yet" - but two deployment settings make
    the streak structurally unreachable, and under those the card is telling
    an operator to wait for something that will never arrive.

    Deterministic and observed, never predicted: the second case counts real
    verdicts rather than guessing what the auth mode will produce.

    `remedy=False` drops the SKEIN_AGENT_REVIEW instruction and keeps the
    fact. The instruction is an operator's, and Approvals repeats this
    sentence on EVERY proposal card to an audience that cannot act on an env
    var - the second case's remedy stays, because "sign in before you
    approve" is the reviewer's own move."""
    if not config.AGENT_REVIEW:
        # With the gate off, only expired elevated grants still wait for a
        # verdict.
        fix = " To collect verdicts, set SKEIN_AGENT_REVIEW=1." if remedy else ""
        if any(row["review_expired"] for row in authority_matrix()):
            return (
                "The review gate is off, so current grants apply directly and record no verdict."
                " Expired elevated grants still wait for review." + fix
            )
        return (
            "The review gate is off, so agent writes apply directly and record no verdict."
            " Trust cannot increase." + fix
        )
    settled = (
        db.query_one(
            "SELECT COUNT(*) AS n, COUNT(*) FILTER (WHERE reviewed_strong = 1 AND reviewed_override = 0) AS strong"
            " FROM pending_changes WHERE status != 'pending'"
        )
        # query_one is Optional to mypy. An aggregate always returns a row.
        or {}
    )
    total, strong = int(settled.get("n") or 0), int(settled.get("strong") or 0)
    if total and not strong:
        return (
            f"Skein recorded {total} verdict{'' if total == 1 else 's'}."
            " None used strong identity. Only strong-identity verdicts count toward"
            " a promotion streak. If deployment sign-in is available, use it before"
            " you approve or reject. Otherwise, use a personal API key."
        )
    return ""


def trust_scores(pairs: set[tuple[str, str]] | None = None) -> list[dict]:
    """Approval stats per (proposer, entity) from pending_changes - every
    review verdict is already a labeled trust signal.

    `pairs` narrows the work to the (proposer, entity) rows a caller will
    actually read. The per-pair loop below runs TWO queries each - the recent
    verdicts and the authority level - so an unfiltered call costs twice every
    pair the deployment has ever settled, a cost that grows with its age. The
    authority scan the suggestion needs is hoisted out of the loop below;
    inside it, that would be a third. The Approvals queue asks about
    the handful on one page (services/review.py::_trust_by_pair).

    AGENTS ONLY, and the filter lives HERE rather than in a caller. Humans
    are in `pending_changes` too - services/ingest.py files every pasted line
    under the person who pasted it - so an unfiltered read is one teammate's
    approval rate, rejection streak and settled count in front of the whole
    roster. That is person-level data judging the PAST, which is the one
    thing the anti-surveillance rule forbids (docs/INSIGHTS.md: no
    leaderboards, ever). `GET /api/agents/trust` served exactly that while a
    caller-side filter made the surface look covered.
    """
    # proposed, approved, rejected and approval_rate count hand verdicts only.
    rows = db.query(
        "SELECT p.proposed_by AS agent, p.entity,"  # noqa: S608 - ROUTINE_JOIN is a module constant
        " COUNT(*) FILTER (WHERE rt.routine_id IS NULL) AS proposed,"
        " COUNT(*) FILTER (WHERE p.status = 'approved' AND rt.routine_id IS NULL) AS approved,"
        " COUNT(*) FILTER (WHERE p.status = 'rejected' AND rt.routine_id IS NULL) AS rejected,"
        " COUNT(*) FILTER (WHERE p.status = 'approved' AND rt.routine_id IS NOT NULL)"
        " AS routine_approved,"
        " COUNT(*) FILTER (WHERE p.status = 'rejected' AND rt.routine_id IS NOT NULL)"
        " AS routine_rejected"
        " FROM pending_changes p JOIN users u ON u.name = p.proposed_by AND u.kind = 'agent'"
        f" {ROUTINE_JOIN}"
        " WHERE p.status != 'pending'"
        " GROUP BY p.proposed_by, p.entity ORDER BY proposed DESC"
    )
    if pairs is not None:
        rows = [r for r in rows if (r["agent"], r["entity"]) in pairs]
    # One scan for the whole loop, not one per row.
    judged = _judged_pairs(_authority_cutoff())
    from .lexicon import REVIEW_ONLY

    review_only = {entity for entity, _action in REVIEW_ONLY}
    for r in rows:
        # Strong verdicts only, or a spoofed X-User could walk an agent to
        # autonomous. A review-only extension entity has no streak:
        # set_authority refuses it, so its promotion could never apply.
        recent = (
            []
            if r["entity"] in review_only
            # Five acceptances of one weekly routine are not five judgments.
            else db.query(
                f"SELECT p.status FROM pending_changes p {ROUTINE_JOIN}"  # noqa: S608 - ROUTINE_JOIN is a module constant
                " WHERE p.proposed_by = ? AND p.entity = ?"
                " AND p.status != 'pending' AND p.reviewed_strong = 1"
                " AND p.reviewed_override = 0 AND rt.routine_id IS NULL"
                " ORDER BY p.reviewed_at DESC NULLS LAST, p.id DESC LIMIT ?",
                (r["agent"], r["entity"], TRUST_STREAK),
            )
        )
        r["last_verified_verdict"] = recent[0]["status"] if recent else ""
        streak = 0
        for row in recent:
            if row["status"] != "approved":
                break
            streak += 1
        rejection_streak = 0
        for row in recent:
            if row["status"] != "rejected":
                break
            rejection_streak += 1
        r["approval_rate"] = round(r["approved"] / r["proposed"], 2) if r["proposed"] else 0
        r["recent_streak"] = streak
        r["rejection_streak"] = rejection_streak
        authority = authority_status(r["agent"], r["entity"])
        r["configured_level"] = authority["level"]
        # API clients read this as the configured level. The expiry shows in
        # effective_level.
        r["current_level"] = authority["level"]
        r["effective_level"] = authority["effective_level"]
        r["review_by"] = authority["review_by"]
        r["review_expired"] = authority["review_expired"]
        # Offers only the rung review_authority files, and only where it can
        # file one.
        r["suggestion"] = (
            f"{streak} straight approvals - consider promoting to notify"
            if streak >= TRUST_STREAK
            and r["configured_level"] == "review"
            and not promotion_blocked(r["agent"], r["entity"], r["configured_level"], judged)
            else ""
        )
    return rows


DEMOTION_STREAK = 3


def _authority_cutoff() -> str:
    """How far back a human verdict still buys silence. One definition."""
    return (datetime.now(UTC) - timedelta(days=28)).isoformat(timespec="seconds")


def _judged_pairs(cutoff: str) -> set[tuple[str, str]]:
    """(agent, entity) with an authority proposal pending or freshly rejected.

    ONE scan. `pending_changes WHERE entity='authority'` is unindexed -
    idx_pending_changes_proposer_entity is on (proposed_by, entity) and cannot
    serve it - and it carries a json.loads per row, so running it per pair
    inside a loop costs the whole table times the roster.
    """
    return {
        (json.loads(p["payload"]).get("agent"), json.loads(p["payload"]).get("entity"))
        for p in db.query(
            "SELECT payload FROM pending_changes WHERE entity = 'authority'"
            " AND (status = 'pending' OR (status = 'rejected' AND reviewed_at > ?))",
            (cutoff,),
        )
    }


def promotion_blocked(
    agent: str, entity: str, level: str, judged: set[tuple[str, str]] | None = None
) -> str:
    """Why a promotion cannot be proposed for this pair, or "".

    ONE definition, because two surfaces act on it: `review_authority` files
    the proposal, and the Approvals queue tells a reviewer that the next
    approval will file one. A restatement in either place is a promise the
    other does not keep - `task_completion` is the highest-volume entity a
    delegated agent proposes on, and it can never be promoted at all.

    `judged` is the pre-scanned set from _judged_pairs, for a caller in a
    loop. Without it every call re-scans the authority proposals, so a page
    showing N pairs pays N table scans - the N+1 this module removed from
    trust_scores, reintroduced one function over.
    """
    from ..tools._gate import ALWAYS_REVIEW
    from .users import is_agent

    # A caller that passes `judged` comes from trust_scores, whose query
    # returns agents only.
    if judged is None and not is_agent(agent):
        return "authority levels apply to agent identities only"
    if entity in NO_AUTHORITY:
        # set_authority refuses these, so a filed proposal could never apply.
        return f"'{entity}' never carries an authority level"
    if entity in ALWAYS_REVIEW:
        return f"'{entity}' always waits for a human"
    if level != "review":
        return "a promotion climbs one rung, from 'needs approval'"
    recent = (
        (agent, entity) in judged
        if judged is not None
        else _authority_recently_judged(agent, entity)
    )
    if recent:
        return "a human judged this pair's authority in the last 28 days"
    return ""


def _authority_recently_judged(agent: str, entity: str) -> bool:
    """A pending authority proposal, or one a human declined inside 28 days.
    Refiling either is nagging, so `review_authority` stays silent - and the
    queue must not advertise what the job will decline to file."""
    return (agent, entity) in _judged_pairs(_authority_cutoff())


def review_authority(*, actor: str = "scheduler", auth_mode: str = "") -> dict:
    """Turn earned trust into FILED PROPOSALS instead of a buried hint.
    Promotions climb one rung (review -> notify) on a strong-verdict approval
    streak; demotions to review fire on a strong-verdict rejection streak.
    The system only proposes - a human approves, and agents can never
    approve anything, so there is no self-promotion path."""
    # Only an administrator can approve one, so file nothing when none can
    # exist. The scheduled job passes the composed auth mode
    # (main.py::_job_specs).
    from ..routes.deps import administrator_possible

    if not administrator_possible(auth_mode or config.AUTH_MODE):
        return {"filed": 0, "proposals": []}
    filed = []
    # Pairs with a pending proposal, or one that a human declined in the last
    # 28 days.
    seen = _judged_pairs(_authority_cutoff())
    from .users import is_person_agent

    for r in trust_scores():
        # A person agent's streak is that person's judgment, and an authority
        # proposal is visible to the team. An administrator sets its level by
        # hand.
        if is_person_agent(r["agent"]):
            continue
        target = None
        why = ""
        if r["recent_streak"] >= TRUST_STREAK and not promotion_blocked(
            r["agent"], r["entity"], r["configured_level"], seen
        ):
            target = "notify"
            why = f"{r['recent_streak']} straight strong-verdict approvals"
        elif r["rejection_streak"] >= DEMOTION_STREAK and r["configured_level"] in (
            "autonomous",
            "notify",
        ):
            target = "review"
            why = f"{r['rejection_streak']} straight strong-verdict rejections"
        if not target or (r["agent"], r["entity"]) in seen:
            continue
        from .review import propose_change

        p = propose_change(
            "authority",
            "create",
            {
                "agent": r["agent"],
                "entity": r["entity"],
                "level": target,
                "expected_current": r["configured_level"],
            },
            summary=f"authority: {r['agent']}/{r['entity']}"
            f" {r['configured_level']} -> {target} ({why})"
            + (
                " - notify means direct writes with an FYI, no pre-review"
                if target == "notify"
                else ""
            ),
            actor=actor,
            origin="agent",
            notify_team=False,
        )
        filed.append({"proposal_id": p["id"], "agent": r["agent"], "entity": r["entity"]})
    if filed:
        from .notifications import notify

        notify(
            "team",
            f"{len(filed)} authority change{'' if len(filed) == 1 else 's'}"
            " proposed from review history -"
            " promote or demote in Inbox → Approvals.",
            tier="digest",
            link="/review",
        )
    return {"filed": len(filed), "proposals": filed}


def sponsor_to_tell(task_id: int, agent: str) -> dict | None:
    """`sponsor`, `check_in_at` and `awaiting_acceptance` of the open task
    `agent` holds, or None when there is nobody to tell. A notice quotes the title, so a sponsor
    who left the task's crew gets none."""
    task = db.query_one(
        f"SELECT sponsor, check_in_at, visibility, crew_id, created_by, {_AWAITING} FROM tasks"  # noqa: S608 - _AWAITING is a module constant
        " WHERE id = ? AND delegated_agent = ? AND status NOT IN ('done', 'void')",
        (task_id, agent),
    )
    if not task or not task["sponsor"]:
        return None
    reader = scope.Viewer.for_actor(task["sponsor"])
    if not scope.can_read(task["visibility"], task["crew_id"], reader, task["created_by"]):
        return None
    return task


def mission_control() -> list[dict]:
    """One row per agent identity: what it holds, what it's waiting on."""
    agents = db.query(
        "SELECT name, identity_owner FROM users WHERE kind = 'agent' AND active = 1 ORDER BY name"
    )
    # Once per request and never kept: persona files are read live.
    content = delegatable_content()
    out = []
    for a in agents:
        name = a["name"]
        open_tasks = db.query_one(
            "SELECT COUNT(*) AS n FROM tasks WHERE delegated_agent = ? AND status NOT IN ('done', 'void')",
            (name,),
        )
        pending = db.query_one(
            "SELECT COUNT(*) AS n FROM pending_changes WHERE proposed_by = ?"
            " AND status = 'pending'",
            (name,),
        )
        last = db.query_one("SELECT MAX(created_at) AS ts FROM activity WHERE actor = ?", (name,))
        out.append(
            {
                "agent": name,
                "identity_owner": a["identity_owner"],
                "delegatable": is_delegatable_agent_identity(name, a["identity_owner"], content),
                "open_tasks": open_tasks["n"] if open_tasks else 0,
                "pending_proposals": pending["n"] if pending else 0,
                "last_seen": last["ts"] if last else None,
                "authority": authority_matrix(name),
            }
        )
    return out


def agent_inbox(
    agent: str,
    viewer: "scope.Viewer | None" = None,
    task_filter: Callable[[int, dict[str, str]], bool] | None = None,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
    *,
    allow_unclassified: bool = True,
) -> dict:
    """Ambient inbox: everything an agent should look at when it wakes up.
    Deterministic - the same view a human gets from my_day, agent-shaped.

    `viewer=None` means the agent is reading its OWN inbox - the tool door
    passes agent_identity(), the MCP door passes its ACTOR - and the rows stay
    unfiltered: a crew task delegated to an agent is work that agent has to
    see, and crews.add_member refuses an agent identity - so a Viewer built
    from an agent's own name carries no crews and would strip exactly those
    rows (the workspace ones would still come back, which is what makes the
    loss easy to miss).

    GET /api/agents/{agent}/inbox is the other door. It takes the agent name
    off the URL and answers any CurrentUser (another person's `<name>-mcp`
    inbox only its owner and administrators), so it passes the CALLER's viewer
    - without one, a human read every crew task title delegated to any agent
    by walking the roster of agent names.
    """
    if not db.query_one("SELECT id FROM users WHERE name = ?", (agent,)):
        raise db.NotFound(
            f"no such agent '{agent}'. Check the name: a typo reads as an empty inbox."
        )
    tfrag, tp = ("1 = 1", []) if viewer is None else scope.visible_filter(viewer, "tasks")
    qfrag, qp = ("1 = 1", []) if viewer is None else scope.visible_filter(viewer, "questions")
    tasks = db.query(
        "SELECT id, title, description, status, priority, sponsor, due_date,"  # noqa: S608 - scope.visible_filter emits only bound marks
        " acceptance_criteria, check_in_at,"
        f" milestone_id, engagement_id, {_AWAITING} FROM tasks"
        f" WHERE delegated_agent = ? AND status NOT IN ('done', 'void') AND {tfrag}"
        " ORDER BY CASE priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1"
        " WHEN 'medium' THEN 2 ELSE 3 END, id",
        (agent, *tp),
    )
    if task_filter is not None:
        from . import policy_context

        tasks = [
            task
            for task in tasks
            if task_filter(
                int(task["id"]),
                policy_context.existing("task", int(task["id"]))
                if viewer is None
                else policy_context.existing_scoped("task", int(task["id"]), viewer),
            )
        ]
    elif resource_filter is not None:
        from . import policy_context

        tasks = [
            task
            for task in tasks
            if resource_filter(
                "task",
                int(task["id"]),
                policy_context.existing("task", int(task["id"]))
                if viewer is None
                else policy_context.existing_scoped("task", int(task["id"]), viewer),
            )
        ]
    questions = db.query(
        "SELECT id, question, asked_by FROM questions WHERE assigned_to = ?"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" AND status = 'open' AND {qfrag} ORDER BY id",
        (agent, *qp),
    )
    if resource_filter is not None:
        from . import policy_context

        questions = [
            question
            for question in questions
            if resource_filter(
                "question",
                int(question["id"]),
                policy_context.existing("question", int(question["id"]))
                if viewer is None
                else policy_context.existing_scoped("question", int(question["id"]), viewer),
            )
        ]
    # Filtered like the queries above: `summary` and `review_note` quote the
    # target row.
    from .review import _readable

    # A later approval resolves a rejected completion. A generic task update
    # does not.
    rejected = db.query(
        "SELECT p.id, p.entity, p.entity_id, p.summary, p.review_note, p.reviewed_by,"
        " p.payload, p.result_id,"
        " p.review_visibility, p.review_crew_id, p.review_owner, p.policy_context"
        " FROM pending_changes p"
        " WHERE p.proposed_by = ? AND p.status = 'rejected'"
        " AND NOT (p.entity = 'task_completion' AND EXISTS ("
        " SELECT 1 FROM pending_changes later"
        " WHERE later.id > p.id"
        " AND later.entity = 'task_completion' AND later.entity_id = p.entity_id"
        " AND later.status = 'approved'))"
        " ORDER BY p.id DESC LIMIT 10",
        (agent,),
    )
    # An unattended turn reads the workspace tier, because its writes are
    # visible to the team. One exception: a rejected completion of a task
    # listed above, or review.reject_change wakes an agent that cannot read the
    # note it woke for.
    if viewer is None:
        held = {int(task["id"]) for task in tasks}
        workspace = {int(r["id"]) for r in _readable(rejected, scope.NOBODY)}
        rejected = [
            r
            for r in rejected
            if int(r["id"]) in workspace
            or (
                r["entity"] == "task_completion"
                and int(r["entity_id"] or 0) in held
                and r["review_visibility"] != scope.PRIVATE
            )
        ]
    else:
        rejected = _readable(rejected, viewer)
    if resource_filter is not None:
        from .review import filter_policy_resources

        rejected = filter_policy_resources(
            rejected,
            resource_filter,
            allow_unclassified=allow_unclassified,
            viewer=viewer,
        )
    # Notifications carry no tier and quote scoped rows, so the REST door gets
    # no text.
    notifications = db.query(
        "SELECT id, message, link, created_at, source_entity, source_id,"
        " source_policy_context FROM notifications"
        ' WHERE "user" = ? AND read_at IS NULL ORDER BY id DESC LIMIT 20',
        (agent,),
    )
    from .notifications import policy_filter as filter_notifications

    notifications = filter_notifications(
        notifications,
        resource_filter,
        allow_unclassified=allow_unclassified,
        viewer=viewer,
    )
    if viewer is not None:
        notifications = [{k: v for k, v in n.items() if k != "message"} for n in notifications]
    # The agent's last note per open task: its chat session drops the oldest
    # messages (agents/team_agent.py), so a later turn can start with no record
    # of the work. The agent's own door only, because the REST door answers any
    # user for any agent name.
    last_notes: list[dict] = []
    if viewer is None and tasks:
        last_notes = db.query(
            "SELECT DISTINCT ON (task_id) task_id, id, note, created_at"  # noqa: S608 - the interpolation below emits bound marks only
            " FROM task_worklog"
            f" WHERE author = ? AND task_id IN ({','.join('?' * len(tasks))})"
            " ORDER BY task_id, id DESC",
            (agent, *[t["id"] for t in tasks]),
        )
    # The agent's own door only, like last_notes above.
    new_comments: list[dict] = []
    if viewer is None and tasks:
        from .comments import unanswered_for

        new_comments = unanswered_for(agent, [int(t["id"]) for t in tasks])
    return {
        "agent": agent,
        "delegated_tasks": tasks,
        "open_questions": questions,
        "rejected_proposals": rejected,
        "notifications": notifications,
        "last_progress": last_notes,
        "new_comments": new_comments,
    }
