"""A person's own data: what Skein holds that only they can read, the delete
of one of their private records, and an export of it.

Strong identity only (routes/api.py): in trusted-header mode a name is
whatever the caller typed, and these answers are about one named person.

Private records only. A shared record is the team's: others may have built
on it, the same reason a share never narrows (services/sharing.py), and its
readers change over time. A crew row read after its author left the crew
reached them through an export that asked only who wrote it.

The list and the export pass every row through the workplace's projection
policy (projection_policy.ProjectionPolicy), the same per-row gate the other
composite reads apply. A workplace that denies a project's rows on REST
reads denies them here too."""

import json
from pathlib import Path

from .. import db
from . import artifact_files, comments, erasure, policy_context, private_notes, scope, uploads, work
from .projection_policy import ProjectionPolicy

# One line that names a record in the list. Memories (memory.forget) and
# attached files (uploads.delete_upload) have their own surface:
# tests/test_my_data.py checks that LABELS and OWN_SURFACE together cover
# scope.CLASSIFIED.
LABELS = {
    "absences": "kind || ' ' || starts_on || ' to ' || ends_on",
    # Every private artifact but an upload, such as the handoff of a private
    # engagement.
    "artifacts": "kind || ': ' || title",
    "blockers": "title",
    "decisions": "title",
    "engagements": "name",
    "events": "title",
    "intake_requests": "title",
    "lessons": "lesson",
    "milestones": "title",
    "notes": "topic",
    "promises": "promise",
    "questions": "question",
    "standups": "today",
    "task_worklog": "note",
    "comments": "body",
    "routines": "title",
    "tasks": "title",
}
OWN_SURFACE = frozenset({"memories"})

# What the workplace policy calls a row of each table (policy_context._TABLES).
_POLICY_ENTITY = {
    "artifacts": "artifact",
    "blockers": "blocker",
    "decisions": "decision",
    "engagements": "engagement",
    "events": "event",
    "intake_requests": "intake",
    "lessons": "lesson",
    "memories": "memory",
    "milestones": "milestone",
    "notes": "note",
    "promises": "promise",
    "questions": "question",
    "tasks": "task",
}

# Rows that point at a record. The delete is refused while any exists: it would
# leave them pointing at nothing, or take them along (allocations cascade, and
# one names another person's time).
_ENGAGEMENT_CHILDREN = (
    "tasks",
    "milestones",
    "memories",
    "chat_threads",
    "allocations",
    "artifacts",
    "events",
    "lessons",
    "promises",
)
_LINKED: dict[str, tuple[tuple[str, str], ...]] = {
    "engagements": tuple((child, "engagement_id = ?") for child in _ENGAGEMENT_CHILDREN),
    "milestones": (("tasks", "milestone_id = ?"),),
    "decisions": (("decisions", "superseded_by = ?"),),
    "tasks": (
        ("blockers", "task_id = ?"),
        ("tasks", "waiting_on_type = 'task' AND waiting_on_id = ?"),
    ),
    "blockers": (("tasks", "waiting_on_type = 'blocker' AND waiting_on_id = ?"),),
    "promises": (("tasks", "waiting_on_type = 'promise' AND waiting_on_id = ?"),),
    "questions": (("tasks", "waiting_on_type = 'question' AND waiting_on_id = ?"),),
}


def summary(person: str) -> dict:
    counts = erasure.holdings(person)
    files = uploads.list_uploads(person)["files"]
    # The Attached files card counts uploads apart.
    counts["uploads"] = len(files)
    counts["artifacts"] = max(0, counts["artifacts"] - len(files))
    return {"counts": counts, "file_bytes": uploads.used_bytes(person)}


def _kind(table: str) -> str:
    if table not in LABELS:
        raise db.NotFound("Your data has no list for this kind of record. Select a kind it lists.")
    return scope.CLASSIFIED[table]


def _private(table: str) -> str:
    """The WHERE clause for one person's private rows of `table`."""
    clause = f'visibility = ? AND "{scope.CLASSIFIED[table]}" = ?'
    return clause + " AND kind <> 'upload'" if table == "artifacts" else clause


def _permitted(table: str, rows: list[dict], policy: ProjectionPolicy) -> list[dict]:
    if policy.allows_unclassified():
        # The core policy alone denies a row whose parent this person can no
        # longer read. Here that hides their own record from them, with no
        # other place to find it.
        return rows
    if table == "comments":
        # A comment has no project of its own: the record it is on decides, as
        # in routes/api.py::_decide_comment.
        parents = {
            row["id"]: comments.parent_of(row["task_id"], row["decision_id"], row["blocker_id"])
            for row in rows
        }
        contexts = policy_context.resource_contexts(list(parents.values()), policy.viewer)
        return [
            row
            for row in rows
            if (parent := parents[row["id"]]) in contexts
            and policy.permits(*parent, contexts[parent])
        ]
    entity = _POLICY_ENTITY.get(table)
    return policy.filter_rows(entity, rows) if entity else rows


# A link to a record the person can no longer read is only an id, and still
# names it. The tasks have their own redaction, which also judges policy.
_LINKS = {
    "engagement_id": "engagements",
    "milestone_id": "milestones",
    "task_id": "tasks",
    "decision_id": "decisions",
    "blocker_id": "blockers",
    "event_id": "events",
}


