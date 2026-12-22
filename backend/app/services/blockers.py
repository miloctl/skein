"""Blocker & escalation register. Escalation is programmatic: a scheduled
sweep flips open blockers past their escalate_after_hours to 'escalated'."""

from datetime import UTC, datetime, timedelta

from .. import db
from . import scope, work
from .search import index_record

IMPACTS = ("low", "medium", "high", "critical")


def _emit_blocker_event(
    event_type: str,
    blocker_id: int,
    *,
    actor: str,
    origin: str,
    visibility: str,
    changes: tuple[str, ...],
) -> None:
    """Emit from the shared write path so every caller gets one event."""
    from ..public.events import EventActor, ResourceReference, _emit_event
    from .work import _event_actor_kind

    _emit_event(
        event_type,
        actor=EventActor(name=actor, kind=_event_actor_kind(origin)),
        origin=origin,
        resource=ResourceReference(type="blocker", id=str(blocker_id)),
        changes=changes,
        visibility=visibility,
    )


DEFAULT_ESCALATION_HOURS = {"low": 72, "medium": 24, "high": 8, "critical": 2}


def create_policy_context(
    task_id: int,
    visibility: str,
    crew_id: int,
    *,
    actor: str,
) -> dict[str, str]:
    """Resolve one proposed blocker and its task in the writer's scope."""
    tier, cid = scope.resolve_write(visibility, crew_id, actor=actor)
    result = {"classification": tier, "crew_id": str(cid or ""), "project_type": ""}
    if not task_id:
        return result
    viewer = scope.Viewer.for_actor(actor)
    task = work.get_task(task_id, viewer)
    scope.assert_relationship_contains(
        str(task["visibility"]),
        task["crew_id"],
        tier,
        cid,
        child_label="blocker",
    )
    result.update(work.task_read_policy_context(task, viewer))
    result["classification"] = tier
    result["crew_id"] = str(cid or "")
    return result


def existing_policy_context(blocker_id: int, *, actor: str) -> dict[str, str]:
    """Resolve one editable blocker and its authoritative linked project."""
    row = db.query_one("SELECT * FROM blockers WHERE id = ?", (blocker_id,))
    if row is None:
        raise scope.missing("blockers", blocker_id)
    scope.assert_editable("blockers", row, actor, verb="update")
    result = {
        "classification": str(row["visibility"]),
        "crew_id": str(row["crew_id"] or ""),
        "project_type": "",
    }
    task_id = int(row["task_id"] or 0)
    if task_id:
        viewer = scope.Viewer.for_actor(actor)
        try:
            task = work.get_task(task_id, viewer)
            result.update(work.task_read_policy_context(task, viewer))
        except (db.NotFound, ValueError) as exc:
            raise scope.missing("blockers", blocker_id) from exc
        result["classification"] = str(row["visibility"])
        result["crew_id"] = str(row["crew_id"] or "")
    return result


