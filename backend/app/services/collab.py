"""Questions, decisions, standups, and knowledge-base services."""

import re

from .. import db
from . import scope
from .search import index_record

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _resolve_assignee(assigned_to: str, actor: str) -> str:
    """The roster name a question is assigned to, or empty.

    Both the ask and the reassignment take it: notify matches `"user" = ?`
    exactly, so a stored literal that is not a roster name reaches nobody.
    allow_team=False: "team" is the broadcast target of notify, and a question
    nobody in particular owns is never answered."""
    from .users import resolve_teammate

    return resolve_teammate(assigned_to, actor, "assignee", allow_team=False)


def ask_question(
    question: str,
    asked_by: str,
    assigned_to: str = "",
    *,
    actor: str = "",
    origin: str = "human",
    visibility: str = scope.WORKSPACE,
    crew_id: int = 0,
    event_id: int = 0,
) -> dict:
    """Create a question and its directed notices in one transaction."""
    with db.transaction():
        return _ask_question_locked(
            question,
            asked_by,
            assigned_to,
            actor=actor,
            origin=origin,
            visibility=visibility,
            crew_id=crew_id,
            event_id=event_id,
        )


def _ask_question_locked(
    question: str,
    asked_by: str,
    assigned_to: str = "",
    *,
    actor: str = "",
    origin: str = "human",
    visibility: str = scope.WORKSPACE,
    crew_id: int = 0,
    event_id: int = 0,
) -> dict:
    if not question.strip():
        raise ValueError("the question text is required")
    assigned_to = _resolve_assignee(assigned_to, actor or asked_by)
    # inside the transaction: services/scope.py::resolve_write says why
    with db.transaction():
        tier, cid = scope.resolve_write(visibility, crew_id, actor=actor or asked_by)
        if event_id:
            from .schedule import check_event_link

            check_event_link(
                event_id, actor=actor or asked_by, tier=tier, crew_id=cid, label="question"
            )
        scope.assert_readable_by(tier, cid, assigned_to, label="assignee", author=actor or asked_by)
        qid = db.execute(
            "INSERT INTO questions (asked_by, assigned_to, question, origin, created_by,"
            " created_at, visibility, crew_id, event_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " RETURNING id",
            (
                asked_by,
                assigned_to,
                question,
                origin,
                actor or asked_by,
                db.now(),
                tier,
                cid,
                event_id or None,
            ),
        )
        db.log_activity(actor or asked_by, "ask_question", f"#{qid}")
        index_record("question", qid, question[:120], question)
    if assigned_to:
        from .notifications import notify

        notify(
            assigned_to,
            lambda source: f"Question #{source['id']} assigned to you: {source['question'][:80]}",
            tier="digest",
            # The row's own anchor: app/dashboard/page.tsx puts `question-N` on
            # it and lib/hash-target.ts focuses it.
            link=f"/dashboard#question-{qid}",
            source_entity="question",
            source_id=qid,
        )
    from .mentions import scan

    scan(
        "question",
        qid,
        question,
        actor=actor or asked_by,
        exclude=(assigned_to,),
        link=f"/dashboard#question-{qid}",
    )
    return {"id": qid, "status": "open"}


def assign_question(
    question_id: int, assigned_to: str, *, actor: str = "", origin: str = "human"
) -> dict:
    """Assign a question and create its notice in one transaction."""
    with db.transaction():
        return _assign_question_locked(
            question_id,
            assigned_to,
            actor=actor,
            origin=origin,
        )


def _assign_question_locked(
    question_id: int, assigned_to: str, *, actor: str = "", origin: str = "human"
) -> dict:
    row = db.query_one("SELECT * FROM questions WHERE id = ?", (question_id,))
    if not row:
        raise scope.missing("questions", question_id)
    scope.assert_editable("questions", row, actor, verb="assign")
    if row["status"] != "open":
        raise ValueError(f"question #{question_id} is already {row['status']}")
    assigned_to = _resolve_assignee(assigned_to, actor)
    if assigned_to:
        # The notice quotes the question, and the create never checked this
        # name.
        scope.assert_readable_by(
            row["visibility"],
            row["crew_id"],
            assigned_to,
            label="assignee",
            author=row["created_by"],
        )
    db.execute("UPDATE questions SET assigned_to = ? WHERE id = ?", (assigned_to, question_id))
    db.log_activity(
        actor or "system", "assign_question", f"#{question_id} -> {assigned_to} [{origin}]"
    )
    if assigned_to:
        from .notifications import notify

        notify(
            assigned_to,
            lambda source: f"Question #{source['id']} assigned to you: {source['question'][:80]}",
            tier="digest",
            link=f"/dashboard#question-{question_id}",
            source_entity="question",
            source_id=question_id,
        )
    return {"id": question_id, "assigned_to": assigned_to}


