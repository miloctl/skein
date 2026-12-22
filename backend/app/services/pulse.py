"""Team pulse: healthy game mechanics, team-scoped only. Deterministic SQL -
no leaderboards, no individual scores. Seasons are 6-week buckets so nothing
accrues forever."""

from datetime import date, timedelta

from .. import db
from .scope import WORKSPACE_ONLY

SEASON_EPOCH = date(2026, 1, 5)  # a Monday; seasons are 6-week buckets from here
SEASON_DAYS = 42


def season() -> dict:
    days = (db.today() - SEASON_EPOCH).days
    n = days // SEASON_DAYS
    start = SEASON_EPOCH + timedelta(days=n * SEASON_DAYS)
    end = start + timedelta(days=SEASON_DAYS - 1)
    return {
        "label": f"{start.year}·S{n + 1}",
        "start": start.isoformat(),
        "end": end.isoformat(),
        # The same boundary as an instant, for the timestamp columns.
        "start_ts": db.local_midnight_utc(start),
        "days_left": (end - db.today()).days,
    }


def standup_chain() -> dict:
    """Consecutive weekdays where every participating human posted a standup.
    One shared number - the team holds the chain together.

    Roster = active humans who posted at least one standup in the last 30 days.
    This keeps 'anonymous' rows, typo'd X-User names, and service accounts from
    zeroing the chain forever - you join the chain by playing."""
    cutoff = db.local_midnight_utc(db.today() - timedelta(days=30))
    humans = [
        u["name"]
        for u in db.query(
            "SELECT u.name FROM users u WHERE u.kind = 'human' AND u.active = 1"  # noqa: S608 - WORKSPACE_ONLY is a scope constant
            " AND u.name != 'anonymous'"
            " AND EXISTS (SELECT 1 FROM standups s WHERE s.author = u.name"
            f"             AND s.{WORKSPACE_ONLY} AND s.created_at >= ?)",
            (cutoff,),
        )
    ]
    if not humans:
        return {"chain": 0, "humans": 0}
    # 130 days covers the 90 steps of the loop and its weekend rewind.
    lookback = db.local_midnight_utc(db.today() - timedelta(days=130))
    by_day: dict[str, set[str]] = {}
    for r in db.query(
        f"SELECT created_at, author FROM standups WHERE {WORKSPACE_ONLY} AND created_at >= ?",  # noqa: S608 - scope constant
        (lookback,),
    ):
        by_day.setdefault(db.local_day(r["created_at"]), set()).add(r["author"])
    chain = 0
    day = db.today()
    if day.weekday() >= 5:
        day -= timedelta(days=day.weekday() - 4)
    for _ in range(90):
        if day.weekday() < 5:
            authors = by_day.get(day.isoformat(), set())
            if not set(humans) <= authors:
                # today doesn't break the chain until it's over
                if day == db.today():
                    day -= timedelta(days=1)
                    continue
                break
            chain += 1
        day -= timedelta(days=1)
    return {"chain": chain, "humans": len(humans)}


def blocker_speedrun() -> list[dict]:
    """Average + best clear time per impact tier, this season. Raising blockers
    is scoring, not failing - only clear times are shown, never who."""
    start = season()["start_ts"]  # a timestamp column - see season()
    rows = db.query(
        "SELECT impact,"  # noqa: S608 - WORKSPACE_ONLY is a scope constant
        " COUNT(*) AS cleared,"
        " ROUND(AVG((EXTRACT(epoch FROM resolved_at::timestamptz - created_at::timestamptz) / 86400.0) * 24)::numeric, 1)"
        " AS avg_hours,"
        " ROUND(MIN((EXTRACT(epoch FROM resolved_at::timestamptz - created_at::timestamptz) / 86400.0) * 24)::numeric, 1)"
        " AS best_hours"
        # A row resolved before it was raised is a data fault, and it averages
        # in as a negative clear time.
        f" FROM blockers WHERE {WORKSPACE_ONLY} AND status = 'resolved' AND resolved_at >= ?"
        " AND resolved_at >= created_at"
        " GROUP BY impact"
        " ORDER BY CASE impact WHEN 'critical' THEN 0 WHEN 'high' THEN 1"
        " WHEN 'medium' THEN 2 ELSE 3 END",
        (start,),
    )
    return rows


def pulse() -> dict:
    # One strip for every reader, so each count reads the workspace tier.
    s = season()
    open_blockers = db.query_one(
        f"SELECT COUNT(*) AS n FROM blockers WHERE {WORKSPACE_ONLY} AND status != 'resolved'"  # noqa: S608 - scope constant
    )
    spotted = db.query_one(
        f"SELECT COUNT(*) AS n FROM blockers WHERE {WORKSPACE_ONLY} AND created_at >= ?",  # noqa: S608 - scope constant
        (s["start_ts"],),
    )
    lessons = db.query_one(
        f"SELECT COUNT(*) AS n FROM lessons WHERE {WORKSPACE_ONLY} AND created_at >= ?",  # noqa: S608 - scope constant
        (s["start_ts"],),
    )
    shipped = db.query_one(
        f"SELECT COUNT(*) AS n FROM engagements WHERE {WORKSPACE_ONLY}"  # noqa: S608 - scope constant
        " AND status = 'closed' AND closed_at >= ?",
        (s["start_ts"],),
    )
    milestones_shipped = db.query_one(
        f"SELECT COUNT(*) AS n FROM milestones WHERE {WORKSPACE_ONLY} AND status = 'done'"  # noqa: S608 - scope constant
        " AND completed_at IS NOT NULL AND completed_at >= ?",
        (s["start_ts"],),
    )
    return {
        "season": s,
        "standup_chain": standup_chain(),
        "blocker_speedrun": blocker_speedrun(),
        "season_totals": {
            "blockers_spotted": spotted["n"] if spotted else 0,
            "blockers_open": open_blockers["n"] if open_blockers else 0,
            "lessons_recorded": lessons["n"] if lessons else 0,
            "engagements_shipped": shipped["n"] if shipped else 0,
            "milestones_shipped": milestones_shipped["n"] if milestones_shipped else 0,
        },
    }
