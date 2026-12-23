"""Rotation handoff generator: deterministic assembly of everything the
incoming roster needs, written as a markdown artifact. LLM narrative polish
can be layered on later, same pattern as digest._narrate."""

from pathlib import Path

from .. import config, db
from ..agents.identity import refuse_when_consultative
from . import artifact_files, scope, wording
from . import refs as entity_refs

# One page. routes/api.py::_artifact_page reads more batches when a policy
# denies rows.
LIST_LIMIT = 50
MAX_ARTIFACT_BYTES = 8 * 1024 * 1024


def generate_handoff(
    engagement_id: int, *, actor: str = "system", viewer: scope.Viewer = scope.NOBODY
) -> dict:
    refuse_when_consultative("generate handoffs")
    # The caller's viewer, never the workspace tier: a crew member who sees the
    # engagement in the list must not read "no engagement" here.
    efrag, ep = scope.visible_filter(viewer, "engagements")
    eng = db.query_one(
        f"SELECT * FROM engagements WHERE id = ? AND {efrag}",  # noqa: S608 - scope.visible_filter emits only bound marks
        (engagement_id, *ep),
    )
    if not eng:
        raise scope.missing("engagements", engagement_id)
    name = eng["name"]
    # The body is for the artifact's readers, not for the caller. The
    # questions, decisions and reviews below cover the whole platform, and the
    # row takes the engagement's tier.
    viewer = scope.audience(eng["visibility"], eng["crew_id"], viewer)
    mfrag, mp = scope.visible_filter(viewer, "milestones")
    tfrag, tp = scope.visible_filter(viewer, "tasks", "t")
    lfrag, lp = scope.visible_filter(viewer, "lessons")

    milestones = db.query(
        f"SELECT * FROM milestones WHERE engagement_id = ? AND {mfrag}"  # noqa: S608 - scope.visible_filter emits only bound marks
        " ORDER BY due_date IS NULL, due_date",
        (engagement_id, *mp),
    )
    from .work import redact_task_relationships

    tasks = redact_task_relationships(
        db.query(
            f"SELECT t.* FROM tasks t WHERE {tfrag}"  # noqa: S608 - scope.visible_filter emits only bound marks
            " AND (t.engagement_id = ? OR t.milestone_id IN (SELECT id FROM milestones WHERE engagement_id = ?))"
            " AND t.status NOT IN ('done', 'void')",
            (*tp, engagement_id, engagement_id),
        ),
        viewer,
    )
    from .portfolio import _linked_blockers

    blockers = _linked_blockers(engagement_id, viewer)
    qfrag, qp = scope.visible_filter(viewer, "questions")
    questions = db.query(
        f"SELECT * FROM questions WHERE status = 'open' AND {qfrag}",  # noqa: S608 - scope.visible_filter emits only bound marks
        tuple(qp),
    )
    dfrag, dp = scope.visible_filter(viewer, "decisions")
    decisions = db.query(
        f"SELECT * FROM decisions WHERE {dfrag} ORDER BY id DESC LIMIT 20",  # noqa: S608 - scope.visible_filter emits only bound marks
        tuple(dp),
    )
    # a proposal's summary quotes the row it changes
    from .review import _readable

    pending = _readable(db.query("SELECT * FROM pending_changes WHERE status = 'pending'"), viewer)
    lessons = db.query(
        f"SELECT * FROM lessons WHERE {lfrag}"  # noqa: S608 - scope.visible_filter emits only bound marks
        " AND (engagement_id = ? OR project_class = ?)",
        (*lp, engagement_id, eng["project_class"]),
    )

    lines = [
        f"# Handoff package - {name}",
        "",
        f"*Class: {wording.flatten(eng['project_class'])} · Lead: {eng['lead'] or 'unset'} ·"
        f" Status: {eng['status']} · Generated: {db.now()} by {actor}*",
        "",
        f"## Summary\n{eng['summary'] or '(none recorded)'}",
        "",
        "## Milestone status",
    ]
    for m in milestones:
        lines.append(
            f"- [{m['status']}] #{m['id']} {wording.quoted(m['title'])}"
            + (f" - due {m['due_date']}" if m["due_date"] else "")
        )
    lines += ["", "## Open tasks"]
    lines += [
        f"- [{t['status']}/{t['priority']}] #{t['id']} {wording.quoted(t['title'])}"
        f" (@{t['assignee'] or 'unassigned'})"
        for t in tasks
    ] or ["- none"]
    lines += ["", "## Unresolved blockers (this engagement)"]
    lines += [
        f"- [{b['status']}/{b['impact']}] #{b['id']} {wording.quoted(b['title'])}"
        f" (owner: {b['owner'] or 'unowned'})"
        for b in blockers
    ] or ["- none"]
    lines += ["", "## Unanswered questions (team-wide)"]
    lines += [
        f"- #{q['id']} {wording.quoted(q['question'])} (→ {q['assigned_to'] or 'unassigned'})"
        for q in questions
    ] or ["- none"]
    lines += ["", "## Recent decisions (with rationale)"]
    lines += [
        f"- **{wording.quoted(d['title'])}** - {wording.quoted(d['decision'])}"
        + (f" *(context: {d['context']})*" if d["context"] else "")
        for d in decisions
    ] or ["- none"]
    lines += ["", "## Pending reviews (team-wide)"]
    lines += [f"- #{p['id']} {p['summary']} (proposed by {p['proposed_by']})" for p in pending] or [
        "- none"
    ]
    lines += ["", "## Lessons relevant to this class"]
    lines += [
        f"- {wording.quoted(les['lesson'])}"
        + (f" → {wording.quoted(les['recommendation'])}" if les["recommendation"] else "")
        for les in lessons
    ] or ["- none"]

    markdown = "\n".join(lines)
    safe_name = name.replace("/", "_")
    if safe_name in (".", ".."):
        safe_name = f"engagement-{engagement_id}"
    day = db.today().isoformat()
    logical = Path(config.DATA_DIR) / "artifacts" / safe_name / f"{day}-handoff-{engagement_id}.md"
    with db.transaction():
        db.name_lock(db.LOCK_ARTIFACT, f"handoff:{engagement_id}:{day}")
        prefix = f"{day}-handoff-{engagement_id}"
        existing = db.query_one(
            "SELECT id, path FROM artifacts WHERE kind = 'handoff'"
            " AND engagement_id = ? AND path LIKE ? ORDER BY id DESC LIMIT 1",
            (engagement_id, f"%/{prefix}%"),
        )
        path = artifact_files.unique_revision(logical)
        content_sha256 = artifact_files.publish(
            path,
            markdown.encode("utf-8"),
            old=Path(existing["path"]) if existing else None,
        )
        title = f"Handoff - {name}"
        if existing:
            aid = int(existing["id"])
            db.execute(
                "UPDATE artifacts SET title = ?, path = ?, content_sha256 = ?,"
                " created_by = ?, created_at = ? WHERE id = ?",
                (title, str(path), content_sha256, actor, db.now(), aid),
            )
            # ids only: the ledger is permanent, and the name can be private
            db.log_activity(
                actor,
                "generate_handoff",
                f"engagement #{engagement_id} -> artifact #{aid} (rewritten)",
            )
        else:
            aid = db.execute(
                "INSERT INTO artifacts (engagement_id, kind, title, path, created_by, created_at,"
                " visibility, crew_id, content_sha256)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                (
                    engagement_id,
                    "handoff",
                    title,
                    str(path),
                    actor,
                    db.now(),
                    eng["visibility"],
                    eng["crew_id"],
                    content_sha256,
                ),
            )
            db.log_activity(
                actor, "generate_handoff", f"engagement #{engagement_id} -> artifact #{aid}"
            )
        # the name, never the path: an absolute path maps the server's disk
        return {"artifact_id": aid, "file": path.name, "markdown": markdown}


