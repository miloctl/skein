"""Field guide: first-use feature discovery ("knots"). Predicates DETECT use
from data the platform already has; feature_unlocks HOLDS the state (the rows
a predicate detected can be pruned or deleted, and the unlock survives them).
A person's unlock rows are self-visible only - the anti-surveillance rule
outranks the provenance convention here, so like tool_usage these writes never
touch the team-visible activity feed. Spec and the non-negotiables:
docs/FIELD-GUIDE.md."""

import contextlib
import logging
import re
import time
from collections.abc import Callable
from datetime import date, timedelta
from urllib.parse import urlsplit

import yaml

from .. import config, db
from . import scope
from .schedule import LINKED

KNOTS_FILE = config.STOCK_DIR / "fieldguide" / "knots.yaml"
SETS = ("loops", "hitches", "bends", "stoppers", "manager")
UNADOPTED_GRACE_DAYS = 30

log = logging.getLogger("skein.fieldguide")


def _has(sql: str, params: tuple) -> bool:
    return db.query_one(sql + " LIMIT 1", params) is not None


def _act(user: str, action: str, like: str = "") -> bool:
    sql = "SELECT 1 FROM activity WHERE actor = ? AND action = ?"
    params: tuple = (user, action)
    if like:
        sql += " AND detail LIKE ?"
        params = (user, action, like)
    return _has(sql, params)


def _guided_first_week_predates(user: str, since: str) -> bool:
    # Silent only for evidence from before the card shipped: a blanket mark
    # hides the notice from everyone who finishes now.
    cutoff = db.local_midnight_utc(date.fromisoformat(since))
    viewer = scope.Viewer.for_actor(user)
    standup_visible, standup_params = scope.visible_filter(viewer, "standups")
    return _has(
        "SELECT 1 FROM activity WHERE actor = ? AND action = 'capture' AND created_at < ?",
        (user, cutoff),
    ) and _has(
        f"SELECT 1 FROM standups WHERE author = ? AND created_at < ? AND {standup_visible}",  # noqa: S608 -- scope emits bound marks
        (user, cutoff, *standup_params),
    )


