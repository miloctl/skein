"""Portfolio layer: engagement health, allocation conflicts, flow metrics,
slip forecasting, what-if intake, and the exec readout. All deterministic SQL
over data the team already records - receipts shown for every verdict."""

from collections.abc import Callable
from datetime import date, timedelta

from .. import db
from . import refs, scope, wording
from .absences import TEAM_SEES_DATES
from .scope import WORKSPACE_ONLY
from .slas import SILENCE_DAYS, STALE_WIP_DAYS, VERDICT_FLOOR_N
from .stats import median as _median

# A wait on a cleared target is over. The keys mirror work.WAITING_ON_TYPES: a
# type with no query here is a KeyError on /portfolio.
_WAIT_SATISFIED = {
    "task": "SELECT id FROM tasks WHERE status IN ('done', 'void') AND id IN ({marks})",
    "blocker": "SELECT id FROM blockers WHERE status = 'resolved' AND id IN ({marks})",
    "promise": "SELECT id FROM promises WHERE status != 'open' AND id IN ({marks})",
    "question": "SELECT id FROM questions WHERE status = 'answered' AND id IN ({marks})",
}


def health_changes(health: list[dict], since: date | None = None) -> list[dict]:
    """Which engagements MOVED since their last snapshot, and which way.

    The first question asked of a readout is direction, not state: "is Atlas
    newly yellow" has a different answer from "is Atlas yellow", and only one
    of them tells anybody to do something. engagement_health computes state at
    request time and keeps no history, so this reads the daily snapshots
    (services/adoption.py::snapshot_health) written for exactly this.

    `since` is the moment being compared BACK TO, and it must match what the
    caller's heading claims. Defaulting to yesterday answers "moved since
    yesterday" - which for a WEEKLY artifact is the wrong 24 hours six days
    out of seven: an engagement that went yellow on Wednesday reads as
    unchanged in Monday's readout, under a heading promising exactly that
    change. Callers pass the date their last one covered.

    Compared against the most recent snapshot at or before `since`, never
    today's: today's snapshot is today's state, and nothing would ever appear
    to have moved. An engagement with no earlier snapshot is new to the
    comparison and is reported as such rather than as a change from green -
    it never was green, and inventing a previous state is inventing a trend.
    """
    since = since or (db.today() - timedelta(days=1))
    if not health:
        return []
    ids = [h["id"] for h in health]
    marks = ",".join("?" * len(ids))
    prior = {
        r["engagement_id"]: r["health"]
        for r in db.query(
            "SELECT engagement_id, health FROM health_snapshots s"  # noqa: S608 - placeholders only
            f" WHERE engagement_id IN ({marks}) AND day <= ?"
            " AND day = (SELECT MAX(day) FROM health_snapshots"
            "            WHERE engagement_id = s.engagement_id AND day <= ?)",
            (*ids, since.isoformat(), since.isoformat()),
        )
    }
    out = []
    for h in health:
        was = prior.get(h["id"])
        if was == h["health"]:
            continue
        out.append(
            {
                "id": h["id"],
                "name": h["name"],
                "from": was,  # None = first time this engagement is scored
                "to": h["health"],
            }
        )
    return out


def _iso_week(day: str) -> str:
    """The ISO week label a YYYY-MM-DD belongs to, in the shape committed_week
    stores (2026-W31). Takes a DATE STRING, which is what makes it worth a
    helper: the interrupt ratio compares its output against that column, and
    the conversion from a stored timestamp has to happen first. Callers that
    already hold a date object format it inline."""
    iso = date.fromisoformat(day).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _satisfied_targets(waits: list[dict]) -> set[tuple[str, int]]:
    """(waiting_on_type, waiting_on_id) pairs whose dependency has cleared.
    One IN query per target type - the per-wait probe this replaces was one
    query per waiting task, on every /portfolio load."""
    by_type: dict[str, set[int]] = {}
    for w in waits:
        by_type.setdefault(w["waiting_on_type"], set()).add(w["waiting_on_id"])
    done: set[tuple[str, int]] = set()
    for typ, ids in by_type.items():
        marks = ", ".join("?" for _ in ids)
        sql = _WAIT_SATISFIED[typ].format(marks=marks)
        done.update((typ, r["id"]) for r in db.query(sql, tuple(ids)))
    return done


