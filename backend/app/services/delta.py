"""A read-only recent summary and explicit per-reader review metadata."""

import hashlib
import json
from datetime import timedelta

from .. import db
from . import refs, scope, wording

FINDING_CAP = 50
PROJECTION_VERSION = 1


def _review_metadata(user: str) -> dict:
    row = db.query_one("SELECT value FROM app_settings WHERE key = ?", (f"delta_reviewed:{user}",))
    return json.loads(row["value"]) if row else {"revision": 0, "snapshot_id": ""}


def brief(user: str, viewer: scope.Viewer = scope.NOBODY) -> dict:
    """Seven team dates. Review state never changes what is returned."""
    from .portfolio import engagement_health, health_changes

    today = db.today()
    start = today - timedelta(days=6)
    day = start.isoformat()
    since = db.local_midnight_utc(start)
    until = db.local_midnight_utc(today + timedelta(days=1))
    items: list[dict] = []

    # Only moves. A color that stands still belongs to the manager queue
    # (intervention.py).
    for moved in health_changes(engagement_health(viewer, as_of=today), start):
        worse = _WORSE.get((moved["from"] or "", moved["to"]))
        # Every engagement is unscored before the first daily snapshot, so a
        # first green is not news.
        if not moved["from"] and moved["to"] == "green":
            continue
        items.append(
            {
                "kind": "health_moved",
                "entity": "engagement",
                "entity_id": moved["id"],
                "headline": (
                    f"{moved['name']} went {moved['to']}"
                    if moved["from"]
                    else f"{moved['name']} is scored {moved['to']} for the first time"
                ),
                "direction": "worse" if worse else "better" if worse is False else "new",
                "receipts": [
                    refs.receipt(
                        f"engagement #{moved['id']} {moved['from'] or 'unscored'} to {moved['to']}"
                    )
                ],
                "link": f"/engagement/{moved['id']}",
            }
        )

    # The filter and the dedupe come before the cap, or old and system findings
    # hide the new ones and the summary still reads quiet.
    from .insights import ADOPTION_RULE
    from .intervention import _SYSTEM_AUDIENCE

    eligible = (
        "(SELECT DISTINCT ON (f.rule_id, f.subject)"
        " f.id, f.rule_id, f.subject, f.severity, f.message, f.created_at"
        " FROM findings f WHERE f.created_at >= ? AND f.created_at < ?"
        " AND NOT (f.rule_id = ANY(?))"
        # By finding id, not by subject: a resolved subject can fire again
        # (insights._suppressed).
        " AND NOT EXISTS (SELECT 1 FROM finding_dispositions d WHERE d.finding_id = f.id)"
        " AND NOT EXISTS (SELECT 1 FROM findings old WHERE old.rule_id = f.rule_id"
        " AND old.subject = f.subject AND old.created_at < ?)"
        " ORDER BY f.rule_id, f.subject, f.created_at, f.id) eligible"
    )
    window = (since, until, sorted(_SYSTEM_AUDIENCE), since)
    findings = db.query(
        "SELECT * FROM " + eligible + " WHERE rule_id <> ?"  # noqa: S608 - fixed SQL, values bound
        " ORDER BY CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1"
        " WHEN 'low' THEN 2 ELSE 3 END, created_at, id LIMIT ?",
        (*window, ADOPTION_RULE, FINDING_CAP + 1),
    )
    # One row for all unused field-guide cards, outside the cap: a new install
    # files one finding per card, and a truncated summary cannot be marked
    # reviewed.
    adoption = db.query(
        "SELECT id, severity, subject FROM " + eligible + " WHERE rule_id = ?"  # noqa: S608 - fixed SQL, values bound
        " ORDER BY created_at, id",
        (*window, ADOPTION_RULE),
    )
    truncated = len(findings) > FINDING_CAP
    for f in findings[:FINDING_CAP]:
        items.append(
            {
                "kind": "finding_new",
                "entity": "finding",
                "entity_id": f["id"],
                "headline": f["message"],
                "rule_id": f["rule_id"],
                "severity": f["severity"],
                "direction": "new",
                "receipts": [refs.receipt(f"finding #{f['id']} ({f['severity']})")],
                "link": "/insights",
            }
        )
    if adoption:
        from .fieldguide import UNADOPTED_GRACE_DAYS, registry

        count = len(adoption)
        one = count == 1
        features = {k["id"]: k["feature"] for k in registry()}
        items.append(
            {
                "kind": "finding_new",
                "entity": "finding",
                "entity_id": adoption[0]["id"],
                "headline": (
                    f"{count} field-guide feature{'' if one else 's'}"
                    f" {'has' if one else 'have'} no team-wide first use"
                    f" {UNADOPTED_GRACE_DAYS} days after {'it' if one else 'they'}"
                    " entered the field guide."
                ),
                "rule_id": ADOPTION_RULE,
                "severity": "low",
                "direction": "new",
                # The feature name tells the receipts apart. quoted() keeps
                # refs from parsing the name as a link.
                "receipts": [
                    refs.receipt(
                        f"finding #{f['id']} ({f['severity']}):"
                        f" {wording.quoted(features.get(f['subject'], f['subject']))}"
                    )
                    for f in adoption
                ],
                "link": "/insights",
            }
        )

    # A promise is overdue from the day after its due date, so the first day of
    # the window needs the due date before it.
    for p in db.query(
        f"SELECT id, promise, to_whom, due_date FROM promises"  # noqa: S608 - module constant
        f" WHERE status = 'open' AND direction = 'given' AND {scope.WORKSPACE_ONLY}"
        " AND due_date IS NOT NULL AND due_date < ? AND due_date >= ?"
        " ORDER BY due_date, id",
        (today.isoformat(), (start - timedelta(days=1)).isoformat()),
    ):
        items.append(
            {
                "kind": "promise_broke",
                "entity": "promise",
                "entity_id": p["id"],
                "headline": f"The promise to {p['to_whom'] or 'the team'} passed its date",
                "direction": "worse",
                "receipts": [refs.receipt(f"promise #{p['id']} was due {p['due_date']}")],
                "link": f"/portfolio#promise-{p['id']}",
            }
        )

    tfrag, tp = scope.visible_filter(viewer, "tasks", alias="t")
    for c in db.query(
        # The task's own filter too: the row quotes its title, and a sponsor
        # can lose the right to read it.
        "SELECT p.id, p.entity_id, t.title FROM pending_changes p"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" JOIN tasks t ON t.id = p.entity_id AND {tfrag}"
        " WHERE p.entity = 'task_completion' AND p.status = 'pending'"
        " AND t.sponsor = ? AND p.created_at >= ? AND p.created_at < ?"
        " ORDER BY p.created_at, p.id",
        (*tp, user, since, until),
    ):
        items.append(
            {
                "kind": "acceptance_waiting",
                "entity": "proposal",
                "entity_id": c["id"],
                "headline": f"An agent submitted '{c['title']}' for your acceptance",
                "direction": "new",
                "receipts": [refs.receipt(f"proposal #{c['id']} on task #{c['entity_id']}")],
                "link": f"/review?id={c['id']}",
            }
        )

    snapshot_id = hashlib.sha256(
        json.dumps(
            {"version": PROJECTION_VERSION, "user": user, "items": items, "truncated": truncated},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    reviewed = _review_metadata(user)
    return {
        "user": user,
        "since": since,
        "window_start": day,
        "window_end": today.isoformat(),
        "items": items,
        "quiet": not items,
        "snapshot_id": snapshot_id,
        "review_revision": reviewed["revision"],
        "reviewed": reviewed["snapshot_id"] == snapshot_id,
        "truncated": truncated,
    }


def acknowledge(user: str, snapshot: dict, snapshot_id: str, revision: int) -> dict:
    """Save only the authorized fingerprint, never a source timestamp or body."""
    if snapshot["truncated"]:
        # Not a Conflict: a refresh returns the same incomplete summary, so a
        # 409 names a retry that cannot succeed.
        raise ValueError(
            "The summary is incomplete. It cannot be marked reviewed."
            " Open Insights to work through the findings."
        )
    if snapshot["snapshot_id"] != snapshot_id:
        raise db.Conflict("The summary changed. Refresh before you mark it reviewed.")
    # The route must end its read snapshot first. Joining it here leaves the
    # metadata CAS on a stale repeatable-read snapshot after the lock waits.
    with db.transaction():
        db.name_lock(db.LOCK_RECEIPT, f"delta_reviewed:{user}")
        current = _review_metadata(user)
        if current["snapshot_id"] == snapshot_id and revision in (
            current["revision"],
            current["revision"] - 1,
        ):
            return {
                "snapshot_id": snapshot_id,
                "review_revision": current["revision"],
                "reviewed": True,
            }
        if current["revision"] != revision:
            raise db.Conflict("The review state changed. Refresh before you mark it reviewed.")
        metadata = {
            "version": PROJECTION_VERSION,
            "snapshot_id": snapshot_id,
            "revision": revision + 1,
            "origin": "human",
            "created_by": user,
        }
        db.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (f"delta_reviewed:{user}", json.dumps(metadata, separators=(",", ":")), db.now()),
        )
        db.log_activity(user, "review_delta", "origin=human")
    return {"snapshot_id": snapshot_id, "review_revision": revision + 1, "reviewed": True}


# A first score is absent: it has no earlier color to be worse or better than.
_WORSE = {
    ("green", "yellow"): True,
    ("green", "red"): True,
    ("yellow", "red"): True,
    ("yellow", "green"): False,
    ("red", "yellow"): False,
    ("red", "green"): False,
}