# id -> first-use test. None = tied only by mark(). tests/test_fieldguide.py
# pins the activity wordings these match.
PREDICATES: dict[str, Callable[[str], bool] | None] = {
    "capture": lambda u: _act(u, "capture"),
    "standup": lambda u: _has("SELECT 1 FROM standups WHERE author = ?", (u,)),
    "guided_first_week": lambda u: (
        _act(u, "capture") and _has("SELECT 1 FROM standups WHERE author = ?", (u,))
    ),
    "first_watch": None,
    "todays_three": None,
    # Trailing %: update_task's detail can carry a suffix (work.py's `note`).
    "task_done": lambda u: _act(u, "complete_task") or _act(u, "update_task", "#% done%"),
    "task_peek": None,
    "threads": lambda u: _has("SELECT 1 FROM comments WHERE created_by = ?", (u,)),
    "decision": lambda u: _has(
        "SELECT 1 FROM decisions WHERE decided_by = ? AND review_by IS NOT NULL"
        " AND review_by != ''",
        (u,),
    ),
    "question_asked": lambda u: _has("SELECT 1 FROM questions WHERE asked_by = ?", (u,)),
    "question_answered": lambda u: _act(u, "answer_question"),
    "convention": lambda u: _has(
        "SELECT 1 FROM notes WHERE (author = ? OR created_by = ?) AND topic LIKE 'convention%'",
        (u, u),
    ),
    # Tied by the page's own mark route: a plain capture writes a note too.
    "notes": None,
    # The same: agent tools and playbooks write events without the page.
    "calendar": None,
    # Tied by get_task_board: the ledger cannot tell which page sent a move.
    "board": None,
    "routine": lambda u: _act(u, "create_routine"),
    # Only `skein context --write` sends tier, and get_context_pack marks it.
    "repo_pack": None,
    # created_by, so an agent's approved create does not tie it for the person
    # who asked (review.approve_change applies as the agent).
    "meeting_links": lambda u: _has(
        " UNION ALL ".join(
            f"SELECT 1 FROM {table} WHERE created_by = ? AND event_id IS NOT NULL"  # noqa: S608 - tables from schedule.LINKED
            for table, _title in LINKED.values()
        ),
        (u,) * len(LINKED),
    ),
    "search": None,
    "browser_signin": lambda u: _act(u, "create_browser_session"),
    # set_theme writes no activity row, so the profile row is the evidence.
    "theme": lambda u: _has("SELECT 1 FROM users WHERE name = ? AND theme <> ''", (u,)),
    "timeaway": lambda u: _act(u, "add_absence"),
    "intake": lambda u: _has(
        "SELECT 1 FROM intake_requests WHERE requester = ? OR created_by = ?", (u, u)
    ),
    "promise": lambda u: _has("SELECT 1 FROM promises WHERE created_by = ?", (u,)),
    "growth": lambda u: _act(u, "set_growth_interests"),
    # A row means a message reached POST /api/chat (chat_threads.claim_thread).
    # tool_usage's `chat` surface ties on a page load.
    "chat": lambda u: _has("SELECT 1 FROM chat_threads WHERE owner = ?", (u,)),
    # routes/chat.py marks a nonempty page with a `before` cursor.
    "chat_history": None,
    # routes/chat.py marks a search that returned a result.
    "chat_search": None,
    "shared_chat": lambda u: _has(
        "SELECT 1 FROM chat_members member JOIN chat_threads thread"
        " ON thread.id = member.thread_id"
        " WHERE member.person = ? AND thread.kind = 'shared'",
        (u,),
    ),
    # Both leave no record of their own, so their routes mark them.
    "page_help": None,
    "bosun": None,
    "flocks": lambda u: _has('SELECT 1 FROM flock_traces WHERE "user" = ?', (u,)),
    # routes/chat.py marks it: the write carries the AGENT's name.
    "chat_capture": None,
    # routes/chat.py marks it: `/as` writes the same usage_log row.
    "consult": None,
    "activity_feed": None,  # read-only page - tied by mark() on the feed route
    "recent_summary_review": lambda u: _has(
        "SELECT 1 FROM app_settings WHERE key = ?", (f"delta_reviewed:{u}",)
    ),
    "chat_engagement": lambda u: _has(
        "SELECT 1 FROM chat_threads WHERE owner = ? AND engagement_id IS NOT NULL", (u,)
    ),
    "offweb": lambda u: _has(
        "SELECT 1 FROM tool_usage WHERE \"user\" = ? AND surface IN ('cli', 'mcp')", (u,)
    ),
    "reports": None,
    "ingest": lambda u: _act(u, "ingest_notes"),
    "delegate": lambda u: _act(u, "delegate_task"),
    "mention": lambda u: _has("SELECT 1 FROM mention_log WHERE mentioned_by = ?", (u,)),
    # Never ties (knots.yaml `ties: never`): services/forge.py names no pusher,
    # and a team-wide query ties people who never used it.
    "forge": None,
    "remote-tools": lambda u: _has(
        "SELECT 1 FROM mcp_servers WHERE scope = 'personal' AND owner = ?", (u,)
    ),
    # reviewed_override = 0: the reviewer was the sponsor.
    "sponsor_verdict": lambda u: _has(
        "SELECT 1 FROM pending_changes WHERE entity = 'task_completion' AND reviewed_by = ?"
        " AND status IN ('approved', 'rejected') AND reviewed_override = 0",
        (u,),
    ),
    "standup_blocker": lambda u: _has(
        "SELECT 1 FROM standups WHERE author = ? AND TRIM(blockers) != ''", (u,)
    ),
    "finding_converted": lambda u: _act(u, "disposition_finding", "% converted"),
    # Terminal only: update_promise also logs an open -> open edit.
    "settle": lambda u: any(
        _act(u, "update_promise", f"#% {s}") for s in ("kept", "missed", "withdrawn")
    ),
    "resolve_blocker": lambda u: _act(u, "resolve_blocker"),
    # task_id: capture and standups never set it.
    "task_blocker": lambda u: _has(
        "SELECT 1 FROM blockers WHERE created_by = ? AND task_id IS NOT NULL", (u,)
    ),
    "close_engagement": lambda u: _act(u, "update_engagement", "#% closed"),
    # A read leaves no row, so the engagement under their name is the signal.
    "engagement_brief": lambda u: _has(
        "SELECT 1 FROM engagements WHERE created_by = ? OR lead = ?", (u, u)
    ),
    # A read too. These are the writes a person makes from it.
    "needs_a_call": lambda u: (
        _act(u, "disposition_finding")
        or _act(u, "reconfirm_decision")
        or _act(u, "resolve_blocker")
    ),
    # A read: its route marks it.
    "provenance": None,
    "project_memory": lambda u: _has(
        "SELECT 1 FROM memories WHERE created_by = ? AND engagement_id IS NOT NULL", (u,)
    ),
    # The person's own proposal: an agent's logs as the agent.
    "team_memory": lambda u: _act(u, "propose_change", "% create memory"),
    "share_record": lambda u: (
        _act(u, "share_with_team") or _act(u, "share_absence") or _act(u, "share_growth_interests")
    ),
    "one_on_one_pairing": lambda u: _act(u, "propose_pairing") or _act(u, "accept_pairing"),
    "chat_attachment": lambda u: _act(u, "upload_file"),
    "my_data": lambda u: _act(u, "export_my_data") or _act(u, "delete_private_record"),
    # The AGENT signs the write. get_artifact marks it when a person opens the
    # document.
    "agent_document": None,
    # An agent's write logs the agent, so only a person's own ties this.
    "document_revisions": lambda u: (
        _act(u, "create_document") or _act(u, "edit_document") or _act(u, "restore_document")
    ),
    "review": lambda u: _has(
        "SELECT 1 FROM pending_changes WHERE reviewed_by = ?"
        " AND status IN ('approved', 'rejected')",
        (u,),
    ),
    "ritual": lambda u: _act(u, "week_open") or _act(u, "week_close"),
    "authority_half_life": lambda u: _act(u, "set_authority"),
    "readout": lambda u: _act(u, "exec_readout"),
    "handoff": lambda u: _act(u, "generate_handoff"),
    "model_pick": lambda u: _act(u, "set_model_pick"),
    "chat_model": lambda u: _act(u, "set_chat_model"),
    "chat_reasoning": lambda u: _act(u, "set_chat_reasoning"),
    "reasoning_level": lambda u: _act(u, "set_reasoning_level"),
    "agent_pause": lambda u: _act(u, "set_agent_automation"),
    "playbook_closeout": lambda u: _act(u, "playbook_closeout"),
    # The scheduled run passes no actor, so only a manual backup ties this.
    "backup": lambda u: _act(u, "backup"),
    # The ledger row: a deleted allocation takes its created_by with it.
    "allocate": lambda u: _act(u, "allocate"),
    # Trailing %, as in task_done.
    "void_task": lambda u: _act(u, "update_task", "#% void%"),
}

