"""Daily retention pruning. activity is the provenance ledger - kept
forever; everything pruned here is derivable telemetry, already-consumed
claims/notifications, or a copy of content that outlived its reason.

Daily, because a horizon is a promise about how long a copy lives: a monthly
run kept every copy up to a month past it. The horizons and the backup keep
count (admin.BACKUP_KEEP) together set how long a deleted record can still
exist anywhere."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .. import db
from . import artifact_files, scope, wording

# Every table in `removed` needs an entry, or prune raises KeyError.
PRUNE_LABEL = {
    "forecast_snapshots": "forecast snapshot",
    "health_snapshots": "health snapshot",
    "notifications": "read notification",
    "job_runs": "job run",
    "job_outcomes": "job outcome",
    "mention_log": "orphan mention record",
    "extension_outbox": "delivered extension event",
    "browser_sessions": "expired browser session",
    "rate_hits": "expired rate window",
    "sessions": "model session",
    "artifacts": "old daily digest",
    "context_packs": "old context-pack version",
    "pending_changes": "cleared proposal",
    "usage_log": "cleared cost-row name",
}

FORECAST_SNAPSHOT_DAYS = 365
READ_NOTIFICATION_DAYS = 90
JOB_ROW_DAYS = 90
EXTENSION_EVENT_DAYS = 90
IDLE_SESSION_DAYS = 90
# Copies of records, made for one day's reader: digests, old context-pack
# versions, and the text of settled proposals and their remote tool calls.
DERIVED_COPY_DAYS = 180
# An unattended run's session is scratch once the run ends.
RUNNER_SESSION_DAYS = 30
# usage_log keeps its cost forever. The requester's name leaves after a year.
USAGE_NAME_DAYS = 365
# The legacy export file is a full copy of the workspace tier, deleted rows
# included.
EXPORT_FILE_DAYS = 14

# Every public table carries one retention decision: PRUNE_LABEL (pruned here),
# CASCADED (pruned with its parent) or KEPT (with the reason).
# tests/test_retention.py checks these maps against the live schema.
_USER_DELETED = "user-deleted content: removal is a person's decision, never an age prune"
_CHAT_LIFECYCLE = "chat lifecycle owns deletion (delete_thread and folder operations)"
_DERIVED = "derived from content: rebuilt on demand, rows leave with their entity"
KEPT = {
    "activity": "hash-chained provenance ledger, kept forever",
    "flock_traces": "per-turn token counts usage_log cannot reconstruct",
    "tool_usage": "one row per day/user/surface; the adoption trend is the read",
    "schema_version": "migration receipts the boot depends on",
    "users": "the roster: deactivation, never deletion, keeps provenance resolvable",
    "released_names": "freed names stay refused as long as the ledger names them, which is forever",
    "oidc_identities": "stable sign-in bindings; removal would let a subject claim a new user",
    "api_keys": "credential audit rows: revocation deactivates in place",
    "mcp_servers": "owner-deleted personal servers, never age-pruned",
    "app_settings": "admin-set values: the settings form owns their lifecycle",
    "agent_authority": "the authority matrix the tool gate reads",
    "agent_wakeups": "one current operational wake state per agent, updated in place",
    "feature_unlocks": "one row per unlocked feature",
    "extension_review_invocations": "execution outcome of a reviewed remote write; its arguments and result are cleared with its proposal's text (prune)",
    "extension_command_receipts": "extension write receipts: provenance",
    "forge_receipts": "permanent repository/event/raw-payload fingerprints and delivery-ID bindings: pruning re-enables replay after human edits",
    "memories": "owner-forgettable (memory.forget), never age-pruned",
    "one_on_one_pairs": "consent records: a participant ends a pairing, never an age prune",
    "merge_requests": "consent records for a merge that moved private data, kept as its receipt",
    "search_index": _DERIVED,
    "embeddings": _DERIVED,
    **dict.fromkeys(
        (
            "chat_folders",
            "chat_threads",
            "chat_messages",
            "chat_members",
            "chat_invitations",
            "chat_agent_runs",
        ),
        _CHAT_LIFECYCLE,
    ),
    **dict.fromkeys(
        (
            "tasks",
            "notes",
            "questions",
            "decisions",
            "blockers",
            "milestones",
            "engagements",
            "promises",
            "standups",
            "task_worklog",
            # Not CASCADED: that map names one parent per child, and a comment
            # has three possible parents (core_migrations/046_comments.sql).
            "comments",
            "routines",
            "absences",
            "allocations",
            "events",
            "intake_requests",
            "lessons",
            "findings",
            "finding_dispositions",
            "feedback",
            "crews",
            "crew_members",
        ),
        _USER_DELETED,
    ),
}
# child table -> the pruned-or-kept parent whose ON DELETE CASCADE removes it.
# tests/test_retention.py checks that the cascade exists in the live schema.
CASCADED = {
    "document_revisions": "artifacts",
    "extension_event_attempts": "extension_outbox",
    "extension_event_deliveries": "extension_outbox",
    "notification_reads": "notifications",
    "session_agents": "sessions",
    "session_messages": "session_agents",
    "session_multi_agents": "sessions",
    "session_offload": "sessions",
}
# The same contract for the private schema's tables (tests/test_retention.py).
PRIVATE_KEPT = {
    "notes": "owner-deleted (private_notes.delete_note), never age-pruned",
    "audit": "private write trail beside the notes, kept forever",
}


def _cutoff(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")


@db.transaction()
def prune(*, actor: str = "scheduler") -> dict:
    # The TEAM day, the day of the local 04:00 firing. East of UTC+4 the UTC
    # day at that hour is the previous one, so a startup catch-up can hold the
    # key already, and that night's prune never runs.
    day = db.today().isoformat()
    if not db.claim_job("retention-prune", day):
        return {"skipped": "already pruned today", "status": "noop"}
    from .. import ratelimit
    from . import browser_sessions

    removed = {
        "rate_hits": ratelimit.prune(),
        "forecast_snapshots": db.execute_rowcount(
            "DELETE FROM forecast_snapshots WHERE created_at < ?",
            (_cutoff(FORECAST_SNAPSHOT_DAYS),),
        ),
        "health_snapshots": db.execute_rowcount(
            "DELETE FROM health_snapshots WHERE created_at < ?",
            (_cutoff(FORECAST_SNAPSHOT_DAYS),),
        ),
        # Capture receipts (`capture:<user>`) expire here too: an outbox row
        # re-sent after the horizon files a duplicate, the safe direction.
        #
        # Forge deliveries and cron firings stay for good, or an old event or
        # an uncertain external effect runs again: an annual job computes the
        # same firing key all year. An interval firing's key is a window number
        # (jobs.fire_key) and never comes back, so its receipt can go.
        "job_runs": db.execute_rowcount(
            "DELETE FROM job_runs WHERE created_at < ? AND job != 'forge-delivery'"
            " AND (job NOT LIKE 'fire:%' OR run_key ~ '^[0-9]+$')"
            " AND (lease_until = '' OR NULLIF(lease_until, '')::timestamptz <= clock_timestamp())",
            (_cutoff(JOB_ROW_DAYS),),
        ),
        "job_outcomes": db.execute_rowcount(
            "DELETE FROM job_outcomes WHERE created_at < ?", (_cutoff(JOB_ROW_DAYS),)
        ),
        # Pending too: with no subscriber composed, public/events.py leaves
        # rows pending so that a disabled extension keeps its backlog, and
        # nothing else removes them.
        "extension_outbox": db.execute_rowcount(
            "DELETE FROM extension_outbox"
            " WHERE status IN ('delivered', 'dead', 'pending') AND created_at < ?",
            (_cutoff(EXTENSION_EVENT_DAYS),),
        ),
        # A model session replays everything its agent read, a record deleted
        # since included. The chat stays, and its next turn starts fresh.
        "sessions": _prune_idle_sessions()
        # agent_runner and agent_wakeups name these. The table has no date
        # column, so the date comes from the SDK's session payload.
        + db.execute_rowcount(
            "DELETE FROM sessions WHERE session_id ~ '^(run|wake):[^:]+:'"
            " AND payload::jsonb ->> 'created_at' < ?",
            (_cutoff(RUNNER_SESSION_DAYS),),
        ),
        # From here on, the tables a rename also writes go in
        # users._ATTRIBUTION order, or the two deadlock
        # (tests/test_lock_order.py). A merge deletes the source's
        # browser_sessions and notifications BEFORE that walk, so the two can
        # still deadlock. One side then rolls back: the merge answers 503
        # (db.BUSY_ERRORS), or the next firing prunes.
        "pending_changes": _clear_settled_proposals(),
        # A 'team' row is read in `notification_reads`, one row for each
        # person: mark_read never stamps read_at on it. It goes once EVERY
        # active human has dismissed it.
        "notifications": db.execute_rowcount(
            "DELETE FROM notifications WHERE created_at < ? AND ("
            " (\"user\" != 'team' AND read_at IS NOT NULL)"
            # `mark_read_matching` stamps read_at on a team row when the thing
            # it points at is settled. That hides the row from every unread
            # list, so nobody can dismiss it and the arm below never matches.
            " OR (\"user\" = 'team' AND read_at IS NOT NULL)"
            " OR (\"user\" = 'team' AND NOT EXISTS ("
            "   SELECT 1 FROM users u WHERE u.kind = 'human' AND u.active = 1"
            "   AND u.name != 'anonymous'"
            "   AND NOT EXISTS (SELECT 1 FROM notification_reads r"
            '     WHERE r.notification_id = notifications.id AND r."user" = u.name)))'
            ")",
            (_cutoff(READ_NOTIFICATION_DAYS),),
        ),
        "usage_log": db.execute_rowcount(
            # The thread id (a hash of the name for the default thread) and the
            # run ids also link the row to the person.
            "UPDATE usage_log SET requested_by = '', thread_id = '', trigger_message_id = NULL,"
            " chat_agent_run_id = NULL WHERE requested_by <> '' AND created_at < ?",
            (_cutoff(USAGE_NAME_DAYS),),
        ),
        "browser_sessions": browser_sessions.prune_expired(),
        "artifacts": _prune_digests(),
        "exports": _prune_legacy_exports(),
        "context_packs": _prune_pack_versions(),
        # Orphans only, never by age: the (entity, entity_id, person) key is
        # the notify-once promise, and without it an edit of an old row pings
        # the same person again.
        "mention_log": db.execute_rowcount(
            "DELETE FROM mention_log WHERE"
            " (entity = 'task' AND entity_id NOT IN (SELECT id FROM tasks))"
            " OR (entity = 'note' AND entity_id NOT IN (SELECT id FROM notes))"
            " OR (entity = 'question' AND entity_id NOT IN (SELECT id FROM questions))"
            " OR (entity = 'decision' AND entity_id NOT IN (SELECT id FROM decisions))"
            " OR (entity = 'chat_message' AND entity_id NOT IN (SELECT id FROM chat_messages))"
        ),
    }
    # A sentence, not a payload: the My Day feed renders this detail verbatim.
    # `exports` is files on disk, not a table, so its label stays out of
    # PRUNE_LABEL, which tests/test_retention.py holds to the live schema.
    labels = {**PRUNE_LABEL, "exports": "legacy export file"}
    gone = [wording.count(n, labels[table]) for table, n in removed.items() if n]
    db.log_activity(
        actor,
        "retention_prune",
        ", ".join(gone) if gone else "nothing old enough to remove",
    )
    return removed


def _prune_legacy_exports() -> int:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path

    from .. import config

    directory = Path(config.DATA_DIR) / "exports"
    if not directory.is_dir():
        return 0
    cutoff = (datetime.now(UTC) - timedelta(days=EXPORT_FILE_DAYS)).timestamp()
    gone = 0
    for path in directory.glob("export-*.json"):
        if path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)
            gone += 1
    return gone


def _prune_digests() -> int:
    """Daily digests past the horizon. Uploads and documents are never
    age-pruned: removing those is their person's decision."""
    rows = db.query(
        "DELETE FROM artifacts WHERE kind = 'digest' AND created_at < ? RETURNING path",
        (_cutoff(DERIVED_COPY_DAYS),),
    )
    for row in rows:
        if row["path"]:
            artifact_files.delete_after_commit(Path(row["path"]))
    return len(rows)