def answer_question(
    question_id: int, answer: str, answered_by: str = "", *, actor: str = "", origin: str = "human"
) -> dict:
    """Answer a question and create its notices in one transaction."""
    with db.transaction():
        return _answer_question_locked(
            question_id,
            answer,
            answered_by,
            actor=actor,
            origin=origin,
        )


def _answer_question_locked(
    question_id: int, answer: str, answered_by: str = "", *, actor: str = "", origin: str = "human"
) -> dict:
    row = db.query_one("SELECT * FROM questions WHERE id = ?", (question_id,))
    if not row:
        raise scope.missing("questions", question_id)
    scope.assert_editable("questions", row, actor or answered_by, verb="answer")
    if not answer.strip():
        raise ValueError("the answer text is required")
    if row["status"] == "answered" and row["answer"] and row["answer"] != answer:
        raise ValueError(
            f"question #{question_id} already has an answer - read it first,"
            " then ask a follow-up question. Do not overwrite it"
        )
    db.execute(
        "UPDATE questions SET answer = ?, status = 'answered', answered_at = ? WHERE id = ?",
        (answer, db.now(), question_id),
    )
    db.log_activity(actor or answered_by or "system", "answer_question", f"#{question_id}")
    row = db.query_one("SELECT * FROM questions WHERE id = ?", (question_id,))
    if row:
        index_record("question", question_id, row["question"][:120], f"{row['question']} {answer}")
        who = actor or answered_by
        if row["asked_by"] and row["asked_by"] != who:
            from .notifications import notify

            notify(
                row["asked_by"],
                lambda source: (
                    f"Your question #{source['id']} was answered: {source['answer'][:120]}"
                ),
                tier="digest",
                link=f"/dashboard#question-{question_id}",
                source_entity="question",
                source_id=question_id,
            )
        from .mentions import scan

        scan(
            "question",
            question_id,
            answer,
            actor=who,
            exclude=(row["asked_by"],),
            link=f"/dashboard#question-{question_id}",
        )
    return {"id": question_id, "status": "answered"}


def list_questions(status: str = "", viewer: scope.Viewer = scope.NOBODY) -> list[dict]:
    frag, vp = scope.visible_filter(viewer, "questions")
    if status:
        return db.query(
            f"SELECT * FROM questions WHERE status = ? AND {frag}"  # noqa: S608 - scope.visible_filter emits only bound marks
            " ORDER BY id DESC LIMIT 200",
            (status, *vp),
        )
    return db.query(
        f"SELECT * FROM questions WHERE {frag}"  # noqa: S608 - scope.visible_filter emits only bound marks
        " ORDER BY status = 'answered', id DESC LIMIT 200",
        tuple(vp),
    )


DECISION_CATEGORIES = ("", "charter")  # charter: team mission/ownership/norms


def record_decision(
    title: str,
    decision: str,
    context: str = "",
    decided_by: str = "",
    review_by: str = "",
    category: str = "",
    *,
    actor: str = "",
    origin: str = "human",
    visibility: str = scope.WORKSPACE,
    crew_id: int = 0,
    event_id: int = 0,
) -> dict:
    """Create a decision and its mention notices in one transaction."""
    with db.transaction():
        return _record_decision_locked(
            title,
            decision,
            context,
            decided_by,
            review_by,
            category,
            actor=actor,
            origin=origin,
            visibility=visibility,
            crew_id=crew_id,
            event_id=event_id,
        )


