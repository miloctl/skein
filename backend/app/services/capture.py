"""Quick capture: freeform text -> routed record via rule-based classification.
No LLM required; an agent classifier can replace `classify` later behind the
same interface."""

import re
from collections.abc import Callable
from datetime import timedelta

from .. import db
from . import blockers, collab, promises, scope, wording, work

# Explicit prefixes first: "req: blocked on X" is a request, not a blocker.
PATTERNS = [
    ("question", re.compile(r"^\s*(q:|question:)", re.I)),
    ("blocker", re.compile(r"^\s*(blocked|blocker|stuck)\b[:\s]", re.I)),
    ("decision", re.compile(r"^\s*(decision:|decided\b)", re.I)),
    ("promise", re.compile(r"^\s*(promised?:|commitment:)", re.I)),
    # Its own prefix, not a flag on `promised:`: here somebody ELSE made the
    # commitment.
    ("awaiting", re.compile(r"^\s*(awaiting:|waiting for:)", re.I)),
    ("request", re.compile(r"^\s*(req:|request:)", re.I)),
    ("task", re.compile(r"^\s*(todo:|task:)", re.I)),
    ("note", re.compile(r"^\s*(note:|fyi:|til:)", re.I)),
    ("question", re.compile(r"\?\s*$")),
    ("blocker", re.compile(r"\b(blocked (by|on)|waiting on)\b", re.I)),
    ("decision", re.compile(r"\bwe (decided|chose|are going with)\b", re.I)),
    ("promise", re.compile(r"\bwe (promised|committed to)\b", re.I)),
    ("task", re.compile(r"^\s*(fix|add|update|implement|write|ship|review|schedule)\b", re.I)),
]

PREFIX = re.compile(
    r"^\s*(q|question|todo|task|note|fyi|til|decision|blocker|blocked|stuck"
    r"|promised?|commitment|awaiting|waiting for|req|request):\s*",
    re.I,
)


def capture_body(text: str) -> str:
    """Remove one explicit prefix, refusing a prefix that names no record."""
    if re.fullmatch(r"\s*blocked on\s*", text, re.I):
        raise ValueError(
            "The capture prefix has no text after it. Add text after the prefix, then try again."
        )
    match = PREFIX.match(text)
    if not match:
        return text.strip()
    body = text[match.end() :].strip()
    if not body:
        raise ValueError(
            "The capture prefix has no text after it. Add text after the prefix, then try again."
        )
    return body


# `q: mira - where do we log?` assigns to mira. The person group can span
# newlines, so split_assignee's known-user check is what keeps arbitrary text
# from becoming an assignee.
_Q_ASSIGN = re.compile(
    r"^(?P<person>[^\s\u2014\u2013:-][^\u2014\u2013:]{0,40}?)"
    r"\s*(?:\u2014|\u2013|:|\s-\s)\s*(?P<body>.+)$",
    re.S,
)
# "the redlines - soon" is one body, not a party named "the redlines".
_NOT_A_NAME = frozenset(
    ("the", "a", "an", "this", "that", "these", "those", "we", "they", "it", "our", "his", "her")
)
# `decision: … review by 2026-10-01` feeds the half-life sweep
#
# The lookbehind lets a match start only where a run of separators starts. At
# each separator, a 64 KB line of them holds the process for 40 seconds.
_REVIEW_BY = re.compile(
    r"(?<![\s,;\u2014\u2013-])[\s,;\u2014\u2013-]*\breview by\s+(?P<date>\d{4}-\d{2}-\d{2})\s*$",
    re.I,
)
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
# The chaser and My Day run on this date: a promise without one is never raised.
# Full weekday names only. "by sun" and "by next friday" can mean something else.
_BY_DATE = re.compile(
    r"(?<![\s,;\u2014\u2013-])[\s,;\u2014\u2013-]*\bby\s+"
    rf"(?P<date>\d{{4}}-\d{{2}}-\d{{2}}|{'|'.join(_WEEKDAYS)})[\s.,;:!?]*$",
    re.I,
)


