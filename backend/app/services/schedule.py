"""Team calendar services."""

import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

from .. import config, db
from . import policy_context, scope
from .scope import WORKSPACE_ONLY

DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ].*)?$")


def _canon(label: str, value: str) -> str:
    # Stored as YYYY-MM-DDTHH:MM in UTC: the ICS builder and every text
    # comparison need that one shape.
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"{label} must be an ISO timestamp (for example 2026-07-24T15:00)"
        ) from None
    # A year under 1000 is stored unpadded, and one past 9999 overflows.
    # db.local_wall then refuses the row, and every event list answers 400.
    if not 1000 <= dt.year <= 9000:
        raise ValueError(f"{label} must be in a year from 1000 to 9000")
    if len(value) == 10:
        return value  # date-only stays a date: an all-day VEVENT, not midnight
    # No offset means the team's clock: the calendar form, the playbooks and
    # the agent tools send local time.
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=config.TZ)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M")


def _check_span(starts_at: str, ends_at: str) -> None:
    # An ICS client drops or misplaces an event whose end precedes its start or
    # is of the other kind.
    if ends_at and (len(ends_at) != len(starts_at) or ends_at <= starts_at):
        raise ValueError("ends_at must be after starts_at, and of the same kind (date or time)")


def _check_engagement(engagement_id: int, actor: str, *, tier: str, crew_id: int | None) -> None:
    # Filtered, so a hidden engagement reads like an absent one.
    efrag, ep = scope.visible_filter(scope.Viewer.for_actor(actor), "engagements")
    engagement = db.query_one(
        f"SELECT visibility, crew_id FROM engagements WHERE id = ? AND {efrag}",  # noqa: S608 - scope.visible_filter emits only bound marks
        (engagement_id, *ep),
    )
    if engagement is None:
        raise ValueError(scope.missing_text("engagements", engagement_id))
    # Every policy reader drops an event whose engagement it cannot read, so a
    # narrower engagement hides the event from its own readers.
    scope.assert_relationship_contains(
        engagement["visibility"], engagement["crew_id"], tier, crew_id, child_label="event"
    )


def schedule_event(
    title: str,
    starts_at: str,
    ends_at: str = "",
    description: str = "",
    attendees: str = "",
    agenda: str = "",
    engagement_id: int = 0,
    *,
    actor: str = "system",
    origin: str = "human",
    visibility: str = scope.WORKSPACE,
    crew_id: int = 0,
) -> dict:
    if not title.strip():
        raise ValueError("event title is required")
    starts_at = _canon("starts_at", starts_at)
    ends_at = _canon("ends_at", ends_at) if ends_at else ""
    _check_span(starts_at, ends_at)
    from .search import index_record

    with db.transaction():
        tier, crew = scope.resolve_write(visibility, crew_id, actor=actor)
        if engagement_id:
            _check_engagement(engagement_id, actor, tier=tier, crew_id=crew)
        eid = db.execute(
            "INSERT INTO events (title, description, starts_at, ends_at, attendees,"
            " agenda, engagement_id, origin, created_by, created_at, visibility, crew_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " RETURNING id",
            (
                title,
                description,
                starts_at,
                ends_at or None,
                attendees,
                agenda,
                engagement_id or None,
                origin,
                actor,
                db.now(),
                tier,
                crew,
            ),
        )
        index_record("event", eid, title, f"{description} {attendees} {starts_at}")
        db.log_activity(
            actor, "schedule_event", scope.detail(tier, f"#{eid}", f"{title} @ {starts_at}")
        )
    return {"id": eid, "title": title, "starts_at": starts_at}