def _record_decision_locked(
    title: str,
    decision: str,
    context: str = "",
    decided_by: str = "",
    review_by: str = "",
    category: str = "",
    *,
    actor: str = "",
    origin: str = "human",
    visibility: str = scope.WORKSPACE,
    crew_id: int = 0,
    event_id: int = 0,
) -> dict:
    if not title.strip() or not decision.strip():
        raise ValueError("decision title and text are required")
    from .users import resolve_teammate

    decided_by = resolve_teammate(decided_by, actor, "decided_by")
    if review_by:
        from datetime import date

        try:
            date.fromisoformat(review_by)
        except ValueError as exc:
            raise ValueError("review_by must be a real date (YYYY-MM-DD)") from exc
    if review_by and not DATE_RE.match(review_by):
        raise ValueError(
            "review_by must be YYYY-MM-DD. The stale sweep does not read any other format."
        )
    if category not in DECISION_CATEGORIES:
        raise ValueError(f"category must be one of {DECISION_CATEGORIES}")
    if category == "charter" and not review_by:
        raise ValueError(
            "charter entries need a review_by date - the whole point is that"
            " they get reconfirmed instead of silently rotting"
        )
    with db.transaction():
        tier, cid = scope.resolve_write(visibility, crew_id, actor=actor or decided_by)
        # The decider must be a reader: sweep_stale_decisions quotes the title
        # to them.
        scope.assert_readable_by(tier, cid, decided_by, label="decider", author=actor or decided_by)
        if event_id:
            from .schedule import check_event_link

            check_event_link(
                event_id, actor=actor or decided_by, tier=tier, crew_id=cid, label="decision"
            )
        did = db.execute(
            "INSERT INTO decisions (title, context, decision, decided_by, review_by, category,"
            " origin, created_by, created_at, visibility, crew_id, event_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " RETURNING id",
            (
                title,
                context,
                decision,
                decided_by,
                review_by or None,
                category,
                origin,
                actor or decided_by,
                db.now(),
                tier,
                cid,
                event_id or None,
            ),
        )
        db.log_activity(
            actor or decided_by or "system",
            "record_decision",
            scope.detail(tier, f"#{did}", title),
        )
        index_record("decision", did, title, f"{decision} {context}")
    from .mentions import scan

    scan(
        "decision",
        did,
        f"{title} {decision} {context}",
        actor=actor or decided_by or "system",
        link="/charter",
    )
    return {"id": did, "title": title}


def supersede_decision(
    decision_id: int,
    title: str,
    decision: str,
    context: str = "",
    decided_by: str = "",
    review_by: str = "",
    *,
    actor: str = "",
    origin: str = "human",
) -> dict:
    """Decisions have a half-life: the record chains rather than mutates, so
    nobody cites a dead decision without seeing what replaced it."""
    # One transaction: record_decision can refuse after the claim, and a
    # partial run leaves a decision superseded by nothing. Do not copy its
    # checks here, they drift.
    with db.transaction():
        old = db.query_one("SELECT * FROM decisions WHERE id = ?", (decision_id,))
        if not old:
            raise scope.missing("decisions", decision_id)
        scope.assert_editable("decisions", old, actor or decided_by, verb="supersede")
        # Claimed before the successor exists, or two racing supersedes leave
        # two active decisions.
        claimed = db.execute_rowcount(
            "UPDATE decisions SET status = 'superseded' WHERE id = ? AND status != 'superseded'",
            (decision_id,),
        )
        if not claimed:
            current = db.query_row(
                "SELECT superseded_by FROM decisions WHERE id = ?", (decision_id,)
            )
            raise ValueError(
                f"decision #{decision_id} already superseded by #{current['superseded_by']}"
            )
        if old["category"] == "charter" and not review_by:
            # A charter entry always carries a review date.
            from datetime import timedelta

            review_by = (db.today() + timedelta(days=90)).isoformat()
        new = record_decision(
            title,
            decision,
            context or f"Supersedes #{decision_id}: {old['title']}",
            decided_by,
            review_by,
            category=old["category"],  # a charter entry's replacement stays charter
            actor=actor,
            origin=origin,
            # The default context quotes the old title, so the successor takes
            # its tier.
            visibility=old["visibility"],
            crew_id=old["crew_id"] or 0,
        )
        db.execute("UPDATE decisions SET superseded_by = ? WHERE id = ?", (new["id"], decision_id))
        db.log_activity(
            actor or decided_by or "system",
            "supersede_decision",
            f"#{decision_id} -> #{new['id']}",
        )
    return {**new, "supersedes": decision_id}