def raise_blocker(
    title: str,
    detail: str = "",
    owner: str = "",
    impact: str = "medium",
    task_id: int = 0,
    source: str = "",
    escalate_after_hours: int = 0,
    *,
    actor: str = "system",
    origin: str = "human",
    visibility: str = scope.WORKSPACE,
    crew_id: int = 0,
    event_id: int = 0,
) -> dict:
    from .users import resolve_teammate

    owner = resolve_teammate(owner, actor, "owner")
    if not title.strip():
        raise ValueError("blocker title is required")
    if impact not in IMPACTS:
        raise ValueError(f"impact must be one of {IMPACTS}")
    hours = escalate_after_hours or DEFAULT_ESCALATION_HOURS[impact]
    ts = db.now()
    with db.transaction():
        tier, cid = scope.resolve_write(visibility, crew_id, actor=actor)
        # the meeting before the task: schedule.link_item holds the event and
        # then the item row, and the reverse order deadlocks against it
        if event_id:
            from .schedule import check_event_link

            check_event_link(event_id, actor=actor, tier=tier, crew_id=cid, label="blocker")
        if task_id:
            tfrag, tp = scope.visible_filter(scope.Viewer.for_actor(actor), "tasks", "task")
            # FOR UPDATE: the status read here decides the flip to blocked
            # below. Unlocked, a task finished between the two goes back to
            # Blocked and loses its completed_at.
            task = db.query_one(
                f"SELECT task.* FROM tasks task WHERE task.id = ? AND {tfrag} FOR UPDATE",  # noqa: S608 -- scope emits bound marks
                (task_id, *tp),
            )
            if task is None:
                raise ValueError(scope.missing_text("tasks", task_id))
            scope.assert_relationship_contains(
                task["visibility"],
                task["crew_id"],
                tier,
                cid,
                child_label="blocker",
            )
        # author=actor: capture.py hardcodes owner=actor and post_standup
        # passes owner=author, so without the self-exemption every private
        # capture and standup that named a blocker was refused
        scope.assert_readable_by(tier, cid, owner, label="owner", author=actor)
        bid = db.execute(
            "INSERT INTO blockers (title, detail, owner, impact, task_id, source,"
            " escalate_after_hours, origin, created_by, created_at, updated_at,"
            " visibility, crew_id, event_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " RETURNING id",
            (
                title,
                detail,
                owner,
                impact,
                task_id or None,
                source,
                hours,
                origin,
                actor,
                ts,
                ts,
                tier,
                cid,
                event_id or None,
            ),
        )
        # a finished task stays finished: flipping it clears completed_at (flow
        # metrics lose the completion) and brings a void task back into search
        if task_id and task is not None and task["status"] not in ("done", "void"):
            from .work import update_task

            update_task(task_id, status="blocked", actor=actor, origin=origin)
        db.log_activity(actor, "raise_blocker", scope.detail(tier, f"#{bid}", title))
        index_record("blocker", bid, title, f"{detail} {owner}")
        _emit_blocker_event(
            "skein.blocker.created",
            bid,
            actor=actor,
            origin=origin,
            visibility=tier,
            changes=("title", "detail", "owner", "impact", "task_id", "status"),
        )
    return {"id": bid, "title": title, "status": "open", "escalate_after_hours": hours}


def edit_blocker(
    blocker_id: int,
    title: str = "",
    detail: str = "",
    owner: str = "",
    impact: str = "",
    *,
    actor: str = "system",
    origin: str = "human",
) -> dict:
    """Correct an open blocker's wording/owner/impact - resolution stays its
    own verb."""
    with db.transaction():
        return _edit_blocker_locked(
            blocker_id, title, detail, owner, impact, actor=actor, origin=origin
        )


def _edit_blocker_locked(
    blocker_id: int,
    title: str = "",
    detail: str = "",
    owner: str = "",
    impact: str = "",
    *,
    actor: str = "system",
    origin: str = "human",
) -> dict:
    """The row change, its receipt, its index, and its event are one unit.

    Split, a failure between them leaves a written row that no subscriber
    hears about.
    """
    row = db.query_one("SELECT * FROM blockers WHERE id = ?", (blocker_id,))
    if not row:
        raise scope.missing("blockers", blocker_id)
    scope.assert_editable("blockers", row, actor, verb="edit")
    if row["status"] == "resolved":
        raise ValueError(f"blocker #{blocker_id} is resolved - history stays put")
    if impact and impact not in IMPACTS:
        raise ValueError(f"impact must be one of {IMPACTS}")
    fields: dict[str, str | int] = {
        k: v
        for k, v in [("title", title), ("detail", detail), ("owner", owner), ("impact", impact)]
        if v
    }
    if not fields:
        raise ValueError("nothing to update")
    # the escalation clock follows the impact UNLESS the creator set a custom
    # deadline. Without this, a blocker keeps the clock of the impact it was
    # filed with, whatever impact it is edited to
    if (
        impact
        and impact != row["impact"]
        and row["escalate_after_hours"] == DEFAULT_ESCALATION_HOURS.get(row["impact"])
    ):
        fields["escalate_after_hours"] = DEFAULT_ESCALATION_HOURS[impact]
    for clearable in ("detail", "owner"):
        if fields.get(clearable) == "-":
            fields[clearable] = ""
    # the NEW owner is checked as a reader, not just the one raise_blocker
    # checked: sweep_escalations quotes this blocker's title to whoever `owner`
    # names at sweep time, and its comment claims the owner was already
    # verified. Without this, an edit hands a crew blocker to a non-member and
    # the sweep tells them its title.
    if fields.get("owner"):
        scope.assert_readable_by(
            row["visibility"], row["crew_id"], str(fields["owner"]), label="owner", author=actor
        )
    sets = ", ".join(f"{k} = ?" for k in fields)
    db.execute(
        f"UPDATE blockers SET {sets} WHERE id = ?",  # noqa: S608 - keys hardcoded
        (*fields.values(), blocker_id),
    )
    # the id and the field names, never the text (collab.update_note)
    db.log_activity(actor, "edit_blocker", f"#{blocker_id} {' '.join(fields)}")
    new = db.query_one("SELECT title, detail, owner FROM blockers WHERE id = ?", (blocker_id,))
    if new:
        index_record("blocker", blocker_id, new["title"], f"{new['detail']} {new['owner']}")
    _emit_blocker_event(
        "skein.blocker.updated",
        blocker_id,
        actor=actor,
        origin=origin,
        visibility=str(row["visibility"] or scope.WORKSPACE),
        changes=tuple(fields),
    )
    return {"id": blocker_id, "updated": list(fields)}


