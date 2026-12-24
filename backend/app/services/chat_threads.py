"""Named chat threads with folders, plus the UI transcript log.

The transcript (chat_messages) is the provider-agnostic history the chat
sidebar rehydrates from - written by the chat route for mock and real
providers alike, so history is keyless-first. It is the UI's copy; the
Strands session files remain the model's own conversation memory.

Solo threads stay owner-scoped by the trusted-network identity (X-User). That
is a convenience boundary, not privacy: anything marked fb: belongs in quick
capture or the People page. Shared threads are different. Every read and write
requires strong identity plus an active membership, and a nonmember gets the
same not-found response as an absent thread.
"""

import hashlib
import json
import re
import secrets
import shutil
from collections.abc import Sequence

import psycopg

from .. import config, db
from . import leases, scope
from .users import fold

_THREAD_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TITLE_LEN = 60


def start_model_turn(thread_id: str, owner: str, attachments: Sequence[int] = ()) -> str:
    from . import uploads

    with db.transaction():
        token = db.claim_job(f"chat-turn:{thread_id}", "turn", lease_seconds=leases.LEASE_SECONDS)
        if not token:
            raise db.ResourceBusy(
                "The model session is in use. Wait for the current turn to finish."
            )
        # uploads.delete_upload looks for this lease under the same lock, so a
        # delete either finds it or ends the turn here. A turn with no new file
        # takes it too: it reads the earlier ones again from its session.
        db.name_lock(db.LOCK_UPLOAD, owner)
        for artifact_id in attachments:
            uploads.owned_upload(artifact_id, owner)
        # The lease row before the session lock: a fenced session write locks
        # in that order (leases.lock_fences), and the reverse deadlocks with
        # it.
        db.name_lock(db.LOCK_SESSION, thread_id)
        # The owner can delete the chat after claim_thread. FOR SHARE makes a
        # delete wait, and then find this lease. Without a chat, the turn
        # writes a session that no delete, prune or erasure finds. If another
        # person claimed the id since, it answers from their conversation.
        if not db.query_one(
            "SELECT 1 FROM chat_threads WHERE id = ? AND owner = ? AND kind = 'solo' FOR SHARE",
            (thread_id.partition(PERSONA_SEP)[0], owner),
        ):
            raise db.NotFound("No chat was found.")
    return token


def finish_model_turn(thread_id: str, key: str) -> None:
    db.release_job(f"chat-turn:{thread_id}", "turn", key)


def model_turn_active(thread_id: str) -> bool:
    return (
        db.query_one(
            "SELECT 1 FROM job_runs WHERE job = ?"
            " AND NULLIF(lease_until, '')::timestamptz > clock_timestamp() LIMIT 1",
            (f"chat-turn:{thread_id}",),
        )
        is not None
    )


def _check_id(thread_id: str) -> str:
    if not _THREAD_ID.fullmatch(thread_id):
        raise ValueError("invalid thread id")
    return thread_id


DEFAULT_PREFIX = "default-"
# ":" is outside _THREAD_ID, and routes/chat.py strips it from what a caller
# sends. So nobody can type a persona session id and open another person's
# session.
PERSONA_SEP = ":"
_LEGACY_PERSONA_SEP = "--"


def persona_session_id(thread_id: str, persona: str) -> str:
    return f"{thread_id}{PERSONA_SEP}{persona}"


def transcript_header(author_kind: str, author: str, message_id: int) -> str:
    """How a room agent's prompt labels one shared message
    (shared_chat_agents._prompt)."""
    return f"[{author_kind} {author or 'Skein'} | message {message_id}]\n"


def default_thread_id(owner: str) -> str:
    """The thread a caller that names none gets - one per person.

    The literal 'default' was ONE row shared by every caller that omitted a
    thread id (the ChatRequest field default, so an omitted id and an explicit
    'default' are indistinguishable). Each of them restored the same
    model-side session, so a scripted client answered out of whoever posted
    last. Hashed rather than the name itself: two roster names that differ
    only in characters the thread-id charset strips would collide on one row.
    The hash is derived, not secret - claim_thread refuses a mismatched
    claim on this shape, because the roster is readable and a guessable id
    that the first caller owns is a squat.
    """
    return f"{DEFAULT_PREFIX}{hashlib.sha256(owner.encode()).hexdigest()[:16]}"


def claim_thread(thread_id: str, owner: str) -> str:
    """Take the thread for this owner, or refuse. Must run BEFORE the id
    reaches build_agent.

    log_message below refuses to cross-file a transcript, but it runs after
    build_agent has already restored the model-side conversation, and
    agents/session_store.py keys on session_id alone with no owner column.
    So naming another person's thread id answered the caller out of that
    person's history: the transcript write was refused and their sidebar
    stayed empty, which is why nothing on any surface showed what had gone
    out. Claiming here is also what makes an orphaned session unreachable -
    a stream cancelled between build_agent and the first log_message leaves
    session rows behind with no thread row to guard them.

    NotFound, not a refusal that names the owner: main.py's rule is that an
    owner-scoped miss is a 404 everywhere, because any other status confirms
    the row exists.
    """
    _check_id(thread_id)
    # The id is computable from a roster name and the first claim wins, so a
    # teammate could otherwise take this chat for good.
    if thread_id.startswith(DEFAULT_PREFIX) and thread_id != default_thread_id(owner):
        raise db.NotFound("No chat was found.")
    now = db.now()
    with db.transaction():
        claimed = db.execute_rowcount(
            "INSERT INTO chat_threads"
            " (id, owner, title, created_at, updated_at, kind, created_by)"
            " VALUES (?, ?, 'New chat', ?, ?, 'solo', ?)"
            " ON CONFLICT DO NOTHING",
            (thread_id, owner, now, now, owner),
        )
        if claimed:
            # A session can wait under an id with no thread row
            # (import_file_sessions stores every legacy directory), and
            # build_agent would restore it into this turn. Not a 404: on the
            # owner's own default- id that is a permanent lockout.
            from ..agents.session_store import delete_thread_sessions

            delete_thread_sessions(thread_id)
    row = db.query_one("SELECT owner, kind FROM chat_threads WHERE id = ?", (thread_id,))
    if not row or row["owner"] != owner or row["kind"] != "solo":
        raise db.NotFound("No chat was found.")
    return thread_id


def _title_from(text: str) -> str:
    # A /flock turn and a refused /as log the raw command (routes/chat.py), so
    # the title drops it.
    text = re.sub(r"^/(?:as|flock)\s+[a-z0-9-]+\s+", "", text.strip(), flags=re.I)
    line = text.splitlines()[0].strip() if text.strip() else "New chat"
    return line[:TITLE_LEN] + ("…" if len(line) > TITLE_LEN else "")


# TITLE_PROMPT forbids these and models still produce them. The label comes off
# before the quotes, or 'Name: "Ship it"' keeps its opening quote.
_TITLE_LABEL = re.compile(r"^(?:title|name)\s*[:\-]\s*", re.I)
# Curly quotes are escaped because ruff rejects the single pair in source
# (RUF001).
_TITLE_QUOTES = "\"'" + "\u201c\u201d\u2018\u2019"


def _clean_title(text: str) -> str:
    """One bare line from whatever shape the model answered in."""
    stripped = text.strip()
    if not stripped:
        return ""
    line = _TITLE_LABEL.sub("", stripped.splitlines()[0].strip())
    line = line.strip("#*_ ").strip()
    return line.strip(_TITLE_QUOTES).strip()[:TITLE_LEN]


def pending_auto_title(thread_id: str, owner: str) -> tuple[str, str] | None:
    """(current title, first user message) for a thread that still carries the
    title _title_from derived, or None when no summary must run.

    The title IS the guard - no column records where a title came from. A
    thread the owner renamed through set_thread below no longer matches
    _title_from, so a summary that finishes after the rename finds no match
    and drops. Without this read the rename would be overwritten by a model
    call the owner never saw, and the name they typed is not recoverable.
    """
    _check_id(thread_id)
    row = db.query_one(
        "SELECT title FROM chat_threads WHERE id = ? AND owner = ? AND kind = 'solo'",
        (thread_id, owner),
    )
    if not row:
        return None
    firsts = db.query(
        "SELECT content FROM chat_messages WHERE thread_id = ? AND role = 'user'"
        " ORDER BY id LIMIT 2",
        (thread_id,),
    )
    # Exactly one: a failed summary leaves the derived title in place, so
    # without this bound every later turn pays for another try.
    if len(firsts) != 1:
        return None
    if row["title"] != _title_from(firsts[0]["content"]):
        return None
    return row["title"], firsts[0]["content"]