def _workspace_targets(waits: list[dict]) -> set[tuple[str, int]]:
    """(waiting_on_type, waiting_on_id) pairs whose row every roster member
    can read. One IN query per target type, as _satisfied_targets."""
    from .work import _WAITING_TABLES

    by_type: dict[str, set[int]] = {}
    for w in waits:
        by_type.setdefault(w["waiting_on_type"], set()).add(w["waiting_on_id"])
    shown: set[tuple[str, int]] = set()
    for typ, ids in by_type.items():
        marks = ", ".join("?" for _ in ids)
        shown.update(
            (typ, r["id"])
            for r in db.query(
                f"SELECT id FROM {_WAITING_TABLES[typ]} WHERE {WORKSPACE_ONLY} AND id IN ({marks})",  # noqa: S608 - closed table map, scope constant, placeholders built above
                tuple(ids),
            )
        )
    return shown


def _linked_blockers(engagement_id: int, viewer: scope.Viewer = scope.NOBODY) -> list[dict]:
    # Both sides take the filter: a crew blocker can hang on a workspace task,
    # and the handoff writes this list to a file.
    bfrag, bp = scope.visible_filter(viewer, "blockers", "b")
    tfrag, tp = scope.visible_filter(viewer, "tasks", "t")
    rows = db.query(
        f"SELECT b.* FROM blockers b JOIN tasks t ON t.id = b.task_id AND {tfrag}"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" WHERE {bfrag}"
        " AND (t.engagement_id = ? OR t.milestone_id IN (SELECT id FROM milestones WHERE engagement_id = ?))"
        " AND b.status != 'resolved'",
        (*tp, *bp, engagement_id, engagement_id),
    )
    from . import blockers

    contexts = blockers.blocker_collection_policy_contexts(rows, viewer)
    return [
        row for row in rows if not contexts.get(int(row["id"]), {}).get("relationship_conflict")
    ]