def sweep_stale_decisions() -> list[dict]:
    """Mark stale decisions and create their notices in one transaction."""
    with db.transaction():
        return _sweep_stale_decisions_locked()


def _sweep_stale_decisions_locked() -> list[dict]:
    """Flip active decisions past their review_by date to stale (once - the
    status flip is the claim). Scheduled daily; stale ≠ wrong, it means
    'reconfirm or supersede me'."""
    swept = []
    for d in db.query(
        "SELECT * FROM decisions WHERE status = 'active'"
        " AND review_by IS NOT NULL AND review_by < ?",
        (db.today().isoformat(),),  # vs review_by, a date column
    ):
        claimed = db.execute_rowcount(
            "UPDATE decisions SET status = 'stale' WHERE id = ? AND status = 'active'", (d["id"],)
        )
        if not claimed:
            continue
        swept.append({**d, "status": "stale"})
        from .notifications import notify

        # The message quotes the title, so a scoped decision tells its decider
        # and never "team". The decider is checked again here, because a person
        # can leave the crew after the decision was filed.
        decider_reads = d["decided_by"] and scope.can_read(
            d["visibility"],
            d["crew_id"],
            scope.Viewer.for_actor(d["decided_by"]),
            d["created_by"],
        )
        if decider_reads or d["visibility"] == scope.WORKSPACE:
            notify(
                d["decided_by"] or "team",
                lambda source: (
                    f"Decision #{source['id']} '{source['title']}' passed its review-by date"
                    f" ({source['review_by']}). Reconfirm it or supersede it."
                    if source["status"] == "stale"
                    else None
                ),
                tier="digest",
                link="/",
                source_entity="decision",
                source_id=int(d["id"]),
            )
        db.log_activity(
            "scheduler", "stale_decision", scope.detail(d["visibility"], f"#{d['id']}", d["title"])
        )
    return swept


def reconfirm_decision(decision_id: int, review_by: str = "", *, actor: str = "system") -> dict:
    """Reconfirming without a new date pushes review_by out 90 days - it must
    never silently remove the half-life (that would defeat the sweep)."""
    from datetime import date, timedelta

    row = db.query_one("SELECT * FROM decisions WHERE id = ?", (decision_id,))
    if not row:
        raise scope.missing("decisions", decision_id)
    scope.assert_editable("decisions", row, actor, verb="reconfirm")
    if row["status"] == "superseded":
        raise ValueError(f"decision #{decision_id} was superseded - reconfirm the successor")
    if review_by:
        from datetime import date

        try:
            date.fromisoformat(review_by)
        except ValueError as exc:
            raise ValueError("review_by must be a real date (YYYY-MM-DD)") from exc
    if review_by and not DATE_RE.match(review_by):
        raise ValueError("review_by must be YYYY-MM-DD")
    if not review_by:
        review_by = (db.today() + timedelta(days=90)).isoformat()
    db.execute(
        "UPDATE decisions SET status = 'active', review_by = ? WHERE id = ?",
        (review_by, decision_id),
    )
    db.log_activity(actor, "reconfirm_decision", f"#{decision_id} until {review_by}")
    return {"id": decision_id, "status": "active", "review_by": review_by}


def list_decisions(
    limit: int = 50, status: str = "", category: str = "", viewer: scope.Viewer = scope.NOBODY
) -> list[dict]:
    frag, vp = scope.visible_filter(viewer, "decisions")
    # The scope fragment seeds the list, so no branch can emit a query without
    # it.
    where, params = [frag], list(vp)
    if status:
        where.append("status = ?")
        params.append(status)
    if category:
        where.append("category = ?")
        params.append(category)
    return db.query(
        f"SELECT * FROM decisions WHERE {' AND '.join(where)}"  # noqa: S608 - clauses hardcoded, and scope.visible_filter emits only bound marks
        " ORDER BY id DESC LIMIT ?",
        (*params, limit),
    )


# What people type to say there are none.
NO_BLOCKERS = frozenset({"none", "n/a", "na", "no", "nope", "nothing", "no blockers", "-"})