def set_auto_title(thread_id: str, owner: str, previous: str, title: str) -> bool:
    """Compare-and-set a summarized title. False when the owner renamed the
    thread while the model ran: their name wins and the summary is dropped.

    updated_at is left alone on purpose. It orders the chat list, and the turn
    that triggered this summary already touched it - bumping it again here
    would reorder the list for a change the owner never made.
    """
    _check_id(thread_id)
    clean = _clean_title(title)
    if not clean:
        return False
    return bool(
        db.execute_rowcount(
            "UPDATE chat_threads SET title = ?"
            " WHERE id = ? AND owner = ? AND kind = 'solo' AND title = ?",
            (clean, thread_id, owner, previous),
        )
    )


def log_message(thread_id: str, owner: str, role: str, content: str) -> None:
    """Append to the transcript, creating/touching the thread row. Opening a
    chat in the UI leaves no residue: a row is born only when a turn is
    logged here, or when POST /api/chat claims the id above."""
    _check_id(thread_id)
    if role not in ("user", "assistant"):
        raise ValueError("role must be user or assistant")
    if not content.strip():
        return
    now = db.now()
    with db.transaction():
        # Only a user message starts a chat. A flock or command turn holds no
        # lease, so its reply can land after a delete.
        if role == "user":
            db.execute(
                "INSERT INTO chat_threads"
                " (id, owner, title, created_at, updated_at, kind, created_by)"
                " VALUES (?, ?, 'New chat', ?, ?, 'solo', ?)"
                " ON CONFLICT DO NOTHING",
                (thread_id, owner, now, now, owner),
            )
        # Held before the insert: its foreign key fails when a delete lands in
        # between, and takes a weaker lock that deadlocks with the update below.
        row = db.query_one(
            "SELECT owner, kind FROM chat_threads WHERE id = ? FOR NO KEY UPDATE", (thread_id,)
        )
        if row is None:
            return
        if row and (row["owner"] != owner or row["kind"] != "solo"):
            # Another owner's chat, or a private room.
            return
        if role == "user":
            db.execute(
                "UPDATE chat_threads SET title = ? WHERE id = ? AND title = 'New chat'",
                (_title_from(content), thread_id),
            )
        db.execute(
            "INSERT INTO chat_messages"
            " (thread_id, role, content, created_at, author_kind, author)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                thread_id,
                role,
                content,
                now,
                "human" if role == "user" else "legacy",
                owner if role == "user" else "",
            ),
        )
        db.execute("UPDATE chat_threads SET updated_at = ? WHERE id = ?", (now, thread_id))


# Past this the chats untouched longest leave the sidebar. Their rows stay.
THREAD_LIMIT = 500
FOLDER_LIMIT = 200
# Bounds one response, not the conversation: get_message_page reaches the rest.
MESSAGE_LIMIT = 1000


def list_threads(owner: str) -> list[dict]:
    return db.query(
        "SELECT id, title, folder, engagement_id, model_id, created_at, updated_at"
        " FROM chat_threads"
        " WHERE owner = ? AND kind = 'solo' ORDER BY updated_at DESC, id DESC LIMIT ?",
        (owner, THREAD_LIMIT),
    )


def _own(thread_id: str, owner: str) -> dict:
    _check_id(thread_id)
    row = db.query_one(
        "SELECT * FROM chat_threads WHERE id = ? AND owner = ? AND kind = 'solo'",
        (thread_id, owner),
    )
    if not row:
        raise db.NotFound("No chat was found.")
    return row


def thread_contains(thread_id: str, needle: str) -> bool:
    """Existence-only content probe (no ownership check) - the chat route
    uses it to emit a persona masthead once per persona per thread on EVERY
    provider, including mock (which never creates a session dir). Transcripts
    are logged under the BASE thread id, so this must be probed there."""
    return bool(
        db.query_one(
            "SELECT 1 AS x FROM chat_messages WHERE thread_id = ? AND content LIKE ? LIMIT 1",
            (thread_id, f"%{needle}%"),
        )
    )


def get_messages(thread_id: str, owner: str) -> list[dict]:
    _own(thread_id, owner)
    # Newest first, then reversed: an ascending LIMIT returns the start.
    rows = db.query(
        "SELECT role, content, created_at FROM chat_messages WHERE thread_id = ?"
        " ORDER BY id DESC LIMIT ?",
        (thread_id, MESSAGE_LIMIT),
    )
    return rows[::-1]


def get_message_page(
    thread_id: str,
    owner: str,
    *,
    before: int | None = None,
    through: int | None = None,
    limit: int = 50,
) -> dict:
    """`through` is a search hit's message: the newest page, extended back to
    hold it, so the chat opens with that message loaded. Past MESSAGE_LIMIT
    the window stops short of it and the client says so."""
    _own(thread_id, owner)
    if before is not None and through is not None:
        raise ValueError("The request names two message cursors. Send before or through, not both.")
    limit = max(1, min(limit, 200))
    cursor = before if before is not None else through
    if cursor is not None and not db.query_one(
        "SELECT 1 FROM chat_messages WHERE thread_id = ? AND id = ?", (thread_id, cursor)
    ):
        # The cursor is looked up inside this thread, so another person's
        # message id answers like an absent one.
        raise db.NotFound("No chat message was found.")
    if through is not None:
        newer = db.query_row(
            "SELECT COUNT(*) AS n FROM chat_messages WHERE thread_id = ? AND id >= ?",
            (thread_id, through),
        )["n"]
        limit = max(limit, min(newer, MESSAGE_LIMIT))
    rows = db.query(
        "SELECT id, role, content, created_at FROM chat_messages WHERE thread_id = ?"  # noqa: S608 - fixed fragments, bound cursor
        + (" AND id < ?" if before is not None else "")
        + " ORDER BY id DESC LIMIT ?",
        (thread_id, *([before] if before is not None else []), limit + 1),
    )
    messages = rows[:limit][::-1]
    return {
        "messages": messages,
        "next_before": messages[0]["id"] if len(rows) > limit else None,
    }


SEARCH_LIMIT = 30
SEARCH_WORDS = 8
SEARCH_TIMEOUT_MS = 3000
_SNIPPET_SIDE = 60


def _like(word: str) -> str:
    """A word as an ILIKE pattern that matches only itself. Unescaped, a
    search for `%` matches every message and `_` matches any character."""
    return "%" + re.sub(r"([\\%_])", r"\\\1", word) + "%"


def _snippet(text: str, words: list[str]) -> str:
    """About 120 characters around the first match, every match in <b>. The
    client renders the tags as text runs, never as HTML
    (components/snippet.tsx), so a literal <b> in a message is cosmetic only."""
    # Collapsed first, or indented code fills the window with spaces.
    text = " ".join(text.split())
    # Longest first, or `cert` ahead of `certificate` bolds half the word.
    ordered = sorted(words, key=len, reverse=True)
    found = re.compile("|".join(re.escape(w) for w in ordered), re.IGNORECASE)
    # None when the database matched a case form that re.IGNORECASE does not.
    first = found.search(text)
    start = max(0, first.start() - _SNIPPET_SIDE) if first else 0
    end = (first.end() if first else 0) + _SNIPPET_SIDE
    window = found.sub(lambda m: f"<b>{m.group(0)}</b>", text[start:end].strip())
    return ("…" if start else "") + window + ("…" if end < len(text) else "")