_registry_cache: list[dict] | None = None
_tours_cache: dict[str, tuple[str, ...]] = {}


def registry() -> list[dict]:
    """Load + validate knots.yaml once. Cards, predicates, and named tours
    fail together so no help surface can publish a partial registry."""
    global _registry_cache, _tours_cache
    if _registry_cache is not None:
        return [dict(k) for k in _registry_cache]
    data = yaml.safe_load(KNOTS_FILE.read_text())
    knots = data.get("knots") if isinstance(data, dict) else None
    if not isinstance(knots, list) or not knots:
        raise ValueError("knots.yaml is malformed (expected a 'knots' list)")
    seen: set[str] = set()
    for k in knots:
        kid = k.get("id", "")
        if not kid or kid in seen:
            raise ValueError(f"knots.yaml: missing or duplicate id '{kid}'")
        seen.add(kid)
        if kid not in PREDICATES:
            raise ValueError(f"knot '{kid}' has no predicate in fieldguide.PREDICATES")
        if k.get("set") not in SETS:
            raise ValueError(f"knot '{kid}' has invalid set '{k.get('set')}'")
        ties = k.get("ties", "predicate")
        if ties not in ("predicate", "mark", "never"):
            raise ValueError(f"knot '{kid}' has unknown ties '{ties}'")
        # Or unadopted() reports it forever, and every week can suggest it.
        if PREDICATES[kid] is None and ties == "predicate":
            raise ValueError(
                f"knot '{kid}' has no predicate, so it must declare ties:"
                " 'mark' (a route calls fieldguide.mark) or 'never'"
            )
        # Or a real feature leaves the zero-adoption sweep.
        if PREDICATES[kid] is not None and ties != "predicate":
            raise ValueError(f"knot '{kid}' has a predicate, so ties must be 'predicate'")
        for field in ("feature", "knot", "pitch", "how", "link", "since"):
            if not k.get(field):
                raise ValueError(f"knot '{kid}' is missing '{field}'")
        link = urlsplit(str(k["link"]))
        if (
            link.scheme
            or link.netloc
            or not link.path.startswith("/")
            or link.path.startswith("//")
        ):
            raise ValueError(f"knot '{kid}' link must be an in-app path")
        db.validate_date("since", str(k["since"]), allow_clear=False)
        # Suggestions exclude by role, the page groups by set.
        if (k["set"] == "manager") != (k.get("role") == "manager"):
            raise ValueError(f"knot '{kid}': set 'manager' and role 'manager' must travel together")
    orphans = set(PREDICATES) - seen
    if orphans:
        raise ValueError(f"predicates without a card in knots.yaml: {sorted(orphans)}")

    raw_tours = data.get("tours", {})
    if not isinstance(raw_tours, dict):
        raise ValueError("knots.yaml is malformed (expected 'tours' to be a mapping)")
    tours: dict[str, tuple[str, ...]] = {}
    cards_by_id = {card["id"]: card for card in knots}
    for name, raw_steps in raw_tours.items():
        if not isinstance(name, str) or re.fullmatch(r"[a-z][a-z0-9-]{0,63}", name) is None:
            raise ValueError("knots.yaml has an invalid tour name")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise ValueError(f"tour '{name}' must contain knot ids")
        if any(not isinstance(kid, str) or not kid for kid in raw_steps):
            raise ValueError(f"tour '{name}' must contain knot ids")
        if len(set(raw_steps)) != len(raw_steps):
            raise ValueError(f"tour '{name}' repeats a knot id")
        for kid in raw_steps:
            card = cards_by_id.get(kid)
            if card is None:
                raise ValueError(f"tour '{name}' references an unknown knot")
            if card.get("ties") == "never":
                raise ValueError(f"tour '{name}' references a knot that never ties")
        tours[name] = tuple(raw_steps)

    _registry_cache = knots
    _tours_cache = tours
    return [dict(k) for k in knots]


