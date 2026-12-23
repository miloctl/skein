"""One ranked queue of what a manager could actually do something about.

Skein computes the manager's evidence in seven places that never met:
engagement health, the escalated blocker register, overdue given promises,
unowned due work, undispositioned findings, stale decisions, and stale WIP.
Each has its own page, its own ordering and its own vocabulary, and no reader
has ever seen them ranked against each other. The count is the ARMS below, and
docs/FEATURES.md states the same seven - a number in two places disagreed once
already.

Composition only - no table, no write path, no new habit. Every row here is a
row one of those engines already produced, restated in one shape and ordered by
consequence. The receipt travels with it, so a reader can disagree with the
ranking without leaving the page.

Deliberately NOT a score anybody sees. The rank exists to order the list; the
row says what is true and what to do about it, and a manager who reads the
receipt and skips the item has used this correctly.
"""

import re
from collections.abc import Callable
from datetime import date, timedelta

from .. import db
from . import refs, scope, wording
from .slas import STALE_WIP_DAYS

# Not measurements. An order the team can argue with: a commitment already
# broken comes above one about to break, and both come above work that is only
# untidy.
#
# The kind alone sets the band. Reach and age order the rows inside it
# (_order), because a sum lets an old untidy row climb past a broken
# commitment.
_WEIGHT = {
    "blocker_escalated": 100,
    "engagement_red": 90,
    "promise_overdue": 80,
    "finding_high": 70,
    "engagement_yellow": 40,
    "finding_medium": 35,
    "decision_stale": 30,
    "work_unowned": 25,
    "stale_wip": 20,
    "finding_low": 10,
}


def _age_days(stamp: str | None) -> int:
    """Whole days since a stored timestamp or date, floored at 0.

    A future date scores 0 rather than a negative. Without the floor a task due
    next week subtracts from its own weight and sorts below rows of the same
    kind that are merely younger.
    """
    if not stamp:
        return 0
    try:
        day = db.local_day(stamp) if "T" in stamp else stamp[:10]
        gap = db.today() - date.fromisoformat(day)
    except ValueError:
        return 0
    return max(0, gap.days)


def _order(kind: str, *, age: int = 0, reach: int = 0) -> tuple[int, int, int]:
    """The sort key: band, then reach, then age. Higher sorts earlier.

    A tuple, not a sum. Age is capped at 30 days - past that a thing is not
    getting more urgent, it is getting ignored - and an uncapped term would pin
    one forgotten row to the top of its band forever.
    """
    return (_WEIGHT.get(kind, 10), reach, min(age, 30))


# A rule belongs here only if an arm below emits the same row. The arm names
# the owner and the action, and the finding stays on /insights. A rule whose
# row no arm emits is lost from this queue.
_RESTATED_BY_A_RAW_ARM = frozenset(
    {
        "decision_decay",  # section 6 emits the decision itself
        "aging_wip",  # section 7 emits the task itself
    }
)

# Rules that only whoever runs the server can act on. They stay on /insights,
# in the digest and on /settings. `budget` is absent on purpose: the people in
# the meeting decide about spend.
_SYSTEM_AUDIENCE = frozenset(
    {
        "job_stale",  # the scheduler did not run - process/config
        "activity_chain_broken",  # compare ledger against backups - operator
        "ledger_rows_adopted",  # same remediation path as the chain rule
        "flock_member_failing",  # fix is a persona file and the model it names
        "token_anomaly",  # model-spend telemetry, not assignable work
        "turn_runaway",  # a runaway agent turn - operator inspects the run
    }
)

_RULE_LABELS = {
    "job_stale": "Scheduled job",
    "activity_chain_broken": "Activity ledger integrity",
    "ledger_rows_adopted": "Activity ledger recovery",
    "flock_member_failing": "Flock member",
    "token_anomaly": "Model token anomaly",
    "turn_runaway": "Long agent turn",
    "review_stall": "Review queue",
    "rejection_spike": "Review quality",
    "plan_drift": "Plan drift",
    "interrupt_load": "Unplanned work",
}


def finding_audience(rule_id: str) -> str:
    return "system" if rule_id in _SYSTEM_AUDIENCE else "team"


def finding_label(rule_id: str) -> str:
    return _RULE_LABELS.get(rule_id, rule_id.replace("_", " ").capitalize())


# A finding is filed at most once per ISO week, so a condition that clears on
# Tuesday stays listed until Sunday. These rules are one cheap read, made again
# when the queue is built. A rule about a window (rejection_spike) does not
# belong here: it stays true of its window.
def _review_stall_still_true(finding: dict) -> bool:
    from .insights import _r_review_stall

    return bool(_r_review_stall())