def search_chats(owner: str, member: str, q: str) -> dict:
    """The chats where every word of `q` appears, as part of a word, in one
    message or in the title. One result per chat, newest match first.

    `member` is the caller's name only when the caller may read shared rooms
    (routes/chat.py decides): blank for a weak identity, which the shared-chat
    routes refuse (StrongUser), or under a workplace rule that denies those
    routes. A blank binds as NULL, which no membership row equals. The rest is
    _require_member's own test, an active membership."""
    words = q.split()
    if not words:
        raise ValueError("The search has no words. Type a word to search your chats.")
    if len(words) > SEARCH_WORDS:
        raise ValueError(
            f"The search has more than {SEARCH_WORDS} words. Use {SEARCH_WORDS} words or fewer."
        )
    patterns = tuple(_like(w) for w in words)

    def every(column: str) -> str:
        return " AND ".join([f"{column} ILIKE ? ESCAPE '\\'"] * len(words))

    # One newest-first index scan per chat, so the search reads only the
    # caller's messages. A plain join lets the planner scan every person's.
    # shortcut: no text index, so a search costs one pass over those messages,
    # and when that gets slow the database owner installs pg_trgm (the app role
    # cannot: deploy/postgres-init/10-app-role.sh) and a migration adds a
    # gin_trgm_ops index on content.
    #
    # The solo branch keeps THREAD_LIMIT because runtime-provider.tsx loads a
    # transcript only for a chat in GET /api/chats. A hit past the cap would
    # open an empty chat.
    with db.read_transaction():
        # ILIKE costs text length times pattern length and the caller picks
        # both, so a few crafted searches could hold every worker thread.
        db.query_one("SELECT set_config('statement_timeout', ?, true)", (str(SEARCH_TIMEOUT_MS),))
        try:
            rows = db.query(
                "WITH mine AS ("  # noqa: S608 - fixed fragments; every word is a bound mark
                " (SELECT id, kind, title, updated_at FROM chat_threads"
                "  WHERE owner = ? AND kind = 'solo' ORDER BY updated_at DESC, id DESC LIMIT ?)"
                " UNION ALL"
                " SELECT t.id, t.kind, t.title, t.updated_at FROM chat_threads t"
                "  JOIN chat_members m ON m.thread_id = t.id"
                "  WHERE t.kind = 'shared' AND m.person = ? AND m.left_at IS NULL)"
                " SELECT mine.id AS thread_id, mine.kind, mine.title, hit.id AS message_id,"
                " COALESCE(hit.created_at, mine.updated_at) AS matched_at, hit.content"
                " FROM mine LEFT JOIN LATERAL ("
                "  SELECT id, created_at, content FROM chat_messages"
                f"  WHERE thread_id = mine.id AND deleted_at IS NULL AND {every('content')}"
                "  ORDER BY id DESC LIMIT 1) hit ON TRUE"
                f" WHERE hit.id IS NOT NULL OR ({every('mine.title')})"
                # db.now() keeps whole seconds, so the message id breaks a tie
                " ORDER BY matched_at DESC, hit.id DESC NULLS LAST, mine.id LIMIT ?",
                (owner, THREAD_LIMIT, member or None, *patterns, *patterns, SEARCH_LIMIT + 1),
            )
        except psycopg.errors.QueryCanceled:
            raise ValueError(
                f"The search stopped after {SEARCH_TIMEOUT_MS // 1000} seconds."
                " Search with fewer or shorter words."
            ) from None
    return {
        "results": [
            {
                **{key: row[key] for key in row if key != "content"},
                "snippet": _snippet(row["content"], words) if row["content"] else "",
            }
            for row in rows[:SEARCH_LIMIT]
        ],
        "truncated": len(rows) > SEARCH_LIMIT,
    }


FOLDER_LEN = 40


def create_folder(owner: str, name: str) -> dict:
    name = name.strip()[:FOLDER_LEN]
    if not name:
        raise ValueError("folder name is required")
    existing = _snap_folder(owner, name)
    db.execute(
        "INSERT INTO chat_folders (owner, name, created_at) VALUES (?, ?, ?)"
        " ON CONFLICT DO NOTHING",
        (owner, existing, db.now()),
    )
    return {"name": existing}


def list_folders(owner: str) -> list[str]:
    """Union of registered folders and any legacy folder still on a thread."""
    rows = db.query(
        "SELECT name FROM chat_folders WHERE owner = ?"
        " UNION SELECT DISTINCT folder FROM chat_threads"
        " WHERE owner = ? AND kind = 'solo' AND folder != ''"
        " ORDER BY 1 LIMIT ?",
        (owner, owner, FOLDER_LIMIT),
    )
    return [r["name"] for r in rows]


def delete_folder(owner: str, name: str) -> dict:
    """Remove the folder; its chats become unfiled (never deleted)."""
    name = name.strip()
    unfiled = db.execute_rowcount(
        "UPDATE chat_threads SET folder = '' WHERE owner = ? AND kind = 'solo' AND folder = ?",
        (owner, name),
    )
    db.execute("DELETE FROM chat_folders WHERE owner = ? AND name = ?", (owner, name))
    return {"name": name, "unfiled": unfiled}


def _snap_folder(owner: str, wanted: str) -> str:
    """Case-insensitively reuse an existing folder spelling.

    Asks the database rather than scanning `list_folders`, which is capped:
    past FOLDER_LIMIT the scan misses `zebra` for `Zebra`, and the primary key
    (owner, name) compares names case-sensitively, so a second folder
    differing only in case is filed. A decision computed over a truncated list is the bug
    api_keys.active_key_count exists to avoid, one file over.
    """
    # Folded in Python: PostgreSQL's lower() lacks the NFKC step of users.fold,
    # so one name could be two folders. Neither query is capped.
    target = fold(wanted)
    for row in db.query("SELECT name FROM chat_folders WHERE owner = ?", (owner,)):
        if fold(row["name"]) == target:
            return str(row["name"])
    for row in db.query(
        "SELECT DISTINCT folder AS name FROM chat_threads"
        " WHERE owner = ? AND kind = 'solo' AND folder != ''",
        (owner,),
    ):
        if fold(row["name"]) == target:
            return str(row["name"])
    return wanted


def thread_model(thread_id: str, *, raw: bool = False) -> str:
    """The /model pick for a solo chat, or empty. Ignored - never guessed -
    when the menu no longer offers it, the same rule as the admin pick.
    `raw` returns the stored id even then, so /model can REPORT the stale
    pick instead of silently answering "team model"."""
    row = db.query_one("SELECT model_id FROM chat_threads WHERE id = ?", (thread_id,))
    picked = str(row["model_id"]) if row else ""
    if raw:
        return picked
    return picked if picked in config.MODELS else ""


def set_thread_model(thread_id: str, owner: str, model_id: str) -> str:
    """Empty clears the pick. The id must be on the menu (settings.check_menu_model)."""
    from . import settings

    model_id = (model_id or "").strip()
    if model_id:
        settings.check_menu_model(model_id)
    with db.transaction():
        _own(thread_id, owner)
        # A delete can land after _own, and the ledger must not name a chat
        # that is gone.
        changed = db.execute_rowcount(
            "UPDATE chat_threads SET model_id = ?, updated_at = ?"
            " WHERE id = ? AND owner = ? AND kind = 'solo'",
            (model_id, db.now(), thread_id, owner),
        )
        if not changed:
            raise db.NotFound("No chat was found.")
        db.log_activity(owner, "set_chat_model", f"{thread_id}: {model_id or 'default'}")
    return model_id


def thread_reasoning(thread_id: str) -> str:
    """The /reasoning pick for a solo chat, or empty. The model may not offer
    it: settings.turn_reasoning decides what a turn actually runs with."""
    row = db.query_one("SELECT reasoning FROM chat_threads WHERE id = ?", (thread_id,))
    return str(row["reasoning"]) if row else ""


def set_thread_reasoning(thread_id: str, owner: str, level: str) -> str:
    """Empty clears the pick. The level must be one the model of this chat
    offers (settings.check_reasoning_level)."""
    from . import settings

    level = (level or "").strip().lower()
    _check_id(thread_id)
    with db.transaction():
        # Locked before the check: a /model between the read and the write
        # would validate the level against a model the chat no longer runs. The
        # team pick is not locked, because settings.turn_reasoning drops a
        # level that pick does not offer.
        row = db.query_one(
            "SELECT model_id FROM chat_threads"
            " WHERE id = ? AND owner = ? AND kind = 'solo' FOR UPDATE",
            (thread_id, owner),
        )
        if not row:
            raise db.NotFound("No chat was found.")
        if level:
            picked = str(row["model_id"])
            settings.check_reasoning_level(
                level,
                picked if picked in config.MODELS else settings.model_pick_state()["model"],
                "The model of this chat",
            )
        db.execute(
            "UPDATE chat_threads SET reasoning = ?, updated_at = ? WHERE id = ?",
            (level, db.now(), thread_id),
        )
        db.log_activity(owner, "set_chat_reasoning", f"{thread_id}: {level or 'default'}")
    return level