def update_event(
    event_id: int,
    title: str = "",
    starts_at: str = "",
    ends_at: str = "",
    description: str = "",
    attendees: str = "",
    agenda: str = "",
    engagement_id: int = 0,
    *,
    actor: str = "system",
    origin: str = "human",
) -> dict:
    """Change or reschedule an event. An empty field is unchanged, and "-"
    clears ends_at, description, attendees or agenda. engagement_id 0 is
    unchanged and a negative one unlinks.

    No visibility: an update never changes a tier (policy_context.py, the
    note above `for_change`'s classification), and an event that narrowed
    would leave the rows linked to it wider than it.
    """
    from .search import index_record

    with db.transaction():
        # Held before the read: the span check below uses the stored half of
        # the times.
        row = db.query_one("SELECT * FROM events WHERE id = ? FOR UPDATE", (event_id,))
        if not row:
            raise scope.missing("events", event_id)
        scope.assert_editable("events", row, actor, verb="update")
        fields: dict = {}
        if title:
            if not title.strip():
                raise ValueError("event title is required")
            fields["title"] = title
        if starts_at or ends_at:
            start = _canon("starts_at", starts_at) if starts_at else row["starts_at"]
            if ends_at == "-":
                end = ""
            elif ends_at:
                end = _canon("ends_at", ends_at)
            else:
                end = row["ends_at"] or ""
            _check_span(start, end)
            if starts_at:
                fields["starts_at"] = start
            if ends_at:
                fields["ends_at"] = end or None
        for name, value in (
            ("description", description),
            ("attendees", attendees),
            ("agenda", agenda),
        ):
            if value:
                fields[name] = "" if value == "-" else value
        if engagement_id:
            if engagement_id > 0:
                _check_engagement(
                    engagement_id, actor, tier=row["visibility"], crew_id=row["crew_id"]
                )
            fields["engagement_id"] = engagement_id if engagement_id > 0 else None
        if not fields:
            raise ValueError("nothing to update")
        sets = ", ".join(f"{k} = ?" for k in fields)
        db.execute(
            f"UPDATE events SET {sets} WHERE id = ?",  # noqa: S608 - keys come from the fixed names above
            (*fields.values(), event_id),
        )
        new = {**row, **fields}
        index_record(
            "event",
            event_id,
            new["title"],
            f"{new['description']} {new['attendees']} {new['starts_at']}",
        )
        # The field names only: the ledger outlives the event.
        db.log_activity(
            actor,
            "update_event",
            scope.detail(row["visibility"], f"#{event_id}", " ".join(fields)),
        )
    return {"id": event_id, "updated": list(fields)}


# The kinds the capture grammar files (services/capture.py::PATTERNS). A new
# kind needs the event_id column (044_event_links.sql) and an entry in
# sharing._PARENTS, or its row shares to the roster while its meeting stays
# narrower.
LINKED = {
    "note": ("notes", "topic"),
    "task": ("tasks", "title"),
    "decision": ("decisions", "title"),
    "question": ("questions", "question"),
    "blocker": ("blockers", "title"),
    "promise": ("promises", "promise"),
    "intake": ("intake_requests", "title"),
}
# a void task leaves every list (work.py), this one included
_LINKED_LIVE = {"task": " AND status <> 'void'"}
EVENT_ITEMS_LIMIT = 100


def _linked_table(kind: str) -> str:
    if kind not in LINKED:
        raise ValueError(f"kind must be one of: {', '.join(LINKED)}")
    return LINKED[kind][0]


def check_event_link(
    event_id: int, *, actor: str, tier: str, crew_id: int | None, label: str
) -> None:
    """Refuse a link to an event the writer cannot read, or to one narrower
    than the row: every reader of the row reads its event_id, and a private
    meeting's sequential id is data (scope.relationship_contains).

    The probe holds the event FOR KEY SHARE, so a concurrent cancel waits for
    this transaction. Unheld, the cancel commits between the probe and the
    insert, and the foreign key turns the caller's write into a 500.
    """
    frag, vp = scope.visible_filter(scope.Viewer.for_actor(actor), "events")
    event = db.query_one(
        f"SELECT visibility, crew_id FROM events WHERE id = ? AND {frag} FOR KEY SHARE",  # noqa: S608 - scope.visible_filter emits only bound marks
        (event_id, *vp),
    )
    if event is None:
        raise ValueError(scope.missing_text("events", event_id))
    scope.assert_relationship_contains(
        event["visibility"], event["crew_id"], tier, crew_id, child_label=label
    )