def _promise_still_ahead(finding: dict) -> bool:
    from .insights import promise_due_text

    # Section 3 emits an overdue promise itself, so its finding stays out. So
    # does one that quotes the promise as it was before an edit.
    row = db.query_one(
        "SELECT due_date, promise, to_whom FROM promises WHERE id = ? AND status = 'open' AND due_date >= ?"  # noqa: S608 - module constant
        f" AND {scope.WORKSPACE_ONLY}",
        (finding["receipt"].get("promise_id", 0), db.today().isoformat()),
    )
    return row is not None and finding["message"] == promise_due_text(row)


def _question_still_open(finding: dict) -> bool:
    # The status by id and nothing else, so no text of the row leaves here.
    row = db.query_one(
        "SELECT 1 FROM questions WHERE id = ? AND status = 'open'",
        (finding["receipt"].get("question_id", 0),),
    )
    return row is not None


_RECHECK = {
    "promise_due": _promise_still_ahead,
    "review_stall": _review_stall_still_true,
    "question_aging": _question_still_open,
}


def _quoted_record(finding: dict) -> tuple[str, int] | None:
    """The one record whose text a finding holds, read from its receipt."""
    for key, value in (finding.get("receipt") or {}).items():
        entity = key.removesuffix("_id")
        # task_abandoned stores the task itself.
        record_id = value.get("id") if isinstance(value, dict) else value
        if entity in refs.TARGETS and isinstance(record_id, int):
            return entity, record_id
    return None


def _still_true(finding: dict) -> bool:
    probe = _RECHECK.get(finding["rule_id"])
    if probe is None:
        return True
    try:
        return bool(probe(finding))
    except Exception:  # a malformed receipt must not empty the arm
        return True


def _dedupe(rows: list[dict]) -> list[dict]:
    """One row per (entity, id), keeping the strongest band it appeared in.

    The sources overlap by design - a task that is unassigned, due, in progress
    and untouched satisfies both the unowned arm and the stale-WIP arm. Left in,
    the manager reads the same task twice inside one ranked list, and the page
    hands React a duplicate key.

    Takes an already-sorted list, so the first appearance is the strongest one.
    """
    seen: set[tuple[str, int]] = set()
    out = []
    for row in rows:
        key = (row["entity"], row["entity_id"])
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


# Rules whose message ends with what to do (insights.py). Add a rule here when
# its message ends that way, or its row shows the generic line.
_ENDS_WITH_INSTRUCTION = frozenset(
    {
        "authority_stale",
        "budget",
        "experiment_overdue",
        "meeting_no_outcome",
        "plan_drift",
        "rejection_spike",
    }
)


def _finding_action(finding: dict) -> str:
    """What to do about a finding: the rule's own instruction when its message
    ends with one, and the generic triage verbs when it does not."""
    if finding["rule_id"] in _ENDS_WITH_INSTRUCTION:
        # The last separator, because a quoted title can hold one too.
        tail = re.split(r" - |\. ", finding["message"])[-1].rstrip(".")
        return tail[:1].upper() + tail[1:]
    return "Convert it to work, defer it with a date, or dismiss it with a reason"


def _finding_receipt(finding: dict) -> str:
    """A finding's stored receipt as one sentence naming its rows.

    `findings.receipt` is a JSON object recorded when the rule fired
    (services/insights.py) - the ids and numbers behind the claim. A key ending
    in `_id` whose stem names an entity becomes a reference, so
    `{"promise_id": 1}` reads "promise #1" and services/refs.py resolves it to
    a link. Everything else renders as `key: value`, in the order the rule
    wrote it. A rule that stored nothing falls back to its own message, which
    is worse than a receipt and better than an empty line.
    """
    parts = []
    for key, value in (finding.get("receipt") or {}).items():
        stem = key[:-3] if key.endswith("_id") else ""
        if stem in refs.TARGETS and isinstance(value, int):
            parts.append(f"{stem} #{value}")
        elif isinstance(value, list):
            # A rule can store whole rows (review_stall). The count and the ids
            # are the receipt.
            ids = [v["id"] for v in value if isinstance(v, dict) and isinstance(v.get("id"), int)]
            named = f" ({', '.join(f'#{i}' for i in ids[:5])})" if ids else ""
            parts.append(f"{key.replace('_', ' ')}: {wording.count(len(value), 'row')}{named}")
        else:
            parts.append(f"{key.replace('_', ' ')}: {value}")
    return ", ".join(parts) if parts else finding["message"]