def post_standup(
    author: str,
    yesterday: str = "",
    today: str = "",
    blockers: str = "",
    *,
    actor: str = "",
    origin: str = "human",
    visibility: str = scope.WORKSPACE,
    crew_id: int = 0,
) -> dict:
    with db.transaction():
        tier, cid = scope.resolve_write(visibility, crew_id, actor=actor or author)
        sid = db.execute(
            "INSERT INTO standups (author, yesterday, today, blockers, origin, created_by,"
            " created_at, visibility, crew_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " RETURNING id",
            (author, yesterday, today, blockers, origin, actor or author, db.now(), tier, cid),
        )
        index_record("standup", sid, f"{author}'s standup", f"{yesterday} {today} {blockers}")
        db.log_activity(actor or author, "post_standup", f"#{sid}")
        # No fork for an agent's private standup: raise_blocker refuses a
        # private row whose owner is not its author.
        agent_private = tier == scope.PRIVATE and origin != "human"
        if (
            not agent_private
            and blockers.strip()
            and blockers.strip().rstrip(".!").lower() not in NO_BLOCKERS
        ):
            from .blockers import raise_blocker

            # The child takes the standup's tier, or a crew's sentence reaches
            # the digest and search.
            raise_blocker(
                title=blockers.strip()[:120],
                detail=f"Auto-extracted from {author}'s standup #{sid}",
                owner=author,
                source=f"standup:{sid}",
                actor=actor or author,
                origin=origin,
                visibility=tier,
                crew_id=cid or 0,
            )
    return {"id": sid}


def list_standups(limit: int = 30, viewer: scope.Viewer = scope.NOBODY) -> list[dict]:
    frag, vp = scope.visible_filter(viewer, "standups")
    return db.query(
        f"SELECT * FROM standups WHERE {frag} ORDER BY id DESC LIMIT ?",  # noqa: S608 - scope.visible_filter emits only bound marks
        (*vp, limit),
    )


def save_note(
    topic: str,
    content: str,
    author: str = "",
    *,
    actor: str = "",
    origin: str = "human",
    visibility: str = scope.WORKSPACE,
    crew_id: int = 0,
    event_id: int = 0,
) -> dict:
    """Create a note and its mention notices in one transaction."""
    with db.transaction():
        return _save_note_locked(
            topic,
            content,
            author,
            actor=actor,
            origin=origin,
            visibility=visibility,
            crew_id=crew_id,
            event_id=event_id,
        )


def _save_note_locked(
    topic: str,
    content: str,
    author: str = "",
    *,
    actor: str = "",
    origin: str = "human",
    visibility: str = scope.WORKSPACE,
    crew_id: int = 0,
    event_id: int = 0,
) -> dict:
    if not topic.strip() and not content.strip():
        raise ValueError("a note needs a topic or content")
    with db.transaction():
        tier, cid = scope.resolve_write(visibility, crew_id, actor=actor or author)
        if event_id:
            from .schedule import check_event_link

            check_event_link(event_id, actor=actor or author, tier=tier, crew_id=cid, label="note")
        nid = db.execute(
            "INSERT INTO notes (topic, content, author, origin, created_by, created_at,"
            " visibility, crew_id, event_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " RETURNING id",
            (
                topic,
                content,
                author,
                origin,
                actor or author or "system",
                db.now(),
                tier,
                cid,
                event_id or None,
            ),
        )
        db.log_activity(
            actor or author or "system", "save_note", scope.detail(tier, f"#{nid}", topic)
        )
        index_record("note", nid, topic, content)
    from .mentions import scan

    scan("note", nid, f"{topic} {content}", actor=actor or author or "system", link="/")
    return {"id": nid, "topic": topic}


def get_note(note_id: int, viewer: scope.Viewer = scope.NOBODY) -> dict | None:
    # The topic and the content reach the review queue (tools/collab.py), and a
    # reviewer can be outside the note's crew.
    frag, vp = scope.visible_filter(viewer, "notes")
    return db.query_one(
        f"SELECT * FROM notes WHERE id = ? AND {frag}",  # noqa: S608 - scope.visible_filter emits only bound marks
        (note_id, *vp),
    )