def engagement_health(
    viewer: scope.Viewer = scope.NOBODY,
    *,
    name_assignees: bool = True,
    as_of: date | None = None,
    project_filter: Callable[[str], bool] | None = None,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
) -> list[dict]:
    """R/Y/G per non-closed engagement, each signal listed as a receipt.

    Filtered, defaulting to NOBODY: /portfolio passes the caller's viewer, and
    the exec readout (services/readout.py) writes a markdown file with no
    viewer at all - which is exactly the workspace tier this default gives it.

    name_assignees=False drops the one receipt that carries a person's name.
    Callers that EGRESS their output pass it - see the stale-WIP receipt below.
    """
    as_of = as_of or db.today()
    today = as_of.isoformat()
    stale_cutoff = db.local_midnight_utc(as_of - timedelta(days=STALE_WIP_DAYS))
    silence_cutoff = db.local_midnight_utc(as_of - timedelta(days=SILENCE_DAYS))
    frag, vp = scope.visible_filter(viewer, "engagements")
    engagements = db.query(
        f"SELECT * FROM engagements WHERE status != 'closed' AND {frag} ORDER BY id",  # noqa: S608 - scope.visible_filter emits only bound marks
        tuple(vp),
    )
    if project_filter is not None:
        engagements = [
            engagement
            for engagement in engagements
            if project_filter(str(engagement.get("project_class") or ""))
        ]
    # A task reaches an engagement by its own engagement_id or by its
    # milestone's. The id set below drops the duplicate, and a task whose two
    # paths reach different engagements counts toward both.
    overdue_by: dict[int, list[dict]] = {}
    mfrag, mp = scope.visible_filter(viewer, "milestones")
    from . import policy_context

    overdue_rows = db.query(
        f"SELECT id, title, due_date, engagement_id FROM milestones WHERE {mfrag}"  # noqa: S608 - scope.visible_filter emits only bound marks
        " AND status != 'done' AND due_date IS NOT NULL AND due_date < ? ORDER BY id",
        (*mp, today),
    )
    for m in policy_context.filter_resource_rows(
        "milestone", overdue_rows, viewer, resource_filter
    ):
        overdue_by.setdefault(m["engagement_id"], []).append(m)
    blockers_by: dict[int, list[dict]] = {}
    bfrag, bp = scope.visible_filter(viewer, "blockers", "b")
    tfrag, tp = scope.visible_filter(viewer, "tasks", "t")
    blocker_rows = db.query(
        "SELECT b.*, t.engagement_id AS t_eng, m.engagement_id AS m_eng"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" FROM blockers b JOIN tasks t ON t.id = b.task_id AND {tfrag}"
        " LEFT JOIN milestones m ON m.id = t.milestone_id"
        f" WHERE b.status != 'resolved' AND {bfrag} ORDER BY b.id",
        (*tp, *bp),
    )
    from . import blockers

    blocker_contexts = blockers.blocker_collection_policy_contexts(blocker_rows, viewer)
    blocker_rows = policy_context.filter_resource_rows(
        "blocker", blocker_rows, viewer, resource_filter
    )
    for b in blocker_rows:
        if blocker_contexts.get(int(b["id"]), {}).get("relationship_conflict"):
            continue
        for eng_id in {b.pop("t_eng"), b.pop("m_eng")} - {None}:
            blockers_by.setdefault(eng_id, []).append(b)
    stale_by: dict[int, list[dict]] = {}
    waits_by: dict[int, list[dict]] = {}
    last_by: dict[int, str] = {}
    open_by: dict[int, int] = {}
    from .work import consistent_task_rows, redact_task_relationships

    all_waits: list[dict] = []
    # Finished engagements keep their tasks, so a read of every task grows for
    # good. Both links, because either one puts a task on an engagement.
    shown = [eng["id"] for eng in engagements]
    task_rows = db.query(
        "SELECT t.id, t.title, t.assignee, t.status, t.updated_at,"  # noqa: S608 - scope.visible_filter emits only bound marks
        " t.waiting_on_type, t.waiting_on_id,"
        " t.engagement_id AS t_eng, m.engagement_id AS m_eng"
        " FROM tasks t LEFT JOIN milestones m ON m.id = t.milestone_id"
        f" WHERE {tfrag} AND (t.engagement_id = ANY(?) OR m.engagement_id = ANY(?))"
        " ORDER BY t.id",
        (*tp, shown, shown),
    )
    task_rows = consistent_task_rows(task_rows, viewer)
    task_rows = policy_context.filter_resource_rows("task", task_rows, viewer, resource_filter)
    for t in redact_task_relationships(task_rows, viewer, resource_filter):
        engs = {t["t_eng"], t["m_eng"]} - {None}
        if not engs:
            continue
        finished = t["status"] in ("done", "void")
        is_wait = not finished and t["waiting_on_type"] is not None
        if is_wait:
            all_waits.append(t)
        for eng_id in engs:
            if t["status"] == "in_progress" and t["updated_at"] and t["updated_at"] < stale_cutoff:
                stale_by.setdefault(eng_id, []).append(t)
            if is_wait:
                waits_by.setdefault(eng_id, []).append(t)
            if t["updated_at"] and t["updated_at"] > last_by.get(eng_id, ""):
                last_by[eng_id] = t["updated_at"]
            if not finished:
                open_by[eng_id] = open_by.get(eng_id, 0) + 1
    satisfied = _satisfied_targets(all_waits)
    out = []
    for eng in engagements:
        name = eng["name"]
        receipts = []
        overdue = overdue_by.get(eng["id"], [])
        for m in overdue:
            receipts.append(
                f"milestone #{m['id']} {wording.quoted(m['title'])} overdue since {m['due_date']}"
            )
        blocked = blockers_by.get(eng["id"], [])
        escalated = [b for b in blocked if b["status"] == "escalated"]
        for b in escalated:
            receipts.append(f"blocker #{b['id']} {wording.quoted(b['title'])} is escalated")
        for b in blocked:
            if b["status"] == "open":
                receipts.append(f"blocker #{b['id']} {wording.quoted(b['title'])} open")
        for t in stale_by.get(eng["id"], []):
            # A name beside stale work judges the past, so a caller whose text
            # leaves this app passes name_assignees=False: the readout and the
            # agent tools. A screen names the person to talk to.
            who = f" (@{t['assignee'] or 'unassigned'})" if name_assignees else ""
            receipts.append(
                f"task #{t['id']} {wording.quoted(t['title'])} in progress >{STALE_WIP_DAYS}d{who}"
            )
        for t in waits_by.get(eng["id"], []):
            if (t["waiting_on_type"], t["waiting_on_id"]) in satisfied:
                continue
            receipts.append(
                f"task #{t['id']} {wording.quoted(t['title'])} waiting on"
                f" {t['waiting_on_type']} #{t['waiting_on_id']}"
            )
        last_ts = last_by.get(eng["id"], "")
        silent = bool(open_by.get(eng["id"]) and last_ts and last_ts < silence_cutoff)
        if silent:
            receipts.append(f"no task activity since {db.local_day(last_ts)}")

        if escalated or len(overdue) >= 2:
            color = "red"
        elif receipts:
            color = "yellow"
        else:
            color = "green"
        out.append(
            {
                "id": eng["id"],
                "name": name,
                "status": eng["status"],
                "lead": eng["lead"],
                "health": color,
                "receipts": receipts,
                # The same sentences with their references: a screen shows the
                # links, and a document has nowhere to put them (refs.py).
                "receipt_refs": [refs.receipt(r) for r in receipts],
            }
        )
    return out