def first_watch() -> dict:
    cards = registry()
    step_ids = _tours_cache.get("first-watch")
    if step_ids is None:
        raise ValueError("knots.yaml is missing the first-watch tour")
    cards_by_id = {card["id"]: card for card in cards}
    fields = ("id", "feature", "knot", "pitch", "how", "link")
    return {"steps": [{field: cards_by_id[kid][field] for field in fields} for kid in step_ids]}


def cards_for_path(path: str) -> list[dict]:
    """Field-guide cards whose links lead to this route or one of its parents."""
    if not path.startswith("/") or path.startswith("//") or "?" in path or "#" in path:
        raise ValueError("path must be an in-app path")
    route = path.rstrip("/") or "/"
    return [
        card
        for card in registry()
        if (link := urlsplit(str(card["link"])).path.rstrip("/") or "/") == route
        or (link != "/" and route.startswith(f"{link}/"))
    ]


def _is_active_human(person: str) -> bool:
    row = db.query_one(
        "SELECT 1 FROM users WHERE name = ? AND kind = 'human' AND active = 1"
        " AND name != 'anonymous'",
        (person,),
    )
    return row is not None


def _tied(person: str) -> dict[str, dict]:
    return {
        r["knot"]: r
        for r in db.query(
            "SELECT knot, seen, first_at FROM feature_unlocks WHERE person = ? AND kind = 'tied'",
            (person,),
        )
    }


# hint() runs on nearly every page load, so within the TTL it reuses the last
# sweep. guide() and unadopted() always sweep. Process-local, and the conftest
# reset clears it between test databases.
DETECT_TTL_SECONDS = 15 * 60
_last_detect: dict[str, float] = {}


def reset() -> None:
    _last_detect.clear()


