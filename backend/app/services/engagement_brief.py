"""One engagement, whole: what it is for, where it stands, and what is next.

An engagement's context was spread across seven surfaces. Its outcome lived on
Browse, its health on Work → Health, its blockers in the register, its
decisions on Charter, its reports on Reports, its agent work on Team → Agents,
and its plan drift only appeared at close. Answering "how is Atlas going" meant
touring all seven and assembling the answer by hand - which is the work this
product exists to remove, done by the person it exists to help.

The engagement CONTEXT PACK already compiles most of this, and it is the right
output for an agent: markdown, on demand, cheap tokens. It is the wrong output
for a screen, where a reader needs to open the milestone the health receipt
names. This is the same composition returning rows instead of prose, so the two
cannot drift about what an engagement is - both read the same services.

Composition only. No table, no write path. Every number here keeps its own home.
"""

from collections.abc import Callable
from datetime import timedelta

from . import refs, scope

# How many open tasks the brief lists. frontend/app/engagement/[id]/page.tsx
# holds the same number and shows "50+" at it.
TASK_CAP = 50

# How many rows of the portfolio queue this brief reads before it narrows them.
# The queue ranks every engagement, so a small window drops this engagement's
# rows behind another's. The page names the window it read.
QUEUE_SCAN = 50


def brief(
    engagement_id: int,
    viewer: scope.Viewer = scope.NOBODY,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
) -> dict:
    """Everything about one engagement a person needs before they act.

    Viewer-scoped at every read, and the engagement itself is fetched through
    the filter first: an unreadable engagement raises `scope.missing` exactly
    as an absent one does, so a caller walking sequential ids cannot tell which
    engagements exist (services/scope.py::Viewer).
    """
    from .. import db
    from . import policy_context
    from .handoff import list_artifacts
    from .intervention import interventions
    from .playbooks import close_out_diff
    from .portfolio import _linked_blockers, engagement_health, health_changes
    from .work import consistent_task_rows, engagement_member_sql, redact_task_relationships

    efrag, ep = scope.visible_filter(viewer, "engagements")
    eng = db.query_one(
        f"SELECT * FROM engagements WHERE id = ? AND {efrag}",  # noqa: S608 - scope.visible_filter emits only bound marks
        (engagement_id, *ep),
    )
    if not eng:
        raise scope.missing("engagements", engagement_id)

    # The pass that every other surface reads, so there is one definition of
    # red.
    health = next(
        (
            h
            for h in engagement_health(viewer, resource_filter=resource_filter)
            if h["id"] == engagement_id
        ),
        None,
    )
    moved = next(
        (m for m in health_changes([health] if health else []) if m["id"] == engagement_id),
        None,
    )

    mfrag, mp = scope.visible_filter(viewer, "milestones")
    tfrag, tp = scope.visible_filter(viewer, "tasks", "t")
    lfrag, lp = scope.visible_filter(viewer, "lessons")

    milestones = db.query(
        f"SELECT * FROM milestones WHERE engagement_id = ? AND {mfrag}"  # noqa: S608 - scope.visible_filter emits only bound marks
        " ORDER BY due_date IS NULL, due_date",
        (engagement_id, *mp),
    )
    milestones = policy_context.filter_resource_rows(
        "milestone", milestones, viewer, resource_filter
    )
    tasks = redact_task_relationships(
        consistent_task_rows(
            db.query(
                f"SELECT t.* FROM tasks t WHERE {tfrag}"  # noqa: S608 - scope.visible_filter emits only bound marks
                f" AND {engagement_member_sql()}"
                " AND t.status NOT IN ('done', 'void')"
                " ORDER BY CASE t.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1"
                " WHEN 'medium' THEN 2 ELSE 3 END, t.due_date IS NULL, t.due_date, t.id"
                f" LIMIT {TASK_CAP}",
                (*tp, engagement_id, engagement_id),
            ),
            viewer,
        ),
        viewer,
        resource_filter,
    )
    tasks = policy_context.filter_resource_rows("task", tasks, viewer, resource_filter)
    # What each agent carries, with its last note. Its own query, because
    # `tasks` is capped for display: a delegated task past the cap would leave
    # this card while the acceptance queue still names it.
    delegated_rows = consistent_task_rows(
        db.query(
            f"SELECT t.* FROM tasks t WHERE {tfrag}"  # noqa: S608 - scope.visible_filter emits only bound marks
            " AND (t.engagement_id = ? OR t.milestone_id IN"
            "      (SELECT id FROM milestones WHERE engagement_id = ?))"
            " AND t.status NOT IN ('done', 'void') AND t.delegated_agent != ''"
            " ORDER BY t.id",
            (*tp, engagement_id, engagement_id),
        ),
        viewer,
    )
    delegated_rows = policy_context.filter_resource_rows(
        "task", delegated_rows, viewer, resource_filter
    )
    delegated = _delegated(
        redact_task_relationships(delegated_rows, viewer, resource_filter), viewer
    )

    # `_mine` matches against every open task, not the capped list. Otherwise
    # the card says that nothing in the queue belongs here while a later task
    # has a row.
    all_task_rows = consistent_task_rows(
        db.query(
            f"SELECT t.id FROM tasks t WHERE {tfrag}"  # noqa: S608 - scope.visible_filter emits only bound marks
            " AND (t.engagement_id = ? OR t.milestone_id IN"
            "      (SELECT id FROM milestones WHERE engagement_id = ?))"
            " AND t.status NOT IN ('done', 'void')",
            (*tp, engagement_id, engagement_id),
        ),
        viewer,
    )
    all_task_rows = policy_context.filter_resource_rows(
        "task", all_task_rows, viewer, resource_filter
    )
    task_ids = {r["id"] for r in all_task_rows}
    blockers = _linked_blockers(engagement_id, viewer)
    blockers = policy_context.filter_resource_rows("blocker", blockers, viewer, resource_filter)
    lessons = db.query(
        f"SELECT * FROM lessons WHERE {lfrag}"  # noqa: S608 - scope.visible_filter emits only bound marks
        " AND (engagement_id = ? OR project_class = ?) ORDER BY id DESC LIMIT 10",
        (*lp, engagement_id, eng["project_class"]),
    )
    lessons = policy_context.filter_resource_rows("lesson", lessons, viewer, resource_filter)
    artifacts = list_artifacts(engagement_id, viewer)
    artifacts = policy_context.filter_resource_rows("artifact", artifacts, viewer, resource_filter)
    # Counts of what moved on this engagement since local midnight yesterday,
    # read from the rows because a ledger row names no engagement.
    _ON_ENGAGEMENT = (
        " AND (t.engagement_id = ? OR t.milestone_id IN"
        "      (SELECT id FROM milestones WHERE engagement_id = ?))"
    )
    since = db.local_midnight_utc(db.today() - timedelta(days=1))
    tasks_done = db.query_one(
        f"SELECT COUNT(*) AS n FROM tasks t WHERE {tfrag}{_ON_ENGAGEMENT}"  # noqa: S608 - scope.visible_filter emits only bound marks
        " AND t.completed_at >= ?",
        (*tp, engagement_id, engagement_id, since),
    )
    bfrag2, bp2 = scope.visible_filter(viewer, "blockers", "b")
    # Both sides carry the filter, as in portfolio._linked_blockers.
    blocker_join = (
        f"FROM blockers b JOIN tasks t ON t.id = b.task_id AND {tfrag}"
        f" WHERE {bfrag2}{_ON_ENGAGEMENT}"
    )
    blockers_opened = db.query_one(
        f"SELECT COUNT(*) AS n {blocker_join} AND b.created_at >= ?",
        (*tp, *bp2, engagement_id, engagement_id, since),
    )
    blockers_resolved = db.query_one(
        f"SELECT COUNT(*) AS n {blocker_join} AND b.status = 'resolved' AND b.resolved_at >= ?",
        (*tp, *bp2, engagement_id, engagement_id, since),
    )

    # A closed engagement's page is an archive, so it lists the finished work.
    # An active engagement's finished work has its own surfaces.
    done_work: list[dict] = []
    done_count = 0
    if eng["status"] == "closed":
        row = db.query_one(
            f"SELECT COUNT(*) AS c FROM tasks t WHERE {tfrag}{_ON_ENGAGEMENT}"  # noqa: S608 - scope.visible_filter emits only bound marks
            " AND t.status = 'done'",
            (*tp, engagement_id, engagement_id),
        )
        done_count = (row or {}).get("c", 0)
        done_work = db.query(
            f"SELECT t.id, t.title, t.assignee, t.completed_at FROM tasks t"  # noqa: S608 - scope.visible_filter emits only bound marks
            f" WHERE {tfrag}{_ON_ENGAGEMENT} AND t.status = 'done'"
            f" ORDER BY t.completed_at DESC NULLS LAST, t.id DESC LIMIT {TASK_CAP}",
            (*tp, engagement_id, engagement_id),
        )
        done_work = policy_context.filter_resource_rows("task", done_work, viewer, resource_filter)

    return {
        "engagement": eng,
        "done_work": done_work,
        "done_count": done_count,
        "since_yesterday": {
            "tasks_done": (tasks_done or {}).get("n", 0),
            "blockers_opened": (blockers_opened or {}).get("n", 0),
            "blockers_resolved": (blockers_resolved or {}).get("n", 0),
        },
        "health": {
            "color": health["health"] if health else "",
            "receipts": [refs.receipt(r) for r in (health or {}).get("receipts", [])],
            # None when the color did not change, and when no earlier snapshot
            # exists to compare with.
            "moved_from": moved["from"] if moved else None,
        },
        "milestones": milestones,
        "tasks": tasks,
        "blockers": blockers,
        "delegated": delegated,
        "lessons": lessons,
        "artifacts": artifacts,
        # {} for an engagement with no playbook, or when this viewer cannot
        # read a planned row. The plan is stored at kickoff, so this is drift
        # that the team can still act on.
        "plan_diff": close_out_diff(engagement_id, viewer, resource_filter=resource_filter),
        # The portfolio queue's own rows, narrowed to this engagement, so the
        # two pages cannot recommend different things.
        "next_actions": _mine(
            interventions(viewer, limit=QUEUE_SCAN, resource_filter=resource_filter),
            engagement_id,
            task_ids,
            blockers,
        ),
        "queue_scanned": QUEUE_SCAN,
    }