def link_item(event_id: int, kind: str, item_id: int, *, actor: str = "system") -> dict:
    """Record that an existing row came out of a meeting."""
    table = _linked_table(kind)
    with db.transaction():
        # The event, then the row: review.approve_change holds them in that
        # order, and the reverse deadlocks with it.
        policy_context.hold_resource("event", event_id)
        row = db.query_one(f"SELECT * FROM {table} WHERE id = ? FOR UPDATE", (item_id,))  # noqa: S608 - table from LINKED
        if not row:
            raise scope.missing(table, item_id)
        scope.assert_editable(table, row, actor, verb="link")
        check_event_link(
            event_id, actor=actor, tier=row["visibility"], crew_id=row["crew_id"], label=kind
        )
        db.execute(f"UPDATE {table} SET event_id = ? WHERE id = ?", (event_id, item_id))  # noqa: S608 - table from LINKED
        db.log_activity(
            actor,
            "link_event",
            scope.detail(row["visibility"], f"{kind} #{item_id}", f"to event #{event_id}"),
        )
    return {"event_id": event_id, "kind": kind, "id": item_id}


def unlink_item(event_id: int, kind: str, item_id: int, *, actor: str = "system") -> dict:
    table = _linked_table(kind)
    with db.transaction():
        row = db.query_one(f"SELECT * FROM {table} WHERE id = ? FOR UPDATE", (item_id,))  # noqa: S608 - table from LINKED
        if not row:
            raise scope.missing(table, item_id)
        scope.assert_editable(table, row, actor, verb="unlink")
        if int(row.get("event_id") or 0) != event_id:
            raise ValueError("This record is not linked to this meeting.")
        db.execute(f"UPDATE {table} SET event_id = NULL WHERE id = ?", (item_id,))  # noqa: S608 - table from LINKED
        db.log_activity(
            actor,
            "unlink_event",
            scope.detail(row["visibility"], f"{kind} #{item_id}", f"from event #{event_id}"),
        )
    return {"event_id": event_id, "kind": kind, "id": item_id, "unlinked": True}


def event_items(
    event_id: int,
    viewer: scope.Viewer = scope.NOBODY,
    *,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
) -> dict[str, list[dict]]:
    """What came out of one meeting, each kind at the viewer's own tier and
    through the workplace policy, as engagement_brief.brief reads the rows
    under an engagement."""
    if get_event(event_id, viewer) is None:
        raise scope.missing("events", event_id)
    out: dict[str, list[dict]] = {}
    for kind, (table, title) in LINKED.items():
        frag, vp = scope.visible_filter(viewer, table)
        rows = db.query(
            f"SELECT id, {title} AS title, visibility, crew_id FROM {table}"  # noqa: S608 - table and column from LINKED, scope.visible_filter emits only bound marks
            f" WHERE event_id = ? AND {frag}{_LINKED_LIVE.get(kind, '')} ORDER BY id LIMIT ?",
            (event_id, *vp, EVENT_ITEMS_LIMIT),
        )
        out[kind] = policy_context.filter_resource_rows(kind, rows, viewer, resource_filter)
    return out


