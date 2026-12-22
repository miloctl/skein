"""Exec readout: curated executive projection - never a raw table dump.
Lives outside portfolio.py so portfolio and insights never import each other;
this module is the one place that composes both."""

from datetime import date, timedelta
from pathlib import Path

from .. import config, db
from . import artifact_files, wording
from .insights import digest_findings
from .portfolio import allocation_conflicts, engagement_health, flow_metrics, health_changes
from .pulse import season
from .scope import WORKSPACE_ONLY
from .wording import count


def _wip_summary(tasks: int, people: int) -> str:
    """Team totals for a forwardable artifact - see the call site for why the
    names do not travel. Takes the COUNTS, not the per-person list: this
    module asks flow_metrics for the aggregated shape, so wip_by_person is
    empty here by design. Sentence-form counts agree with their nouns
    (CLAUDE.md wording): "1 task across 1 person", "4 tasks across 2 people"."""
    if not people:
        return "none in progress"
    return (
        f"{tasks} task{'' if tasks == 1 else 's'} in progress"
        f" across {people} {'person' if people == 1 else 'people'}"
    )


def exec_readout(*, actor: str = "system") -> dict:
    """Written as a markdown artifact so it can be forwarded as-is."""
    # No names here or in flow_metrics below: this markdown is built to be
    # forwarded (portfolio.engagement_health states the rule).
    health = engagement_health(name_assignees=False)
    conflicts = allocation_conflicts()
    flow = flow_metrics(name_people=False)
    s = season()
    shipped = db.query(
        f"SELECT name, closed_at FROM engagements WHERE status = 'closed' AND {WORKSPACE_ONLY}"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
        " AND closed_at >= ? ORDER BY closed_at DESC",
        (s["start_ts"],),  # a timestamp column - services/pulse.py::season
    )
    due_soon = db.query(
        # Only what the team owes: this heading leaves the team.
        f"SELECT * FROM promises WHERE status = 'open' AND audience = 'external'"  # noqa: S608 - scope filters emit only bound marks
        f" AND direction = 'given' AND {WORKSPACE_ONLY}"
        " AND due_date IS NOT NULL AND due_date <= ? ORDER BY due_date",
        ((db.today() + timedelta(days=14)).isoformat(),),
    )
    escalated = db.query(
        f"SELECT * FROM blockers WHERE status = 'escalated' AND {WORKSPACE_ONLY}"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
    )

    dot = {"red": "🔴", "yellow": "🟡", "green": "🟢"}
    lines = [f"# Exec readout - {db.today().isoformat()} ({s['label']})", ""]
    lines.append("## Engagements")
    for h in health:
        lines.append(
            f"- {dot[h['health']]} **{wording.quoted(h['name'])}** ({h['status']}, lead: {h['lead'] or 'unset'})"
        )
        for r in h["receipts"][:3]:
            lines.append(f"  - {r}")
    if not health:
        lines.append("- none active")

    # The day the previous readout covered. health_changes defaults to
    # yesterday, which hides a change from earlier in the week. Today's own
    # readout is not the previous one: this one replaces it.
    prior = db.query_one(
        "SELECT created_at FROM artifacts WHERE kind = 'readout' AND created_at < ?"
        " ORDER BY created_at DESC LIMIT 1",
        (db.local_midnight_utc(db.today()),),
    )
    # local_day, never [:10]: health_snapshots.day is the team day. Sliced, a
    # late evening readout west of UTC compares with a later snapshot and the
    # section vanishes.
    since = date.fromisoformat(db.local_day(prior["created_at"])) if prior else None
    # A first observation is not a change. Filtered before the heading, or the
    # heading prints with nothing under it.
    moved = [m for m in health_changes(health, since) if m["from"]]
    if moved:
        lines += [
            "",
            # The word must match the window that health_changes used.
            f"## What changed since {since.isoformat() if since else 'yesterday'}",
        ]
        for m in moved:
            lines.append(
                f"- {dot[m['to']]} **{wording.quoted(m['name'])}**: {m['from']} → {m['to']}"
            )

    lines += ["", "## Shipped this season"]
    # The team's day: closed_at is UTC.
    lines += [
        f"- {wording.quoted(r['name'])} ({db.local_day(r['closed_at'])})" for r in shipped
    ] or ["- none yet"]
    lines += ["", "## Top risks"]
    risk_lines = [
        f"- Escalated blocker #{b['id']}: {wording.quoted(b['title'])}" for b in escalated
    ]
    risk_lines += [f"- {c['person']} at {c['total_percent']}% ({c['detail']})" for c in conflicts]
    lines += risk_lines or ["- none flagged"]
    findings = digest_findings()
    if findings:
        lines += ["", "## This week's findings"]
        lines += [f"- [{f['severity']}] {wording.flatten(f['message'])}" for f in findings]
    lines += ["", "## External promises due in 14 days"]
    lines += [
        f"- {c['due_date']}: {wording.quoted(c['promise'])} (to {c['to_whom'] or 'unspecified'})"
        for c in due_soon
    ] or ["- none recorded"]
    ct = flow["cycle_time"]
    lines += [
        "",
        "## Flow",
        f"- {count(ct['tasks_done'], 'task')} done in 8 weeks"
        + (
            f", median cycle {ct['median_days']}d, avg {ct['avg_days']}d"
            if ct["tasks_done"]
            else ""
        ),
        # Totals, never names: a forwarded document must not judge a person's
        # past work. /portfolio keeps the per-person list.
        "- WIP: " + _wip_summary(flow["wip_total"], flow["wip_people"]),
    ]
    markdown = "\n".join(lines)

    day = db.today().isoformat()
    title = f"Exec readout {day}"
    logical = Path(config.DATA_DIR) / "artifacts" / "portfolio" / f"{day}-exec-readout.md"
    with db.transaction():
        db.name_lock(db.LOCK_ARTIFACT, f"readout:{day}")
        existing = db.query_one(
            "SELECT id, path FROM artifacts WHERE kind = 'readout' AND title = ?"
            " ORDER BY id LIMIT 1",
            (title,),
        )
        path = artifact_files.unique_revision(logical)
        content_sha256 = artifact_files.publish(
            path,
            markdown.encode("utf-8"),
            old=Path(existing["path"]) if existing else None,
        )
        if existing:
            aid = existing["id"]
            db.execute(
                "UPDATE artifacts SET path = ?, content_sha256 = ?, created_by = ?,"
                " created_at = ? WHERE id = ?",
                (str(path), content_sha256, actor, db.now(), aid),
            )
        else:
            aid = db.execute(
                "INSERT INTO artifacts"
                " (engagement_id, kind, title, path, created_by, created_at, content_sha256)"
                " VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
                (None, "readout", title, str(path), actor, db.now(), content_sha256),
            )
        db.log_activity(actor, "exec_readout", f"artifact #{aid}")
        return {"artifact_id": aid, "path": str(path), "markdown": markdown}