class ArtifactUnreadable(RuntimeError):
    """The row is there and the caller may read it, and the FILE is not.

    Its own class rather than a bare RuntimeError so app/main.py can answer
    JSON for these raises and only these. A handler on RuntimeError itself
    would catch every one in the process - Starlette's, anyio's, the SDK's -
    and put its raw message in a response body, which is how an error stops
    being ours and starts echoing something a caller never should see.
    """


def is_engagement_less(artifact_id: int, viewer: scope.Viewer) -> bool:
    """True for a visible row with no engagement: a composite of every project
    (readout, digest, ritual) or unclassified text (document). Its policy
    context resolves to an empty project, so the reader judges it as an
    aggregate (routes/api.py::get_artifact)."""
    frag, params = scope.visible_filter(viewer, "artifacts")
    row = db.query_one(
        f"SELECT engagement_id FROM artifacts WHERE id = ? AND {frag}",  # noqa: S608 - scope.visible_filter emits only bound marks
        (artifact_id, *params),
    )
    return row is not None and row["engagement_id"] is None


def read_artifact(
    artifact_id: int,
    viewer: scope.Viewer = scope.NOBODY,
    *,
    # The defaults apply the viewer's tier only. A new caller must pass its
    # destination's policy in all three (routes/api.py::get_artifact), or its
    # threads skip every workplace rule.
    resource_filter: entity_refs.ResourceFilter | None = None,
    proposal_filter: entity_refs.ResourceFilter | None = None,
    allow_unclassified_proposals: bool = True,
) -> dict:
    """One artifact's body, for a reader who may see the row.

    Every generator here (handoff, the week rituals, the digest, the exec
    readout) writes a markdown file and a row pointing at it, and this is the
    one way to read one back: `list_artifacts` hands out a server-side PATH,
    which a browser cannot open.
    """
    frag, vp = scope.visible_filter(viewer, "artifacts")
    marks = ", ".join("?" for _ in _NOT_A_REPORT)
    # Here as well as in list_artifacts: ids are sequential, so a caller can
    # ask for a row that no list shows.
    row = db.query_one(
        f"SELECT * FROM artifacts WHERE id = ? AND kind NOT IN ({marks}) AND {frag}",  # noqa: S608 - scope.visible_filter emits only bound marks
        (artifact_id, *_NOT_A_REPORT, *vp),
    )
    if not row:
        raise scope.missing("artifacts", artifact_id)
    # The threat is a restored or hand-edited row: without this check one
    # crafted path reads any file that the server user can, such as
    # /proc/self/environ with every injected Secret.
    root = (Path(config.DATA_DIR) / "artifacts").resolve()
    try:
        path = Path(row["path"]).resolve()
    except ValueError as e:
        raise ArtifactUnreadable(
            f"artifact #{artifact_id} has an unreadable stored path."
            " Check the row against data/artifacts, then regenerate it."
        ) from e
    if not path.is_relative_to(root):
        raise scope.missing("artifacts", artifact_id)
    # From here only our own state can fail, so it stays a 500 and an operator
    # sees it. A 404 says "no such artifact" about a row that the reader can
    # see in the list.
    revision = None
    if row["kind"] == "document":
        # The body comes from the revision row, never from the file. A save
        # deletes the old file, and old text beside the new number lets the
        # editor's next save (PUT /api/documents) overwrite a revision that its
        # person never saw.
        revision = db.query_one(
            "SELECT revision, body FROM document_revisions WHERE artifact_id = ?"
            " AND content_sha256 = ? ORDER BY revision DESC LIMIT 1",
            (artifact_id, row["content_sha256"]),
        )
    markdown = revision["body"] if revision else _read_markdown(artifact_id, path, row)
    out = {
        **{key: value for key, value in row.items() if key != "content_sha256"},
        "markdown": markdown,
        "threads": entity_refs.readable_refs(
            markdown,
            viewer,
            resource_filter=resource_filter,
            proposal_filter=proposal_filter,
            allow_unclassified_proposals=allow_unclassified_proposals,
            # an apostrophe in a document does not open a quoted title
            quoted=row["kind"] != "document",
        ),
    }
    if row["kind"] == "document":
        # no row yet: documents._head seeds revision 1 at the next write
        out["revision"] = int(revision["revision"]) if revision else 1
    return out