def update_thread(
    thread_id: str,
    owner: str,
    *,
    title: str = "",
    folder: str | None = None,
    engagement_id: int | None = None,
) -> dict:
    _own(thread_id, owner)
    if engagement_id is not None:
        # 0 clears the link.
        if engagement_id == 0:
            db.execute(
                "UPDATE chat_threads SET engagement_id = NULL, updated_at = ? WHERE id = ?",
                (db.now(), thread_id),
            )
        else:
            # The owner's own reach. Unfiltered, a hidden id would be accepted
            # and an absent one refused, which tells them apart.
            efrag, ep = scope.visible_filter(scope.Viewer.for_actor(owner), "engagements")
            if not db.query_one(
                f"SELECT 1 FROM engagements WHERE id = ? AND {efrag}",  # noqa: S608 - scope.visible_filter emits only bound marks
                (engagement_id, *ep),
            ):
                raise db.NotFound(scope.missing_text("engagements", engagement_id))
            db.execute(
                "UPDATE chat_threads SET engagement_id = ?, updated_at = ? WHERE id = ?",
                (engagement_id, db.now(), thread_id),
            )
    if title:
        db.execute(
            "UPDATE chat_threads SET title = ?, updated_at = ? WHERE id = ?",
            (title.strip()[:TITLE_LEN], db.now(), thread_id),
        )
    if folder is not None:
        wanted = folder.strip()[:FOLDER_LEN]
        if wanted:
            wanted = _snap_folder(owner, wanted)
            # registered, so the folder stays when its last chat leaves
            db.execute(
                "INSERT INTO chat_folders (owner, name, created_at) VALUES (?, ?, ?)"
                " ON CONFLICT DO NOTHING",
                (owner, wanted, db.now()),
            )
        db.execute(
            "UPDATE chat_threads SET folder = ?, updated_at = ? WHERE id = ?",
            (wanted, db.now(), thread_id),
        )
    return db.query_row("SELECT * FROM chat_threads WHERE id = ?", (thread_id,))


def delete_thread(thread_id: str, owner: str) -> dict:
    """Remove the thread, its transcript, the model-side sessions (including
    per-persona session variants) AND its flock traces - a deleted chat is
    gone."""
    _own(thread_id, owner)
    with db.transaction():
        # Before the lease read: a turn that starts holds this row until its
        # lease is visible (start_model_turn).
        if not db.query_one(
            "SELECT 1 FROM chat_threads WHERE id = ? AND owner = ? FOR UPDATE", (thread_id, owner)
        ):
            # Another delete won. A chat that claimed the id since is not this
            # one.
            raise db.NotFound("No chat was found.")
        # A turn in flight still writes its reply and its session, and both
        # need the rows this deletes. A persona turn leases `<thread>:<slug>`.
        if db.query_one(
            "SELECT 1 FROM job_runs WHERE (job = ? OR left(job, ?) = ?)"
            " AND NULLIF(lease_until, '')::timestamptz > clock_timestamp() LIMIT 1",
            (
                f"chat-turn:{thread_id}",
                len(f"chat-turn:{thread_id}{PERSONA_SEP}"),
                f"chat-turn:{thread_id}{PERSONA_SEP}",
            ),
        ):
            raise db.Conflict(
                "This chat is answering a message. Wait for the reply, then delete it."
            )
        remove_thread(thread_id)
        db.log_activity(owner, "delete_chat", f"thread {thread_id}")
    return {"id": thread_id, "deleted": True}


def remove_thread(thread_id: str) -> None:
    """A thread and everything that copies it, with no ownership check and no
    ledger row: delete_thread checks and records the owner's delete, and
    erasure.erase records its own."""
    from ..agents.session_store import delete_thread_sessions

    db.execute("DELETE FROM chat_messages WHERE thread_id = ?", (thread_id,))
    db.execute("DELETE FROM chat_threads WHERE id = ?", (thread_id,))
    # GET /api/flocks/traces still serves a trace whose chat is gone, and it
    # names the person and what each member spent.
    db.execute("DELETE FROM flock_traces WHERE thread_id = ?", (thread_id,))
    delete_thread_sessions(thread_id)
    # Leftover files of the legacy session store. It predates PERSONA_SEP, so
    # only the legacy separator occurs on disk.
    for pattern in (f"session_{thread_id}", f"session_{thread_id}{_LEGACY_PERSONA_SEP}*"):
        for path in config.SESSIONS_DIR.glob(pattern):
            shutil.rmtree(path, ignore_errors=True)


SHARED_PREFIX = "shared-"
_MESSAGE_KEY = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_AGENT_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
_LEADING_AGENT = re.compile(r"^@([a-z0-9][a-z0-9-]{1,40})(?:\s+|$)")
MESSAGE_TEXT_LEN = 20_000
SHARED_AGENT_LIMIT = 4


def _shared_missing() -> db.NotFound:
    return db.NotFound("No shared chat was found.")


def _invitation_missing() -> db.NotFound:
    return db.NotFound("No invitation was found.")


def _participant_missing() -> db.NotFound:
    # The actor is a verified member here, so this can name the real cause.
    # _shared_missing would say that the room itself is gone.
    return db.NotFound("That name is not a participant in this shared chat.")


def _lock_shared(thread_id: str) -> dict:
    _check_id(thread_id)
    row = db.query_one("SELECT * FROM chat_threads WHERE id = ? FOR UPDATE", (thread_id,))
    if not row or row["kind"] != "shared":
        raise _shared_missing()
    return row


def _active_member(thread_id: str, person: str) -> dict | None:
    return db.query_one(
        "SELECT * FROM chat_members WHERE thread_id = ? AND person = ? AND left_at IS NULL",
        (thread_id, person),
    )


def _advance_member_read(thread_id: str, person: str, message_id: int) -> None:
    db.execute(
        "UPDATE chat_members SET last_read_message_id = GREATEST(last_read_message_id, ?)"
        " WHERE thread_id = ? AND person = ? AND left_at IS NULL",
        (message_id, thread_id, person),
    )


def _require_member(thread_id: str, person: str, *, steward: bool = False) -> tuple[dict, dict]:
    row = db.query_one(
        "SELECT t.*, m.role AS member_role, m.joined_at, m.last_read_message_id"
        " FROM chat_threads t JOIN chat_members m ON m.thread_id = t.id"
        " WHERE t.id = ? AND t.kind = 'shared' AND m.person = ? AND m.left_at IS NULL",
        (thread_id, person),
    )
    if not row:
        raise _shared_missing()
    if steward and row["member_role"] != "steward":
        raise PermissionError("Only a shared-chat steward can do this.")
    return row, {
        "person": person,
        "role": row["member_role"],
        "joined_at": row["joined_at"],
    }


def _require_locked_member(
    thread_id: str, person: str, *, steward: bool = False
) -> tuple[dict, dict]:
    thread = _lock_shared(thread_id)
    member = _active_member(thread_id, person)
    if not member:
        raise _shared_missing()
    if steward and member["role"] != "steward":
        raise PermissionError("Only a shared-chat steward can do this.")
    return thread, member


def _require_open(thread: dict) -> None:
    if thread.get("archived_at"):
        raise db.Conflict("This shared chat is archived. Restore it before you continue.")


def _hold_identities(*names: str) -> None:
    for identity in sorted({fold(name) for name in names if name}):
        db.name_lock(db.LOCK_IDENTITY, identity)


def _system_message(thread_id: str, content: str, created_at: str) -> int:
    return db.execute(
        "INSERT INTO chat_messages"
        " (thread_id, role, content, created_at, author_kind, author)"
        " VALUES (?, 'assistant', ?, ?, 'system', 'Skein') RETURNING id",
        (thread_id, content, created_at),
    )


def _public_message(row: dict) -> dict:
    return {
        key: row.get(key)
        for key in (
            "id",
            "thread_id",
            "role",
            "author_kind",
            "author",
            "content",
            "created_at",
            "turn_id",
            "reply_to_message_id",
            "deleted_at",
        )
    }


