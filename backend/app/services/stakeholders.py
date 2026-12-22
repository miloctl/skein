"""Open threads with people outside the team.

Three tables already record a name from outside - a promise's `to_whom`, an
intake request's `requester`, a question's `asked_by` - and nothing ever put
them together. So "what is open with Acme" was
answerable only by remembering, and the answer arrived after the meeting with
Acme rather than before it.

READ ONLY. No table, no new write path, no new habit: every row here is
already being written by somebody doing their ordinary work, and this reads
it back. Nothing is inferred about the person - a name appears because a row
names it, and the brief quotes the row.
"""

from .. import db
from . import activity, scope

# Outside means not on the roster, inactive members included: a teammate who
# left is not a stakeholder.
#
# Per table, newest first. Without the ORDER BY the cap can drop a party with a
# recent thread.
_LIMIT = 200

_SYSTEM = {a.lower() for a in activity.SYSTEM_ACTORS}


def _fold(name: str) -> str:
    from .users import fold

    return fold(name)


def _roster() -> set[str]:
    return {_fold(u["name"]) for u in db.query("SELECT name FROM users")}


def _outside(name: str, roster: set[str]) -> bool:
    from .users import fold

    clean = (name or "").strip()
    # A bare initial is not a party, and neither is a reserved actor name.
    if len(clean) < 2 or clean.lower() in _SYSTEM:
        return False
    folded = fold(clean)
    if folded in roster:
        return False
    # Token overlap, because these columns are free text: "Dana W." is the
    # teammate Dana, and a past-due date beside a teammate judges a person on a
    # shared surface. A vendor contact with a teammate's first name is left
    # off, which is the cheaper mistake.
    tokens = {t for t in folded.replace(".", " ").split() if len(t) > 2}
    return not any(
        tokens & {t for t in mate.replace(".", " ").split() if len(t) > 2} for mate in roster
    )


def open_threads(viewer: scope.Viewer = scope.NOBODY) -> list[dict]:
    """Every outside party with something open, and what it is.

    Viewer-scoped on all three reads: a brief assembled from rows a caller
    cannot see would leak both the row and the fact that the party exists.
    """
    roster = _roster()
    threads: dict[str, dict] = {}
    # The roster is excluded in SQL, before the LIMIT, or roster rows use up
    # the cap. The sentinel keeps an empty roster from `IN ()`, a syntax error.
    mates = tuple(roster) or ("",)
    fold_marks = ", ".join("?" for _ in mates)

    def add(party: str, kind: str, text: str, when: str) -> None:
        if not _outside(party, roster):
            return
        # Keyed on the fold: "Acme" and "ACME" are one party.
        row = threads.setdefault(_fold(party), {"party": party.strip(), "items": []})
        row["items"].append({"kind": kind, "text": text[:120], "when": when or ""})

    pfrag, pp = scope.visible_filter(viewer, "promises")
    for p in db.query(
        f"SELECT * FROM promises WHERE status = 'open' AND {pfrag}"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" AND LOWER(TRIM(to_whom)) NOT IN ({fold_marks})"
        " ORDER BY id DESC LIMIT ?",
        (*pp, *mates, _LIMIT),
    ):
        owed = "they owe us" if p["direction"] == "received" else "we owe them"
        add(p["to_whom"], f"promise ({owed})", p["promise"], p["due_date"] or "")

    ifrag, ip = scope.visible_filter(viewer, "intake_requests")
    for r in db.query(
        f"SELECT * FROM intake_requests WHERE status IN ('submitted', 'scored') AND {ifrag}"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" AND LOWER(TRIM(requester)) NOT IN ({fold_marks})"
        " ORDER BY id DESC LIMIT ?",
        (*ip, *mates, _LIMIT),
    ):
        add(r["requester"], "request awaiting triage", r["title"], "")

    qfrag, qp = scope.visible_filter(viewer, "questions")
    for q in db.query(
        f"SELECT * FROM questions WHERE status = 'open' AND {qfrag}"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" AND LOWER(TRIM(asked_by)) NOT IN ({fold_marks})"
        " ORDER BY id DESC LIMIT ?",
        (*qp, *mates, _LIMIT),
    ):
        add(q["asked_by"], "question waiting on us", q["question"], "")

    return sorted(threads.values(), key=lambda t: (-len(t["items"]), t["party"]))


def brief_for_event(event_id: int, viewer: scope.Viewer = scope.NOBODY) -> dict:
    """What is open with the outside people attending this meeting.

    Attached to the MEETING rather than sent as a digest: a stakeholder brief
    is only useful in the hour before you speak to them, and a list of every
    open thread with everybody is a report nobody reads.
    """
    frag, vp = scope.visible_filter(viewer, "events")
    ev = db.query_one(
        f"SELECT * FROM events WHERE id = ? AND {frag}",  # noqa: S608 - scope.visible_filter emits only bound marks
        (event_id, *vp),
    )
    if not ev:
        raise scope.missing("events", event_id)
    from .users import fold

    # Folded like the party names, or "legal" misses "Legal".
    names = {fold(a) for a in (ev["attendees"] or "").split(",") if a.strip()}
    threads = [t for t in open_threads(viewer) if fold(t["party"]) in names]
    return {
        "event_id": event_id,
        "title": ev["title"],
        "starts_at": ev["starts_at"],
        "threads": threads,
    }
