"""Share with the team: the one-way widening of a row its author wrote at
"only you" or for one crew.

Never narrower. Once the roster has read a row, its digest lines, search
hits, embeddings and exports may already carry it, and a narrower tier cannot
recall those copies. Narrowing stays a separate question for that reason.

Child rows keep their own tier: a blocker forked from a private standup stays
private until its author shares it too (collab.post_standup)."""

from collections.abc import Callable

from .. import db
from . import scope, work
from .search import index_record

# table -> (search entity, the row's index text). Private rows are never
# indexed (search._is_private), so a share indexes the row here, in the format
# its own service writes. A format that drifts leaves the shared row findable
# by other words.
SHAREABLE: dict[str, tuple[str, Callable[[dict], tuple[str, str]]]] = {
    "standups": (
        "standup",
        lambda r: (f"{r['author']}'s standup", _join(r, "yesterday", "today", "blockers")),
    ),
    "notes": ("note", lambda r: (r["topic"] or "", r["content"] or "")),
    "tasks": ("task", lambda r: (r["title"] or "", _join(r, "description", "assignee"))),
    "questions": (
        "question",
        lambda r: ((r["question"] or "")[:120], _join(r, "question", "answer")),
    ),
    "decisions": ("decision", lambda r: (r["title"] or "", _join(r, "decision", "context"))),
    "blockers": ("blocker", lambda r: (r["title"] or "", _join(r, "detail", "owner"))),
    "promises": ("promise", lambda r: ((r["promise"] or "")[:120], _join(r, "promise", "to_whom"))),
    "intake_requests": (
        "intake",
        lambda r: (r["title"] or "", _join(r, "detail", "requester", "project_class")),
    ),
}


# The links each create path checks with scope.assert_relationship_contains
# (work.py, blockers.py, engagements.py, schedule.check_event_link).
_MEETING = ("events", "event_id")
_PARENTS: dict[str, tuple[tuple[str, str], ...]] = {
    "tasks": (("milestones", "milestone_id"), ("engagements", "engagement_id"), _MEETING),
    "blockers": (("tasks", "task_id"), _MEETING),
    "promises": (("engagements", "engagement_id"), _MEETING),
    "notes": (_MEETING,),
    "questions": (_MEETING,),
    "decisions": (_MEETING,),
    "intake_requests": (_MEETING,),
}


def _parent_is_workspace(table: str, row_id: int) -> bool:
    row = db.query_one(f"SELECT visibility FROM {table} WHERE id = ?", (row_id,))  # noqa: S608 - table from _PARENTS
    return row is not None and row["visibility"] == scope.WORKSPACE


def _join(row: dict, *columns: str) -> str:
    return " ".join(str(row[column] or "") for column in columns)


def share_with_team(table: str, row_id: int, *, actor: str) -> dict:
    """Make one row the actor wrote visible to everyone on the roster."""
    if table not in SHAREABLE:
        raise ValueError("This kind of record cannot be shared.")
    author = scope.CLASSIFIED[table]
    with db.transaction():
        # FOR UPDATE: the index text below comes from this read, so an edit
        # that lands in between leaves the shared row findable by its old
        # words.
        row = db.query_one(
            f"SELECT * FROM {table} WHERE id = ? FOR UPDATE",  # noqa: S608 - table from SHAREABLE
            (row_id,),
        )
        # The roster tier FIRST: everyone can already read that row, so saying
        # so reveals nothing. A row somebody else wrote gets scope.missing: the
        # refusal must not say that a private one exists.
        if row and row["visibility"] == scope.WORKSPACE:
            raise ValueError("Everyone on the roster already sees this.")
        if not row or row[author] != actor:
            raise scope.missing(table, row_id)
        # Every reader hides a workspace row under a narrower parent
        # (work.consistent_task_rows), so the share would report success for a
        # row nobody else can open.
        for parent, column in _PARENTS.get(table, ()):
            if row.get(column) and not _parent_is_workspace(parent, int(row[column])):
                raise ValueError(
                    "This record belongs to work that fewer people can see."
                    " Share that work with the team first."
                )
        # The rule work.update_task applies to a waiting_on link
        # (scope.assert_relationship_contains): a row the roster reads must not
        # point at one that fewer people can see.
        if (
            table == "tasks"
            and row.get("waiting_on_type")
            and row.get("waiting_on_id")
            and not _parent_is_workspace(
                work._WAITING_TABLES[row["waiting_on_type"]], int(row["waiting_on_id"])
            )
        ):
            raise ValueError(
                "This task waits on work that fewer people can see."
                " Share that work with the team first, or remove the wait."
            )
        db.execute(
            f"UPDATE {table} SET visibility = ?, crew_id = NULL WHERE id = ?",  # noqa: S608 - table from SHAREABLE
            (scope.WORKSPACE, row_id),
        )
        entity, text = SHAREABLE[table]
        # A void task stays out of search (work.update_task deindexes it).
        if not (table == "tasks" and row["status"] == "void"):
            index_record(entity, row_id, *text(row))
        db.log_activity(actor, "share_with_team", f"#{row_id} {scope.NOUN[table]}")
    return {"id": row_id, "visibility": scope.WORKSPACE}