def redact_room_engagement(details: dict, resource_filter) -> dict:
    """The rule _shared_details applies at read, for the write routes that
    answer with the same details: a create, a member or agent change, an
    accepted invitation, an archive. Each one carried a denied engagement's
    id and name past the filter the read route holds."""
    if not details.get("engagement_id"):
        return details
    engagement = db.query_one(
        "SELECT project_class, visibility FROM engagements WHERE id = ?",
        (details["engagement_id"],),
    )
    if engagement and resource_filter(
        "engagement",
        int(details["engagement_id"]),
        {
            "project_type": str(engagement.get("project_class") or ""),
            "classification": str(engagement.get("visibility") or ""),
        },
    ):
        return details
    return {**details, "engagement_id": None, "engagement_name": ""}


def _shared_details(thread_id: str, person: str, *, resource_filter=None) -> dict:
    thread, member = _require_member(thread_id, person)
    member_rows = db.query(
        "SELECT m.person, m.role, m.joined_at, m.last_read_message_id,"
        " COALESCE(u.kind, 'human') AS kind"
        " FROM chat_members m LEFT JOIN users u ON u.name = m.person"
        " WHERE m.thread_id = ? AND m.left_at IS NULL"
        " ORDER BY m.role DESC, m.person",
        (thread_id,),
    )
    members = [
        {
            "person": row["person"],
            "role": row["role"],
            "joined_at": row["joined_at"],
            # Members only, for the "Seen by" line. An agent's cursor never
            # moves, so it would show an agent that never looks.
            **(
                {"kind": "agent"}
                if row["kind"] == "agent"
                else {"last_read_message_id": int(row["last_read_message_id"])}
            ),
        }
        for row in member_rows
    ]
    engagement = (
        db.query_one(
            f"SELECT id, name, project_class, visibility FROM engagements"  # noqa: S608 - fixed scope fragment
            f" WHERE id = ? AND {scope.WORKSPACE_ONLY}",
            (thread["engagement_id"],),
        )
        if thread.get("engagement_id")
        else None
    )
    if (
        engagement
        and resource_filter is not None
        and not resource_filter(
            "engagement",
            int(engagement["id"]),
            {
                "project_type": str(engagement.get("project_class") or ""),
                "classification": str(engagement.get("visibility") or ""),
            },
        )
    ):
        # a denied engagement shows as no link, never by name
        engagement = None
    pending = (
        db.query(
            "SELECT id, person, invited_by, created_at FROM chat_invitations"
            " WHERE thread_id = ? AND status = 'pending' ORDER BY id",
            (thread_id,),
        )
        if member["role"] == "steward"
        else []
    )
    return {
        "id": thread["id"],
        "kind": "shared",
        "title": thread["title"],
        "created_by": thread["created_by"],
        "created_at": thread["created_at"],
        "updated_at": thread["updated_at"],
        "archived_at": thread.get("archived_at"),
        "engagement_id": thread.get("engagement_id") if engagement else None,
        "engagement_name": str((engagement or {}).get("name") or ""),
        "viewer": person,
        "role": member["role"],
        "members": members,
        "pending_invitations": pending,
    }


def create_shared_chat(title: str, creator: str) -> dict:
    title = title.strip()[:TITLE_LEN]
    if not title:
        raise ValueError("shared chat title is required")
    thread_id = f"{SHARED_PREFIX}{secrets.token_hex(16)}"
    now = db.now()
    with db.transaction():
        _hold_identities(creator)
        db.execute(
            "INSERT INTO chat_threads"
            " (id, owner, title, folder, created_at, updated_at, kind, created_by)"
            " VALUES (?, ?, ?, '', ?, ?, 'shared', ?)",
            (thread_id, creator, title, now, now, creator),
        )
        db.execute(
            "INSERT INTO chat_members"
            " (thread_id, person, role, joined_at, added_by)"
            " VALUES (?, ?, 'steward', ?, ?)",
            (thread_id, creator, now, creator),
        )
        db.log_activity(creator, "create_shared_chat", f"thread {thread_id}")
    return _shared_details(thread_id, creator)


def list_shared_chats(person: str) -> list[dict]:
    return db.query(
        "SELECT t.id, t.title, t.created_by, t.created_at, t.updated_at,"
        " t.archived_at, t.engagement_id, m.role, m.last_read_message_id,"
        " (SELECT COUNT(*) FROM chat_members members"
        "  WHERE members.thread_id = t.id AND members.left_at IS NULL) AS member_count,"
        " (SELECT COUNT(*) FROM chat_messages messages"
        "  WHERE messages.thread_id = t.id AND messages.id > m.last_read_message_id)"
        " AS unread_count"
        " FROM chat_threads t JOIN chat_members m ON m.thread_id = t.id"
        " WHERE t.kind = 'shared' AND m.person = ? AND m.left_at IS NULL"
        " ORDER BY t.updated_at DESC, t.id DESC LIMIT ?",
        (person, THREAD_LIMIT),
    )


def unread_shared_count(person: str) -> int:
    """The Chat nav badge's number: unread messages across this person's
    active shared-chat memberships, plus their pending invitations. Callers
    pass a STRONG identity's name or "" - a weak identity cannot read shared
    chats, so its badge must read 0, not count rooms it cannot open."""
    if not person:
        return 0
    row = db.query_one(
        "SELECT"
        " (SELECT COUNT(*) FROM chat_messages messages"
        "  JOIN chat_members m ON m.thread_id = messages.thread_id"
        "  JOIN chat_threads t ON t.id = m.thread_id"
        "  WHERE t.kind = 'shared' AND m.person = ? AND m.left_at IS NULL"
        "  AND messages.id > m.last_read_message_id)"
        " + (SELECT COUNT(*) FROM chat_invitations"
        "    WHERE person = ? AND status = 'pending') AS waiting",
        (person, person),
    )
    return int(row["waiting"]) if row else 0


def get_shared_chat(thread_id: str, person: str, *, resource_filter=None) -> dict:
    return _shared_details(thread_id, person, resource_filter=resource_filter)


def add_shared_chat_agent(
    thread_id: str,
    actor: str,
    agent: str,
    *,
    share_history: bool,
) -> dict:
    """`share_history` is the steward's deliberate choice to let the agent
    read the messages before it joined. Without it the agent starts at its
    join point: the earlier messages were written for the people in the
    room, and each call sends what the agent reads to the model provider."""
    if not _AGENT_SLUG.fullmatch(agent):
        raise ValueError("agent is not on the configured bench")
    from . import personas, users

    if agent not in personas.bench_slugs():
        raise ValueError("agent is not on the configured bench")
    now = db.now()
    with db.transaction():
        # Both identities before the thread row: users.rename_user locks in
        # that order, and the reverse deadlocks with it.
        _hold_identities(actor, agent)
        agent_row = users.ensure_agent_identity(agent)
        if not agent_row["active"]:
            raise ValueError("agent is not active")
        thread, _ = _require_locked_member(thread_id, actor, steward=True)
        _require_open(thread)
        existing = _active_member(thread_id, agent)
        if existing:
            return _shared_details(thread_id, actor)
        count = db.query_row(
            "SELECT COUNT(*) AS n FROM chat_members m JOIN users u ON u.name = m.person"
            " WHERE m.thread_id = ? AND m.left_at IS NULL AND u.kind = 'agent'",
            (thread_id,),
        )["n"]
        if int(count) >= SHARED_AGENT_LIMIT:
            raise db.Conflict("This shared chat already has four agents.")
        # First, because its id is the join point.
        joined = _system_message(
            thread_id,
            f"{actor} added {agent} as an agent and shared the earlier messages with it."
            f" It stays silent until a participant calls @{agent}."
            if share_history
            else f"{actor} added {agent} as an agent. It reads messages from here on,"
            f" and it stays silent until a participant calls @{agent}.",
            now,
        )
        if not share_history:
            # A re-added agent still has its old model session, which would
            # replay the history that this message says it cannot read.
            db.execute(
                "DELETE FROM sessions WHERE session_id IN (?, ?)",
                (
                    persona_session_id(thread_id, agent),
                    f"{thread_id}{_LEGACY_PERSONA_SEP}{agent}",
                ),
            )
        db.execute(
            "INSERT INTO chat_members"
            " (thread_id, person, role, joined_at, left_at, added_by, last_read_message_id,"
            " history_from)"
            " VALUES (?, ?, 'member', ?, NULL, ?, 0, ?)"
            " ON CONFLICT (thread_id, person) DO UPDATE SET role = 'member',"
            " joined_at = EXCLUDED.joined_at, left_at = NULL,"
            " added_by = EXCLUDED.added_by, last_read_message_id = 0,"
            " history_from = EXCLUDED.history_from",
            (thread_id, agent, now, actor, 0 if share_history else joined),
        )
        db.execute("UPDATE chat_threads SET updated_at = ? WHERE id = ?", (now, thread_id))
        db.log_activity(actor, "add_shared_chat_agent", f"thread {thread_id}")
    return _shared_details(thread_id, actor)