def linked_counts(
    event_ids: list[int],
    viewer: scope.Viewer = scope.NOBODY,
    *,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
) -> dict[int, int]:
    """{event id: rows that came out of it}, counting only rows the viewer
    can read and the policy permits. A count that includes a hidden row tells
    the reader that row exists."""
    if not event_ids:
        return {}
    marks = ",".join("?" for _ in event_ids)
    parts, params = [], []
    for kind, (table, _title) in LINKED.items():
        frag, vp = scope.visible_filter(viewer, table)
        parts.append(
            f"SELECT '{kind}' AS kind, id, event_id FROM {table}"  # noqa: S608 - kind and table from LINKED, scope.visible_filter emits only bound marks
            f" WHERE event_id IN ({marks}) AND {frag}{_LINKED_LIVE.get(kind, '')}"
        )
        params += [*event_ids, *vp]
    rows = db.query(
        f"SELECT kind, id, event_id FROM ({' UNION ALL '.join(parts)}) linked LIMIT ?",  # noqa: S608 - kinds and tables from LINKED, scope.visible_filter emits only bound marks
        (*params, len(event_ids) * EVENT_ITEMS_LIMIT),
    )
    counts: dict[int, int] = {}
    for kind in LINKED:
        of_kind = [r for r in rows if r["kind"] == kind]
        for r in policy_context.filter_resource_rows(kind, of_kind, viewer, resource_filter):
            counts[int(r["event_id"])] = counts.get(int(r["event_id"]), 0) + 1
    return counts


def list_events(
    from_date: str = "", limit: int = 50, viewer: scope.Viewer = scope.NOBODY
) -> list[dict]:
    if from_date:
        # A text comparison with a malformed value returns [], which reads as
        # "no events".
        head = from_date[:10]
        if not DATE_PREFIX_RE.match(from_date):
            raise ValueError("from_date must be YYYY-MM-DD or an ISO timestamp")
        try:
            date.fromisoformat(head)
            if len(from_date) > 10:
                parsed = datetime.fromisoformat(from_date)
                if parsed.tzinfo is not None:
                    # The stored form carries no offset, and the comparison is
                    # text.
                    raise ValueError(
                        "from_date must not carry a time zone offset. Give the team's local time."
                    )
        except ValueError as exc:
            raise ValueError(
                str(exc)
                if "offset" in str(exc)
                else "from_date must be a real date (YYYY-MM-DD) or ISO timestamp"
            ) from exc
    frag, vp = scope.visible_filter(viewer, "events")
    if from_date:
        # starts_at is UTC with a time, and the team's own date without one.
        start = _canon("from_date", from_date)
        if len(start) == 10:
            start = db.local_event_window(date.fromisoformat(start))[0]
        rows = db.query(
            f"SELECT * FROM events WHERE {frag}"  # noqa: S608 - scope.visible_filter emits only bound marks
            " AND starts_at >= CASE WHEN length(starts_at) > 10 THEN ? ELSE ? END"
            " ORDER BY starts_at LIMIT ?",
            (*vp, start, from_date[:10], limit),
        )
    else:
        rows = db.query(
            f"SELECT * FROM events WHERE {frag} ORDER BY starts_at LIMIT ?",  # noqa: S608 - scope.visible_filter emits only bound marks
            (*vp, limit),
        )
    return [with_local(r) for r in rows]


def with_local(row: dict) -> dict:
    """An event row plus its times on the team clock, the shape a person
    typed. starts_at stays UTC for anything that compares or converts."""
    return {
        **row,
        "starts_local": db.local_wall(row["starts_at"]),
        "ends_local": db.local_wall(row["ends_at"]) if row.get("ends_at") else None,
    }


# Six weeks, the largest month grid.
CALENDAR_MAX_DAYS = 42
# Per kind. The query asks for one row more, and a kind that returns it is
# named in `truncated`.
CALENDAR_LIMIT = 500

# Rows written before schedule_event checked the end can hold one before the
# start or of the other kind. NULL falls back to the start.
_DRAWN_END = (
    "(CASE WHEN length(ends_at) = length(starts_at) AND ends_at > starts_at THEN ends_at END)"
)


