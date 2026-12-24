"""Programmatic search: PostgreSQL full text always, optional embeddings
when configured.

`index_record` is called by every service on write, so the index is always
current. Embeddings are a pluggable enhancement gated on config.EMBED_READY
(SKEIN_EMBEDDINGS=1 plus a valid SKEIN_EMBED_PROVIDER setup - openai,
openai_compatible, or ollama): vectors are stored alongside and blended into
results; otherwise hybrid search degrades cleanly to full-text-only.
"""

import heapq
import json
import logging
import re
from collections.abc import Callable, Iterator

from .. import config, db
from . import scope

_SHORT_ID = re.compile(r"^(?:#(\d{1,18})|([a-z_]+)(?:\s+#?|#)(\d{1,18}))$", re.ASCII)


def _short_id_hit(q: str) -> dict | None:
    """`#42` / `task 42` / `blocker #3` jump straight to the row - the forms
    /ask citations (`entity #id`) and git trailers (`#12`) put in front of
    people. Bare `#N` means task, matching what the trailers mean by it.
    The index row IS the kind list: an unknown word or missing id falls
    through to FTS, and a new entity is covered the day it is first indexed.
    ASCII + 18-digit cap keep every match inside a bigint, so an oversized
    id is a search miss, never an OverflowError. A separator is
    required ("task 42", never "task42") so a literal token in a body is
    not reinterpreted as a ref."""
    m = _SHORT_ID.match(q.strip().lower())
    if not m:
        return None
    row = db.query_one(
        "SELECT entity, entity_id, title, substr(body, 1, 120) AS snippet"
        " FROM search_index WHERE entity = ? AND entity_id = ?",
        (m.group(2) or "task", int(m.group(1) or m.group(3))),
    )
    return {**row, "rank": None} if row else None


_ENTITY_TABLE = {
    "blocker": "blockers",
    # Never indexed. mentions._reaches reads the tier here, and without it a
    # crew comment notifies a non-member.
    "comment": "comments",
    "decision": "decisions",
    "document": "artifacts",
    "engagement": "engagements",
    "event": "events",
    "intake": "intake_requests",
    "lesson": "lessons",
    "memory": "memories",
    "milestone": "milestones",
    "note": "notes",
    "promise": "promises",
    "question": "questions",
    "standup": "standups",
    "task": "tasks",
}
# The `kind=` values that GET /api/search accepts.
INDEXED_KINDS = frozenset(_ENTITY_TABLE) - {"comment"}  # never indexed, see above


def _tier_of(entity: str, entity_id: int) -> tuple[str, int | None] | None:
    """The row's tier, or None when the entity carries none."""
    table = _ENTITY_TABLE.get(entity)
    if table is None or table not in scope.CLASSIFIED:
        return None
    row = db.query_one(
        f"SELECT visibility, crew_id FROM {table} WHERE id = ?",  # noqa: S608 - constant map
        (entity_id,),
    )
    return (row["visibility"], row["crew_id"]) if row else None


def visible_hits(hits: list[dict], viewer: "scope.Viewer", reader: str = "") -> list[dict]:
    """Drop the hits this viewer may not read.

    A memory addressed to one person (its `user`) reaches only that person,
    whatever its tier: `reader` is who is asking, by name. Recall, the memory
    list and forget already held that rule, and search was the one surface
    that served one person's memories to everybody. The default reads no
    addressed memory, so a caller that names nobody fails closed.

    The index carries no tier of its own. Adding one would mean reindexing
    every row on any visibility change, and the tier would then be a second
    copy that can go stale - so it is read off the source rows instead.

    Without this every crew row was world-readable through search, /ask, the
    MCP search_workspace tool, and the by-id fetch - which voids every filter
    the list endpoints apply.

    One query per TABLE, not per hit: this filters BEFORE the `limit * 4`
    over-fetch is truncated, so a 20-result page probes 80 rows, and a per-hit
    read is 80 round trips against 3.
    """
    want: dict[str, set[int]] = {}
    for h in hits:
        table = _ENTITY_TABLE.get(h["entity"])
        if table in scope.CLASSIFIED:
            want.setdefault(table, set()).add(h["entity_id"])
    rows: dict[tuple[str, int], tuple[str, int | None, str]] = {}
    for table, ids in want.items():
        marks = ", ".join("?" for _ in ids)
        author = scope.CLASSIFIED[table]
        for r in db.query(
            f'SELECT id, visibility, crew_id, "{author}" AS author FROM {table}'  # noqa: S608 - table and column from constant maps, ids are bound marks; quoted because memories' `user` is CURRENT_USER unquoted
            f" WHERE id IN ({marks})",
            tuple(ids),
        ):
            rows[table, r["id"]] = (r["visibility"], r["crew_id"], r["author"] or "")
    out = []
    for h in hits:
        table = _ENTITY_TABLE.get(h["entity"])
        if table not in scope.CLASSIFIED:
            out.append(h)  # the entity carries no tier at all
            continue
        row = rows.get((table, h["entity_id"]))
        if row is None:
            # The source row is gone. A hit whose tier cannot be checked is not
            # served.
            continue
        if table == "memories" and row[2] and row[2] != reader:
            continue  # scope.CLASSIFIED's author column for memories IS the addressee
        if scope.can_read(row[0], row[1], viewer, row[2]):
            out.append(h)
    return out