def allocation_conflicts(viewer: scope.Viewer = scope.NOBODY) -> list[dict]:
    """People allocated >100% across non-closed engagements whose windows
    cover today (open-ended allocations always count). Sums every tier and
    masks the names the viewer may not read (scope.visible_name)."""
    today = db.today().isoformat()
    name, np = scope.visible_name(viewer, "engagements", "e.name", alias="e")
    return db.query(
        "SELECT a.person, SUM(a.percent) AS total_percent,"  # noqa: S608 - scope.visible_name emits only bound marks
        f" string_agg({name} || ' (' || a.percent || '%)', ', ') AS detail"
        " FROM allocations a JOIN engagements e ON e.id = a.engagement_id"
        " WHERE e.status != 'closed'"
        " AND (a.starts_on IS NULL OR a.starts_on <= ?)"
        " AND (a.ends_on IS NULL OR a.ends_on >= ?)"
        " GROUP BY a.person HAVING SUM(a.percent) > 100"
        " ORDER BY total_percent DESC",
        (*np, today, today),
    )


def capacity_ahead(weeks: int = 6, viewer: scope.Viewer = scope.NOBODY) -> list[dict]:
    """Allocation per person per week, for the next `weeks` weeks.

    allocation_conflicts and what_if both bind their window predicates to
    TODAY, so they answer one question: who is over right now. The staffing
    questions a manager actually holds are forward-shaped - "who frees up when
    Atlas closes in three weeks", "does accepting this conflict with Dana's
    allocation that STARTS next month" - and a request accepted today against
    today's numbers is a conflict Skein notices only when the date arrives.

    A table, one row per week, never a Gantt: a week grid answers the staffing
    question without pretending to schedule the work.

    Person-level and forward-looking, which is the direction the
    anti-surveillance rule permits - this plans the future, it does not score
    the past, so `a.person` is served raw. It is the ENGAGEMENT name that
    scope.visible_name masks, the way allocation_conflicts masks the same
    column.
    """
    weeks = max(1, min(weeks, 26))
    monday = db.today() - timedelta(days=db.today().weekday())
    name, np = scope.visible_name(viewer, "engagements", "e.name", alias="e")
    out = []
    for i in range(weeks):
        start = monday + timedelta(weeks=i)
        end = start + timedelta(days=6)
        rows = db.query(
            "SELECT a.person, SUM(a.percent) AS total_percent,"  # noqa: S608 - scope.visible_name emits only bound marks
            f" string_agg({name} || ' (' || a.percent || '%)', ', ') AS detail"
            " FROM allocations a JOIN engagements e ON e.id = a.engagement_id"
            " WHERE e.status != 'closed'"
            " AND (a.starts_on IS NULL OR a.starts_on <= ?)"
            " AND (a.ends_on IS NULL OR a.ends_on >= ?)"
            " GROUP BY a.person ORDER BY total_percent DESC",
            (*np, end.isoformat(), start.isoformat()),
        )
        # The kind shows at the workspace tier only, the rule of
        # absences.away_today.
        away = db.query(
            "SELECT person, kind, visibility FROM absences"  # noqa: S608 - TEAM_SEES_DATES is a module constant
            f" WHERE starts_on <= ? AND ends_on >= ? AND {TEAM_SEES_DATES}",
            (end.isoformat(), start.isoformat()),
        )
        iso = start.isocalendar()
        out.append(
            {
                "week": f"{iso.year}-W{iso.week:02d}",
                "starts_on": start.isoformat(),
                "people": rows,
                "over": [r["person"] for r in rows if (r["total_percent"] or 0) > 100],
                # Time away is capacity that the allocations do not know about.
                "away": [
                    {
                        "person": a["person"],
                        "kind": a["kind"] if a["visibility"] == scope.WORKSPACE else "away",
                    }
                    for a in away
                ],
            }
        )
    return out


