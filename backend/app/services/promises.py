"""The promise ledger: promises made to people outside the team.
The exec readout reads from here - a promise that isn't recorded is a
promise the team can't keep on purpose."""

from datetime import UTC, datetime, timedelta

from .. import db
from . import scope, wording
from .search import index_record
from .users import is_agent

STATUSES = ("open", "kept", "missed", "withdrawn")
# 'external': promises to people outside the team (exec readout material).
# 'team': the manager's own promises TO the team - visible so they get kept.
AUDIENCES = ("external", "team")
# who owes whom. `to_whom` is the OTHER PARTY either way.
DIRECTIONS = ("given", "received")


def _emit_promise_event(
    event_type: str,
    promise_id: int,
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
        resource=ResourceReference(type="promise", id=str(promise_id)),
        changes=changes,
        visibility=visibility,
    )


def add_promise(
    promise: str,
    to_whom: str = "",
    due_date: str = "",
    engagement_id: int = 0,
    audience: str = "external",
    direction: str = "given",
    *,
    actor: str = "system",
    origin: str = "human",
    visibility: str = scope.WORKSPACE,
    crew_id: int = 0,
    event_id: int = 0,
) -> dict:
    db.validate_date("due_date", due_date, allow_clear=False)
    if not promise.strip():
        raise ValueError("the promise text is required")
    if audience not in AUDIENCES:
        raise ValueError(f"audience must be one of {AUDIENCES}")
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS}")
    efrag, ep = scope.visible_filter(scope.Viewer.for_actor(actor), "engagements")
    if engagement_id and not db.query_one(
        f"SELECT id FROM engagements WHERE id = ? AND {efrag}",  # noqa: S608 - scope.visible_filter emits only bound marks
        (engagement_id, *ep),
    ):
        raise ValueError(scope.missing_text("engagements", engagement_id))
    ts = db.now()
    with db.transaction():
        tier, crew = scope.resolve_write(visibility, crew_id, actor=actor)
        if event_id:
            from .schedule import check_event_link

            check_event_link(event_id, actor=actor, tier=tier, crew_id=crew, label="promise")
        # No assert_readable_by on to_whom: a recipient is not a roster name.
        # It holds "the board" or a customer.
        cid = db.execute(
            "INSERT INTO promises (promise, to_whom, engagement_id, due_date, audience,"
            " direction, origin, created_by, created_at, updated_at, visibility, crew_id,"
            " event_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " RETURNING id",
            (
                promise,
                to_whom,
                engagement_id or None,
                due_date or None,
                audience,
                direction,
                origin,
                actor,
                ts,
                ts,
                tier,
                crew,
                event_id or None,
            ),
        )
        # A literal verb in each branch: tests/test_activity_feed.py finds the
        # logged verbs by reading the source for `log_activity(actor, "`, and a
        # variable hides both.
        detail = scope.detail(tier, f"#{cid}", promise[:80])
        if direction == "received":
            db.log_activity(actor, "await_promise", detail)
        else:
            db.log_activity(actor, "add_promise", detail)
        index_record("promise", cid, promise[:120], f"{promise} {to_whom}")
        _emit_promise_event(
            "skein.promise.created",
            cid,
            actor=actor,
            origin=origin,
            visibility=tier,
            changes=("promise", "to_whom", "due_date", "audience", "direction", "status"),
        )
    return {"id": cid, "promise": promise, "status": "open", "direction": direction}


def update_promise(
    promise_id: int, status: str, *, actor: str = "system", origin: str = "human"
) -> dict:
    with db.transaction():
        return _update_promise_locked(promise_id, status, actor=actor, origin=origin)