def invite_to_shared_chat(
    thread_id: str, inviter: str, person: str, *, share_history: bool
) -> dict:
    if not share_history:
        raise ValueError("history sharing must be confirmed")
    from . import users

    target = users.resolve_teammate(person, actor=inviter, label="person", allow_team=False)
    if target == inviter:
        raise ValueError("that person is already a participant")
    now = db.now()
    with db.transaction():
        # users.rename_user takes this lock before it moves memberships. The
        # roster row is read again under it, or the invitation can land on a
        # name that a rename just removed.
        _hold_identities(inviter, target)
        target_row = db.query_one("SELECT kind, active FROM users WHERE name = ?", (target,))
        if not target_row or not target_row["active"]:
            raise ValueError("person is not an active teammate")
        if target_row["kind"] != "human":
            raise ValueError("agents cannot be invited as human participants")
        thread, _ = _require_locked_member(thread_id, inviter, steward=True)
        _require_open(thread)
        if _active_member(thread_id, target):
            raise db.Conflict("That person is already a participant.")
        pending = db.query_one(
            "SELECT * FROM chat_invitations"
            " WHERE thread_id = ? AND person = ? AND status = 'pending'",
            (thread_id, target),
        )
        if pending:
            return pending
        invitation_id = db.execute(
            "INSERT INTO chat_invitations"
            " (thread_id, person, invited_by, share_history, status, created_at)"
            " VALUES (?, ?, ?, TRUE, 'pending', ?) RETURNING id",
            (thread_id, target, inviter, now),
        )
        db.log_activity(inviter, "invite_to_shared_chat", f"invitation {invitation_id}")
        from .notifications import notify

        notify(
            target,
            "You have a private shared-chat invitation.",
            tier="immediate",
            link="/chat",
            source_entity="chat_invitation",
            source_id=invitation_id,
        )
    return db.query_row("SELECT * FROM chat_invitations WHERE id = ?", (invitation_id,))


def list_shared_chat_invitations(person: str) -> list[dict]:
    return db.query(
        "SELECT id, invited_by, created_at FROM chat_invitations"
        " WHERE person = ? AND status = 'pending' ORDER BY id",
        (person,),
    )


def revoke_shared_chat_invitation(thread_id: str, actor: str, invitation_id: int) -> dict:
    with db.transaction():
        _hold_identities(actor)
        _require_locked_member(thread_id, actor, steward=True)
        invitation = db.query_one(
            "SELECT id, person FROM chat_invitations"
            " WHERE id = ? AND thread_id = ? AND status = 'pending' FOR UPDATE",
            (invitation_id, thread_id),
        )
        if not invitation:
            raise db.NotFound("No pending invitation was found.")
        now = db.now()
        db.execute(
            "UPDATE chat_invitations SET status = 'revoked', responded_at = ? WHERE id = ?",
            (now, invitation_id),
        )
        _clear_invitation_notice(invitation_id, str(invitation["person"]))
        db.log_activity(actor, "revoke_shared_chat_invitation", f"invitation {invitation_id}")
    return {"id": invitation_id, "status": "revoked"}


def _clear_invitation_notice(invitation_id: int, person: str) -> None:
    db.execute(
        "UPDATE notifications SET read_at = ? WHERE source_entity = 'chat_invitation'"
        ' AND source_id = ? AND "user" = ? AND read_at IS NULL',
        (db.now(), invitation_id, person),
    )


def _invitation_thread(invitation_id: int, person: str) -> str:
    row = db.query_one(
        "SELECT thread_id FROM chat_invitations WHERE id = ? AND person = ?",
        (invitation_id, person),
    )
    if not row:
        raise _invitation_missing()
    return str(row["thread_id"])


def accept_shared_chat_invitation(invitation_id: int, person: str) -> dict:
    now = db.now()
    with db.transaction():
        _hold_identities(person)
        thread_id = _invitation_thread(invitation_id, person)
        thread = _lock_shared(thread_id)
        invitation = db.query_one(
            "SELECT * FROM chat_invitations WHERE id = ? AND person = ? FOR UPDATE",
            (invitation_id, person),
        )
        if not invitation:
            raise _invitation_missing()
        if invitation["status"] == "accepted":
            return _shared_details(thread_id, person)
        if invitation["status"] != "pending":
            raise db.Conflict("This invitation is no longer pending.")
        # After the status checks, or a person who is no longer invited learns
        # that the room is archived.
        _require_open(thread)
        db.execute(
            "INSERT INTO chat_members"
            " (thread_id, person, role, joined_at, left_at, added_by, last_read_message_id)"
            " VALUES (?, ?, 'member', ?, NULL, ?, 0)"
            " ON CONFLICT (thread_id, person) DO UPDATE SET"
            " role = CASE WHEN chat_members.left_at IS NULL"
            "   THEN chat_members.role ELSE 'member' END,"
            " joined_at = CASE WHEN chat_members.left_at IS NULL"
            "   THEN chat_members.joined_at ELSE EXCLUDED.joined_at END,"
            " left_at = NULL,"
            " added_by = CASE WHEN chat_members.left_at IS NULL"
            "   THEN chat_members.added_by ELSE EXCLUDED.added_by END,"
            " last_read_message_id = CASE WHEN chat_members.left_at IS NULL"
            "   THEN chat_members.last_read_message_id ELSE 0 END",
            (thread_id, person, now, invitation["invited_by"]),
        )
        db.execute(
            "UPDATE chat_invitations SET status = 'accepted', responded_at = ? WHERE id = ?",
            (now, invitation_id),
        )
        _clear_invitation_notice(invitation_id, person)
        _system_message(thread_id, f"{person} joined the private shared chat.", now)
        db.execute("UPDATE chat_threads SET updated_at = ? WHERE id = ?", (now, thread_id))
        db.log_activity(person, "accept_shared_chat", f"invitation {invitation_id}")
    return _shared_details(thread_id, person)


def decline_shared_chat_invitation(invitation_id: int, person: str) -> dict:
    with db.transaction():
        _hold_identities(person)
        thread_id = _invitation_thread(invitation_id, person)
        _lock_shared(thread_id)
        invitation = db.query_one(
            "SELECT * FROM chat_invitations WHERE id = ? AND person = ? FOR UPDATE",
            (invitation_id, person),
        )
        if not invitation:
            raise _invitation_missing()
        if invitation["status"] == "declined":
            return {"id": invitation_id, "status": "declined"}
        if invitation["status"] != "pending":
            raise db.Conflict("This invitation is no longer pending.")
        now = db.now()
        db.execute(
            "UPDATE chat_invitations SET status = 'declined', responded_at = ? WHERE id = ?",
            (now, invitation_id),
        )
        _clear_invitation_notice(invitation_id, person)
        db.log_activity(person, "decline_shared_chat", f"invitation {invitation_id}")
    return {"id": invitation_id, "status": "declined"}


def _active_agent_run(thread_id: str, agent: str = "") -> bool:
    if agent:
        row = db.query_one(
            "SELECT 1 FROM chat_agent_runs"
            " WHERE thread_id = ? AND agent = ?"
            " AND (status IN ('pending', 'running') OR execution_active = TRUE) LIMIT 1",
            (thread_id, agent),
        )
    else:
        row = db.query_one(
            "SELECT 1 FROM chat_agent_runs"
            " WHERE thread_id = ? AND (status IN ('pending', 'running') OR execution_active = TRUE) LIMIT 1",
            (thread_id,),
        )
    return row is not None


def _invited_agent(thread_id: str, agent: str) -> bool:
    return (
        db.query_one(
            "SELECT 1 FROM chat_members m JOIN users u ON u.name = m.person"
            " WHERE m.thread_id = ? AND m.person = ? AND m.left_at IS NULL"
            " AND u.kind = 'agent' AND u.active = 1",
            (thread_id, agent),
        )
        is not None
    )