def flow_metrics(weeks: int = 8, *, name_people: bool = True) -> dict:
    """Cycle time / throughput / WIP from timestamps the platform already has.
    No estimates, no story points.

    name_people=False aggregates the two person-named parts - wip_by_person
    and the stale_wip assignees - for a caller whose output EGRESSES. Same
    split, and the same reason, as engagement_health's name_assignees: an
    agent's reply is text a manager pastes somewhere, and this function is
    judging the past. `team_capacity` is the planning-shaped read an agent
    should reach for when the question is who has room."""
    cutoff = db.local_midnight_utc(db.today() - timedelta(weeks=weeks))
    # No viewer here, and each caller is team-wide or leaves the app, so every
    # count reads the workspace tier.
    done = db.query(
        "SELECT created_at, completed_at, committed_week,"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
        " ROUND((EXTRACT(epoch FROM completed_at::timestamptz - created_at::timestamptz) / 86400.0)::numeric, 1) AS days"
        f" FROM tasks WHERE completed_at IS NOT NULL AND completed_at >= ? AND {WORKSPACE_ONLY}",
        (cutoff,),
    )
    cycle_days = sorted(r["days"] for r in done)
    n = len(cycle_days)
    cycle = {
        "tasks_done": n,
        "avg_days": round(sum(cycle_days) / n, 1) if n else None,
        "median_days": _median(cycle_days),
    }
    throughput: dict[str, int] = {}
    for r in done:
        d = date.fromisoformat(db.local_day(r["completed_at"])).isocalendar()
        throughput[f"{d.year}-W{d.week:02d}"] = throughput.get(f"{d.year}-W{d.week:02d}", 0) + 1
    # Work that arrived and finished inside one week, and was never on that
    # week's commitment line. A team ratio, never per person: it judges the
    # past (docs/FEATURES.md).
    planned = unplanned = 0
    for r in done:
        finished_week = _iso_week(db.local_day(r["completed_at"]))
        if r["committed_week"] == finished_week:
            planned += 1
        elif r["created_at"] and _iso_week(db.local_day(r["created_at"])) == finished_week:
            unplanned += 1
    settled = planned + unplanned
    interrupts = {
        "planned": planned,
        "unplanned": unplanned,
        # Named for what it measures: a task that carried over from an earlier
        # week is in neither part, so this is not a share of all finished work.
        "same_week_unplanned_share": (
            round(unplanned / settled, 2)
            # Withheld under the floor that docs/INSIGHTS.md sets.
            if settled >= VERDICT_FLOOR_N
            else None
        ),
        "n": settled,
        "carried_over": len(done) - settled,
        "window_weeks": weeks,
    }
    wip = db.query(
        "SELECT COALESCE(NULLIF(assignee, ''), 'unassigned') AS person,"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
        f" COUNT(*) AS in_progress FROM tasks WHERE status = 'in_progress' AND {WORKSPACE_ONLY}"
        " GROUP BY person ORDER BY in_progress DESC"
    )
    stale_cutoff = db.local_midnight_utc(db.today() - timedelta(days=STALE_WIP_DAYS))
    stale = db.query(
        "SELECT id, title, assignee,"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
        " FLOOR(EXTRACT(epoch FROM now() - updated_at::timestamptz) / 86400.0)::int"
        " AS days_stale"
        f" FROM tasks WHERE status = 'in_progress' AND updated_at < ? AND {WORKSPACE_ONLY}"
        " ORDER BY updated_at",
        (stale_cutoff,),
    )
    return {
        "cycle_time": cycle,
        "throughput_by_week": dict(sorted(throughput.items())),
        "wip_by_person": wip if name_people else [],
        "wip_total": sum(int(w["in_progress"]) for w in wip),
        "wip_people": len(wip),
        "stale_wip": (
            stale
            if name_people
            else [{k: v for k, v in t.items() if k != "assignee"} for t in stale]
        ),
        "interrupts": interrupts,
    }