def _update_promise_locked(
    promise_id: int, status: str, *, actor: str = "system", origin: str = "human"
) -> dict:
    """The settlement, its receipt, and its event are one unit."""
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    row = db.query_one("SELECT * FROM promises WHERE id = ? FOR UPDATE", (promise_id,))
    if not row:
        raise scope.missing("promises", promise_id)
    scope.assert_editable("promises", row, actor, verb="settle")
    if row["status"] != "open":
        raise ValueError(f"promise #{promise_id} already {row['status']}")
    db.execute(
        "UPDATE promises SET status = ?, updated_at = ? WHERE id = ?",
        (status, db.now(), promise_id),
    )
    db.log_activity(actor, "update_promise", f"#{promise_id} {status}")
    _emit_promise_event(
        "skein.promise.updated",
        promise_id,
        actor=actor,
        origin=origin,
        visibility=str(row["visibility"] or scope.WORKSPACE),
        changes=("status",),
    )
    return {"id": promise_id, "status": status}


def edit_promise(
    promise_id: int,
    promise: str = "",
    due_date: str = "",
    to_whom: str = "",
    *,
    actor: str = "system",
    origin: str = "human",
) -> dict:
    """Correct a promise's wording, date, or counterparty."""
    with db.transaction():
        return _edit_promise_locked(
            promise_id, promise, due_date, to_whom, actor=actor, origin=origin
        )


def _edit_promise_locked(
    promise_id: int,
    promise: str = "",
    due_date: str = "",
    to_whom: str = "",
    *,
    actor: str = "system",
    origin: str = "human",
) -> dict:
    """The row change, its receipt, and its event are one unit."""
    """Correct the wording/date of an OPEN promise - old→new logged; settled
    promises stay as history."""
    db.validate_date("due_date", due_date)
    row = db.query_one("SELECT * FROM promises WHERE id = ? FOR UPDATE", (promise_id,))
    if not row:
        raise scope.missing("promises", promise_id)
    scope.assert_editable("promises", row, actor, verb="edit")
    if row["status"] != "open":
        raise ValueError(f"promise #{promise_id} is {row['status']} - history stays put")
    fields: dict[str, str | None] = {
        k: v for k, v in [("promise", promise), ("due_date", due_date), ("to_whom", to_whom)] if v
    }
    if not fields:
        raise ValueError("nothing to update")
    if fields.get("due_date") == "-":
        fields["due_date"] = None
    if fields.get("to_whom") == "-":
        fields["to_whom"] = ""
    sets = ", ".join(f"{k} = ?" for k in fields)
    # A CHANGED due date renegotiates the promise, so the chase starts over.
    # Without the reset, the first chase after the new date goes straight to
    # the team. A form that sends the current date back must not reset it, or
    # the team never hears.
    renegotiated = "due_date" in fields and fields["due_date"] != row["due_date"]
    reset = ", nudge_count = 0, last_nudged_at = NULL" if renegotiated else ""
    db.execute(
        f"UPDATE promises SET {sets}{reset}, updated_at = ? WHERE id = ?",  # noqa: S608 - keys hardcoded
        (*fields.values(), db.now(), promise_id),
    )
    # the id and the field names, never the text (collab.update_note)
    db.log_activity(actor, "edit_promise", f"#{promise_id} {' '.join(fields)}")
    if "promise" in fields or "to_whom" in fields:
        # The title and body that add_promise indexes, or search keeps the old
        # wording.
        edited = db.query_row("SELECT promise, to_whom FROM promises WHERE id = ?", (promise_id,))
        index_record(
            "promise",
            promise_id,
            edited["promise"][:120],
            f"{edited['promise']} {edited['to_whom']}",
        )
    _emit_promise_event(
        "skein.promise.updated",
        promise_id,
        actor=actor,
        origin=origin,
        visibility=str(row["visibility"] or scope.WORKSPACE),
        changes=tuple(fields),
    )
    return {"id": promise_id, "updated": list(fields)}


def list_promises(
    status: str = "",
    audience: str = "",
    viewer: scope.Viewer = scope.NOBODY,
    direction: str = "",
) -> list[dict]:
    frag, vp = scope.visible_filter(viewer, "promises")
    where, params = [frag], list(vp)
    if status:
        where.append("status = ?")
        params.append(status)
    if audience:
        where.append("audience = ?")
        params.append(audience)
    if direction:
        where.append("direction = ?")
        params.append(direction)
    return db.query(
        f"SELECT * FROM promises WHERE {' AND '.join(where)}"  # noqa: S608 - clauses hardcoded, and scope.visible_filter emits only bound marks
        " ORDER BY status != 'open', due_date IS NULL, due_date, id DESC LIMIT 100",
        tuple(params),
    )