def split_party(body: str) -> tuple[str, str]:
    """(who, rest) for `awaiting: legal - the redlines`.

    Takes the name whether or not it matches the roster, unlike
    split_assignee. The party we wait on is usually a vendor, a customer or
    another team - services/promises.py::add_promise records the same reason
    for not checking `to_whom` against crew membership. An assignee has to be
    a real person because work is handed TO them; this name is only ever
    quoted back in a nudge.
    """
    m = _Q_ASSIGN.match(body)
    if m:
        who = m.group("person").strip()
        # Up to three words with no leading article, not "no spaces": "acme
        # corp" is a party.
        words = who.split()
        if who and len(who) <= 40 and 1 <= len(words) <= 3 and words[0].lower() not in _NOT_A_NAME:
            return who, m.group("body").strip()
    return "", body


def split_by_date(body: str) -> tuple[str, str]:
    """(due_date, rest) when the body ends with `by YYYY-MM-DD` or `by Friday`.

    A weekday is the next such day on the team clock, today included."""
    m = _BY_DATE.search(body)
    if not m:
        return "", body
    due = m.group("date").lower()
    if due in _WEEKDAYS:
        today = db.today()
        ahead = (_WEEKDAYS.index(due) - today.weekday()) % 7
        due = (today + timedelta(days=ahead)).isoformat()
    return due, body[: m.start()].strip()


def _known_user(name: str) -> str:
    from . import users

    candidates = {u["name"].lower(): u["name"] for u in users.list_users()}
    return candidates.get(name.strip().lower(), "")


def split_assignee(body: str) -> tuple[str, str]:
    """(assignee, rest) when the body starts with a known user + separator."""
    m = _Q_ASSIGN.match(body)
    if m:
        person = _known_user(m.group("person"))
        if person:
            return person, m.group("body").strip()
    return "", body


def split_review_by(body: str) -> tuple[str, str]:
    """(review_by, rest) when the body ends with `review by YYYY-MM-DD`."""
    m = _REVIEW_BY.search(body)
    if m:
        return m.group("date"), body[: m.start()].strip()
    return "", body


def classify(text: str) -> str:
    for kind, pattern in PATTERNS:
        if pattern.search(text):
            return kind
    return "note"


def is_private_feedback(text: str) -> bool:
    """Does this text carry an fb: line? Any surface that could route text to
    a team-visible record must refuse first - chat, the session bridge, ingest
    and MCP all ask here rather than importing the private module, so the
    privacy canary in test_privacy can stay a strict source-level rule."""
    from . import private_notes

    return any(private_notes.FB_GUARD.match(ln) for ln in text.splitlines())


def plan(text: str, *, actor: str = "system", origin: str = "human") -> tuple[str, str, dict]:
    """(kind, review-registry entity, payload) for one capture.

    The agent path PROPOSES this payload and the review registry applies it by
    calling the create handler with **payload, so the keys here must be the
    handler's own kwargs. A generic {"text": ...} was applicable by nothing:
    every captured proposal failed at apply and reset to pending, wedging the
    review inbox forever. capture() files this same payload, so the two paths
    cannot read one text differently. test_authority.py::
    test_every_classified_capture_kind_produces_an_applicable_proposal pins
    that every payload above applies through the registry.
    """
    kind = classify(text)
    body = capture_body(text)
    if kind == "question":
        assignee, q = split_assignee(body)
        return kind, "question", {"question": q, "asked_by": actor, "assigned_to": assignee}
    if kind == "blocker":
        return kind, "blocker", {"title": body[:120], "detail": body, "owner": actor}
    if kind == "decision":
        review_by, d = split_review_by(body)
        return (
            kind,
            "decision",
            {
                "title": d[:80],
                "decision": d,
                "decided_by": actor,
                "review_by": review_by,
            },
        )
    if kind == "promise":
        due, rest = split_by_date(body)
        return kind, "promise", {"promise": rest or body, "due_date": due}
    if kind == "awaiting":
        who, rest = split_party(body)
        due, rest = split_by_date(rest or body)
        return (
            kind,
            "promise",
            {
                "promise": rest or body,
                "to_whom": who,
                "due_date": due,
                "direction": "received",
            },
        )
    if kind == "request":
        return kind, "intake", {"title": body[:120], "detail": body}
    if kind == "task":
        due, rest = split_by_date(body)
        body = rest or body
        return (
            kind,
            "task",
            {
                "title": body[:120],
                "description": body if len(body) > 120 else "",
                "assignee": actor if origin == "human" else "",
                "due_date": due,
            },
        )
    return kind, "note", {"topic": body[:60], "content": body, "author": actor}


