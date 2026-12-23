"""Weekly commitment line: the team commits tasks to an ISO week, and a
Monday job drafts the plan as a pending-changes proposal - the same review
inbox humans already work, so the plan is approved, not imposed."""

import json
from datetime import timedelta

from .. import db
from . import policy_context, scope, wording
from .scope import WORKSPACE_ONLY
from .work import redact_task_relationships, update_task, week_monday

MAX_PER_PERSON = 5


def current_week(offset: int = 0) -> str:
    iso = (db.today() + timedelta(weeks=offset)).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def week_view(week: str = "") -> dict:
    week = week or current_week()
    week_monday(week)
    tasks = redact_task_relationships(
        db.query(
            "SELECT t.*, m.title AS milestone_title FROM tasks t"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
            # In ON, not WHERE, which would drop every task with no milestone.
            f" LEFT JOIN milestones m ON m.id = t.milestone_id AND m.{WORKSPACE_ONLY}"
            # A void task leaves the line. Otherwise the correction counts
            # against kept-%.
            f" WHERE t.{WORKSPACE_ONLY} AND t.committed_week = ? AND t.status != 'void'"
            " ORDER BY t.assignee NULLS FIRST, t.id",
            (week,),
        ),
        scope.NOBODY,
    )
    done = sum(1 for t in tasks if t["status"] == "done")
    return {
        "week": week,
        "committed": len(tasks),
        "done": done,
        "kept_percent": round(100 * done / len(tasks)) if tasks else None,
        "tasks": tasks,
        # The Monday job can have proposed this week's plan already
        # (_pending_plan_proposal). Without it, Health invites a second draft
        # of the same week. The summary carries task ids from the workspace
        # tier and no titles.
        "pending_proposal": _pending_plan_proposal(week),
    }


def _pending_plan_proposal(week: str) -> dict | None:
    for row in db.query(
        "SELECT id, summary, payload FROM pending_changes"
        " WHERE status = 'pending' AND entity = 'weekly_plan' ORDER BY id"
    ):
        try:
            if json.loads(row["payload"]).get("week") == week:
                return {"id": row["id"], "summary": row["summary"]}
        except (ValueError, TypeError):
            continue
    return None


def draft_plan(week: str = "") -> dict:
    """Deterministic draft: per active human, their open tasks ranked by
    priority then due date, capped so the line stays honest."""
    week = week or current_week()
    monday = week_monday(week)
    items = []
    skipped: list[dict] = []
    from .absences import weekday_overlap

    humans = db.query(
        "SELECT name FROM users WHERE kind = 'human' AND active = 1"
        " AND name != 'anonymous' ORDER BY name"
    )
    for h in humans:
        away_days = weekday_overlap(h["name"], monday)
        if away_days >= 3:
            # A plan for a person who is away most of the week makes the kept-%
            # a lie, so they are skipped and reported.
            skipped.append({"person": h["name"], "away_days": away_days})
            continue
        rows = db.query(
            # The workspace tier: one plan for the whole team, and every item
            # carries its task title.
            "SELECT id, title, priority, due_date FROM tasks"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
            f" WHERE assignee = ? AND {WORKSPACE_ONLY} AND status IN ('todo', 'in_progress')"
            " AND (committed_week IS NULL OR committed_week != ?)"
            " ORDER BY CASE priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1"
            " WHEN 'medium' THEN 2 ELSE 3 END, due_date IS NULL, due_date, id"
            " LIMIT ?",
            (h["name"], week, MAX_PER_PERSON),
        )
        items += [{"task_id": r["id"], "title": r["title"], "assignee": h["name"]} for r in rows]
    return {"week": week, "items": items, "skipped_absent": skipped}


def apply_plan(
    week: str, task_ids: list[int], *, actor: str = "system", origin: str = "human"
) -> dict:
    """Registry-applied: sets committed_week on each task. Called on approval
    of a weekly_plan proposal, or directly by a human."""
    week_monday(week)
    if not task_ids:
        raise ValueError("no tasks in the plan")
    # A task narrowed since the draft must not block the plan. update_task
    # raises a ValueError for it, so the rest is applied and the skipped ids
    # are reported.
    committed, skipped = [], []
    task_ids = list(dict.fromkeys(task_ids))  # a repeated id commits and counts once
    # In id order, as the direct plan holds them
    # (routes/api.py::post_week_plan). An approved proposal arrives here with
    # no holds, and in draft order it deadlocks with that plan.
    for tid in sorted(t for t in task_ids if isinstance(t, int)):
        policy_context.hold_resource("task", tid)
    for tid in task_ids:
        try:
            update_task(int(tid), committed_week=week, actor=actor, origin=origin)
            committed.append(int(tid))
        except ValueError:
            skipped.append(int(tid))
    if not committed:
        # scope.missing gives an absent row and a hidden row one answer, so
        # this text must not claim a deletion.
        raise ValueError(
            "no task in the plan can be committed. Draft the week again from current tasks."
        )
    db.log_activity(
        actor,
        "apply_weekly_plan",
        f"{week}: {len(committed)} tasks" + (f", skipped {skipped}" if skipped else ""),
    )
    return {"week": week, "committed": len(committed), "task_ids": committed, "skipped": skipped}


def propose_weekly_plan(*, actor: str = "scheduler") -> dict:
    """Commit the weekly claim and proposal together so a failed draft can retry."""
    with db.transaction():
        return _propose_weekly_plan_locked(actor=actor)


def _propose_weekly_plan_locked(*, actor: str) -> dict:
    """An empty Monday must not consume the week's claim."""
    week = current_week()
    draft = draft_plan(week)
    if not draft["items"]:
        return {"skipped": "nothing to commit"}
    if not db.claim_job("weekly-plan", week):
        return {"status": "noop", "skipped": f"plan for {week} already drafted"}
    from .review import propose_change

    names = ", ".join(f"#{i['task_id']}" for i in draft["items"][:10])
    # A silent skip reads as "covered everyone".
    skipped = ""
    if draft["skipped_absent"]:
        who = ", ".join(f"{s['person']} ({s['away_days']}d)" for s in draft["skipped_absent"])
        skipped = f" - skipped for absence: {who}"
    return propose_change(
        "weekly_plan",
        "create",
        {"week": week, "task_ids": [i["task_id"] for i in draft["items"]]},
        summary=f"Weekly commitment line {week}: {wording.count(len(draft['items']), 'task')} ({names}){skipped}",
        actor=actor,
        origin="agent",
    )