def _read_markdown(artifact_id: int, path: Path, row: dict) -> str:
    # False for a FIFO and a device node too: a read of either never returns
    if not path.is_file():
        # Retention deletes a row before its file, so a row with no file means
        # a missing data volume.
        raise ArtifactUnreadable(
            f"artifact #{artifact_id} has no file on disk."
            " Check that the volume holding data/artifacts is mounted."
        )
    if path.stat().st_size > MAX_ARTIFACT_BYTES:
        raise ArtifactUnreadable(
            f"artifact #{artifact_id} is too large to read. Open the file on the server instead."
        )
    try:
        data = path.read_bytes()
        if not artifact_files.content_matches(data, row.get("content_sha256")):
            raise ArtifactUnreadable(
                f"artifact #{artifact_id} does not match its stored digest."
                " Restore the matching artifact volume, or regenerate the report."
            )
        return data.decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ArtifactUnreadable(
            f"artifact #{artifact_id} is not readable text."
            " Check that the file is the markdown the generator wrote."
        ) from e


# Not a markdown report, and Reports renders each row as markdown.
# `plan-snapshot` (services/playbooks.py) is JSON that only close_out_diff
# reads. `upload` (services/uploads.py) is a person's own file with its own
# owner-scoped route.
_NOT_A_REPORT = ("plan-snapshot", "upload")


def list_artifacts(
    engagement_id: int = 0,
    viewer: scope.Viewer = scope.NOBODY,
    *,
    before: int = 0,
    limit: int = LIST_LIMIT,
) -> list[dict]:
    frag, vp = scope.visible_filter(viewer, "artifacts")
    marks = ", ".join("?" for _ in _NOT_A_REPORT)
    sql = f"SELECT * FROM artifacts WHERE kind NOT IN ({marks}) AND {frag}"  # noqa: S608 - scope.visible_filter emits only bound marks
    params: list[str | int] = [*_NOT_A_REPORT, *vp]
    if engagement_id:
        sql += " AND engagement_id = ?"
        params.append(engagement_id)
    if before:
        sql += " AND id < ?"
        params.append(before)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    return [
        {key: value for key, value in row.items() if key != "content_sha256"}
        for row in db.query(sql, tuple(params))
    ]