def _delegated(tasks: list[dict], viewer: scope.Viewer) -> list[dict]:
    """Delegated tasks with their latest worklog note, in one pass.

    The note is filtered on `task_worklog`'s OWN tier, never on the task's: a
    worklog row inherits the task's tier at write time (`scope.inherit`), and
    reading through the parent instead would trust a link rather than a filter.
    The delegation door `list_worklog` opens for a sponsor is deliberately NOT
    reproduced here - this list is a summary line, and a reader who needs the
    log opens the task panel, which carries the door.
    """
    from .. import db

    delegated = [t for t in tasks if t["delegated_agent"]]
    if not delegated:
        return []
    marks = ",".join("?" * len(delegated))
    outer, vp = scope.visible_filter(viewer, "task_worklog", alias="w")
    inner, vp2 = scope.visible_filter(viewer, "task_worklog", alias="x")
    ids = [t["id"] for t in delegated]
    latest: dict[int, dict] = {}
    # One row per task, chosen in SQL. A note keeps its own tier: when an
    # author shares a crew task with the team, the older notes stay in the
    # crew.
    for row in db.query(
        f"SELECT w.task_id, w.note, w.created_at FROM task_worklog w"  # noqa: S608 - marks are bound, visible_filter emits only bound marks
        f" WHERE w.task_id IN ({marks}) AND {outer}"
        f" AND w.id = (SELECT MAX(x.id) FROM task_worklog x"
        f"             WHERE x.task_id = w.task_id AND {inner})",
        (*ids, *vp, *vp2),
    ):
        latest[row["task_id"]] = row
    return [
        {
            "task_id": t["id"],
            "title": t["title"],
            "agent": t["delegated_agent"],
            "sponsor": t["sponsor"],
            "status": t["status"],
            "last_note": (latest.get(t["id"]) or {}).get("note", ""),
            "last_note_at": (latest.get(t["id"]) or {}).get("created_at", ""),
        }
        for t in delegated
    ]


def _mine(
    queue: list[dict],
    engagement_id: int,
    task_ids: set[int],
    blockers: list[dict],
) -> list[dict]:
    """The queue rows that belong to this engagement.

    Matched against the rows this brief already listed, never by re-running the
    queries: a second set of predicates would let the portfolio queue and this
    one recommend different things about the same engagement.
    """
    # `promise` and `decision` rows are absent, so they reach a reader through
    # the portfolio queue alone. A decision names no engagement. A promise can
    # name one (promises.engagement_id), but its queue row does not carry it.
    # The queue emits no `milestone` row.
    mine = {
        "engagement": {engagement_id},
        "task": task_ids,
        "blocker": {b["id"] for b in blockers},
    }
    kept = [r for r in queue if r["entity_id"] in mine.get(r["entity"], set())]
    # A finding names its engagement in the receipt, and intervention.py links
    # that row to this page.
    kept += [
        r
        for r in queue
        if r["entity"] == "finding" and (r.get("engagement_id") or 0) == engagement_id
    ]
    return kept