def _leading_agent_mentions(content: str, called: set[str]) -> list[str]:
    """The called agents at the head of the message, stopping at the first
    @token that is not one of them: the rule components/shared-chat.tsx
    invokedAgents applies. Reading every leading @token refused "@agent @dana
    please" whatever the client sent."""
    mentions: list[str] = []
    rest = content.lstrip()
    while (match := _LEADING_AGENT.match(rest)) and match[1] in called:
        if match[1] not in mentions:
            mentions.append(match[1])
        rest = rest[match.end() :]
    return mentions


def post_shared_message(
    thread_id: str,
    person: str,
    content: str,
    client_key: str,
    *,
    invoke_agent: str = "",
    invoke_agents: list[str] | None = None,
    requester_subject: dict | None = None,
) -> dict:
    if not _MESSAGE_KEY.fullmatch(client_key):
        raise ValueError("invalid message key")
    if not content.strip():
        raise ValueError("message is required")
    if len(content) > MESSAGE_TEXT_LEN:
        raise ValueError("message is too long")
    agents = list(
        dict.fromkeys(([invoke_agent] if invoke_agent else []) + list(invoke_agents or []))
    )
    if len(agents) > SHARED_AGENT_LIMIT:
        raise ValueError("one message can call at most four agents")
    if any(not _AGENT_SLUG.fullmatch(agent) for agent in agents):
        raise ValueError("agent is not available in this shared chat")
    if agents and set(_leading_agent_mentions(content, set(agents))) != set(agents):
        raise ValueError("agent calls must match the leading @mentions in the message")
    from . import capture, mentions

    if capture.is_private_feedback(content):
        raise ValueError(
            "Feedback notes are private, and each member can read this chat."
            " A line with fb: in its first five words is a feedback note."
            " Use Quick capture or the People page."
        )
    people, mentioned_agents = mentions.names_in(content, actor=person)
    identity_names = {person, *people, *mentioned_agents, *agents}
    with db.transaction():
        _hold_identities(*identity_names)
        thread, _ = _require_locked_member(thread_id, person)
        _require_open(thread)
        existing = db.query_one(
            "SELECT * FROM chat_messages WHERE thread_id = ? AND author = ? AND client_key = ?",
            (thread_id, person, client_key),
        )
        if existing:
            runs = db.query(
                "SELECT agent, status FROM chat_agent_runs WHERE trigger_message_id = ?",
                (existing["id"],),
            )
            if {run["agent"] for run in runs} != set(agents):
                raise db.Conflict("This message key already names a different agent call.")
            if any(run["status"] == "pending" for run in runs):
                from . import shared_chat_agents

                db.on_commit(shared_chat_agents.kick_after_commit)
            _advance_member_read(thread_id, person, int(existing["id"]))
            return _public_message(existing)
        if any(not _invited_agent(thread_id, agent) for agent in agents):
            raise ValueError("agent is not available in this shared chat")
        now = db.now()
        batch_id = secrets.token_hex(16) if agents else ""
        turn_id = batch_id
        message_id = db.execute(
            "INSERT INTO chat_messages"
            " (thread_id, role, content, created_at, author_kind, author, client_key, turn_id)"
            " VALUES (?, 'user', ?, ?, 'human', ?, ?, ?) RETURNING id",
            (thread_id, content, now, person, client_key, turn_id),
        )
        _advance_member_read(thread_id, person, int(message_id))
        if agents:
            saved_subject = json.dumps(requester_subject or {}, separators=(",", ":"))
            for agent in agents:
                run_turn_id = batch_id if len(agents) == 1 else secrets.token_hex(16)
                db.execute(
                    "INSERT INTO chat_agent_runs"
                    " (turn_id, batch_id, thread_id, trigger_message_id, agent, requested_by,"
                    " requester_subject, status, requested_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                    (
                        run_turn_id,
                        batch_id,
                        thread_id,
                        message_id,
                        agent,
                        person,
                        saved_subject,
                        now,
                    ),
                )
            from . import shared_chat_agents

            db.on_commit(shared_chat_agents.kick_after_commit)
        mentions.scan_shared_message(
            thread_id,
            message_id,
            content,
            actor=person,
        )
        db.execute("UPDATE chat_threads SET updated_at = ? WHERE id = ?", (now, thread_id))
        if agents:
            db.log_activity(person, "invoke_shared_chat_agent", f"message {message_id}")
        else:
            db.log_activity(person, "post_shared_chat_message", f"message {message_id}")
    return _public_message(db.query_row("SELECT * FROM chat_messages WHERE id = ?", (message_id,)))


def get_shared_messages(
    thread_id: str,
    person: str,
    *,
    after: int | None = None,
    before: int | None = None,
) -> list[dict]:
    _require_member(thread_id, person)
    if after is not None and before is not None:
        raise ValueError("use one shared-chat message cursor")
    if after is not None:
        rows = db.query(
            "SELECT * FROM chat_messages WHERE thread_id = ? AND id > ? ORDER BY id LIMIT ?",
            (thread_id, after, MESSAGE_LIMIT),
        )
    elif before is not None:
        rows = db.query(
            "SELECT * FROM chat_messages WHERE thread_id = ? AND id < ? ORDER BY id DESC LIMIT ?",
            (thread_id, before, MESSAGE_LIMIT),
        )[::-1]
    else:
        rows = db.query(
            "SELECT * FROM chat_messages WHERE thread_id = ? ORDER BY id DESC LIMIT ?",
            (thread_id, MESSAGE_LIMIT),
        )[::-1]
    return [_public_message(row) for row in rows]


def delete_shared_message(thread_id: str, person: str, message_id: int) -> dict:
    """Author-delete with a tombstone: the text leaves the database, the row
    and its attribution stay, so reply references, run triggers, and read
    cursors keep resolving."""
    with db.transaction():
        _hold_identities(person)
        thread, _ = _require_locked_member(thread_id, person)
        _require_open(thread)
        row = db.query_one(
            "SELECT * FROM chat_messages WHERE id = ? AND thread_id = ? FOR UPDATE",
            (message_id, thread_id),
        )
        if not row:
            raise db.NotFound("No message was found.")
        if row["author_kind"] != "human" or row["author"] != person:
            raise PermissionError("Only the author can delete a message.")
        if row["deleted_at"]:
            return _public_message(row)
        # Any running agent, not only one that answers this message: the delete
        # clears every agent session of the room, and a running turn still
        # writes to its own. claim_next takes the room lock held here, so no
        # run can start before the commit.
        live = db.query_one(
            "SELECT 1 FROM chat_agent_runs WHERE thread_id = ?"
            " AND (status = 'running' OR execution_active = TRUE"
            " OR (trigger_message_id = ? AND status = 'pending')) LIMIT 1",
            (thread_id, message_id),
        )
        if live:
            raise db.Conflict(
                "An agent is answering in this chat. Wait for the response, then delete."
            )
        now = db.now()
        updated = db.query_row(
            "UPDATE chat_messages SET content = '', deleted_at = ? WHERE id = ? RETURNING *",
            (now, message_id),
        )
        # The agent's answer to it repeats text the author withdrew.
        db.execute(
            "UPDATE chat_messages SET content = '', deleted_at = ? WHERE id IN ("
            " SELECT response_message_id FROM chat_agent_runs WHERE thread_id = ?"
            " AND trigger_message_id = ?) AND deleted_at IS NULL",
            (now, thread_id, message_id),
        )
        # A model session holds the message as a summary or a paraphrase, which
        # no search can find. Without a session, an agent reads the room again
        # from its join point, where this message is a placeholder
        # (shared_chat_agents._prompt).
        from ..agents.session_store import delete_thread_sessions

        delete_thread_sessions(thread_id)
        db.log_activity(
            person,
            "delete_shared_chat_message",
            f"thread {thread_id} message {message_id}",
        )
        return _public_message(updated)