def nudge_stale_wip() -> dict:
    """Commit the weekly claim with every notice, or let the whole run retry."""
    with db.transaction():
        return _nudge_stale_wip_locked()


def _nudge_stale_wip_locked() -> dict:
    """A quiet Monday must not consume the week's claim."""
    stale = flow_metrics()["stale_wip"]
    by_person: dict[str, list[dict]] = {}
    for t in stale:
        if t["assignee"]:
            by_person.setdefault(t["assignee"], []).append(t)
    if not by_person:
        return {"nudged": 0}
    iso = db.today().isocalendar()
    if not db.claim_job("stale-wip-nudge", f"{iso.year}-W{iso.week:02d}"):
        return {"status": "noop", "nudged": 0, "skipped": "already nudged this week"}
    from .notifications import notify

    for person, ts in by_person.items():
        titles = ", ".join(f"#{t['id']} {t['title']}" for t in ts[:3])
        notify(
            person,
            f"{len(ts)} task{'' if len(ts) == 1 else 's'} in progress more than"
            f" {STALE_WIP_DAYS} days: {titles}."
            " Split it, unblock it, put it back in the pool, or close it if"
            " it no longer matters.",
            tier="digest",
            link="/",
        )
    return {"nudged": len(by_person)}


def slip_forecast() -> dict:
    """Forecast open milestone dates from the team's own slip history.
    Labeled heuristic: MEDIAN days late across done milestones that had a
    due date (median, not mean - see the note below)."""
    # completed_at first, because a later edit moves updated_at.
    slips = []
    for r in db.query(
        "SELECT COALESCE(completed_at, updated_at) AS finished, due_date"
        " FROM milestones WHERE status = 'done' AND due_date IS NOT NULL"
    ):
        try:
            finished = date.fromisoformat(db.local_day(r["finished"]))
            slips.append(float((finished - date.fromisoformat(r["due_date"])).days))
        except (TypeError, ValueError):
            continue  # a malformed stored date must not sink the forecast
    med = _median(slips)
    median_slip = round(med, 1) if med is not None else 0.0
    applied = max(0.0, median_slip)
    open_ms = db.query(
        # Both sides take the filter: the forecast names milestone titles, and
        # its callers have no viewer.
        f"SELECT m.* FROM milestones m JOIN engagements e ON e.id = m.engagement_id AND e.{WORKSPACE_ONLY}"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
        f" WHERE m.{WORKSPACE_ONLY} AND e.status != 'closed' AND e.kind != 'experiment'"  # timeboxed, not deadlined
        " AND m.status != 'done' AND m.due_date IS NOT NULL ORDER BY m.due_date"
    )
    # One query for all the milestones and one per target type, because the
    # daily snapshot job runs this too.
    waits_by: dict[int, list[dict]] = {}
    if open_ms:
        marks = ", ".join("?" for _ in open_ms)
        for w in db.query(
            # A private task can link to a workspace milestone.
            f"SELECT id, milestone_id, waiting_on_type, waiting_on_id FROM tasks"  # noqa: S608 - placeholders built above, and scope.WORKSPACE_ONLY is a module constant
            f" WHERE {WORKSPACE_ONLY} AND milestone_id IN ({marks}) AND status NOT IN ('done', 'void')"
            f" AND waiting_on_type IS NOT NULL ORDER BY id",
            tuple(m["id"] for m in open_ms),
        ):
            waits_by.setdefault(w["milestone_id"], []).append(w)
    every_wait = [w for ws in waits_by.values() for w in ws]
    satisfied = _satisfied_targets(every_wait)
    # The target's own tier too: sharing.share_with_team refuses a wait on a
    # narrower row, and a stored row can still hold one.
    shown = _workspace_targets(every_wait)
    forecasts = []
    for m in open_ms:
        forecast = (date.fromisoformat(m["due_date"]) + timedelta(days=round(applied))).isoformat()
        waiting = [
            w
            for w in waits_by.get(m["id"], [])
            if (w["waiting_on_type"], w["waiting_on_id"]) not in satisfied
            and (w["waiting_on_type"], w["waiting_on_id"]) in shown
        ]
        forecasts.append(
            {
                "milestone_id": m["id"],
                "title": m["title"],
                "project": m["project"],
                "due_date": m["due_date"],
                "forecast_date": forecast,
                "at_risk": forecast < db.today().isoformat()
                or m["due_date"] < db.today().isoformat(),
                "waiting_on": [
                    f"{w['waiting_on_type']} #{w['waiting_on_id']} (task #{w['id']})"
                    for w in waiting
                ],
            }
        )
    return {
        "basis": {"milestones_measured": len(slips), "median_slip_days": median_slip},
        "forecasts": forecasts,
    }