def update_note(
    note_id: int, topic: str = "", content: str = "", *, actor: str = "", origin: str = "human"
) -> dict:
    # The UPDATE comes before the re-read: it waits for an in-flight
    # delete_note, and the re-read then finds no row. In the other order
    # index_record stores a deleted body again. search.visible_hits hides it
    # from readers, but no later delete reaches it and every backup carries it.
    with db.transaction():
        row = db.query_one("SELECT * FROM notes WHERE id = ?", (note_id,))
        if not row:
            raise scope.missing("notes", note_id)
        scope.assert_editable("notes", row, actor, verb="update")
        fields = {k: v for k, v in [("topic", topic), ("content", content)] if v}
        if not fields:
            raise ValueError("nothing to update")
        sets = ", ".join(f"{k} = ?" for k in fields)
        db.execute(
            f"UPDATE notes SET {sets} WHERE id = ?",  # noqa: S608 - keys hardcoded
            (*fields.values(), note_id),
        )
        # The id and the field names only: the ledger cannot be edited
        # (docs/VISIBILITY.md, "Edits and deletes").
        db.log_activity(actor or "system", "update_note", f"#{note_id} {' '.join(fields)}")
        new = db.query_one("SELECT topic, content FROM notes WHERE id = ?", (note_id,))
        if new:
            index_record("note", note_id, new["topic"], new["content"])
            from .mentions import scan

            scan(
                "note",
                note_id,
                f"{new['topic']} {new['content']}",
                actor=actor or "system",
                link="/",
            )
    return {"id": note_id, "updated": list(fields)}


def delete_note(note_id: int, *, actor: str = "", origin: str = "human") -> dict:
    from .search import deindex_record

    # One transaction, or the deleted body stays in the search index and in
    # every backup.
    with db.transaction():
        row = db.query_one("SELECT * FROM notes WHERE id = ?", (note_id,))
        if not row:
            raise scope.missing("notes", note_id)
        scope.assert_editable("notes", row, actor, verb="delete")
        db.execute("DELETE FROM notes WHERE id = ?", (note_id,))
        deindex_record("note", note_id)
        # The id only: a ledger row cannot be removed.
        db.log_activity(actor or "system", "delete_note", f"#{note_id}")
    return {"id": note_id, "deleted": True}


def recent_activity(viewer: str, limit: int = 50) -> list[dict]:
    """Raw ledger rows, SCOPED like the feed: the viewer's own strand plus
    agents and system processes - another human's rows do not appear here
    either, or the raw endpoint would be the one-curl bypass of the rule the
    feed enforces. Includes unchained rows (seq IS NULL), which the feed
    cannot show: its cursor is seq.

    Ordered by seq, not id. `id` is outside the chain digest, so ordering the
    provenance feed by it lets the visible timeline be resequenced while
    verification still reports intact."""
    from .activity import visible_actor_filter

    actor_sql, params = visible_actor_filter(viewer)
    return db.query(
        f"SELECT * FROM activity WHERE {actor_sql}"  # noqa: S608 - placeholders built above
        " ORDER BY COALESCE(seq, 0) DESC, id DESC LIMIT ?",
        (*params, limit),
    )


def search_notes(
    keyword: str = "", viewer: scope.Viewer = scope.NOBODY, *, before: int = 0, limit: int = 25
) -> list[dict]:
    frag, vp = scope.visible_filter(viewer, "notes")
    # Keyset on id, so a note captured meanwhile never shifts a page.
    if before:
        frag, vp = f"{frag} AND id < ?", [*vp, before]
    if keyword:
        # Backslash first: it is PostgreSQL's default LIKE escape.
        literal = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{literal}%"
        # Keep the parentheses: AND binds tighter, and a bare OR returns every
        # tier.
        return db.query(
            # ILIKE, because a person types the keyword. The LIKEs over
            # generated markers (fieldguide, chat_threads) stay case-exact on
            # purpose.
            f"SELECT * FROM notes WHERE (topic ILIKE ? OR content ILIKE ?)"  # noqa: S608 - scope.visible_filter emits only bound marks
            f" AND {frag} ORDER BY id DESC LIMIT ?",
            (like, like, *vp, limit),
        )
    return db.query(
        f"SELECT * FROM notes WHERE {frag} ORDER BY id DESC LIMIT ?",  # noqa: S608 - scope.visible_filter emits only bound marks
        (*vp, limit),
    )