def claim_capture(actor: str, capture_key: str) -> bool:
    """Claim one caller-scoped capture key inside its write transaction."""
    if not capture_key:
        return True
    if not db.in_transaction():
        raise RuntimeError("capture idempotency needs an active transaction")
    return db.claim_job(f"capture:{actor}", capture_key)


def capture(
    text: str,
    *,
    actor: str = "system",
    origin: str = "human",
    strong_auth: bool = False,
    visibility: str = scope.WORKSPACE,
    crew_id: int = 0,
) -> dict:
    text = text.strip()
    if not text:
        raise ValueError("nothing to capture")
    # Every line, before classification: an fb: line in a capture becomes a
    # team-visible, indexed record. The route skips policy on this same
    # FB_GUARD, so a narrower test here lets "/x fb:" carry a task past policy.
    from . import private_notes

    if any(private_notes.FB_GUARD.match(ln) for ln in text.splitlines()):
        if len(text.splitlines()) > 1:
            raise ValueError(
                "fb: lines must be captured alone - they are private and the"
                " rest of a capture is team-visible. Use /ingest for"
                " multi-line notes (fb: lines are skipped there)."
            )
        if origin != "human":
            raise ValueError("feedback notes are human-only - agents cannot write them")
        if not strong_auth:
            raise ValueError(wording.strong_identity_required("Private feedback"))
        person, body = private_notes.parse_feedback(text)  # raises on bad format
        result = private_notes.add_note(actor, person, body, kind="feedback")
        return {"kind": "feedback", **result, "visibility": scope.PRIVATE}
    from . import intake

    kind, _entity, payload = plan(text, actor=actor, origin=origin)
    create: dict[str, Callable[..., dict]] = {
        "question": collab.ask_question,
        "blocker": blockers.raise_blocker,
        "decision": collab.record_decision,
        "promise": promises.add_promise,
        "awaiting": promises.add_promise,
        "request": intake.submit_request,
        "task": work.create_task,
        "note": collab.save_note,
    }
    result = create[kind](
        **payload, actor=actor, origin=origin, visibility=visibility, crew_id=crew_id
    )
    db.log_activity(actor, "capture", f"{kind} #{result.get('id')}")
    receipt = {"kind": kind, **result, "visibility": visibility}
    # "" says that the line named no date. No key: this kind takes none.
    if "due_date" in payload:
        receipt["due_date"] = payload["due_date"]
    return receipt


def refusal(
    payload: dict, viewer: scope.Viewer, *, actor: str, visibility: str, crew_id: int
) -> str:
    """The sentence capture() refuses this plan() payload with, or "". The
    palette shows it before the person files."""
    # Before the assignee: who is in a crew is shared inside it, and the check of
    # the assignee answers that for any name.
    if visibility == scope.CREW and crew_id not in viewer.crew_ids:
        return f"no crew #{crew_id} for {actor}"
    try:
        db.validate_date("due_date", payload.get("due_date", ""), allow_clear=False)
        scope.assert_readable_by(
            visibility, crew_id, payload.get("assigned_to", ""), label="assignee", author=actor
        )
    except ValueError as exc:
        return str(exc)
    return ""