def calendar_range(
    start: str,
    end: str,
    viewer: scope.Viewer = scope.NOBODY,
    *,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
    assignee: str = "",
) -> dict:
    """Everything with a date between two team days, inclusive: events, open
    task, milestone and promise due dates, and time away.

    `assignee` narrows tasks to one person, for "only my tasks".
    """
    from .absences import TEAM_SEES_DATES

    for label, value in (("start", start), ("end", end)):
        if not value:
            raise ValueError(f"{label} is required (YYYY-MM-DD)")
        db.validate_date(label, value, allow_clear=False)
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if last < first:
        raise ValueError("end must be on or after start")
    if (last - first).days >= CALENDAR_MAX_DAYS:
        raise ValueError(f"a calendar range covers at most {CALENDAR_MAX_DAYS} days")
    win_start = db.local_event_window(first)[0]
    win_end = db.local_event_window(last)[1]
    truncated: list[str] = []

    def capped(kind: str, rows: list[dict]) -> list[dict]:
        if len(rows) > CALENDAR_LIMIT:
            truncated.append(kind)
            return rows[:CALENDAR_LIMIT]
        return rows

    def permitted(entity: str, rows: list[dict]) -> list[dict]:
        return policy_context.filter_resource_rows(entity, rows, viewer, resource_filter)

    # Overlap, not start-in-window: a meeting that runs into the range belongs
    # on the grid. An all-day end is exclusive, as in the ICS feed (RFC 5545).
    #
    # shortcut: `starts_at < ?` has no lower bound, so this reads every event
    # before the window end, if events reach six figures, add a span cap or a
    # range index.
    frag, vp = scope.visible_filter(viewer, "events")
    events = db.query(
        f"SELECT * FROM events WHERE {frag} AND ("  # noqa: S608 - scope.visible_filter emits only bound marks
        f"(length(starts_at) > 10 AND starts_at < ? AND COALESCE({_DRAWN_END} > ?, starts_at >= ?))"
        f" OR (length(starts_at) = 10 AND starts_at <= ? AND COALESCE({_DRAWN_END} > ?, starts_at >= ?))"
        ") ORDER BY starts_at, id LIMIT ?",
        (*vp, win_end, win_start, win_start, end, start, start, CALENDAR_LIMIT + 1),
    )
    frag, vp = scope.visible_filter(viewer, "tasks")
    mine = " AND assignee = ?" if assignee else ""
    tasks = db.query(
        # The link ids stay out: work.redact_task_relationships hides them per
        # reader, and this read does not call it.
        "SELECT id, title, due_date, assignee, status, priority, visibility, crew_id"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" FROM tasks WHERE status NOT IN ('done', 'void') AND due_date >= ? AND due_date <= ?"
        f" AND {frag}{mine} ORDER BY due_date, id LIMIT ?",
        (start, end, *vp, *([assignee] if assignee else []), CALENDAR_LIMIT + 1),
    )
    frag, vp = scope.visible_filter(viewer, "milestones")
    milestones = db.query(
        "SELECT id, title, due_date, status, owner, visibility, crew_id FROM milestones"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" WHERE status != 'done' AND due_date >= ? AND due_date <= ? AND {frag}"
        " ORDER BY due_date, id LIMIT ?",
        (start, end, *vp, CALENDAR_LIMIT + 1),
    )
    frag, vp = scope.visible_filter(viewer, "promises")
    promises = db.query(
        "SELECT id, promise, to_whom, due_date, direction, visibility, crew_id FROM promises"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" WHERE status = 'open' AND due_date >= ? AND due_date <= ? AND {frag}"
        " ORDER BY due_date, id LIMIT ?",
        (start, end, *vp, CALENDAR_LIMIT + 1),
    )
    # Another person's past window judges them (docs/INSIGHTS.md, the
    # anti-surveillance rule), so it shows only from today on. Your own shows
    # at any date.
    today = db.today().isoformat()
    frag, vp = scope.visible_filter(viewer, "absences")
    readable = db.query(
        "SELECT id, person, kind, starts_on, ends_on, note, visibility, crew_id FROM absences"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" WHERE starts_on <= ? AND ends_on >= ? AND {frag} AND (person = ? OR ends_on >= ?)"
        " ORDER BY starts_on, person LIMIT ?",
        (end, start, *vp, viewer.name, today, CALENDAR_LIMIT + 1),
    )
    # Windows the viewer cannot read but whose dates the owner shared, masked
    # as portfolio.capacity_ahead masks them: the kind reads "away", and the
    # note and the row id stay out.
    shared = capped(
        "time_away",
        db.query(
            "SELECT id, person, starts_on, ends_on, visibility, crew_id FROM absences"  # noqa: S608 - TEAM_SEES_DATES and scope.visible_filter emit only constants and bound marks
            f" WHERE starts_on <= ? AND ends_on >= ? AND {TEAM_SEES_DATES} AND NOT {frag}"
            " AND ends_on >= ? ORDER BY starts_on, person LIMIT ?",
            (end, start, *vp, today, CALENDAR_LIMIT + 1),
        ),
    )
    if resource_filter is not None:
        shared = [
            row
            for row in shared
            if resource_filter(
                "absence",
                int(row["id"]),
                {
                    "classification": str(row["visibility"]),
                    "crew_id": str(row["crew_id"] or ""),
                    "project_type": "",
                },
            )
        ]
    away = capped(
        "time_away",
        permitted("absence", capped("time_away", readable))
        + [
            {
                "person": r["person"],
                "kind": "away",
                "starts_on": r["starts_on"],
                "ends_on": r["ends_on"],
            }
            for r in shared
        ],
    )
    # Capped before the policy filter: a filter that drops a few rows must not
    # hide that the query reached its LIMIT.
    return {
        "start": start,
        "end": end,
        "today": today,
        "events": [with_local(r) for r in permitted("event", capped("events", events))],
        "tasks": permitted("task", capped("tasks", tasks)),
        "milestones": permitted("milestone", capped("milestones", milestones)),
        "promises": permitted("promise", capped("promises", promises)),
        "time_away": away,
        "truncated": sorted(set(truncated)),
    }