def _is_private(entity: str, entity_id: int) -> bool:
    """Whether this record must stay out of the index.

    Looked up HERE rather than passed in by each of the 20 callers. A
    parameter is a thing a call site can forget, and a forgotten one puts the
    body in the FTS index - where /ask, semantic search, the MCP
    search_workspace tool and the by-id fetch all read it, and where deleting
    the row later does not take back what was already served. One SELECT on a
    primary key - inside the caller's transaction where there is one, and on
    its own connection where there is not (intake.submit_request indexes after
    its transaction closes).
    """
    table = _ENTITY_TABLE.get(entity)
    if table is None or table not in scope.CLASSIFIED:
        return False
    row = db.query_one(f"SELECT visibility FROM {table} WHERE id = ?", (entity_id,))  # noqa: S608 - constant map
    return row is not None and row["visibility"] == scope.PRIVATE


def index_record(entity: str, entity_id: int, title: str, body: str) -> None:
    with db.transaction():
        if _is_private(entity, entity_id):
            # A record demoted to private leaves the index.
            deindex_record(entity, entity_id)
            return
        db.execute(
            "INSERT INTO search_index (entity, entity_id, title, body)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT (entity, entity_id) DO UPDATE"
            " SET title = excluded.title, body = excluded.body",
            (entity, entity_id, title, body),
        )
    # After commit: the embed is an HTTP call of up to 5 seconds, and inline it
    # holds the caller's row locks that long. A rollback drops it.
    text = f"{title}\n{body}"
    if not db.on_commit(lambda: _maybe_embed(entity, entity_id, text)):
        _maybe_embed(entity, entity_id, text)


def deindex_record(entity: str, entity_id: int) -> None:
    """Hard-deleted rows must leave the index too. visible_hits drops a hit
    whose row is gone, but the index holds the full text, and so does every
    backup of it. The vector goes with it: an orphaned embedding can't leak
    content (snippets come from search_index), but it outranks live records
    and silently burns a semantic result slot per query, forever."""
    # Together, or a reader finds a vector with nothing to cite.
    with db.transaction():
        db.execute(
            "DELETE FROM search_index WHERE entity = ? AND entity_id = ?",
            (entity, entity_id),
        )
        db.execute(
            "DELETE FROM embeddings WHERE entity = ? AND entity_id = ?",
            (entity, entity_id),
        )


# Words the any-word fallback drops. PostgreSQL drops most of them too, but not
# `every`, `also` or `must`, and those match too many rows. Closed-class words
# ONLY. People search for a status or a domain noun, so `done`, `open`, `new`,
# `need` and `want` are absent on purpose, and `may` is also a month.
#
# fmt: off
_STOPWORDS = frozenset({
    "the", "and", "but", "for", "nor", "yet", "with", "from",
    "into", "onto", "over", "under", "about", "after", "before", "between",
    "during", "than", "upon", "via", "per",
    "you", "your", "yours", "our", "ours", "their", "theirs", "its",
    "his", "her", "hers", "they", "them", "this", "that", "these",
    "those", "there", "here",
    "what", "which", "who", "whom", "whose", "why", "when", "where",
    "how",
    "any", "all", "some", "each", "every", "other", "another", "such",
    "both", "same",
    "are", "was", "were", "been", "being", "has", "have", "had",
    "does", "did", "doing", "can", "could", "should", "shall", "might",
    "must",
    "not", "only", "just", "also", "very", "too", "more", "most",
    "less", "least", "then",
})
# fmt: on


FALLBACK_WORDS = 32