def what_if(
    request_id: int, people: list[str], percent: int = 50, viewer: scope.Viewer = scope.NOBODY
) -> dict:
    """Project team capacity if this intake request were accepted and staffed
    with `people` at `percent` each."""
    if not 1 <= percent <= 100:
        raise ValueError("percent must be 1-100")
    if not people:
        raise ValueError("name at least one person to staff")
    frag, fp = scope.visible_filter(viewer, "intake_requests")
    req = db.query_one(
        f"SELECT * FROM intake_requests WHERE id = ? AND {frag}",  # noqa: S608 - scope.visible_filter emits only bound marks
        (request_id, *fp),
    )
    if not req:
        raise scope.missing("intake_requests", request_id)
    today = db.today().isoformat()
    current = {
        r["person"]: r["total_percent"]
        for r in db.query(
            "SELECT a.person, SUM(a.percent) AS total_percent"
            " FROM allocations a JOIN engagements e ON e.id = a.engagement_id"
            " WHERE e.status != 'closed'"
            " AND (a.starts_on IS NULL OR a.starts_on <= ?)"
            " AND (a.ends_on IS NULL OR a.ends_on >= ?)"
            " GROUP BY a.person",
            (today, today),
        )
    }
    interests = {
        r["name"]: r["growth_interests"]
        for r in db.query(
            "SELECT name, growth_interests FROM users WHERE growth_interests != '' AND growth_shared"
        )
    }
    away: dict[str, str] = {}
    # The nearest window wins. A hidden row counts whatever its kind, or "away"
    # tells the reader that it is PTO.
    for a in db.query(
        "SELECT person, visibility, starts_on, ends_on FROM absences"  # noqa: S608 - TEAM_SEES_DATES is a module constant
        f" WHERE (kind = 'pto' OR visibility <> 'workspace') AND ends_on >= ? AND {TEAM_SEES_DATES}"
        " ORDER BY starts_on, person",
        (today,),
    ):
        shown = "pto" if a["visibility"] == scope.WORKSPACE else "away"
        away.setdefault(a["person"], f"{shown} {a['starts_on']}..{a['ends_on']}")
    projection = []
    for p in people:
        total = current.get(p, 0) + percent
        projection.append(
            {
                "person": p,
                "current_percent": current.get(p, 0),
                "projected_percent": total,
                "overcommitted": total > 100,
                # display-only: the human weighs growth fit, no matching logic
                "growth_interests": interests.get(p, ""),
                # upcoming PTO is a staffing fact, not a veto - shown, not scored
                "upcoming_absence": away.get(p, ""),
            }
        )
    return {
        "request": {"id": req["id"], "title": req["title"], "score": req["score"]},
        "assumed_percent": percent,
        "projection": projection,
        "conflicts": [p for p in projection if p["overcommitted"]],
    }