def team_day_events(d: date) -> list[dict]:
    """Workspace events on team-day d. A date-only row sorts before every
    timestamp of its own day, so a window of timestamps alone drops it at and
    west of UTC, and admits tomorrow's all-day row in the west."""
    start, end = db.local_event_window(d)
    rows = db.query(
        f"SELECT * FROM events WHERE {WORKSPACE_ONLY}"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
        " AND ((length(starts_at) > 10 AND starts_at >= ? AND starts_at < ?) OR starts_at = ?)"
        " ORDER BY starts_at",
        (start, end, d.isoformat()),
    )
    return [with_local(r) for r in rows]


def get_event(event_id: int, viewer: scope.Viewer = scope.NOBODY) -> dict | None:
    """One event, or None. Exists so tools/schedule.py can name an event in a
    proposal summary without writing SQL - it was the only query in app/tools/,
    and the rule is that SQL lives here.

    Filtered, and the default viewer is NOBODY. tools/schedule.py puts the
    title straight into a pending_changes summary a reviewer reads, and that
    reviewer is not necessarily in the event's crew.
    """
    frag, vp = scope.visible_filter(viewer, "events")
    return db.query_one(
        f"SELECT * FROM events WHERE id = ? AND {frag}",  # noqa: S608 - scope.visible_filter emits only bound marks
        (event_id, *vp),
    )


def cancel_event(event_id: int, *, actor: str = "system", origin: str = "human") -> dict:
    from .search import deindex_record

    # One transaction, or the text of a cancelled event stays in the search
    # index and in every backup.
    with db.transaction():
        row = db.query_one("SELECT * FROM events WHERE id = ?", (event_id,))
        if not row:
            raise scope.missing("events", event_id)
        scope.assert_editable("events", row, actor, verb="cancel")
        db.execute("DELETE FROM events WHERE id = ?", (event_id,))
        deindex_record("event", event_id)  # search must never cite a cancelled event
        db.log_activity(
            actor, "cancel_event", scope.detail(row["visibility"], f"#{event_id}", row["title"])
        )
    return {"id": event_id, "cancelled": True}