def fallback_terms(q: str) -> list[str]:
    """The words worth an any-word search once the phrase found nothing:
    3+ characters and not a function word. Empty when the question was
    already one such word - search() just ran it and missed, so re-running
    it costs a second scan for the same nothing. One meaningful word out of
    several is worth it ("what is skein" -> skein). Shared by ask() and
    memory.recall so the two cannot disagree on what a reworded question
    means."""
    tokens = q.split()
    words = [w for w in tokens if len(w) > 2 and w.strip(".,;:!?").lower() not in _STOPWORDS]
    if words and (len(words) > 1 or len(words) != len(tokens)):
        # One tsquery per word, and a chat message can hold 20,000 characters.
        return words[:FALLBACK_WORDS]
    return []


def ask(
    q: str,
    limit: int = 5,
    viewer: "scope.Viewer | None" = None,
    row_filter: Callable[[list[dict]], list[dict]] | None = None,
    reader: str = "",
) -> dict:
    """Q&A with receipts: deterministic FTS answer where every snippet cites
    its row (entity #id), findings-style. Degrades honestly keyless - an LLM
    synthesis can be layered on top later, but the citations ARE the answer.
    NOTE for any future UI: snippets contain literal <b> markup from FTS -
    render as text or strip it; never innerHTML indexed user content."""
    hits = search(q, limit, viewer=viewer, row_filter=row_filter, reader=reader)
    note = ""
    if not hits:
        words = fallback_terms(q)
        if words:
            hits = search(
                q,
                limit,
                terms=words,
                viewer=viewer,
                row_filter=row_filter,
                reader=reader,
            )
            if hits:
                note = "no exact match - loosely related results (word overlap)"
    if not hits:
        note = "nothing indexed matches - try different words"
    return {
        "question": q,
        "citations": [
            {
                "ref": f"{h['entity']} #{h['entity_id']}",
                "title": h["title"],
                "snippet": h["snippet"],
            }
            for h in hits
        ],
        "note": note,
    }


def search(
    q: str,
    limit: int = 20,
    terms: list[str] | None = None,
    viewer: "scope.Viewer | None" = None,
    row_filter: Callable[[list[dict]], list[dict]] | None = None,
    entity: str = "",
    reader: str = "",
) -> list[dict]:
    """`terms` matches ANY of the given words instead of q as a phrase -
    ask()'s fallback when the phrase itself found nothing. `entity` limits
    the match to one kind of record BEFORE the limit applies: filtered after,
    rows of other kinds take every slot (memory.recall)."""
    if not q.strip():
        return []
    if terms:
        # One bound plainto_tsquery per word. In a tsquery string built by
        # hand, a stray `!` or `:*` from a question is a syntax error.
        expr = " || ".join(["plainto_tsquery('english', ?)"] * len(terms))
        params: tuple = tuple(terms)
    else:
        expr = "phraseto_tsquery('english', ?)"
        params = (q,)
    hits = db.query(
        f"WITH q AS (SELECT {expr} AS query)"  # noqa: S608 - expr is a fixed string repeated per term; every value is bound
        " SELECT entity, entity_id, title,"
        " ts_headline('english', body, q.query,"
        " 'StartSel=<b>, StopSel=</b>, MaxWords=18, MinWords=6, MaxFragments=1')"
        " AS snippet,"
        " ts_rank_cd(tsv, q.query) AS rank"
        " FROM search_index, q WHERE tsv @@ q.query"
        + (" AND entity = ?" if entity else "")
        + " ORDER BY rank DESC LIMIT ?",
        # Over-fetched, because the tier is checked after the match.
        (*params, *([entity] if entity else []), limit * 4),
    )
    hits = visible_hits(hits, viewer or scope.NOBODY, reader)[:limit]
    # `note 4` resolves a row without a match, so it needs its own tier check.
    direct = None if terms else _short_id_hit(q)
    if direct and entity and direct["entity"] != entity:
        direct = None
    if direct and not visible_hits([direct], viewer or scope.NOBODY, reader):
        direct = None
    if direct:
        rest = [
            h
            for h in hits
            if (h["entity"], h["entity_id"]) != (direct["entity"], direct["entity_id"])
        ]
        hits = [direct, *rest[: limit - 1]]
    if len(hits) < limit:
        seen = {(h["entity"], h["entity_id"]) for h in hits}
        # Plus the rows FTS holds already, which are skipped below.
        for s in semantic_search(q, limit + len(seen), entity=entity):
            if len(hits) >= limit:
                break
            if (s["entity"], s["entity_id"]) in seen:
                continue
            row = db.query_one(
                "SELECT title, substr(body, 1, 120) AS snippet"
                " FROM search_index WHERE entity = ? AND entity_id = ?",
                (s["entity"], s["entity_id"]),
            )
            if row and not visible_hits(
                [{"entity": s["entity"], "entity_id": s["entity_id"]}],
                viewer or scope.NOBODY,
                reader,
            ):
                continue
            if row:
                hits.append(
                    {
                        "entity": s["entity"],
                        "entity_id": s["entity_id"],
                        "title": row["title"],
                        "snippet": row["snippet"],
                        "rank": None,
                    }
                )
    return row_filter(hits) if row_filter is not None else hits