def _prune_pack_versions() -> int:
    """Old context-pack versions and their archive files. The newest version
    of each pack stays at any age: publish_pack numbers the next version
    from it, and get_pack serves it."""
    from .context_pack import _pack_path

    rows = db.query(
        "DELETE FROM context_packs p WHERE created_at < ? AND version < ("
        " SELECT MAX(version) FROM context_packs q"
        " WHERE COALESCE(q.crew_id, 0) = COALESCE(p.crew_id, 0))"
        " RETURNING COALESCE(crew_id, 0) AS crew_id, version",
        (_cutoff(DERIVED_COPY_DAYS),),
    )
    for row in rows:
        artifact_files.delete_after_commit(_pack_path(int(row["crew_id"]), int(row["version"]))[1])
    return len(rows)


def _tier_keys() -> frozenset[str]:
    from .review import _CREATE_PARENT

    return frozenset(
        {"visibility", "crew_id", *scope.CLASSIFIED.values()}
        | {key for pairs in _CREATE_PARENT.values() for _table, key in pairs}
    )


def _clear_settled_proposals() -> int:
    """The text of a settled proposal past the horizon: the payload and the
    summary. Who proposed, who judged, the verdict and its time stay.

    The payload keeps the keys review._governing_tier reads for a create
    whose row is gone or never came: without them the proposal resolves to
    the workspace tier, and a private create's record reaches the team. An
    approved first use of a personal MCP tool keeps its server, tool and
    version, which mcp_tools._first_use_approved matches: without them the
    tool asks for approval again."""
    keys = _tier_keys()
    # A remote call whose completion is unknown keeps everything: reconciling
    # it needs its arguments, and the review list names it by its summary.
    rows = db.query(
        "SELECT id, payload FROM pending_changes WHERE status IN ('approved', 'rejected')"
        " AND reviewed_at < ? AND text_cleared_at IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM extension_review_invocations i"
        "   WHERE i.change_id = pending_changes.id AND i.status = 'completion_unknown')",
        (_cutoff(DERIVED_COPY_DAYS),),
    )
    now = db.now()
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            payload = {}
        kept = {k: v for k, v in payload.items() if k in keys} if isinstance(payload, dict) else {}
        # The invocation first, the order erasure.erase deletes them in. Not
        # `status = 'rejected'`: an automatic rejection (review.approve_change)
        # leaves its invocation 'pending'.
        db.execute(
            "UPDATE extension_review_invocations SET result = '{}', invocation = CASE"
            " WHEN kind = 'mcp_tool' THEN jsonb_build_object("
            " 'server', invocation::jsonb -> 'server', 'tool', invocation::jsonb -> 'tool',"
            " 'version', invocation::jsonb -> 'version')::text ELSE '{}' END"
            " WHERE change_id = ? AND status <> 'completion_unknown'",
            (row["id"],),
        )
        db.execute(
            "UPDATE pending_changes SET payload = ?, summary = '', text_cleared_at = ? WHERE id = ?",
            (json.dumps(kept), now, row["id"]),
        )
    return len(rows)