def _ics_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\r", "\\n")
        .replace("\n", "\\n")
    )


def _ics_fold(line: str) -> str:
    """RFC 5545 3.1: a content line is at most 75 octets, and a longer one
    continues on the next line after one space. Split between characters,
    never inside a multi-byte one, or the client reads a broken sequence."""
    parts: list[str] = []
    chunk: list[str] = []
    size = 0
    for char in line:
        width = len(char.encode())
        # a continuation line spends one octet on its leading space
        if size + width > (75 if not parts else 74):
            parts.append("".join(chunk))
            chunk, size = [], 0
        chunk.append(char)
        size += width
    parts.append("".join(chunk))
    return "\r\n ".join(parts)


def _ics_dt(iso: str) -> str:
    """RFC 5545 DATE-TIME is exactly YYYYMMDDTHHMMSS - pad the seconds our
    API's own suggested format (2026-07-24T15:00) omits."""
    out = iso.replace("-", "").replace(":", "")[:15]
    if len(out) == 13:  # date + T + HHMM
        out += "00"
    return out


def _ics_dt_lines(prop: str, iso: str) -> list[str]:
    value = _ics_dt(iso)
    if re.fullmatch(r"\d{8}", value):
        return [f"{prop};VALUE=DATE:{value}"]
    if re.fullmatch(r"\d{8}T\d{6}", value):
        # Z: without it the time floats, and each client shows it in its own
        # zone.
        return [f"{prop}:{value}Z"]
    return []  # malformed stored timestamp: drop the property, not the feed


# Without a floor, the LIMIT fills the feed with the oldest events and new
# meetings stop appearing.
ICS_LOOKBACK_DAYS = 90


def ics_feed() -> str:
    """Events + open milestone/promise due dates as an iCalendar feed.
    Team-visible data only; keep the feed inside the trusted network (hosted
    calendar clients would mirror titles off-box - prefer local clients)."""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Skein//calendar//EN",
        "X-WR-CALNAME:Skein",
    ]
    # RFC 5545 requires DTSTAMP on every VEVENT: the moment this feed was made
    stamp = f"DTSTAMP:{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}Z"
    floor = (db.today() - timedelta(days=ICS_LOOKBACK_DAYS)).isoformat()
    for e in db.query(
        f"SELECT * FROM events WHERE starts_at >= ? AND {WORKSPACE_ONLY}"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
        " ORDER BY starts_at LIMIT 500",
        (floor,),
    ):
        start = _ics_dt_lines("DTSTART", e["starts_at"])
        if not start:
            continue
        # The rows _DRAWN_END describes: leave DTEND out.
        end = e["ends_at"] or ""
        valid_end = len(end) == len(e["starts_at"]) and end > e["starts_at"]
        lines += [
            "BEGIN:VEVENT",
            f"UID:event-{e['id']}@skein",
            stamp,
            *start,
            *(_ics_dt_lines("DTEND", end) if valid_end else []),
            f"SUMMARY:{_ics_escape(e['title'])}",
            *([f"DESCRIPTION:{_ics_escape(e['description'])}"] if e["description"] else []),
            "END:VEVENT",
        ]
    for m in db.query(
        f"SELECT id, title, due_date FROM milestones WHERE {WORKSPACE_ONLY}"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
        " AND status != 'done' AND due_date IS NOT NULL ORDER BY due_date LIMIT 200"
    ):
        start = _ics_dt_lines("DTSTART", m["due_date"])
        if not start:  # a malformed stored date must not sink the whole feed
            continue
        lines += [
            "BEGIN:VEVENT",
            f"UID:milestone-{m['id']}@skein",
            stamp,
            *start,
            f"SUMMARY:{_ics_escape('due: ' + m['title'])}",
            "END:VEVENT",
        ]
    for c in db.query(
        f"SELECT id, promise, due_date, direction FROM promises WHERE {WORKSPACE_ONLY}"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
        " AND status = 'open' AND due_date IS NOT NULL ORDER BY due_date LIMIT 200"
    ):
        start = _ics_dt_lines("DTSTART", c["due_date"])
        if not start:
            continue
        lines += [
            "BEGIN:VEVENT",
            f"UID:promise-{c['id']}@skein",
            stamp,
            *start,
            # The word carries the direction: in a mail client, "promised:" on
            # a received promise reads as the reader's own.
            f"SUMMARY:{_ics_escape(('awaiting: ' if c['direction'] == 'received' else 'promised: ') + c['promise'][:80])}",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_ics_fold(line) for line in lines) + "\r\n"