def detect(person: str) -> int:
    """Evaluate untied predicates and materialize unlocks. A person's very
    first detection seeds silently (seen=1): a veteran's history renders as
    already-tied with zero ceremony, never as a wall of 'newly tied'."""
    if not _is_active_human(person):
        return 0
    tied = _tied(person)
    seeding = not tied
    n = 0
    for k in registry():
        pred = PREDICATES[k["id"]]
        if k["id"] in tied or pred is None:
            continue
        try:
            hit = pred(person)
        except Exception:
            # One broken predicate must not stop the guide or the findings run.
            log.exception("field-guide predicate %s crashed", k["id"])
            continue
        if hit:
            silent = k["id"] == "guided_first_week" and _guided_first_week_predates(
                person, str(k["since"])
            )
            n += db.execute_rowcount(
                "INSERT INTO feature_unlocks (person, knot, kind, seen, first_at)"
                " VALUES (?, ?, 'tied', ?, ?)"
                " ON CONFLICT DO NOTHING",
                (person, k["id"], 1 if seeding or silent else 0, db.now()),
            )
    # Last: a sweep that raised must not silence hint() for 15 minutes.
    _last_detect[person] = time.monotonic()
    return n


def mark(person: str, knot: str) -> None:
    """Direct tie for read-only features (search, /ask) - fire-and-forget,
    must never break the request it rides on."""
    # The savepoint is inside the suppress: a hidden database error aborts the
    # caller's transaction without one.
    with contextlib.suppress(Exception), db.savepoint():
        # FIRST: the tied-row read decides the silent seed, and two first marks
        # without the lock both read "none".
        db.name_lock(db.LOCK_FIELD_GUIDE, person)
        cards = {card["id"]: card for card in registry()}
        card = cards.get(knot)
        if card is None or card.get("ties", "predicate") != "mark":
            # Only a `mark` card: a route typo must not mint progress.
            log.debug("mark() called with non-mark knot %r", knot)
            return
        if not _is_active_human(person):
            return
        has_unlock = _has(
            "SELECT 1 FROM feature_unlocks WHERE person = ? AND kind = 'tied'", (person,)
        )
        if not has_unlock:
            # Old evidence first, or it shows as new on the next guide read.
            detect(person)
            has_unlock = _has(
                "SELECT 1 FROM feature_unlocks WHERE person = ? AND kind = 'tied'", (person,)
            )
        db.execute(
            "INSERT INTO feature_unlocks (person, knot, kind, seen, first_at)"
            " VALUES (?, ?, 'tied', ?, ?)"
            " ON CONFLICT DO NOTHING",
            (person, knot, 0 if has_unlock else 1, db.now()),
        )


def dismiss(person: str, knot: str) -> dict:
    """Permanently drop a knot from this person's suggestions. The card stays
    on their guide page; only the unprompted nudge goes quiet."""
    if knot not in PREDICATES:
        raise ValueError("unknown knot - the guide page lists every valid name")
    if not _is_active_human(person):
        raise ValueError("pick a name first - the guide is per-person")
    db.execute(
        "INSERT INTO feature_unlocks (person, knot, kind, seen, first_at)"
        " VALUES (?, ?, 'dismissed', 1, ?)"
        " ON CONFLICT DO NOTHING",
        (person, knot, db.now()),
    )
    return {"dismissed": knot}


def _state(person: str, *, throttled: bool = False) -> tuple[dict[str, dict], set[str]]:
    """detect + tied rows + dismissed set - the choreography hint() and
    guide() share. Caller must have verified _is_active_human. throttled=True
    (hint's lightweight read) skips detect within DETECT_TTL_SECONDS of the
    last sweep; the tied/dismissed rows below are read fresh either way."""
    last = _last_detect.get(person)
    if not (throttled and last is not None and time.monotonic() - last < DETECT_TTL_SECONDS):
        detect(person)
    tied = _tied(person)
    dismissed = {
        r["knot"]
        for r in db.query(
            "SELECT knot FROM feature_unlocks WHERE person = ? AND kind = 'dismissed'",
            (person,),
        )
    }
    return tied, dismissed


