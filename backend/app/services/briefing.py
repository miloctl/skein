"""My Day / attention inbox: pure SQL, answers "what changed and what needs me?"
in one call. Items are grouped by the kind of judgment required (decide /
unblock / commit / review / notice) and each carries a "why you're seeing
this" reason. An LLM narrative can be layered on top later (see digest.py)."""

import json
import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from .. import db
from . import chat_threads, notifications, review, scope, wording
from .schedule import team_day_events
from .scope import WORKSPACE_ONLY

RowFilter = Callable[[str, list[dict]], list[dict]]


def _keep_all(_entity: str, rows: list[dict]) -> list[dict]:
    return rows


# One read each for the page and the count, so the two cannot disagree. `keep` is
# the policy filter. The author test is on top of the tier: a crew-mate's
# promise is readable, and it is not the reader's to keep.
def _own_promises(user: str, viewer: scope.Viewer, week: str, keep: RowFilter) -> list[dict]:
    """The reader's own open promises due by `week`. A received one is not
    theirs to keep, and the cockpit lists it."""
    frag, params = scope.visible_filter(viewer, "promises")
    return keep(
        "promise",
        db.query(
            f"SELECT id, promise, due_date, audience, visibility FROM promises WHERE {frag}"  # noqa: S608 - scope.visible_filter emits only bound marks
            " AND status = 'open' AND direction = 'given' AND created_by = ?"
            " AND due_date IS NOT NULL AND due_date <= ? ORDER BY due_date",
            (*params, user, week),
        ),
    )


def _own_stale_decisions(user: str, viewer: scope.Viewer, keep: RowFilter) -> list[dict]:
    """The reader's own calls past review-by: nobody else can say that one
    still holds. The manager queue lists the team's (intervention.py)."""
    frag, params = scope.visible_filter(viewer, "decisions")
    rows = db.query(
        f"SELECT id, title, visibility FROM decisions WHERE {frag}"  # noqa: S608 - scope.visible_filter emits only bound marks
        " AND status = 'stale' AND decided_by = ? ORDER BY id",
        (*params, user),
    )
    return keep("decision", rows)[:5]