# Hours, not days: a morning meeting is asked about the same afternoon.
OUTCOME_ASK_AFTER_HOURS = 4
# How far back My Day asks about a meeting.
OUTCOME_ASK_LOOKBACK_DAYS = 7
# Weeks without an outcome before a recurring meeting is a finding
# (insights.py), and the least number of meetings that finding needs.
OUTCOME_SILENT_WEEKS = 3


def record_outcome(event_id: int, outcome: str, *, actor: str = "system") -> dict:
    """Mark what came out of a meeting. `recorded` or `none` are BOTH answers
    - a meeting that produced nothing is a fact worth having, and the finding
    below counts exactly those."""
    if outcome not in ("recorded", "none"):
        raise ValueError("outcome must be 'recorded' or 'none'")
    row = db.query_one("SELECT * FROM events WHERE id = ?", (event_id,))
    if not row:
        raise scope.missing("events", event_id)
    scope.assert_editable("events", row, actor, verb="update")
    db.execute("UPDATE events SET outcome_status = ? WHERE id = ?", (outcome, event_id))
    db.log_activity(actor, "record_outcome", f"#{event_id} {outcome}")
    return {"id": event_id, "outcome_status": outcome}


def meetings_awaiting_outcome(viewer: scope.Viewer = scope.NOBODY) -> list[dict]:
    """Meetings that have finished and whose outcome nobody has recorded.

    The window opens OUTCOME_ASK_AFTER_HOURS after the start, not at it: a
    meeting is not over when it begins, and asking during it is noise.

    `starts_at` is naive UTC - `_canon` above stores
    `astimezone(UTC).replace(tzinfo=None)` - so the cutoff is naive UTC too. A
    bare `datetime.now()` is the HOST's clock, which is a different instant on
    any machine that is not on UTC: west of it the window opens hours late,
    and east of it the window opens during the meeting.
    """
    frag, vp = scope.visible_filter(viewer, "events")
    now = datetime.now(UTC)
    cutoff = (now - timedelta(hours=OUTCOME_ASK_AFTER_HOURS)).strftime("%Y-%m-%dT%H:%M")
    # A date-only row sorts before every timestamp of its own day, so an
    # all-day block passes the cutoff during the day it covers. The predicate
    # drops today OR LATER on the team's day, not only today: west of UTC the
    # UTC day turns first, and tomorrow's block passes too.
    today_local = db.today().isoformat()
    # The floor: outcome_status defaults to 'pending', so without it every past
    # meeting lands on My Day. `created_at <= starts_at` drops an event written
    # after its own start, such as a playbook ritual created the same
    # afternoon.
    floor = (now - timedelta(days=OUTCOME_ASK_LOOKBACK_DAYS)).strftime("%Y-%m-%dT%H:%M")
    rows = db.query(
        f"SELECT * FROM events WHERE outcome_status = 'pending'"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" AND starts_at < ? AND starts_at >= ? AND created_at <= starts_at"
        f" AND (length(starts_at) > 10 OR starts_at < ?)"
        f" AND {frag} ORDER BY starts_at DESC LIMIT 20",
        (cutoff, floor, today_local, *vp),
    )
    return [with_local(r) for r in rows]