# One nudge per cycle, not per hourly run. The second silent cycle reaches the
# team.
NUDGE_CYCLE_HOURS = 24
ESCALATE_AFTER_CYCLES = 2


def _names_a_teammate(text: str) -> bool:
    """Return true when free text contains any current or former teammate."""
    from .users import fold, names_someone

    return names_someone(text, {fold(u["name"]) for u in db.query("SELECT name FROM users")})


def chase_received(*, actor: str = "scheduler") -> dict:
    """Chase overdue promises and create their notices in one transaction."""
    with db.transaction():
        return _chase_received_locked(actor=actor)


def _chase_received_locked(*, actor: str) -> dict:
    """Nudge the person waiting on an overdue received promise, and escalate
    to the team when two cycles have passed with no settlement.

    The escalation is the whole point. A promise made TO the team goes quiet
    in exactly one way - nobody chases it - and the person waiting is usually
    the person least able to escalate it. After two silent cycles the fact
    becomes team-visible whether or not they raise it.
    """
    from .notifications import notify

    now = datetime.now(UTC)
    today = db.today().isoformat()
    nudged, escalated, unroutable = [], [], []
    # No viewer filter: a crew or private promise is still chased for the
    # person who recorded it. The guard is on what leaves, below.
    rows = db.query(
        "SELECT * FROM promises WHERE direction = 'received' AND status = 'open'"
        " AND due_date IS NOT NULL AND due_date < ?",
        (today,),
    )
    for row in rows:
        last = row["last_nudged_at"]
        if last:
            seen = datetime.fromisoformat(last)
            if seen.tzinfo is None:
                seen = seen.replace(tzinfo=UTC)
            if now - seen < timedelta(hours=NUDGE_CYCLE_HOURS):
                continue  # already chased this cycle
        cycles = int(row["nudge_count"] or 0) + 1
        # An agent reads no notifications, so its promise goes to the team, as
        # in rituals.week_open.
        target = row["created_by"] or "team"
        # users.is_agent folds the name, as every other agent check does.
        if is_agent(target):
            target = "team"
        # "team" reaches the whole roster, and a scoped promise's text must
        # not. The row is skipped and counted.
        if target == "team" and row["visibility"] != scope.WORKSPACE:
            unroutable.append(row["id"])
            continue
        notify(
            target,
            lambda source: (
                f"Still open with {source['to_whom'] or 'the other party'}:"
                f' "{source["promise"][:80]}" was due {source["due_date"]}.'
            ),
            tier="digest",
            link="/planning",
            source_entity="promise",
            source_id=int(row["id"]),
        )
        nudged.append(row["id"])
        # `==`, not `>=`: a daily repeat of one promise to the whole team gets
        # muted. The recorder is still nudged. The text is quoted only when it
        # names no teammate.
        if cycles == ESCALATE_AFTER_CYCLES and row["visibility"] == scope.WORKSPACE:
            notify(
                "team",
                lambda source: (
                    "A promise made to the team is overdue and unanswered"
                    + (
                        f' "{source["promise"][:80]}"'
                        if not _names_a_teammate(
                            f"{source['promise'][:80]} {source['to_whom'] or ''}"
                        )
                        else ". Read it on Work → Plan the week"
                    )
                    + f", due {source['due_date']}. Skein sent"
                    f" {wording.count(ESCALATE_AFTER_CYCLES, 'reminder')}"
                    " to whoever recorded it."
                ),
                tier="digest",
                link="/planning",
                source_entity="promise",
                source_id=int(row["id"]),
            )
            escalated.append(row["id"])
        db.execute(
            "UPDATE promises SET last_nudged_at = ?, nudge_count = ? WHERE id = ?",
            (db.now(), cycles, row["id"]),
        )
    return {
        "nudged": len(nudged),
        "escalated": len(escalated),
        # Reported, or the job's own log reads as "nothing due".
        "unroutable": len(unroutable),
        "ids": nudged,
    }
