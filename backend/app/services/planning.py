"""The Monday planning cockpit: one read, in meeting order.

Composition only. Every number here already has a home; this module owns the
ORDER. Nothing is computed twice and no new write path exists - a cockpit
that could write would be a sixth place to change a task.

Order is the meeting's order, and it is load-bearing: how last week went
(kept-%, carryover) comes before what this week already holds, which comes
before the weeks ahead, what wants in, what has gone stale, and the one write
the meeting ends with. Reversed, the manager commits the week before seeing
whether the last one landed, which is the mistake the ritual exists to
prevent.

The numbers a reader sees are the CARD TITLES in frontend/app/planning/
page.tsx, not a list here - two numberings of one order drift apart, and a
reader cross-referencing them lands on the wrong card.
"""

from datetime import timedelta

from .. import db
from . import collab, intake, portfolio, promises, scope, stakeholders, weekly, work

# How many direct-waiter leaders get the full walk. It bounds the queries that
# this page runs.
_TOP_CANDIDATES = 5


def cockpit(viewer: scope.Viewer = scope.NOBODY, *, ahead_weeks: int = 6) -> dict:
    """Everything the Monday ritual reads, in the order it is read.

    `viewer` reaches every scoped read, so the cockpit shows exactly what its
    caller may see - a manager without a crew's membership does not learn that
    crew's work exists by opening this page.
    """
    # week_view takes no viewer: the commitment line is the team's shared plan,
    # at the workspace tier.
    week = weekly.week_view()
    last = weekly.week_view(weekly.current_week(-1))
    flow = portfolio.flow_metrics()
    # Computed once: the delta below reads the same list.
    health = portfolio.engagement_health(viewer)
    return {
        # Carryover shows what a kept-% cannot: the tasks that roll forward.
        "last_week": {
            "week": last["week"],
            "committed": last["committed"],
            "done": last["done"],
            "kept_percent": last["kept_percent"],
            "carryover": [
                {"id": t["id"], "title": t["title"], "assignee": t["assignee"]}
                for t in last["tasks"]
                if t["status"] != "done"
            ],
        },
        "week": week,
        "interrupts": flow["interrupts"],
        "capacity_ahead": portfolio.capacity_ahead(ahead_weeks, viewer),
        "conflicts": portfolio.allocation_conflicts(viewer),
        # "scored" too: a score is not a disposition, so the request still
        # waits (services/intake.py).
        "intake": [
            r for r in intake.list_requests(viewer=viewer) if r["status"] in ("submitted", "scored")
        ],
        "stale_decisions": collab.list_decisions(status="stale", viewer=viewer),
        "stakeholders": stakeholders.open_threads(viewer),
        "awaiting": promises.list_promises(status="open", viewer=viewer, direction="received"),
        "health": health,
        # Seven days back, as the page's heading claims. The default of
        # health_changes is yesterday. A row with no `from` is a first
        # observation, not a change (readout.py filters it too).
        #
        # A crew engagement never appears: adoption.snapshot_health records the
        # workspace tier alone, so there is no earlier color to compare.
        "health_changes": [
            c for c in portfolio.health_changes(health, db.today() - timedelta(days=7)) if c["from"]
        ],
        "top_unblocking_move": _top_unblocking_move(viewer),
        "today": db.today().isoformat(),
    }


def _top_unblocking_move(viewer: scope.Viewer) -> dict | None:
    """The open task that releases the most work, or None when nothing waits.

    Two steps, because the honest score is transitive and the transitive walk
    is expensive. Step one ranks every candidate by its DIRECT waiter count in
    a single GROUP BY. Step two walks only the shortlist. Scoring every
    candidate cost two queries each - 602 on a workspace with 300 edges, each
    one its own round trip (services/scope.py records that the round trip
    costs far more than the SELECT it carries), on a page
    whose own docstring promises it computes nothing twice.

    The shortlist can be wrong in one direction: a task with few direct
    waiters but a long chain behind them can outrank one with many direct
    waiters and none. Bounded and occasionally second-best beats unbounded on
    the page a manager opens every Monday.
    """
    frag, vp = scope.visible_filter(viewer, "tasks", alias="t")
    # The waiters are scoped too. Otherwise the rank counts tasks that this
    # reader cannot see.
    wfrag, wp = scope.visible_filter(viewer, "tasks", alias="w")
    ranked = db.query(
        f"SELECT t.id, t.title, t.assignee, COUNT(*) AS direct"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" FROM tasks t JOIN tasks w ON w.waiting_on_type = 'task'"
        f" AND w.waiting_on_id = t.id AND w.status NOT IN ('done', 'void') AND {wfrag}"
        f" WHERE t.status NOT IN ('done', 'void') AND {frag}"
        " GROUP BY t.id ORDER BY direct DESC, t.id LIMIT ?",
        (*wp, *vp, _TOP_CANDIDATES),
    )
    best: dict | None = None
    for t in ranked:
        got = work.downstream(t["id"], viewer)
        if got["unblocks_total"] and (best is None or got["unblocks_total"] > best["unblocks"]):
            best = {
                "id": t["id"],
                "title": t["title"],
                "assignee": t["assignee"],
                "unblocks": got["unblocks_total"],
                # On a cut walk the total is a floor, and the page must say so.
                "depth_capped": got["depth_capped"],
            }
    return best