# Groups, in display order: decide (needs a call), unblock (stuck), commit
# (promised), review (awaits a verdict), notice (worth knowing).
#
# `audience` is "you" for a row addressed to this reader and "team" for a
# shared queue. Shared rows under a "needs you" heading teach the reader to
# skip the page.
def _attention(
    user: str, needs: dict, today: str, week: str, viewer: scope.Viewer, keep: RowFilter
) -> list[dict]:
    items = []
    for ev in needs.get("meetings_awaiting_outcome", []):
        items.append(
            {
                "kind": "meeting",
                "ref_id": ev["id"],
                "visibility": ev["visibility"],
                "group": "notice",
                # "you", though no column names the reader: the two buttons
                # that answer the question are on this card (app/page.tsx).
                "audience": "you",
                "label": f"meeting: {ev['title'][:80]}",
                "reason": (
                    f"it ran {db.local_moment(ev['starts_at'])} and no outcome is recorded"
                    + (f" - agenda: {ev['agenda'][:60]}" if ev["agenda"] else "")
                    + (
                        f". {wording.count(ev['linked'], 'item')} came out of it"
                        if ev.get("linked")
                        else ""
                    )
                ),
                # The event id links each line pasted there back to this
                # meeting.
                "link": f"/ingest?event={ev['id']}",
            }
        )
    for q in needs["open_questions"]:
        items.append(
            {
                "kind": "question",
                "ref_id": q["id"],
                "visibility": q["visibility"],
                "group": "unblock",
                "audience": "you",
                "label": f"question #{q['id']}: {q['question'][:80]}",
                "reason": "assigned to you and still open - someone is waiting on the answer",
                # The row id is in app/dashboard/page.tsx, and
                # lib/hash-target.ts focuses it.
                "link": f"/dashboard#question-{q['id']}",
            }
        )
    for b in needs["your_blockers"]:
        items.append(
            {
                "kind": "blocker",
                "ref_id": b["id"],
                "visibility": b["visibility"],
                "group": "unblock",
                "audience": "you",
                "label": f"blocker #{b['id']}: {b['title']}",
                "reason": f"you own it (impact {b['impact']}) - it escalates on a clock",
                "link": f"/dashboard#blocker-{b['id']}",
            }
        )
    for p in needs["pending_reviews"]:
        sponsored = p["sponsor"] == user
        items.append(
            {
                "kind": "proposal",
                "ref_id": p["id"],
                "visibility": p["visibility"],
                "group": "review",
                "audience": "you" if review.waits_on(p, user) else "team",
                "label": f"proposal #{p['id']}: {p['summary']}",
                "reason": (
                    f"you sponsor this task - {p['proposed_by']} waits for your verdict"
                    if sponsored
                    else f"proposed by {p['proposed_by']} - applies only after a human verdict"
                ),
                "link": f"/review?id={p['id']}",
            }
        )
    for r in needs["intake_to_triage"]:
        items.append(
            {
                "kind": "intake",
                "ref_id": r["id"],
                "visibility": scope.WORKSPACE,
                "group": "decide",
                "audience": "team",
                "label": f"intake #{r['id']}: {r['title']}",
                "reason": "needs an accept, defer, or decline - the requester reads the reason",
                "link": "/intake",
            }
        )
    for d in _own_stale_decisions(user, viewer, keep):
        items.append(
            {
                "kind": "decision",
                "ref_id": d["id"],
                "visibility": d["visibility"],
                "group": "decide",
                "audience": "you",
                "label": f"decision #{d['id']}: {d['title']}",
                "reason": "past its review-by date - reconfirm it or supersede it",
                # The anchor makes /charter show every category
                # (app/charter/page.tsx).
                "link": f"/charter#charter-entry-{d['id']}",
            }
        )
    for c in _own_promises(user, viewer, week, keep):
        overdue = c["due_date"] < today
        items.append(
            {
                "kind": "promise",
                "ref_id": c["id"],
                "visibility": c["visibility"],
                "group": "commit",
                "audience": "you",
                "label": f"promise #{c['id']}: {c['promise'][:80]}",
                "reason": (
                    f"{'OVERDUE since' if overdue else 'due'} {c['due_date']}"
                    + (" - a promise to the team" if c["audience"] == "team" else "")
                ),
                "link": f"/portfolio#promise-{c['id']}",
            }
        )
    proposal_ids = {int(p["id"]) for p in needs["pending_reviews"]}
    visible_notifications = [
        notification
        for notification in needs["notifications"]
        if int(notification.get("pending_change_id") or 0) not in proposal_ids
    ]
    for n, similar in _coalesce(visible_notifications)[:5]:
        items.append(
            {
                "kind": "notification",
                "ref_id": n["id"],
                "visibility": n["visibility"],
                "group": "notice",
                "audience": "you" if n["user"] != "team" else "team",
                "label": _ellipsize(n["message"], 100)
                + (f" (+{similar} similar)" if similar else ""),
                "reason": (
                    "for the whole team - dismiss when read"
                    if n["user"] == "team"
                    else "for you - dismiss when read"
                ),
                "link": n["link"] or "/",
            }
        )
    return items