def resolve_blocker(
    blocker_id: int, resolution: str = "", *, actor: str = "system", origin: str = "human"
) -> dict:
    with db.transaction():
        row = db.query_one("SELECT * FROM blockers WHERE id = ?", (blocker_id,))
        if not row:
            raise scope.missing("blockers", blocker_id)
        scope.assert_editable("blockers", row, actor, verb="resolve")
        if row["task_id"]:
            # The task is held before the blocker write, the order every task
            # write takes (sweep_escalations says where it differs). Without it, two
            # resolves of a task's last two blockers each see the other
            # blocker still open, neither releases the task, and it stays
            # Blocked with no open blocker (task_unblocked false for both).
            from . import policy_context

            policy_context.hold_resource("task", int(row["task_id"]))
        if row["status"] == "resolved":
            raise ValueError(f"blocker #{blocker_id} is already resolved")
        # The status check above decides this write, and the read took no
        # lock - so the WHERE carries it too. Without the CAS both resolvers
        # pass the check and both append: the detail ends up with two
        # "Resolved:" lines, and the second caller must get the refusal above
        # instead.
        settled = db.execute_rowcount(
            "UPDATE blockers SET status = 'resolved', resolved_at = ?, updated_at = ?,"
            " detail = detail || CASE WHEN ? != '' THEN chr(10) || 'Resolved: ' || ? ELSE '' END"
            " WHERE id = ? AND status != 'resolved'",
            (db.now(), db.now(), resolution, resolution, blocker_id),
        )
        if not settled:
            raise ValueError(f"blocker #{blocker_id} is already resolved")
        task_unblocked = 0
        if row["task_id"]:
            # un-block the linked task, unless another blocker still holds it.
            # Nothing records who set `blocked`, so a task a person set by
            # hand is released too.
            task_unblocked = db.execute_rowcount(
                "UPDATE tasks SET status = 'in_progress', updated_at = ?"
                " WHERE id = ? AND status = 'blocked' AND NOT EXISTS ("
                "  SELECT 1 FROM blockers WHERE task_id = ? AND status != 'resolved')",
                (db.now(), row["task_id"], row["task_id"]),
            )
            if task_unblocked:
                from .work import _emit_task_event

                task = db.query_one("SELECT visibility FROM tasks WHERE id = ?", (row["task_id"],))
                if task:
                    _emit_task_event(
                        "skein.task.updated",
                        int(row["task_id"]),
                        actor=actor,
                        origin=origin,
                        visibility=str(task["visibility"]),
                        changes=("status",),
                        correlation_id="",
                        actor_kind="",
                    )
        db.log_activity(actor, "resolve_blocker", f"#{blocker_id}")
        _emit_blocker_event(
            "skein.blocker.updated",
            blocker_id,
            actor=actor,
            origin=origin,
            visibility=str(row["visibility"] or scope.WORKSPACE),
            changes=("status", "resolved_at"),
        )

        # Each notification has one authoritative source. This text names only
        # the waiting task, so an exact task decision governs the whole body.
        waiting = db.query(
            "SELECT id, title, assignee FROM tasks"
            " WHERE waiting_on_type = 'blocker' AND waiting_on_id = ?",
            (blocker_id,),
        )
        if waiting:
            from .notifications import notify

            for t in waiting:
                assignee = str(t["assignee"] or "")
                assignee_reads_blocker = scope.can_read(
                    row["visibility"],
                    row["crew_id"],
                    scope.Viewer.for_actor(assignee),
                    row["created_by"],
                )
                if assignee and assignee != actor and assignee_reads_blocker:
                    notify(
                        assignee,
                        lambda source: f'Task #{source["id"]} "{source["title"]}" can move again.',
                        tier="immediate",
                        link="/dashboard",
                        source_entity="task",
                        source_id=int(t["id"]),
                    )

        created = datetime.fromisoformat(row["created_at"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        age = datetime.now(UTC) - created
        # the workspace tier only: the funeral is addressed to "team", which is
        # every person on the roster, and it quotes the blocker's own title
        if age >= timedelta(days=3) and row["visibility"] == scope.WORKSPACE:  # the Blocker Funeral
            from .notifications import notify

            days = age.days
            notify(
                "team",
                lambda source: (
                    f'🪦 Here lies blocker #{source["id"]} "{source["title"]}".'
                    f" It fought hard. It lost. {days} days."
                ),
                tier="digest",
                link="/dashboard",
                source_entity="blocker",
                source_id=blocker_id,
            )
    # task_unblocked tells the board whether the card moved, with no second read
    return {"id": blocker_id, "status": "resolved", "task_unblocked": bool(task_unblocked)}


def list_blockers(
    status: str = "", owner: str = "", viewer: scope.Viewer = scope.NOBODY
) -> list[dict]:
    frag, vp = scope.visible_filter(viewer, "blockers", "blocker")
    task_visible, task_params = scope.visible_filter(viewer, "tasks", "task")
    sql, params = (
        f"SELECT blocker.*, task.id AS visible_task_id"  # noqa: S608 -- scope emits bound marks
        " FROM blockers blocker LEFT JOIN tasks task ON task.id = blocker.task_id"
        f" AND {task_visible} WHERE {frag}",
        [*task_params, *vp],
    )
    if status:
        sql += " AND blocker.status = ?"
        params.append(status)
    else:
        sql += " AND blocker.status != 'resolved'"
    if owner:
        sql += " AND blocker.owner = ?"
        params.append(owner)
    sql += (
        " ORDER BY CASE blocker.impact WHEN 'critical' THEN 0 WHEN 'high' THEN 1"
        " WHEN 'medium' THEN 2 ELSE 3 END, blocker.created_at LIMIT 200"
    )
    rows = db.query(sql, tuple(params))
    for row in rows:
        visible_task = row.pop("visible_task_id", None)
        if row.get("task_id") and visible_task is None:
            row["task_id"] = None
    return rows


def blocker_collection_policy_contexts(
    rows: list[dict], viewer: scope.Viewer
) -> dict[int, dict[str, str]]:
    """Resolve each visible blocker's linked project without hidden-row oracles."""
    blocker_ids = sorted({int(row["id"]) for row in rows})
    if not blocker_ids:
        return {}
    marks = ",".join("?" for _ in blocker_ids)
    links = {
        int(row["id"]): int(row.get("task_id") or 0)
        for row in db.query(
            f"SELECT id, task_id FROM blockers WHERE id IN ({marks})",  # noqa: S608 -- marks are controlled
            tuple(blocker_ids),
        )
    }
    task_ids = sorted(set(links.values()) - {0})
    task_rows: list[dict] = []
    if task_ids:
        task_marks = ",".join("?" for _ in task_ids)
        visible, params = scope.visible_filter(viewer, "tasks", "task")
        task_rows = db.query(
            f"SELECT task.* FROM tasks task WHERE task.id IN ({task_marks})"  # noqa: S608 -- marks and scope are controlled
            f" AND {visible}",
            (*task_ids, *params),
        )
    task_contexts = work.task_collection_policy_contexts(task_rows, viewer)
    result: dict[int, dict[str, str]] = {}
    for row in rows:
        blocker_id = int(row["id"])
        task_id = links.get(blocker_id, 0)
        attributes = {
            "classification": str(row.get("visibility") or ""),
            "project_type": "",
        }
        if task_id:
            task_context = task_contexts.get(task_id)
            if task_context is None or task_context.get("relationship_conflict"):
                attributes["relationship_conflict"] = "true"
            else:
                attributes["project_type"] = str(task_context.get("project_type") or "")
        result[blocker_id] = attributes
    return result


def sweep_escalations() -> list[dict]:
    """Escalate due blockers and create their notices in one transaction."""
    with db.transaction():
        return _sweep_escalations_locked()


def _sweep_escalations_locked() -> list[dict]:
    """Flip aged open blockers to escalated; called by the scheduler and tests."""
    escalated = []
    now_dt = datetime.now(UTC)
    for b in db.query("SELECT * FROM blockers WHERE status = 'open'"):
        created = datetime.fromisoformat(b["created_at"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if now_dt - created >= timedelta(hours=b["escalate_after_hours"]):
            # Hold the linked TASK before writing this blocker. The notice this
            # sweep files carries a policy snapshot derived from the task's
            # engagement, so a relink landing mid-sweep files a notice whose
            # body and whose snapshot describe different projects. Per blocker
            # the task comes ahead of the blocker write, and the ledger rows
            # queue until commit (services/policy_context.py::hold_resource).
            # The whole sweep is one transaction, so from the second due
            # blocker on, a task hold follows the earlier blockers' row locks:
            # only the first blocker matches the enforcement paths' order.
            from . import policy_context

            if b["task_id"]:
                policy_context.hold_resource("task", int(b["task_id"]))
            claimed = db.execute_rowcount(
                "UPDATE blockers SET status = 'escalated', escalated_at = ?, updated_at = ?"
                " WHERE id = ? AND status = 'open'",
                (db.now(), db.now(), b["id"]),
            )
            if not claimed:  # resolved between our read and write
                continue
            # The sweep owns this transition, and a subscriber tracking blocker
            # state has no other way to learn it happened.
            _emit_blocker_event(
                "skein.blocker.updated",
                b["id"],
                actor="scheduler",
                origin="agent",
                visibility=str(b["visibility"] or scope.WORKSPACE),
                changes=("status", "escalated_at"),
            )
            from .notifications import notify

            # Every tier escalates - a crew blocker that silently never
            # escalates is a worse outcome than one nobody is told about. But
            # the message quotes the title, so it goes to the owner alone: the
            # "team" fallback addresses the whole roster, and an owner is the
            # only name here checked as a reader - by raise_blocker at
            # creation and by edit_blocker on every change to it.
            #
            # Re-checked HERE too, because both of those are WRITE-time and
            # this job runs hourly forever: somebody removed from the crew
            # afterwards was a legitimate owner when the blocker was raised,
            # and scope.audience makes the opposite promise about removal.
            owner_reads = b["owner"] and scope.can_read(
                b["visibility"],
                b["crew_id"],
                scope.Viewer.for_actor(b["owner"]),
                b["created_by"],
            )
            if owner_reads or b["visibility"] == scope.WORKSPACE:
                notify(
                    b["owner"] or "team",
                    lambda source: (
                        f"Blocker #{source['id']} escalated: {source['title']}"
                        if source["status"] == "escalated"
                        else None
                    ),
                    tier="immediate",
                    link="/",
                    source_entity="blocker",
                    source_id=int(b["id"]),
                )
            db.log_activity(
                "scheduler",
                "escalate_blocker",
                scope.detail(
                    b["visibility"],
                    f"#{b['id']}",
                    f"{b['title']} (open {b['escalate_after_hours']}h,"
                    f" owner: {b['owner'] or 'unowned'})",
                ),
            )
            escalated.append(b)
    return escalated