def _suggestion(cards: list[dict], tied: set[str], dismissed: set[str]) -> dict | None:
    """One untied card, rotating weekly (deterministic within a week for a
    given untied set - tying or dismissing mid-week may reshuffle the pick).
    Manager-tagged cards are never pushed; they wait on the page."""
    candidates = [
        k
        for k in cards
        if k["id"] not in tied
        and k["id"] not in dismissed
        and k.get("role") != "manager"
        and k.get("ties") != "never"
    ]
    if not candidates:
        return None
    week = db.today().isocalendar().week
    k = candidates[week % len(candidates)]
    return {"id": k["id"], "feature": k["feature"], "pitch": k["pitch"], "link": k["link"]}


def _tieable(cards: list[dict]) -> int:
    """The denominator of "N of M tied". A card that never ties is not a card
    you missed - counting it caps everyone below M forever, on a number the
    UI presents as completable."""
    return sum(1 for k in cards if k.get("ties") != "never")


def hint(person: str) -> dict:
    """The lightweight read (My Day one-liner, nav menu count): suggestion +
    counts, NO side effects on seen state - landing on My Day must never
    consume the guide page's 'newly tied' strip."""
    cards = registry()
    if not _is_active_human(person):
        return {"suggestion": None, "tied_count": 0, "total": _tieable(cards)}
    tied, dismissed = _state(person, throttled=True)
    ids = {k["id"] for k in cards}
    return {
        "suggestion": _suggestion(cards, set(tied), dismissed),
        # A retired card must not count.
        "tied_count": len(set(tied) & ids),
        "total": _tieable(cards),
    }


def guide(person: str) -> dict:
    """The person's own guide - and ONLY their own; there is deliberately no
    way to read anyone else's (docs/FIELD-GUIDE.md, self-scoped forever)."""
    named = _is_active_human(person)
    tied, dismissed = _state(person) if named else ({}, set())
    registry_cards = registry()
    cards = []
    newly = []
    for k in registry_cards:
        t = tied.get(k["id"])
        card = {
            "id": k["id"],
            "feature": k["feature"],
            "knot": k["knot"],
            "set": k["set"],
            "pitch": k["pitch"],
            "how": k["how"],
            "link": k["link"],
            "role": k.get("role", ""),
            "tied": t is not None,
            # The team's day: [:10] is the UTC day.
            "tied_on": db.local_day(t["first_at"]) if t else "",
        }
        cards.append(card)
        if t and not t["seen"]:
            newly.append({"id": k["id"], "feature": k["feature"], "knot": k["knot"]})
    # Only the rows just shown: an unlock that lands mid-request stays unseen.
    for n in newly:
        db.execute(
            "UPDATE feature_unlocks SET seen = 1 WHERE person = ? AND kind = 'tied' AND knot = ?",
            (person, n["id"]),
        )
    return {
        "cards": cards,
        "newly_tied": newly,
        "suggestion": _suggestion(registry_cards, set(tied), dismissed) if named else None,
        "tied_count": len(set(tied) & {c["id"] for c in cards}),
        "total": _tieable(registry_cards),
        # False for a name the roster does not know, an agent or anonymous.
        "known": named,
    }


def unadopted(grace_days: int = UNADOPTED_GRACE_DAYS) -> list[dict]:
    """Feature-keyed, nameless: cards past their grace window that NOBODY has
    tied. Sweeps detection for all active humans first so the findings rule
    never fires on stale lazy state. Zero-adoption only - when the count is
    zero no individual can be singled out, which is what keeps this on the
    right side of the anti-surveillance rule."""
    humans = db.query(
        "SELECT name FROM users WHERE kind = 'human' AND active = 1 AND name != 'anonymous'"
    )
    for h in humans:
        detect(h["name"])
    cutoff = (db.today() - timedelta(days=grace_days)).isoformat()
    out = []
    for k in registry():
        if str(k["since"]) >= cutoff:
            continue
        if k.get("ties") == "never":
            continue
        if not _has("SELECT 1 FROM feature_unlocks WHERE knot = ? AND kind = 'tied'", (k["id"],)):
            out.append(
                {
                    "id": k["id"],
                    "feature": k["feature"],
                    "link": k["link"],
                    "since": str(k["since"]),
                }
            )
    return out