# Config is read at call time: an import-time copy goes stale when tests reload
# it.


_embed_client = None
_embed_client_key: tuple = ()
_embed_warned = False


def _embeddable(pairs: list[tuple[str, int]]) -> set[tuple[str, int]]:
    """The indexed rows whose text may go to the embeddings endpoint: the
    workspace tier, and no memory addressed to a person.

    The endpoint is a third party, possibly not the chat model's provider,
    and it is the rule every other egress already follows (docs/
    VISIBILITY.md, the sinks table). A crew row or someone's memory sent
    there cannot be taken back. One query per table."""
    want: dict[str, set[int]] = {}
    out: set[tuple[str, int]] = set()
    for entity, entity_id in pairs:
        table = _ENTITY_TABLE.get(entity)
        if table in scope.CLASSIFIED:
            want.setdefault(table, set()).add(int(entity_id))
        else:
            out.add((entity, entity_id))  # the entity carries no tier at all
    entity_of = {table: entity for entity, table in _ENTITY_TABLE.items()}
    for table, ids in want.items():
        marks = ", ".join("?" for _ in ids)
        author = scope.CLASSIFIED[table]
        for r in db.query(
            f'SELECT id, visibility, "{author}" AS author FROM {table} WHERE id IN ({marks})',  # noqa: S608 - constant maps; ids are bound marks
            tuple(ids),
        ):
            addressed = table == "memories" and bool(r["author"])
            if r["visibility"] == scope.WORKSPACE and not addressed:
                out.add((entity_of[table], int(r["id"])))
    return out


def _maybe_embed(entity: str, entity_id: int, text: str) -> None:
    global _embed_warned
    if not config.EMBED_READY:
        return
    if (entity, entity_id) not in _embeddable([(entity, entity_id)]):
        return
    try:
        vec = _embed(text)
        db.execute(
            "INSERT INTO embeddings (entity, entity_id, model, vector)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT (entity, entity_id) DO UPDATE SET"
            " model = excluded.model, vector = excluded.vector",
            (entity, entity_id, config.EMBED_MODEL, json.dumps(vec)),
        )
        _embed_warned = False
    except Exception as exc:
        # Best effort, because full text stays authoritative, and logged once
        # per outage. embed_missing finds the missing row and repairs it.
        if not _embed_warned:
            _embed_warned = True
            logging.getLogger("skein").warning(
                "embedding failed for %s#%s (further failures muted until one succeeds) (%s)",
                entity,
                entity_id,
                type(exc).__name__,
            )


def _embed(text: str) -> list[float]:
    """One cached client, rebuilt when the endpoint or key changes.

    timeout/max_retries are the load-bearing part: index_record runs
    synchronously inside EVERY service write, and the openai default is
    connect=5s read=600s with 2 retries - a hung endpoint would cost ~30
    MINUTES per write and a firewalled one ~17s. Bounded here, the worst
    case is ~5s once, and connection-refused fails in milliseconds.
    """
    global _embed_client, _embed_client_key
    from openai import OpenAI, Timeout

    key = (config.EMBED_BASE_URL, config.embed_key())
    if _embed_client is None or key != _embed_client_key:
        _embed_client = OpenAI(
            base_url=config.EMBED_BASE_URL or None,
            # local servers ignore it, but the client demands something
            api_key=config.embed_key() or "not-needed",
            timeout=Timeout(5.0, connect=2.0),
            max_retries=0,
        )
        _embed_client_key = key
    resp = _embed_client.embeddings.create(model=config.EMBED_MODEL, input=text[:8000])
    return resp.data[0].embedding


def missing_embeddings_count() -> int:
    """How many indexed rows lack a current-model vector. It counts rows
    embed_missing never sends too (_embeddable), so it is an upper bound."""
    return db.query_row(
        "SELECT COUNT(*) AS n FROM search_index s"
        " WHERE NOT EXISTS (SELECT 1 FROM embeddings e"
        "   WHERE e.entity = s.entity AND e.entity_id = s.entity_id AND e.model = ?)",
        (config.EMBED_MODEL,),
    )["n"]