def _ellipsize(text: str, limit: int) -> str:
    """Cut at a word boundary with an ellipsis where one exists; a single
    space-free run (URL, token) hard-cuts at the limit instead."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ·-")
    return cut + "…"


def _coalesce(notifications: list[dict]) -> list[tuple[dict, int]]:
    """Stack near-duplicates ("claude ingested meeting notes: …" × 3) into one
    entry with a count; dismissing it surfaces the next on reload. Short
    prefixes stay separate - "🚢 Shipped: A" and "🚢 Shipped: B" are distinct
    events, not duplicates."""
    grouped: dict[str, list[dict]] = {}
    for n in notifications:
        prefix = n["message"].split(":", 1)[0]
        key = (
            (n["link"] or "") + "|" + prefix
            if ":" in n["message"] and len(prefix) >= 15
            else f"solo|{n['id']}"
        )
        grouped.setdefault(key, []).append(n)
    return [(g[0], len(g) - 1) for g in grouped.values()]


_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def _standup_suggestion(user: str, since: str) -> str:
    """Derive "yesterday" from what actually happened instead of asking for
    it - the minimum daily ask is one 'today' line plus blockers if any."""
    rows = db.query(
        "SELECT action, detail FROM activity WHERE actor = ? AND created_at >= ?"
        " AND action NOT IN ('delete_chat', 'rename_chat', 'move_chat', 'request_key')"
        " ORDER BY id DESC LIMIT 6",
        (user, since),
    )
    parts = []
    for r in rows[:3]:
        detail = _UUID_RE.sub("…", str(r["detail"] or "")).strip()
        parts.append(f"{str(r['action']).replace('_', ' ')} {detail}".strip()[:60])
    return "; ".join(parts)


def _human_digest(rows: list[dict]) -> list[dict]:
    """The "Since yesterday" card is for teammates, not operators: drop
    chat-housekeeping rows (coalesced to one line per actor) and never show
    raw UUIDs in a human digest. Scans every input row (the query caps at 40)
    so the tidy tally is honest, then caps the combined output at 20.
    NOTE: emits synthetic rows (string id "tidy-<actor>", empty created_at) -
    consumers must not parse ids as ints or sort by created_at."""
    out: list[dict] = []
    tidied: dict[str, int] = {}
    for r in rows:
        if r["action"] in ("delete_chat", "rename_chat", "move_chat"):
            tidied[r["actor"]] = tidied.get(r["actor"], 0) + 1
            continue
        detail = _UUID_RE.sub("…", str(r["detail"] or "")).strip()
        out.append({**r, "detail": detail})
    for actor, n in tidied.items():
        out.append(
            {
                "id": f"tidy-{actor}",
                "actor": actor,
                "action": "tidied",
                "detail": f"{n} chat{'s' if n > 1 else ''}",
                "created_at": "",
            }
        )
    return out[:20]


def _scoped_recent(user: str, since: str) -> list[dict]:
    from .activity import visible_actor_filter

    actor_sql, params = visible_actor_filter(user)
    return db.query(
        f"SELECT * FROM activity WHERE created_at >= ? AND {actor_sql}"  # noqa: S608 - placeholders
        " ORDER BY COALESCE(seq, 0) DESC, id DESC LIMIT 40",
        (since, *params),
    )


def _with_linked(
    meetings: list[dict],
    viewer: scope.Viewer,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None,
) -> list[dict]:
    """Each meeting with `linked`, the rows that came out of it which this
    reader may see. The reader still records the outcome: a link is a hint,
    and FEATURES.md (Meeting outcomes) says Skein never infers one."""
    from .schedule import linked_counts

    counts = linked_counts(
        [int(m["id"]) for m in meetings], viewer, resource_filter=resource_filter
    )
    return [{**m, "linked": counts.get(int(m["id"]), 0)} for m in meetings]


def my_day(
    user: str,
    viewer: scope.Viewer = scope.NOBODY,
    row_filter: RowFilter | None = None,
    mixed_filter: Callable[[list[dict]], list[dict]] | None = None,
    allow_unclassified: bool = True,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
    review_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
    review_allow_unclassified: bool = True,
) -> dict:
    """`viewer`, not just `user`: these three lists are addressed to a person
    BY NAME, and a name is self-asserted in trusted-header mode. Keyed on the
    name alone, `X-User: ava` with no credential returned Ava's private task
    and blocker titles, which is the one thing docs/VISIBILITY.md decision 3
    refuses. The filter also expires access the moment somebody leaves a crew
    - membership is checked at the write, and this read outlives it.
    """
    from .work import redact_task_relationships

    # The team's day: due_date and committed_week carry no zone.
    local_today = db.today()
    today = local_today.isoformat()
    week = (local_today + timedelta(days=7)).isoformat()
    # created_at is a UTC instant, so this bound is one too.
    yesterday = db.local_midnight_utc(local_today - timedelta(days=1))
    # The label that `committed_week` stores (weekly.py).
    iso = local_today.isocalendar()
    this_week = f"{iso.year}-W{iso.week:02d}"

    q_f, q_p = scope.visible_filter(viewer, "questions")
    b_f, b_p = scope.visible_filter(viewer, "blockers")
    t_f, t_p = scope.visible_filter(viewer, "tasks")

    from .schedule import meetings_awaiting_outcome

    pending_rows, pending_total = review.pending_changes_summary(
        viewer,
        limit=review.REVIEW_PAGE_LIMIT,
        person=user,
        resource_filter=review_filter,
        allow_unclassified=review_allow_unclassified,
    )
    pending_reviews = [
        {
            "visibility": tier,
            **{
                key: row.get(key)
                for key in (
                    "id",
                    "entity",
                    "entity_id",
                    "action",
                    "summary",
                    "proposed_by",
                    "requested_by",
                    "sponsor",
                    "created_at",
                    "review_visibility",
                    "review_crew_id",
                    "review_owner",
                )
            },
        }
        for row, tier in zip(pending_rows, review.audience(pending_rows), strict=True)
    ]
    needs_you = {
        "meetings_awaiting_outcome": _with_linked(
            meetings_awaiting_outcome(viewer), viewer, resource_filter
        ),
        "open_questions": db.query(
            f"SELECT * FROM questions WHERE status = 'open' AND assigned_to = ? AND {q_f}"  # noqa: S608 - scope.visible_filter emits only bound marks
            " ORDER BY id",
            (user, *q_p),
        ),
        # The first page of the queue that Approvals reads, then the later
        # rows that wait on this reader.
        "pending_reviews": pending_reviews,
        "your_blockers": db.query(
            f"SELECT * FROM blockers WHERE status != 'resolved' AND owner = ? AND {b_f}"  # noqa: S608 - scope.visible_filter emits only bound marks
            " ORDER BY created_at",
            (user, *b_p),
        ),
        "intake_to_triage": db.query(
            f"SELECT id, title, requester, status, score FROM intake_requests"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
            f" WHERE {WORKSPACE_ONLY} AND status IN ('submitted', 'scored')"
            " ORDER BY score DESC LIMIT 10"
        ),
        # UNREAD_FOR, never a second copy of it: a 'team' row is one shared
        # record, and each person reads it for themselves (notification_reads).
        #
        # A notice about a blocker the reader owns repeats the blocker row. It
        # is dropped here and not in _attention, because the policy filter strips
        # source_entity (notifications._public_row) before _attention runs.
        # {b_f} is the filter of `your_blockers`: a reader who does not
        # get the row keeps the notice.
        "notifications": db.query(
            f"SELECT * FROM notifications WHERE {notifications.UNREAD_FOR}"  # noqa: S608 - module constant with bound marks
            " AND NOT (source_entity = 'blocker' AND source_id IN"
            f"  (SELECT id FROM blockers WHERE status != 'resolved' AND owner = ? AND {b_f}))"
            " ORDER BY id DESC LIMIT 20",
            (user, user, user, *b_p),
        ),
    }
    # One notice per source row, the newest. Here for the same reason: the
    # policy filter strips source_entity before _attention runs.
    seen_sources: set[tuple[str, int]] = set()
    deduped_notifications = []
    for n in needs_you["notifications"]:  # ORDER BY id DESC: newest first
        key = (n["source_entity"], int(n["source_id"] or 0))
        if n["source_entity"] and n["source_id"]:
            if key in seen_sources:
                continue
            seen_sources.add(key)
        # The tier of the record that the text quotes, as it was when the notice
        # was written. "": the notice names no such record.
        source = json.loads(n["source_policy_context"] or "{}")
        tier = scope.WORKSPACE if n["user"] == "team" else source.get("classification", "")
        deduped_notifications.append({**n, "visibility": tier})
    needs_you["notifications"] = deduped_notifications
    result: dict[str, Any] = {
        "user": user,
        "date": today,
        "needs_you": needs_you,
        # The full count, because the list has a LIMIT.
        "pending_reviews_total": pending_total,
        # Sent, so the browser does not compute an ISO week in its own time
        # zone.
        "this_week": this_week,
        "your_work": {
            # Urgent or overdue work leads, because it changes the plan. Then
            # this week's commitment, then work already started, then priority
            # and date.
            "tasks": redact_task_relationships(
                db.query(
                    "SELECT * FROM tasks WHERE assignee = ?"  # noqa: S608 - scope.visible_filter emits only bound marks
                    f" AND status IN ('todo', 'in_progress', 'blocked') AND {t_f}"
                    " ORDER BY CASE WHEN priority = 'urgent'"
                    "   OR (due_date IS NOT NULL AND due_date < ?) THEN 0 ELSE 1 END,"
                    " CASE WHEN committed_week = ? THEN 0 ELSE 1 END,"
                    " CASE status WHEN 'in_progress' THEN 0 ELSE 1 END,"
                    " CASE priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1"
                    " WHEN 'medium' THEN 2 ELSE 3 END, due_date IS NULL, due_date LIMIT 200",
                    (user, *t_p, today, this_week),
                ),
                viewer,
            ),
            # The tier filter wraps both arms: a task stays assigned after its
            # assignee leaves the crew, and an unowned one is for its readers.
            "due_soon": redact_task_relationships(
                db.query(
                    "SELECT * FROM tasks WHERE status NOT IN ('done', 'void') AND due_date IS NOT NULL"  # noqa: S608 - scope.visible_filter emits only bound marks
                    f" AND due_date <= ? AND {t_f}"
                    " AND (assignee = ? OR assignee = '')"
                    " ORDER BY due_date NULLS FIRST LIMIT 50",
                    (week, *t_p, user),
                ),
                viewer,
            ),
            "standup_suggestion": _standup_suggestion(user, yesterday),
        },
        "team": {
            "recently_shipped": db.query(
                f"SELECT id, name, closed_at FROM engagements WHERE status = 'closed'"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
                f" AND {WORKSPACE_ONLY} AND closed_at >= ?",
                (db.local_midnight_utc(local_today - timedelta(days=2)),),
            ),
            # A blocker the reader owns is already in `needs_you`.
            "escalated_blockers": db.query(
                f"SELECT * FROM blockers WHERE status = 'escalated' AND owner != ?"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
                f" AND {WORKSPACE_ONLY} ORDER BY created_at",
                (user,),
            ),
            "todays_events": team_day_events(local_today),
            # scoped like /activity: your own strand plus agents and system -
            # My Day must not be the surface where colleagues watch each other
            "recent_activity": _human_digest(_scoped_recent(user, yesterday)),
        },
    }
    if row_filter is not None:
        needs = result["needs_you"]
        needs["open_questions"] = row_filter("question", needs["open_questions"])
        needs["meetings_awaiting_outcome"] = row_filter("event", needs["meetings_awaiting_outcome"])
        needs["your_blockers"] = row_filter("blocker", needs["your_blockers"])
        needs["intake_to_triage"] = row_filter("intake", needs["intake_to_triage"])
        # With a review_filter, pending_reviews arrives filtered by the review
        # policy. A second pass under this policy makes the list and
        # attention_count disagree.
        if mixed_filter is not None and review_filter is None:
            needs["pending_reviews"] = mixed_filter(needs["pending_reviews"])
        from .notifications import policy_filter as filter_notifications

        needs["notifications"] = filter_notifications(
            needs["notifications"],
            resource_filter,
            allow_unclassified=allow_unclassified,
            viewer=viewer,
        )
        result["your_work"]["tasks"] = row_filter("task", result["your_work"]["tasks"])
        result["your_work"]["due_soon"] = row_filter("task", result["your_work"]["due_soon"])
        if not allow_unclassified:
            result["your_work"]["standup_suggestion"] = ""
        result["team"]["recently_shipped"] = row_filter(
            "engagement", result["team"]["recently_shipped"]
        )
        result["team"]["escalated_blockers"] = row_filter(
            "blocker", result["team"]["escalated_blockers"]
        )
        result["team"]["todays_events"] = row_filter("event", result["team"]["todays_events"])
        result["team"]["recent_activity"] = (
            row_filter("activity", result["team"]["recent_activity"]) if allow_unclassified else []
        )
    attention = _attention(user, needs_you, today, week, viewer, row_filter or _keep_all)
    result["attention"] = attention
    # The header reads this number, and attention_count gives the same one to
    # the tab and the CLI (test_attention_count_matches_the_page).
    result["attention_total"] = sum(
        1 for a in attention if a["audience"] == "you" and a["group"] != "notice"
    )
    return result


def attention_count(
    user: str,
    viewer: scope.Viewer = scope.NOBODY,
    review_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
    review_allow_unclassified: bool = True,
    row_filter: RowFilter | None = None,
) -> dict:
    """Two numbers, because two readers ask two different questions.

    `inbox` is the nav badge on Inbox and counts ONLY what lives there -
    proposals awaiting a verdict and requests awaiting triage. Counting a
    blocker or a question here made the badge promise things the destination
    does not show (a 3 that lands on an empty page).

    `yours` is what is addressed to this person BY NAME and asks something of
    them: assigned open questions, owned unresolved blockers, own promises due
    inside a week, own stale decisions, proposals they asked for, and
    acceptances of tasks they sponsor. It is what the tab title and
    `skein attention` carry, and both of those say "waiting on you" - a
    sentence the Inbox number cannot honestly make.

    It MUST equal `my_day`'s `attention_total`, which the header prints: the
    two are read side by side, on a tab and the page that tab opens. Every arm
    below therefore mirrors an arm of `_attention` - the same predicate AND the
    same cap.
    `test_attention_count_matches_the_page` holds the pair together.

    `yours` takes the VIEWER as well as the name, because keying on the
    reader's own name is not enough to match the page. A crew-tier question can
    legitimately be assigned to somebody the crew filter then hides from a weak
    viewer: `_attention` splices `visible_filter` and drops it, so a count that
    tested `assigned_to` alone read "(1) waiting on you" over a page whose
    header said 0 and whose body showed nothing to act on
    (`test_a_row_the_viewer_cannot_read_is_counted_by_neither`).

    `inbox` counts the readable FIFO queue behind Approvals. My Day uses the
    same count, so denied rows cannot make the badge promise work the page omits.

    `row_filter` is the policy filter my_day applies to questions, blockers,
    promises, decisions and intake. The rows it can hide are counted as rows,
    not as COUNT(*), or the tab counts what the page withholds.
    """
    local_today = db.today()
    week = (local_today + timedelta(days=7)).isoformat()
    q_f, q_p = scope.visible_filter(viewer, "questions")
    b_f, b_p = scope.visible_filter(viewer, "blockers")
    pending, pending_total = review.pending_changes_summary(
        viewer,
        limit=review.REVIEW_PAGE_LIMIT,
        person=user,
        resource_filter=review_filter,
        allow_unclassified=review_allow_unclassified,
    )
    own_reviews = sum(1 for row in pending if review.waits_on(row, user))
    keep = row_filter or _keep_all
    filtered = len(_own_promises(user, viewer, week, keep))
    filtered += len(_own_stale_decisions(user, viewer, keep))
    filtered += len(
        keep(
            "question",
            db.query(
                f"SELECT * FROM questions WHERE status = 'open' AND assigned_to = ? AND {q_f}",  # noqa: S608 - scope.visible_filter emits only bound marks
                (user, *q_p),
            ),
        )
    ) + len(
        keep(
            "blocker",
            db.query(
                f"SELECT * FROM blockers WHERE status != 'resolved' AND owner = ? AND {b_f}",  # noqa: S608 - scope.visible_filter emits only bound marks
                (user, *b_p),
            ),
        )
    )
    intake = len(
        keep(
            "intake",
            db.query(
                "SELECT id, title, requester, status, score FROM intake_requests"  # noqa: S608 - scope.WORKSPACE_ONLY is a module constant
                f" WHERE {WORKSPACE_ONLY} AND status IN ('submitted', 'scored')"
                " ORDER BY score DESC LIMIT 10"
            ),
        )
    )
    # Notifications and `chats` are in neither arm: My Day's header leaves out
    # the `notice` group, and a chat message is on neither page.
    # viewer.name is "" for a weak identity, which cannot open a shared chat.
    return {
        "inbox": pending_total + intake,
        "yours": own_reviews + filtered,
        "chats": chat_threads.unread_shared_count(viewer.name),
    }