def _without_hidden_links(rows: list[dict], policy: ProjectionPolicy) -> list[dict]:
    for column, target in _LINKS.items():
        ids = sorted({row[column] for row in rows if row.get(column)})
        if not ids:
            continue
        frag, params = scope.visible_filter(policy.viewer, target)
        marks = ",".join("?" * len(ids))
        linked = db.query(
            f"SELECT id FROM {target} WHERE id IN ({marks}) AND {frag}",  # noqa: S608 - names from _LINKS
            (*ids, *params),
        )
        readable = {row["id"] for row in _permitted(target, linked, policy)}
        for row in rows:
            if row.get(column) and row[column] not in readable:
                row[column] = None
                if column == "engagement_id" and "project" in row:
                    # The engagement's name: update_engagement copies each
                    # rename onto its milestones.
                    row["project"] = ""
    return rows


def list_private(table: str, person: str, policy: ProjectionPolicy) -> list[dict]:
    _kind(table)
    links = ", task_id, decision_id, blocker_id" if table == "comments" else ""
    rows = db.query(
        f"SELECT id, left({LABELS[table]}, 120) AS label, created_at{links} FROM {table}"  # noqa: S608 - table and label from LABELS
        f" WHERE {_private(table)} ORDER BY id DESC LIMIT 200",
        (scope.PRIVATE, person),
    )
    return [
        {key: row[key] for key in ("id", "label", "created_at")}
        for row in _permitted(table, rows, policy)
    ]


def delete_private(table: str, row_id: int, *, actor: str) -> dict:
    """Delete one of the actor's own private records. Anything else reads as
    absent (scope.missing): a different refusal would say which ids are
    somebody's private rows."""
    author = _kind(table)
    with db.transaction():
        row = db.query_one(
            f"SELECT * FROM {table} WHERE id = ? FOR UPDATE",  # noqa: S608 - table from LABELS
            (row_id,),
        )
        if (
            not row
            or row["visibility"] != scope.PRIVATE
            or row[author] != actor
            or (table == "artifacts" and row["kind"] == "upload")
        ):
            raise scope.missing(table, row_id)
        for linked, where in _LINKED.get(table, ()):
            if db.query_one(
                f"SELECT 1 FROM {linked} WHERE {where} LIMIT 1",  # noqa: S608 - names from _LINKED
                (row_id,),
            ):
                raise ValueError(
                    f"Other records are linked to this {scope.NOUN[table]}."
                    " Delete or move them first."
                )
        if table == "tasks":
            # task_worklog.task_id has no foreign key, so nothing else removes
            # these.
            db.execute("DELETE FROM task_worklog WHERE task_id = ?", (row_id,))
        db.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))  # noqa: S608 - table from LABELS
        if table == "artifacts" and row["path"]:
            artifact_files.delete_after_commit(Path(row["path"]))
        # The id and the kind, never the text: the ledger cannot be rewritten.
        db.log_activity(actor, "delete_private_record", f"#{row_id} {scope.NOUN[table]}")
    return {"id": row_id, "deleted": True}


def export(person: str, policy: ProjectionPolicy) -> dict:
    """The person's private records, solo chats, memories addressed to them,
    the 1:1 notes they wrote, and their files by name. File contents stay
    out: each file downloads on its own."""
    records = {}
    for table in scope.CLASSIFIED:
        if table in OWN_SURFACE:
            continue
        rows = db.query(
            f"SELECT * FROM {table} WHERE {_private(table)} ORDER BY id",  # noqa: S608 - table from scope.CLASSIFIED
            (scope.PRIVATE, person),
        )
        rows = _permitted(table, rows, policy)
        records[table] = (
            work.redact_task_relationships(rows, policy.viewer, policy.permits)
            if table == "tasks"
            else _without_hidden_links(rows, policy)
        )
    for row in records["artifacts"]:
        # A server path maps the data volume.
        row.pop("path", None)
        if row["kind"] == "document":
            # Nobody else can read a private document, so every revision is its
            # author's to take.
            row["revisions"] = db.query(
                "SELECT revision, body, restored_from, created_at FROM document_revisions"
                " WHERE artifact_id = ? ORDER BY revision",
                (row["id"],),
            )
    chats = []
    for thread in db.query(
        "SELECT id, title, created_at FROM chat_threads WHERE owner = ? AND kind = 'solo'"
        " ORDER BY created_at",
        (person,),
    ):
        messages = db.query(
            "SELECT role, content, created_at FROM chat_messages WHERE thread_id = ? ORDER BY id",
            (thread["id"],),
        )
        chats.append({**thread, "messages": messages})
    user = db.query_one("SELECT growth_interests FROM users WHERE name = ?", (person,))
    memories = db.query(
        'SELECT id, topic, content, created_at FROM memories WHERE "user" = ? ORDER BY id',
        (person,),
    )
    body = {
        "person": person,
        "exported_at": db.now(),
        "records": records,
        "memories": _permitted("memories", memories, policy),
        "chats": chats,
        "journal_notes": private_notes.export_author(person),
        "feedback": db.query(
            "SELECT id, kind, input, output, verdict, correction, created_at FROM feedback"
            " WHERE created_by = ? ORDER BY id",
            (person,),
        ),
        "files": [
            {key: f[key] for key in ("id", "title", "size", "created_at")}
            for f in uploads.list_uploads(person)["files"]
        ],
        "growth_interests": user["growth_interests"] if user else "",
    }
    # The ledger records that an export happened, never what it held.
    db.log_activity(person, "export_my_data", f"{sum(map(len, records.values()))} record(s)")
    return json.loads(json.dumps(body, default=str))