def interventions(
    viewer: scope.Viewer = scope.NOBODY,
    limit: int = 12,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
) -> list[dict]:
    """The manager's queue, most consequential first.

    Viewer-scoped: this composes rows that carry tiers, and a queue assembled
    from rows the caller cannot open would leak both the row and the fact that
    it exists.

    The findings arm is the one unscoped read. `findings` carries no visibility
    column (001_baseline.sql) - a tier filter there would filter on nothing.
    """
    from . import policy_context
    from .insights import list_findings
    from .portfolio import engagement_health
    from .work import downstream

    out: list[dict] = []
    today = db.today().isoformat()

    # 1. Engagement health.
    for eng in engagement_health(viewer, resource_filter=resource_filter):
        if eng["health"] == "green":
            continue
        red = eng["health"] == "red"
        out.append(
            {
                "kind": "engagement_red" if red else "engagement_yellow",
                "entity": "engagement",
                "entity_id": eng["id"],
                "title": eng["name"],
                "condition": f"health is {eng['health']}",
                "owner": eng["lead"] or "",
                "action": (
                    "Check the receipts, then re-plan, change the staff, or accept the date"
                    if red
                    else "Start with the receipt closest to the date, or re-plan now"
                ),
                "receipts": [refs.receipt(r) for r in eng["receipts"]],
                "order": _order(
                    "engagement_red" if red else "engagement_yellow",
                    reach=len(eng["receipts"]),
                ),
                "link": f"/engagement/{eng['id']}",
            }
        )

    # 2. Escalated blockers.
    bfrag, bp = scope.visible_filter(viewer, "blockers", alias="b")
    for b in db.query(
        f"SELECT b.id, b.title, b.owner, b.impact, b.escalated_at, b.created_at, b.task_id"  # noqa: S608 - scope.visible_filter emits only bound marks
        # The LIMIT comes before the `downstream` walk, which costs several
        # queries per row. Oldest escalation first.
        f" FROM blockers b WHERE b.status = 'escalated' AND {bfrag}"
        " ORDER BY b.escalated_at NULLS FIRST, b.created_at LIMIT 10",
        tuple(bp),
    ):
        reach = len(downstream(b["task_id"], viewer)["unblocks"]) if b["task_id"] else 0
        out.append(
            {
                "kind": "blocker_escalated",
                "entity": "blocker",
                "entity_id": b["id"],
                "title": b["title"],
                "condition": f"blocker #{b['id']} escalated at {b['impact']} impact",
                "owner": b["owner"] or "",
                "action": (
                    f"Unblock {b['owner']} or take it off them"
                    if b["owner"]
                    else "Give it an owner - nobody holds this one"
                ),
                "receipts": [
                    refs.receipt(
                        f"blocker #{b['id']} {wording.quoted(b['title'])} escalated"
                        + (f", holding up {reach} task{'' if reach == 1 else 's'}" if reach else "")
                    )
                ],
                "order": _order("blocker_escalated", age=_age_days(b["escalated_at"]), reach=reach),
                # The row id is in app/dashboard/page.tsx.
                "link": f"/dashboard#blocker-{b['id']}",
            }
        )

    # 3. Overdue promises that the team gave, to outsiders and to each other.
    for p in db.query(
        f"SELECT id, promise, to_whom, due_date, created_by FROM promises"  # noqa: S608 - module constant
        f" WHERE status = 'open' AND direction = 'given' AND {scope.WORKSPACE_ONLY}"
        " AND due_date IS NOT NULL AND due_date < ? ORDER BY due_date",
        (today,),
    ):
        out.append(
            {
                "kind": "promise_overdue",
                "entity": "promise",
                "entity_id": p["id"],
                "title": p["promise"][:80],
                "condition": f"promise to {p['to_whom'] or 'the team'} is past its date",
                "owner": p["created_by"] or "",
                "action": "Settle it or renegotiate the date - the other side is still waiting",
                "receipts": [refs.receipt(f"promise #{p['id']} was due {p['due_date']}")],
                "order": _order("promise_overdue", age=_age_days(p["due_date"])),
                "link": f"/portfolio#promise-{p['id']}",
            }
        )

    # 4. Due work with no owner.
    tfrag, tp = scope.visible_filter(viewer, "tasks", alias="t")
    for t in db.query(
        f"SELECT t.id, t.title, t.due_date FROM tasks t"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" WHERE t.assignee = '' AND t.status NOT IN ('done', 'void') AND {tfrag}"
        " AND t.due_date IS NOT NULL AND t.due_date <= ? ORDER BY t.due_date LIMIT 10",
        (*tp, today),
    ):
        out.append(
            {
                "kind": "work_unowned",
                "entity": "task",
                "entity_id": t["id"],
                "title": t["title"],
                "condition": "due and nobody owns it",
                "owner": "",
                "action": "Assign it or drop it - until somebody owns it, nobody acts on it",
                "receipts": [refs.receipt(f"task #{t['id']} was due {t['due_date']}")],
                "order": _order("work_unowned", age=_age_days(t["due_date"])),
                "link": f"?task={t['id']}",
            }
        )

    # 5. Findings with no disposition. Every filter runs before the [:30], or a
    # skipped row spends a slot.
    fresh = [
        f
        for f in list_findings(weeks=4, limit=200)
        if not f["disposition"]
        and f"finding_{f['severity']}" in _WEIGHT
        and f["rule_id"] not in _RESTATED_BY_A_RAW_ARM
        and f["rule_id"] not in _SYSTEM_AUDIENCE
        and _still_true(f)
    ]
    if resource_filter is not None:
        # The filter at the end of this function judges the finding. The text
        # belongs to the record, so a rule that denies the record decides too.
        quoted = {f["id"]: _quoted_record(f) for f in fresh}
        contexts = policy_context.resource_contexts([q for q in quoted.values() if q], viewer)
        fresh = [
            f
            for f in fresh
            if (record := quoted[f["id"]]) is None
            or (record in contexts and resource_filter(*record, contexts[record]))
        ]
    for f in fresh[:30]:
        kind = f"finding_{f['severity']}"
        out.append(
            {
                "kind": kind,
                "entity": "finding",
                "entity_id": f["id"],
                "title": f["message"],
                "condition": f"{f['severity']} · {f.get('label') or finding_label(str(f['rule_id']))}",
                # `subject` is a dedupe key such as "promise-1", and not a
                # person.
                "owner": "",
                "action": _finding_action(f),
                "receipts": [refs.receipt(_finding_receipt(f))],
                "order": _order(kind),
                # engagement_brief._mine narrows on this value, and the link
                # below uses it.
                "engagement_id": (
                    f["receipt"].get("engagement_id")
                    if isinstance(f.get("receipt"), dict)
                    else None
                ),
                "link": (
                    f"/engagement/{f['receipt']['engagement_id']}"
                    if isinstance(f.get("receipt"), dict) and f["receipt"].get("engagement_id")
                    else "/insights"
                ),
            }
        )

    # 6. Stale decisions. My Day shows a person only their own (briefing.py).
    for d in db.query(
        f"SELECT id, title, decided_by, review_by FROM decisions"  # noqa: S608 - module constant
        f" WHERE status = 'stale' AND {scope.WORKSPACE_ONLY} ORDER BY review_by NULLS FIRST LIMIT 10"
    ):
        out.append(
            {
                "kind": "decision_stale",
                "entity": "decision",
                "entity_id": d["id"],
                "title": d["title"],
                "condition": "past its review-by date",
                "owner": d["decided_by"] or "",
                "action": "Reconfirm it, supersede it, or hand it to somebody who can",
                "receipts": [
                    refs.receipt(f"decision #{d['id']} was due for review {d['review_by']}")
                ],
                "order": _order("decision_stale", age=_age_days(d["review_by"])),
                "link": f"/charter#charter-entry-{d['id']}",
            }
        )

    # 7. Work in progress that has not moved.
    cutoff = db.local_midnight_utc(db.today() - timedelta(days=STALE_WIP_DAYS))
    for t in db.query(
        f"SELECT t.id, t.title, t.assignee, t.updated_at FROM tasks t"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" WHERE t.status = 'in_progress' AND {tfrag} AND t.updated_at < ?"
        " ORDER BY t.updated_at LIMIT 10",
        (*tp, cutoff),
    ):
        out.append(
            {
                "kind": "stale_wip",
                "entity": "task",
                "entity_id": t["id"],
                "title": t["title"],
                "condition": f"in progress and not moved for more than {STALE_WIP_DAYS} days",
                "owner": t["assignee"] or "",
                "action": "Ask the assignee what the task needs",
                "receipts": [
                    refs.receipt(f"task #{t['id']} last moved {db.local_day(t['updated_at'])}")
                ],
                "order": _order("stale_wip", age=_age_days(t["updated_at"])),
                "link": f"?task={t['id']}",
            }
        )

    if resource_filter is not None:
        contexts = policy_context.resource_contexts(
            [(str(row["entity"]), int(row["entity_id"])) for row in out],
            viewer,
        )
        out = [
            row
            for row in out
            if resource_filter(
                str(row["entity"]),
                int(row["entity_id"]),
                contexts.get((str(row["entity"]), int(row["entity_id"])), {}),
            )
        ]

    # `order` never leaves this function: a number beside a row invites an
    # argument about the number.
    out.sort(key=lambda r: (tuple(-v for v in r["order"]), r["entity"], r["entity_id"]))
    out = _dedupe(out)
    for row in out:
        row.pop("order")
    return out[: max(1, min(int(limit), 50))]