def list_shared_agent_runs(thread_id: str, person: str, *, after: int = 0) -> list[dict]:
    """The runs that answer the messages past `after`, or without it the newest
    run of each agent."""
    _require_member(thread_id, person)
    columns = (
        "turn_id, batch_id, trigger_message_id, response_message_id, agent, requested_by,"
        " status, requested_at, started_at, finished_at, error_code, partial_text"
    )
    if after:
        return db.query(
            f"SELECT {columns} FROM chat_agent_runs"  # noqa: S608 - a constant column list
            " WHERE thread_id = ? AND trigger_message_id > ?"
            " ORDER BY trigger_message_id, turn_id LIMIT ?",
            (thread_id, after, MESSAGE_LIMIT),
        )
    # An open room polls this every 2 seconds and shows one run for each agent
    # (components/shared-chat.tsx), so the whole history here costs each poll.
    return db.query(
        f"SELECT * FROM (SELECT DISTINCT ON (agent) {columns} FROM chat_agent_runs"  # noqa: S608 - a constant column list
        " WHERE thread_id = ? ORDER BY agent, trigger_message_id DESC) newest"
        " ORDER BY trigger_message_id, turn_id",
        (thread_id,),
    )


def mark_shared_chat_read(thread_id: str, person: str, message_id: int) -> dict:
    with db.transaction():
        _hold_identities(person)
        _require_locked_member(thread_id, person)
        latest = db.query_row(
            "SELECT COALESCE(MAX(id), 0) AS id FROM chat_messages WHERE thread_id = ?",
            (thread_id,),
        )["id"]
        seen = min(max(0, message_id), int(latest))
        stored = db.execute(
            "UPDATE chat_members SET last_read_message_id = GREATEST(last_read_message_id, ?)"
            " WHERE thread_id = ? AND person = ? AND left_at IS NULL"
            " RETURNING last_read_message_id",
            (seen, thread_id, person),
        )
    return {"thread_id": thread_id, "last_read_message_id": stored}


def set_shared_member_role(thread_id: str, actor: str, person: str, role: str) -> dict:
    if role not in ("steward", "member"):
        raise ValueError("invalid shared-chat role")
    with db.transaction():
        _hold_identities(actor, person)
        _require_locked_member(thread_id, actor, steward=True)
        target = _active_member(thread_id, person)
        if not target:
            raise _participant_missing()
        target_user = db.query_one("SELECT kind FROM users WHERE name = ?", (person,))
        if target_user and target_user["kind"] == "agent" and role == "steward":
            raise ValueError("an agent cannot steward a shared chat")
        if target["role"] == "steward" and role == "member":
            stewards = db.query_row(
                "SELECT COUNT(*) AS n FROM chat_members"
                " WHERE thread_id = ? AND role = 'steward' AND left_at IS NULL",
                (thread_id,),
            )["n"]
            if int(stewards) <= 1:
                raise db.Conflict("A shared chat must keep at least one steward.")
        db.execute(
            "UPDATE chat_members SET role = ?"
            " WHERE thread_id = ? AND person = ? AND left_at IS NULL",
            (role, thread_id, person),
        )
        db.log_activity(actor, "set_shared_chat_role", f"thread {thread_id}")
    return {"thread_id": thread_id, "person": person, "role": role}


def _leave_shared_chat(
    thread_id: str,
    actor: str,
    person: str,
    *,
    steward: bool,
    agent_only: bool = False,
) -> dict:
    with db.transaction():
        _hold_identities(actor, person)
        _require_locked_member(thread_id, actor, steward=steward)
        target = _active_member(thread_id, person)
        if not target:
            raise _participant_missing()
        target_user = db.query_one("SELECT kind FROM users WHERE name = ?", (person,))
        if agent_only and (not target_user or target_user["kind"] != "agent"):
            raise _participant_missing()
        if target_user and target_user["kind"] == "agent" and _active_agent_run(thread_id, person):
            raise db.Conflict("Wait for the agent response before you remove this agent.")
        if target_user and target_user["kind"] == "human":
            running = db.query_one(
                "SELECT 1 FROM chat_agent_runs WHERE thread_id = ? AND requested_by = ?"
                " AND (status = 'running' OR execution_active = TRUE) LIMIT 1",
                (thread_id, person),
            )
            if running:
                raise db.Conflict("Wait for the agent response before you remove this participant.")
            now = db.now()
            db.execute(
                "UPDATE chat_agent_runs SET status = 'refused', finished_at = ?,"
                " error_code = 'requester_removed'"
                " WHERE thread_id = ? AND requested_by = ? AND status = 'pending'",
                (now, thread_id, person),
            )
        if target["role"] == "steward":
            stewards = db.query_row(
                "SELECT COUNT(*) AS n FROM chat_members"
                " WHERE thread_id = ? AND role = 'steward' AND left_at IS NULL",
                (thread_id,),
            )["n"]
            if int(stewards) <= 1:
                raise db.Conflict("A shared chat must keep at least one steward.")
        now = db.now()
        if target_user and target_user["kind"] == "human":
            db.execute(
                "UPDATE notifications notice SET read_at = ? FROM chat_messages message"
                " WHERE notice.source_entity = 'chat_message'"
                ' AND notice.source_id = message.id AND notice."user" = ?'
                " AND notice.read_at IS NULL AND message.thread_id = ?",
                (now, person, thread_id),
            )
        db.execute(
            "UPDATE chat_members SET left_at = ?"
            " WHERE thread_id = ? AND person = ? AND left_at IS NULL",
            (now, thread_id, person),
        )
        db.execute("UPDATE chat_threads SET updated_at = ? WHERE id = ?", (now, thread_id))
        if actor == person:
            db.log_activity(actor, "leave_shared_chat", f"thread {thread_id}")
        else:
            db.log_activity(actor, "remove_shared_chat_member", f"thread {thread_id}")
    return {"thread_id": thread_id, "person": person, "left": True}


def leave_shared_chat(thread_id: str, person: str) -> dict:
    return _leave_shared_chat(thread_id, person, person, steward=False)


def remove_shared_chat_member(thread_id: str, actor: str, person: str) -> dict:
    return _leave_shared_chat(thread_id, actor, person, steward=True)


def remove_shared_chat_agent(thread_id: str, actor: str, agent: str) -> dict:
    return _leave_shared_chat(
        thread_id,
        actor,
        agent,
        steward=True,
        agent_only=True,
    )


def set_shared_chat_archived(thread_id: str, actor: str, archived: bool) -> dict:
    with db.transaction():
        _hold_identities(actor)
        _require_locked_member(thread_id, actor, steward=True)
        if archived and _active_agent_run(thread_id):
            raise db.Conflict("Wait for the agent response before you archive this chat.")
        value = db.now() if archived else None
        db.execute(
            "UPDATE chat_threads SET archived_at = ?, updated_at = ? WHERE id = ?",
            (value, db.now(), thread_id),
        )
        if archived:
            db.log_activity(actor, "archive_shared_chat", f"thread {thread_id}")
        else:
            db.log_activity(actor, "restore_shared_chat", f"thread {thread_id}")
    return _shared_details(thread_id, actor)


def update_shared_chat(
    thread_id: str,
    actor: str,
    *,
    title: str | None = None,
    engagement_id: int | None = None,
    resource_filter=None,
) -> dict:
    if title is None and engagement_id is None:
        raise ValueError("one shared-chat field is required")
    clean_title = title.strip()[:TITLE_LEN] if title is not None else ""
    if title is not None and not clean_title:
        raise ValueError("shared chat title is required")
    with db.transaction():
        _hold_identities(actor)
        _require_locked_member(thread_id, actor, steward=True)
        now = db.now()
        if title is not None:
            db.execute(
                "UPDATE chat_threads SET title = ?, updated_at = ? WHERE id = ?",
                (clean_title, now, thread_id),
            )
            db.log_activity(actor, "rename_shared_chat", f"thread {thread_id}")
        if engagement_id is not None:
            linked = None
            if engagement_id:
                linked = db.query_one(
                    f"SELECT id FROM engagements WHERE id = ? AND {scope.WORKSPACE_ONLY} FOR UPDATE",  # noqa: S608 - fixed scope fragment
                    (engagement_id,),
                )
                if not linked:
                    raise db.NotFound("No workspace engagement was found.")
            db.execute(
                "UPDATE chat_threads SET engagement_id = ?, updated_at = ? WHERE id = ?",
                (linked["id"] if linked else None, now, thread_id),
            )
            db.log_activity(actor, "link_shared_chat_engagement", f"thread {thread_id}")
    return _shared_details(thread_id, actor, resource_filter=resource_filter)