def _prune_idle_sessions() -> int:
    """The sessions of every chat idle past IDLE_SESSION_DAYS, matched the way
    session_store._THREAD_SESSION matches one thread's. One equality per
    form, so each is a hash join: a pattern built from each thread id was
    compiled again for every (session, thread) pair, a minute per thousand
    idle chats."""
    cutoff = _cutoff(IDLE_SESSION_DAYS)
    own = db.execute_rowcount(
        "DELETE FROM sessions s USING chat_threads t WHERE t.updated_at < ? AND s.session_id = t.id",
        (cutoff,),
    )
    persona = db.execute_rowcount(
        "DELETE FROM sessions s USING chat_threads t WHERE t.updated_at < ?"
        " AND s.session_id ~ '^[^:]+:[^:]+$' AND split_part(s.session_id, ':', 1) = t.id",
        (cutoff,),
    )
    # Sessions minted before PERSONA_SEP. Few, so a pairwise match is cheap.
    # `abc--x` stays when it is a chat of its own.
    legacy = db.execute_rowcount(
        "DELETE FROM sessions s USING chat_threads t WHERE t.updated_at < ?"
        " AND strpos(s.session_id, ':') = 0 AND strpos(s.session_id, '--') > 0"
        " AND left(s.session_id, length(t.id) + 2) = t.id || '--'"
        " AND strpos(substr(s.session_id, length(t.id) + 3), '--') = 0"
        " AND NOT EXISTS (SELECT 1 FROM chat_threads o WHERE o.id = s.session_id)",
        (cutoff,),
    )
    return own + persona + legacy