def embed_missing(limit: int = 0, on_error=None) -> tuple[int, int]:
    """Embed every indexed row without a current-model vector; (done, failed).

    The absence of an embeddings row IS the pending state - _maybe_embed is
    best-effort, so a provider outage leaves gaps this query finds. Rows are
    independent and the upsert idempotent, so a concurrent run (job beside a
    manual backfill) double-embeds at worst. Shared by the embed-reconcile
    job (bounded batch) and `python -m app.backfill_embeddings` (unbounded).

    Pages by a (entity, entity_id) cursor: rows _embeddable refuses never get
    a vector, so a plain LIMIT would fetch the same refused rows every hour
    and never reach the ones after them.
    """
    global _embed_warned
    page = limit or 500
    after: tuple[str, int] = ("", 0)
    done = failed = 0
    while True:
        rows = db.query(
            "SELECT s.entity, s.entity_id, s.title, s.body FROM search_index s"
            " WHERE NOT EXISTS (SELECT 1 FROM embeddings e"
            "   WHERE e.entity = s.entity AND e.entity_id = s.entity_id AND e.model = ?)"
            " AND (s.entity, s.entity_id) > (?, ?)"
            " ORDER BY s.entity, s.entity_id LIMIT ?",
            (config.EMBED_MODEL, after[0], after[1], page),
        )
        if not rows:
            return done, failed
        allowed = _embeddable([(r["entity"], int(r["entity_id"])) for r in rows])
        for r in rows:
            after = (r["entity"], int(r["entity_id"]))
            if after not in allowed:
                continue  # never sent: see _embeddable
            try:
                vec = _embed(f"{r['title']}\n{r['body']}")
                db.execute(
                    "INSERT INTO embeddings (entity, entity_id, model, vector)"
                    " VALUES (?, ?, ?, ?)"
                    " ON CONFLICT (entity, entity_id) DO UPDATE SET"
                    " model = excluded.model, vector = excluded.vector",
                    (r["entity"], r["entity_id"], config.EMBED_MODEL, json.dumps(vec)),
                )
                done += 1
                _embed_warned = False
            except Exception as exc:
                failed += 1
                if on_error is not None:
                    on_error(r["entity"], r["entity_id"], exc)
            if limit and done + failed >= limit:
                return done, failed


# The vectors that one search holds at a time. One of 1,536 numbers is about
# 30 KB of JSON text.
_VECTOR_BATCH = 200


def semantic_search(q: str, limit: int = 10, entity: str = "") -> list[dict]:
    """Cosine-similarity search over stored vectors; empty without embeddings.
    Only vectors from the CURRENT model are compared - similarity across two
    embedding spaces is noise, so a model change invalidates rather than
    poisons (stale rows are re-embedded on the record's next write)."""
    if not config.EMBED_READY:
        return []

    def cos(a: list[float], b: list[float]) -> float:
        dot = sum(x * y for x, y in zip(a, b, strict=False))
        na = sum(x * x for x in a) ** 0.5
        nb = sum(x * x for x in b) ** 0.5
        return dot / (na * nb) if na and nb else 0.0

    def scored(qv: list[float]) -> Iterator[dict]:
        for rows in db.query_batches(
            "SELECT entity, entity_id, vector FROM embeddings WHERE model = ?"  # noqa: S608 - a fixed fragment; the entity is bound
            + (" AND entity = ?" if entity else ""),
            (config.EMBED_MODEL, *([entity] if entity else [])),
            batch_size=_VECTOR_BATCH,
        ):
            for r in rows:
                # One unreadable vector must not stop every search.
                try:
                    score = cos(qv, json.loads(r["vector"]))
                except (json.JSONDecodeError, TypeError):
                    logging.getLogger("skein").warning(
                        "embeddings: unreadable vector for %s #%s", r["entity"], r["entity_id"]
                    )
                    continue
                # Without a floor every query fills the page, because sorting
                # always yields rows (config.EMBED_MIN_SCORE).
                if score < config.EMBED_MIN_SCORE:
                    continue
                yield {"entity": r["entity"], "entity_id": r["entity_id"], "score": score}

    try:
        qv = _embed(q)
        # shortcut: the batches bound the memory only. Each search still parses and
        # scores every vector of this model in Python (seconds of CPU at 16,000) and
        # holds a connection meanwhile. Use pgvector when embeddings are on at scale.
        with db.read_transaction():
            return heapq.nsmallest(limit, scored(qv), key=lambda r: -r["score"])
    except Exception:
        return []
