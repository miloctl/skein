"""REST API: reads for the dashboard, writes for humans (the second write path
alongside agent tools - both go through app.services)."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import config, db, ratelimit
from ..extensions.fastapi import (
    PolicyAPIRoute,
    PolicySubjectDep,
    decide,
    enforce_decision,
)
from ..extensions.policy import PolicyDecision, PolicyEffect
from ..extensions.registry import DirectoryOutage
from ..public.errors import PublicError
from ..services import (
    absences,
    activity,
    admin,
    api_keys,
    blockers,
    briefing,
    capture,
    collab,
    comments,
    context_pack,
    crews,
    delegation,
    delta,
    digest,
    documents,
    engagement_brief,
    engagements,
    feedback,
    fieldguide,
    flocks,
    handoff,
    ingest,
    intake,
    intervention,
    mcp_servers,
    memory,
    merges,
    my_data,
    notifications,
    personas,
    planning,
    playbooks,
    policy_context,
    portfolio,
    projection_policy,
    promises,
    provenance,
    pulse,
    readout,
    refs,
    review,
    rituals,
    routines,
    schedule,
    scope,
    search,
    settings,
    sharing,
    stakeholders,
    tuning,
    uploads,
    usage,
    users,
    weekly,
    wording,
    work,
)
from .deps import AdminUser, CurrentUser, StrongUser, ViewerDep, is_administrator

router = APIRouter(prefix="/api", route_class=PolicyAPIRoute)

# The tier that the writer picked. The service checks the crew membership.
Tier = Annotated[str, Field(max_length=16)]


def _permitted_collection(
    request: Request,
    subject: Any,
    rows: list[dict],
    contexts: dict[int, dict[str, str]],
    *,
    action: str,
    resource_type: str,
) -> list[dict]:
    """Filter visible rows through their authoritative workplace policy context.

    A row with no context is withheld: policy_context drops the context of a
    row under a parent the viewer cannot read, and indexing it raised
    KeyError, a 500 that told the caller the hidden parent exists."""
    return [
        row
        for row in rows
        if int(row["id"]) in contexts
        and decide(
            request,
            subject,
            action,
            resource_type,
            resource_id=str(row["id"]),
            project_type=contexts[int(row["id"])]["project_type"],
            classification=contexts[int(row["id"])]["classification"],
            attributes=contexts[int(row["id"])],
        ).effect.value
        == "permit"
    ]


def _require_opaque_project_policy(
    request: Request,
    subject: Any,
    viewer: scope.Viewer,
    action: str,
    *,
    unclassified_inputs: bool = True,
    resource_types: tuple[str, ...] = projection_policy.PROJECT_RESOURCE_TYPES,
) -> projection_policy.ProjectionPolicy:
    """Refuse an opaque derivative when it cannot remove a denied input."""
    policy = projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        action,
        "rest",
        viewer,
    )
    if not policy.allows_all_projects(resource_types) or (
        unclassified_inputs and not policy.allows_unclassified()
    ):
        enforce_decision(
            PolicyDecision(
                PolicyEffect.DENY,
                ("The composite contains a resource that policy does not permit.",),
            )
        )
    return policy


def _require_resource_policy(
    request: Request,
    subject: Any,
    viewer: scope.Viewer,
    action: str,
    entity: str,
    entity_id: int,
) -> dict[str, str]:
    """Authorize one visible domain resource in the caller's read snapshot."""
    attributes = policy_context.existing_scoped(entity, entity_id, viewer)
    if not attributes:
        # By table, not entity + "s": `question_assign` has no such key in
        # scope.NOUN, and the KeyError answers 500 for an id that the caller
        # sent. NOUN holds the classified tables only (tests/test_scope.py).
        table = policy_context.table_of(entity)
        if table in scope.NOUN:
            raise scope.missing(table, entity_id)
        raise db.NotFound(f"no {entity} #{entity_id}")
    enforce_decision(
        decide(
            request,
            subject,
            action,
            entity,
            resource_id=str(entity_id),
            project_type=attributes.get("project_type", ""),
            classification=attributes.get("classification", ""),
            attributes=attributes,
        )
    )
    return attributes


# Every read that returns a row takes CurrentUser, also when the handler does
# not use it: without a caller, a visibility filter cannot be added later
# (docs/VISIBILITY.md). It is not access control. The exceptions are in
# tests/test_route_identity.py::OPEN_READS, each with a reason.


@router.get("/capabilities")
def get_capabilities(
    request: Request,
    subject: PolicySubjectDep,
    actions: str = Query("", max_length=2000),
    project_type: str = Query("", max_length=100),
):
    """Return policy decisions for presentation, not for enforcement."""
    registry = request.app.state.skein_registry
    requested = {item.strip() for item in actions.split(",") if item.strip()}
    if len(requested) > 64:
        raise ValueError("a capability request can name at most 64 actions")
    requested.update(tool.policy_action for tool in registry.tools)
    catalog = registry.action_catalog()
    out = {}
    for action in sorted(requested):
        # An unknown action fails closed: the engine permits a person by
        # default, and the UI of a module that is not installed must stay
        # hidden. `skein.` actions come from routes and are in no catalog. A
        # module cannot declare one
        # (extensions/registry.py::_validate_namespace,
        # lib/extensions/registry.ts::registerAction).
        if action not in catalog and not action.startswith("skein."):
            out[action] = {
                "effect": "deny",
                "reasons": ["No composed module registers this action."],
                "obligations": [],
                "approver_groups": [],
                "approver_capabilities": [],
            }
            continue
        decision = decide(
            request,
            subject,
            action,
            action.split(".", 1)[0],
            project_type=project_type,
        )
        out[action] = {
            "effect": decision.effect.value,
            "reasons": list(decision.reasons),
            "obligations": list(decision.obligations),
            "approver_groups": list(decision.approver_groups),
            "approver_capabilities": list(decision.approver_capabilities),
        }
    return {
        "subject": subject.name,
        "roles": list(subject.roles),
        "capabilities": list(subject.capabilities),
        "modules": list(registry.module_summaries()),
        "actions": out,
    }


@router.get("/milestones")
def get_milestones(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    project: str = "",
    status: str = "",
):
    with db.read_transaction():
        rows = work.list_milestones(project, status, viewer)
        contexts = work.milestone_collection_policy_contexts(rows, viewer)
        return [
            row
            for row in rows
            if decide(
                request,
                subject,
                "skein.rest.get.milestones",
                "milestone",
                resource_id=str(row["id"]),
                project_type=contexts[int(row["id"])]["project_type"],
                classification=contexts[int(row["id"])]["classification"],
                attributes=contexts[int(row["id"])],
            ).effect.value
            == "permit"
        ]


def _task_collection(
    policy: projection_policy.ProjectionPolicy,
    viewer: scope.Viewer,
    *,
    status: str,
    order: str,
    engagement_id: int = 0,
    milestone_id: int = 0,
    assignee: str = "",
    completed_since: str = "",
) -> list[dict]:
    visible: list[dict] = []
    offset = 0
    while len(visible) < work.TASK_LIST_LIMIT:
        rows = work.list_tasks_joined(
            viewer,
            status=status,
            order=order,
            limit=work.TASK_LIST_LIMIT,
            offset=offset,
            engagement_id=engagement_id,
            milestone_id=milestone_id,
            assignee=assignee,
            completed_since=completed_since,
        )
        if not rows:
            break
        contexts = work.task_collection_policy_contexts(rows, viewer)
        visible.extend(
            row for row in rows if policy.permits("task", int(row["id"]), contexts[int(row["id"])])
        )
        offset += len(rows)
        if len(rows) < work.TASK_LIST_LIMIT:
            break
    return work.redact_task_relationships(visible[: work.TASK_LIST_LIMIT], viewer, policy.permits)


@router.get("/tasks")
def get_tasks(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    status: Literal["", "open", "done"] = "",
    order: Literal["priority", "completed"] = "priority",
):
    """Return only rows that the composed workplace policy permits."""
    with db.read_transaction():
        policy = projection_policy.ProjectionPolicy(
            request.app.state.skein_registry.policy_engine,
            subject,
            "skein.rest.get.tasks",
            "rest",
            viewer,
        )
        return _task_collection(policy, viewer, status=status, order=order)


# what dashboard/page.tsx lists and edits: Task Peek loads the rest
_TASK_BROWSE_FIELDS = (
    "id",
    "title",
    "status",
    "priority",
    "assignee",
    "due_date",
    "completed_at",
    "forge_url",
    "visibility",
    "crew_id",
)


@router.get("/tasks/browse")
def get_task_browse(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    """One snapshot for Browse's independently bounded open and done slices."""
    with db.read_transaction():
        policy = projection_policy.ProjectionPolicy(
            request.app.state.skein_registry.policy_engine,
            subject,
            "skein.rest.get.tasks",
            "rest",
            viewer,
        )
        # projected last: policy and redaction read the full rows
        return {
            state: [
                {field: row[field] for field in _TASK_BROWSE_FIELDS}
                for row in _task_collection(policy, viewer, status=state, order=order)
            ]
            for state, order in (("open", "priority"), ("done", "completed"))
        }


# no event_id: the board draws no meeting link
_TASK_BOARD_FIELDS = (
    *_TASK_BROWSE_FIELDS,
    "committed_week",
    "delegated_agent",
    "waiting_on_type",
    "waiting_on_id",
    "quiet_days",
    "blockers",
)


@router.get("/tasks/board")
def get_task_board(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    engagement_id: int = Query(0, ge=0),
    milestone_id: int = Query(0, ge=0),
    mine: bool = False,
):
    """The board's open work and last week of Done (docs/intent/board-view.md).

    Rows and their blockers pass skein.rest.get.tasks, the action Browse and
    the peek use: a workplace rule that hides a task from Browse must hide it
    here, and a board-only action would skip every deployed rule."""
    with db.read_transaction():
        policy = projection_policy.ProjectionPolicy(
            request.app.state.skein_registry.policy_engine,
            subject,
            "skein.rest.get.tasks",
            "rest",
            viewer,
        )
        scope_row = work.board_scope(
            viewer,
            engagement_id=engagement_id,
            milestone_id=milestone_id,
            resource_filter=policy.permits,
        )
        assignee = user if mine else ""
        since = (datetime.now(UTC) - timedelta(days=work.BOARD_DONE_DAYS)).isoformat(
            timespec="seconds"
        )
        slices = {
            state: work.board_cards(
                _task_collection(
                    policy,
                    viewer,
                    status=state,
                    order=order,
                    engagement_id=engagement_id,
                    milestone_id=milestone_id,
                    assignee=assignee,
                    completed_since=completed_since,
                ),
                viewer,
                policy.permits,
            )
            for state, order, completed_since in (
                ("open", "priority", ""),
                ("done", "completed", since),
            )
        }
    fieldguide.mark(user, "board")
    return {
        "scope": scope_row,
        "limit": work.TASK_LIST_LIMIT,
        "done_days": work.BOARD_DONE_DAYS,
        # the team's day, not the browser's: "overdue" must agree with Planning
        "today": db.today().isoformat(),
        **{
            state: [{field: row[field] for field in _TASK_BOARD_FIELDS} for row in rows]
            for state, rows in slices.items()
        },
    }


@router.get("/tasks/{task_id}")
def get_task(
    user: CurrentUser,
    viewer: ViewerDep,
    task_id: int,
    request: Request,
    subject: PolicySubjectDep,
):
    """The side peek's read. Declared after the literal /tasks/browse and
    /tasks/board: FastAPI matches in declaration order, and this route first
    answers both with a 422."""
    try:
        # One snapshot for the row, the decision and the answer. PolicyAPIRoute
        # skips this route, because its lookup without a viewer reveals a
        # hidden task.
        with db.read_transaction():
            task = work.get_task(task_id, viewer)
            domain = work.task_read_policy_context(task, viewer)
            if domain.get("relationship_conflict"):
                raise scope.missing("tasks", task_id)
            enforce_decision(
                decide(
                    request,
                    subject,
                    "skein.rest.get.tasks",
                    "task",
                    resource_id=str(task_id),
                    project_type=domain["project_type"],
                    classification=domain["classification"],
                    attributes=domain,
                )
            )
            policy = projection_policy.ProjectionPolicy(
                request.app.state.skein_registry.policy_engine,
                subject,
                "skein.rest.get.tasks",
                "rest",
                viewer,
            )
            result = work.filter_task_projection(task, viewer, policy.permits)
        delegated_agent = str(result.get("delegated_agent") or "")
        if delegated_agent:
            from ..services import agent_wakeups

            wake = agent_wakeups.status(delegated_agent, task_id=task_id)
            if wake is not None:
                result["agent_wakeup"] = wake
        fieldguide.mark(user, "task_peek")
        return result
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


@router.get("/tasks/{task_id}/worklog")
def get_task_worklog(
    user: CurrentUser,
    viewer: ViewerDep,
    task_id: int,
    request: Request,
    subject: PolicySubjectDep,
):
    try:
        with db.read_transaction():
            task = work.get_task(task_id, viewer)
            domain = work.task_read_policy_context(task, viewer)
            if domain.get("relationship_conflict"):
                raise scope.missing("tasks", task_id)
            enforce_decision(
                decide(
                    request,
                    subject,
                    "skein.rest.get.tasks.worklog",
                    "task",
                    resource_id=str(task_id),
                    project_type=domain["project_type"],
                    classification=domain["classification"],
                    attributes=domain,
                )
            )
            return delegation.list_worklog(task_id, viewer=viewer)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


class CommentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(max_length=comments.BODY_LEN)


def _decide_comment(
    request: Request, subject: Any, action: str, kind: str, pid: int, viewer
) -> None:
    """The thread's parent decides: a workplace rule on a task's project
    governs the task's comments. The generic route gate skips these routes
    (extensions/fastapi.py _HANDLER_POLICY), so this is the only decision."""
    domain = comments.parent_context(kind, pid, viewer)
    enforce_decision(
        decide(
            request,
            subject,
            action,
            kind,
            resource_id=str(pid),
            project_type=domain.get("project_type", ""),
            classification=domain.get("classification", ""),
            attributes=domain,
        )
    )


def _read_thread(kind: str, pid: int, user: str, viewer, request: Request, subject: Any) -> list:
    action = f"skein.rest.get.{kind}s.comments"
    with db.read_transaction():
        _decide_comment(request, subject, action, kind, pid, viewer)
        rows = comments.list_comments(
            viewer,
            task_id=pid if kind == "task" else 0,
            decision_id=pid if kind == "decision" else 0,
            blocker_id=pid if kind == "blocker" else 0,
            me=user,
        )
        policy = projection_policy.ProjectionPolicy(
            request.app.state.skein_registry.policy_engine, subject, action, "rest", viewer
        )
        # At most 20 references per comment: each one is a bound parameter of
        # one query, and past the driver's limit nobody can read the thread.
        # quoted=False: in prose, an apostrophe is not a quote.
        named = {
            row["id"]: list(
                dict.fromkeys(
                    (ref["entity"], ref["id"]) for ref in refs.refs(row["body"], quoted=False)
                )
            )[:20]
            for row in rows
        }
        # one walk per page, not per comment (docs/intent/task-threads.md, D12)
        readable = {
            (ref["entity"], ref["id"]): ref
            for ref in refs.readable_refs(
                "\n".join(
                    f"{entity} #{ref_id}"
                    for key in dict.fromkeys(k for keys in named.values() for k in keys)
                    for entity, ref_id in (key,)
                ),
                viewer,
                resource_filter=policy.permits,
                quoted=False,
            )
        }
        for row in rows:
            row["refs"] = [readable[key] for key in named[row["id"]] if key in readable]
        return rows


def _post_thread(kind: str, pid: int, body: CommentIn, user: str, request: Request, subject: Any):
    with db.transaction():
        # the parent first: the decision is about it, and the service then
        # reads it FOR UPDATE
        policy_context.hold_resource(kind, pid)
        _decide_comment(
            request,
            subject,
            f"skein.rest.post.{kind}s.comments",
            kind,
            pid,
            scope.Viewer.for_actor(user),
        )
        return comments.add_comment(
            body.body,
            task_id=pid if kind == "task" else 0,
            decision_id=pid if kind == "decision" else 0,
            blocker_id=pid if kind == "blocker" else 0,
            actor=user,
        )


@router.get("/tasks/{task_id}/comments")
def get_task_comments(
    task_id: int, user: CurrentUser, viewer: ViewerDep, request: Request, subject: PolicySubjectDep
):
    return _read_thread("task", task_id, user, viewer, request, subject)


@router.post("/tasks/{task_id}/comments")
def post_task_comment(
    task_id: int, body: CommentIn, user: CurrentUser, request: Request, subject: PolicySubjectDep
):
    ratelimit.check("write", user)
    return _post_thread("task", task_id, body, user, request, subject)


@router.get("/decisions/{decision_id}/comments")
def get_decision_comments(
    decision_id: int,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    return _read_thread("decision", decision_id, user, viewer, request, subject)


@router.post("/decisions/{decision_id}/comments")
def post_decision_comment(
    decision_id: int,
    body: CommentIn,
    user: CurrentUser,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("write", user)
    return _post_thread("decision", decision_id, body, user, request, subject)


@router.get("/blockers/{blocker_id}/comments")
def get_blocker_comments(
    blocker_id: int,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    return _read_thread("blocker", blocker_id, user, viewer, request, subject)


@router.post("/blockers/{blocker_id}/comments")
def post_blocker_comment(
    blocker_id: int, body: CommentIn, user: CurrentUser, request: Request, subject: PolicySubjectDep
):
    ratelimit.check("write", user)
    return _post_thread("blocker", blocker_id, body, user, request, subject)


def _held_comment(comment_id: int, user: str, action: str, request: Request, subject: Any) -> None:
    viewer = scope.Viewer.for_actor(user)
    row = comments.get_comment(comment_id, viewer)
    # the parent first, as a post holds it: every comment write locks the
    # parent before the comment
    policy_context.hold_resource(row["parent"], row["parent_id"])
    _decide_comment(request, subject, action, row["parent"], row["parent_id"], viewer)


@router.patch("/comments/{comment_id}")
def patch_comment(
    comment_id: int, body: CommentIn, user: CurrentUser, request: Request, subject: PolicySubjectDep
):
    ratelimit.check("write", user)
    with db.transaction():
        _held_comment(comment_id, user, "skein.rest.patch.comments", request, subject)
        return comments.edit_comment(comment_id, body.body, actor=user)


@router.delete("/comments/{comment_id}")
def delete_comment(comment_id: int, user: CurrentUser, request: Request, subject: PolicySubjectDep):
    ratelimit.check("delete", user)
    with db.transaction():
        _held_comment(comment_id, user, "skein.rest.delete.comments", request, subject)
        return comments.delete_comment(comment_id, actor=user)


@router.get("/questions")
def get_questions(user: CurrentUser, viewer: ViewerDep, status: str = ""):
    return collab.list_questions(status, viewer)


@router.get("/decisions")
def get_decisions(user: CurrentUser, viewer: ViewerDep, status: str = "", category: str = ""):
    return collab.list_decisions(status=status, category=category, viewer=viewer)


@router.get("/standups")
def get_standups(user: CurrentUser, viewer: ViewerDep):
    return collab.list_standups(viewer=viewer)


@router.get("/events")
def get_events(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    from_date: str = "",
):
    with db.read_transaction():
        rows = schedule.list_events(from_date, viewer=viewer)
        contexts = policy_context.engagement_linked_collection_contexts("event", rows, viewer)
        return _permitted_collection(
            request,
            subject,
            rows,
            contexts,
            action="skein.rest.get.events",
            resource_type="event",
        )


@router.get("/events/{event_id}")
def get_event_detail(
    event_id: int,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    policy = projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        "skein.rest.get.events",
        "rest",
        viewer,
    )
    with db.read_transaction():
        _require_resource_policy(
            request, subject, viewer, "skein.rest.get.events", "event", event_id
        )
        row = schedule.get_event(event_id, viewer)
        if row is None:
            raise scope.missing("events", event_id)
        # A record that the agenda names, only when this reader can open it
        # (refs.readable_refs). quoted=False: a person wrote the agenda.
        agenda_refs = refs.readable_refs(
            row["agenda"] or "", viewer, resource_filter=policy.permits, quoted=False
        )
        return {**schedule.with_local(row), "agenda_refs": agenda_refs}


@router.get("/events/{event_id}/items")
def get_event_items(
    event_id: int,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    policy = projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        "skein.rest.get.events.items",
        "rest",
        viewer,
    )
    with db.read_transaction():
        _require_resource_policy(
            request, subject, viewer, "skein.rest.get.events", "event", event_id
        )
        return schedule.event_items(event_id, viewer, resource_filter=policy.permits)


class EventLinkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str = Field(max_length=16)
    item_id: int


def _judge_linked_item(
    request: Request, subject: Any, viewer: scope.Viewer, action: str, kind: str, item_id: int
) -> None:
    """The generic gate judges the event the path names. A link also writes
    the ITEM, so a workplace rule on the item's project must hold too."""
    if kind not in schedule.LINKED:
        raise ValueError(f"kind must be one of: {', '.join(schedule.LINKED)}")
    _require_resource_policy(request, subject, viewer, action, kind, item_id)


@router.post("/events/{event_id}/links")
def post_event_link(
    event_id: int,
    body: EventLinkIn,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("write", user)
    _judge_linked_item(
        request, subject, viewer, "skein.rest.post.events.links", body.kind, body.item_id
    )
    return schedule.link_item(event_id, body.kind, body.item_id, actor=user)


@router.delete("/events/{event_id}/links/{kind}/{item_id}")
def delete_event_link(
    event_id: int,
    kind: str,
    item_id: int,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("write", user)
    _judge_linked_item(request, subject, viewer, "skein.rest.delete.events.links", kind, item_id)
    return schedule.unlink_item(event_id, kind, item_id, actor=user)


@router.get("/calendar")
def get_calendar(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    start: str = Query("", max_length=10),
    end: str = Query("", max_length=10),
    mine: bool = False,
):
    """`mine` narrows tasks to the caller's own. It takes the CurrentUser
    name, not the viewer's: a weak identity reads with an empty viewer name
    and still has tasks assigned to the name it sent."""
    policy = projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        "skein.rest.get.calendar",
        "rest",
        viewer,
    )
    with db.read_transaction():
        return schedule.calendar_range(
            start, end, viewer, resource_filter=policy.permits, assignee=user if mine else ""
        )


@router.get("/personas")
def get_personas():
    return personas.list_personas()


@router.get("/personas/{slug}")
def get_persona(slug: str):
    return personas.get_persona(slug)


@router.get("/flocks")
def get_flocks():
    return flocks.list_flocks()


@router.get("/flocks/traces")
def get_flock_traces(user: CurrentUser, thread: str = "", flock: str = "", limit: int = 20):
    # CurrentUser, not open as the roster above: a trace names a person and the
    # id of their chat
    return flocks.list_traces(user, thread_id=thread, flock=flock, limit=limit)


@router.get("/notes")
def get_notes(
    user: CurrentUser,
    viewer: ViewerDep,
    q: str = "",
    before: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
):
    return collab.search_notes(q, viewer, before=before, limit=limit)


class NotePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: str = Field("", max_length=200)
    content: str = Field("", max_length=20_000)


@router.patch("/notes/{note_id}")
def patch_note(note_id: int, body: NotePatch, user: CurrentUser):
    # an edit notifies each @mention, so it has the cap of a create
    ratelimit.check("write", user)
    try:
        return collab.update_note(note_id, body.topic, body.content, actor=user)
    except db.NotFound:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.delete("/notes/{note_id}")
def delete_note(note_id: int, user: CurrentUser):
    ratelimit.check("delete", user)
    try:
        return collab.delete_note(note_id, actor=user)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


@router.delete("/events/{event_id}")
def delete_event(event_id: int, user: CurrentUser):
    ratelimit.check("delete", user)
    try:
        return schedule.cancel_event(event_id, actor=user)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


@router.get("/activity")
def get_activity(user: CurrentUser, viewer: ViewerDep, request: Request, subject: PolicySubjectDep):
    # A ledger detail is free text that names rows of every project, and a
    # chained row cannot be rewritten. So a workplace rule closes the whole
    # read, as for GET /api/findings.
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.activity")
        return collab.recent_activity(user)


@router.get("/activity/feed")
def get_activity_feed(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    before: int = 0,
    limit: int = 50,
):
    """The rendered feed: agent and system actions plus your own. The scope is
    enforced in the service - there is no parameter for another person."""
    fieldguide.mark(user, "activity_feed")
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.activity.feed")
        return activity.feed(user, limit=limit, before=before)


@router.get("/activity/verify")
def get_activity_verify(user: CurrentUser, tail: int = 0):
    """Recompute the provenance chain. The default walks every chained row.
    tail=1 resumes from the last verified anchor for a lower-cost read.

    This GET does not advance trust marks. The scheduled job owns that write.
    The rate cap bounds a read that grows for the life of the deployment."""
    # One bucket for the deployment: in trusted-header mode, a caller can
    # change the name for a fresh one.
    ratelimit.check("verify", "activity-chain")
    return activity.verify_tail() if tail else activity.verify_chain()


@router.get("/blockers")
def get_blockers(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    status: str = "",
    owner: str = "",
):
    """Return only blocker rows that the composed workplace policy permits."""
    with db.read_transaction():
        rows = blockers.list_blockers(status, owner, viewer)
        contexts = blockers.blocker_collection_policy_contexts(rows, viewer)
        return [
            row
            for row in rows
            if decide(
                request,
                subject,
                "skein.rest.get.blockers",
                "blocker",
                resource_id=str(row["id"]),
                project_type=contexts[int(row["id"])]["project_type"],
                classification=contexts[int(row["id"])]["classification"],
                attributes=contexts[int(row["id"])],
            ).effect.value
            == "permit"
        ]


@router.get("/intake")
def get_intake(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    status: str = "",
):
    with db.read_transaction():
        rows = intake.list_requests(status, viewer)
        return [
            row
            for row in rows
            if decide(
                request,
                subject,
                "skein.rest.get.intake",
                "intake",
                resource_id=str(row["id"]),
                project_type=str(row.get("project_class") or ""),
                classification=str(row.get("visibility") or ""),
            ).effect.value
            == "permit"
        ]


@router.get("/review")
def get_review(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    status: str = "pending",
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
):
    with db.read_transaction():
        policy = projection_policy.ProjectionPolicy(
            request.app.state.skein_registry.policy_engine,
            subject,
            "skein.rest.get.review",
            "rest",
            viewer,
        )
        return review.list_changes(
            status,
            viewer,
            after=after,
            # Pending answers the oldest 50 and `after` pages forward: the
            # queue is first in, first out (docs/FEATURES.md). The settled
            # sizes, 200 and 100, are fixed for existing clients.
            limit=limit
            if limit is not None
            else (50 if status == "pending" else 200 if status else 100),
            resource_filter=policy.permits,
            allow_unclassified=policy.allows_unclassified(),
        )


@router.get("/engagements")
def get_engagements(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    status: str = "",
):
    with db.read_transaction():
        rows = engagements.list_engagements(status, viewer=viewer)
        return [
            row
            for row in rows
            if decide(
                request,
                subject,
                "skein.rest.get.engagements",
                "engagement",
                resource_id=str(row["id"]),
                project_type=str(row.get("project_class") or ""),
                classification=str(row.get("visibility") or ""),
            ).effect.value
            == "permit"
        ]


@router.get("/allocations")
def get_allocations(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    engagement_id: int = 0,
):
    with db.read_transaction():
        rows = engagements.list_allocations(engagement_id, viewer=viewer)
        contexts = policy_context.resource_contexts(
            [("allocation", int(row["id"])) for row in rows], viewer
        )
        return _permitted_collection(
            request,
            subject,
            rows,
            {row_id: value for (_entity, row_id), value in contexts.items()},
            action="skein.rest.get.allocations",
            resource_type="allocation",
        )


@router.delete("/allocations/{allocation_id}")
def delete_allocation(allocation_id: int, user: CurrentUser):
    ratelimit.check("delete", user)
    try:
        return engagements.deallocate(allocation_id, actor=user)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


class AbsenceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    person: str = Field(max_length=64)
    starts_on: str = Field(max_length=10)
    ends_on: str = Field(max_length=10)
    kind: str = Field("pto", max_length=10)
    note: str = Field("", max_length=200)
    # `person` must be able to read it (absences.add_absence). None is the
    # narrowest tier that the service allows for this person.
    visibility: Tier | None = None
    crew_id: int = 0
    # a private window counts in capacity and planning only with this
    share_dates: bool = False


class AbsenceShareIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    team_sees: Literal["dates", "details"]


@router.get("/absences")
def get_absences(user: CurrentUser, viewer: ViewerDep, person: str = ""):
    return absences.list_absences(person, viewer=viewer)


@router.post("/absences")
def post_absence(body: AbsenceIn, user: CurrentUser, request: Request):
    ratelimit.check("absence", user)
    try:
        return absences.add_absence(
            body.person,
            body.starts_on,
            body.ends_on,
            body.kind,
            body.note,
            actor=user,
            # None: the service picks the narrowest tier for this person. Only
            # for a caller who can read it back (_personal_default).
            visibility=body.visibility
            or (None if _personal_default(request) == scope.PRIVATE else scope.WORKSPACE),
            crew_id=body.crew_id,
            dates_shared=body.share_dates,
        )
    except db.NotFound:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


# URL name -> table
_SHARE_KINDS = {
    "standups": "standups",
    "notes": "notes",
    "tasks": "tasks",
    "questions": "questions",
    "decisions": "decisions",
    "blockers": "blockers",
    "promises": "promises",
    "requests": "intake_requests",
}


# the policy entity of each kind that has a project
_SHARE_POLICY_ENTITY = {
    "tasks": "task",
    "blockers": "blocker",
    "promises": "promise",
    "requests": "intake",
}


@router.post("/share/{kind}/{row_id}")
def share_row(
    kind: str,
    row_id: int,
    user: StrongUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    """StrongUser: a weak name reads no private row, and must not widen one."""
    ratelimit.check("write", user)
    if kind not in _SHARE_KINDS:
        raise HTTPException(404, "This kind of record cannot be shared.")
    entity = _SHARE_POLICY_ENTITY.get(kind)
    try:
        with db.transaction():
            if entity:
                # PolicyAPIRoute judges only the literal `share` here, and a
                # widening must not pass where an edit is refused. From the
                # collection resolver, because existing_scoped gives a blocker
                # no project.
                policy_context.hold_resource(entity, row_id)
                context = policy_context.resource_contexts([(entity, row_id)], viewer).get(
                    (entity, row_id)
                )
                if not context:
                    raise scope.missing(_SHARE_KINDS[kind], row_id)
                enforce_decision(
                    decide(
                        request,
                        subject,
                        "skein.rest.post.share",
                        entity,
                        resource_id=str(row_id),
                        project_type=context.get("project_type", ""),
                        classification=context.get("classification", ""),
                        attributes=context,
                    )
                )
            return sharing.share_with_team(_SHARE_KINDS[kind], row_id, actor=user)
    except db.NotFound:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/absences/{absence_id}/share")
def share_absence(absence_id: int, body: AbsenceShareIn, user: StrongUser):
    """StrongUser: a weak name reads no private row, and must not widen one."""
    ratelimit.check("write", user)
    try:
        return absences.share_absence(absence_id, body.team_sees, actor=user)
    except db.NotFound:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.delete("/absences/{absence_id}")
def delete_absence(absence_id: int, user: CurrentUser):
    ratelimit.check("delete", user)  # outside the try: a rate cap is a 429, not a 404
    try:
        return absences.delete_absence(absence_id, actor=user)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


@router.get("/capacity")
def get_capacity(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.read_transaction():
        # Capacity reads engagements and allocations only. With every type, a
        # rule about tasks hides a card that has no task in it.
        _require_opaque_project_policy(
            request,
            subject,
            viewer,
            "skein.rest.get.capacity",
            unclassified_inputs=False,
            resource_types=("engagement", "allocation"),
        )
        return engagements.capacity(viewer)


@router.get("/lessons")
def get_lessons(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    project_class: str = "",
):
    with db.read_transaction():
        rows = engagements.list_lessons(project_class, viewer=viewer)
        contexts = policy_context.resource_contexts(
            [("lesson", int(row["id"])) for row in rows], viewer
        )
        return _permitted_collection(
            request,
            subject,
            rows,
            {row_id: value for (_entity, row_id), value in contexts.items()},
            action="skein.rest.get.lessons",
            resource_type="lesson",
        )


@router.get("/playbooks")
def get_playbooks():
    return playbooks.list_playbooks()


# entity -> (destination action, route resource type, id in path, per-row
# policy). The last one is False where the destination judges no row: a
# decision per row there needs a True here, or a chip confirms a row that its
# page denies. A finding is judged by the record it quotes
# (refs.findings_to_show).
_ARTIFACT_THREAD_DESTINATIONS = {
    "task": ("skein.rest.get.tasks", "tasks", True, True),
    "milestone": ("skein.rest.get.milestones", "milestones", False, True),
    "blocker": ("skein.rest.get.blockers", "blockers", False, True),
    "question": ("skein.rest.get.questions", "questions", False, False),
    "decision": ("skein.rest.get.decisions", "decisions", False, False),
    "promise": ("skein.rest.get.promises", "promises", False, True),
    "engagement": ("skein.rest.get.engagements.brief", "engagements", True, True),
    "lesson": ("skein.rest.get.lessons", "lessons", False, True),
    "finding": ("skein.rest.get.insights", "insights", False, False),
    "intake": ("skein.rest.get.intake", "intake", False, True),
    "event": ("skein.rest.get.events", "events", True, True),
}


def _artifact_thread_filter(request: Request, subject: Any) -> refs.ResourceFilter:
    """Apply the same route and row policy as each thread destination."""
    route_decisions: dict[tuple[str, str, str], bool] = {}

    def permits(entity: str, entity_id: int, attributes: dict[str, str]) -> bool:
        destination = _ARTIFACT_THREAD_DESTINATIONS.get(entity)
        if destination is None:
            return False
        action, route_resource, id_in_path, row_policy = destination
        route_id = str(entity_id) if id_in_path else ""
        key = (action, route_resource, route_id)
        if key not in route_decisions:
            route_decisions[key] = (
                decide(
                    request,
                    subject,
                    action,
                    route_resource,
                    resource_id=route_id,
                ).effect
                == PolicyEffect.PERMIT
            )
        if not route_decisions[key] or not row_policy:
            return route_decisions[key]
        return (
            decide(
                request,
                subject,
                action,
                entity,
                resource_id=str(entity_id),
                project_type=attributes.get("project_type", ""),
                classification=attributes.get("classification", ""),
                attributes=attributes,
            ).effect
            == PolicyEffect.PERMIT
        )

    return permits


def _artifact_page(
    request: Request,
    subject: Any,
    viewer: scope.Viewer,
    engagement_id: int,
    before: int,
) -> tuple[list[dict], int | None]:
    # Workplace policy runs after the SQL filter. Scan past denied rows, or one
    # denied page makes every older report unreachable.
    visible: list[dict] = []
    scan_before = before
    exhausted = False
    # once: a row without an engagement holds every project's text, or text
    # with no class (see get_artifact)
    composite_policy = projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        "skein.rest.get.artifacts",
        "rest",
        viewer,
    )
    composites_permitted = (
        composite_policy.allows_all_projects() and composite_policy.allows_unclassified()
    )
    while len(visible) <= handoff.LIST_LIMIT:
        rows = handoff.list_artifacts(
            engagement_id,
            viewer,
            before=scan_before,
            limit=handoff.LIST_LIMIT,
        )
        if not rows:
            exhausted = True
            break
        contexts = policy_context.resource_contexts(
            [("artifact", int(row["id"])) for row in rows], viewer
        )
        visible.extend(
            _permitted_collection(
                request,
                subject,
                [row for row in rows if composites_permitted or row.get("engagement_id")],
                {row_id: value for (_entity, row_id), value in contexts.items()},
                action="skein.rest.get.artifacts",
                resource_type="artifact",
            )
        )
        scan_before = int(rows[-1]["id"])
        if len(rows) < handoff.LIST_LIMIT:
            exhausted = True
            break
    items = visible[: handoff.LIST_LIMIT]
    next_before = (
        int(items[-1]["id"])
        if items and (len(visible) > handoff.LIST_LIMIT or not exhausted)
        else None
    )
    return items, next_before


@router.get("/artifacts")
def get_artifacts(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    engagement_id: int = 0,
):
    with db.read_transaction():
        return _artifact_page(request, subject, viewer, engagement_id, 0)[0]


@router.get("/artifacts/page")
def get_artifact_page(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    engagement_id: int = 0,
    before: Annotated[int, Query(ge=0)] = 0,
):
    fieldguide.mark(user, "reports")
    with db.read_transaction():
        items, next_before = _artifact_page(request, subject, viewer, engagement_id, before)
        return {"items": items, "next_before": next_before}


@router.get("/artifacts/{artifact_id}")
def get_artifact(
    artifact_id: int,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.read_transaction():
        _require_resource_policy(
            request,
            subject,
            viewer,
            "skein.rest.get.artifacts",
            "artifact",
            artifact_id,
        )
        if handoff.is_engagement_less(artifact_id, viewer):
            # A readout, digest or ritual holds every project's text, and a
            # document has no class. Its row says neither, so judge it as its
            # producer does.
            _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.artifacts")
        review_route_permitted = (
            decide(request, subject, "skein.rest.get.review", "review").effect
            == PolicyEffect.PERMIT
        )
        review_policy = projection_policy.ProjectionPolicy(
            request.app.state.skein_registry.policy_engine,
            subject,
            "skein.rest.get.review",
            "rest",
            viewer,
        )

        def proposal_permits(entity: str, entity_id: int, attributes: dict[str, str]) -> bool:
            return review_route_permitted and review_policy.permits(entity, entity_id, attributes)

        body = handoff.read_artifact(
            artifact_id,
            viewer,
            resource_filter=_artifact_thread_filter(request, subject),
            proposal_filter=proposal_permits,
            allow_unclassified_proposals=(
                review_route_permitted and review_policy.allows_unclassified()
            ),
        )
    # After the read transaction: mark() takes the field-guide lock first, and
    # a request that starts with mark() deadlocks with the other order. An
    # agent's document only: the card is about asking an agent for one.
    if body["kind"] == "document" and users.is_agent(str(body.get("created_by") or "")):
        fieldguide.mark(user, "agent_document")
    return body


class DocumentSave(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # the service's byte check is the real limit: this one counts characters
    content: str = Field(max_length=documents.MAX_DOCUMENT_BYTES)
    base_revision: int = Field(ge=1)


class DocumentRestore(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_revision: int = Field(ge=1)


class DocumentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(max_length=documents.TITLE_LIMIT)
    content: str = Field(max_length=documents.MAX_DOCUMENT_BYTES)
    # No engagement_id: see the cut table in docs/ROADMAP.md.
    visibility: Tier = ""
    crew_id: int = 0


@router.post("/documents")
def post_document(
    body: DocumentIn,
    user: CurrentUser,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("write", user)
    # "Only you", or the roster for a weak name, which reads no private row. In
    # the stored form before the decision: a rule that matches "private" does
    # not see " PRIVATE".
    tier = (body.visibility or _personal_default(request)).strip().lower()
    with db.transaction():
        enforce_decision(
            decide(
                request,
                subject,
                "skein.rest.post.documents",
                "document",
                project_type="",
                classification=tier,
                attributes={"classification": tier, "crew_id": str(body.crew_id or "")},
            )
        )
        made = documents.create_document(
            body.title,
            body.content,
            actor=user,
            origin="human",
            visibility=tier,
            crew_id=body.crew_id,
        )
    return {"id": made["id"], "revision": 1, "title": made["title"]}


def _require_document_policy(
    request: Request, subject: Any, viewer: scope.Viewer, action: str, artifact_id: int
) -> None:
    """The artifact read's own checks, with the caller's viewer: a weak
    trusted-header name cannot reach a private document its read path hides.
    An engagement-less document is unclassified text, judged as its producer
    judges it (get_artifact)."""
    _require_resource_policy(request, subject, viewer, action, "artifact", artifact_id)
    if handoff.is_engagement_less(artifact_id, viewer):
        _require_opaque_project_policy(request, subject, viewer, action)


@router.put("/documents/{artifact_id}")
def put_document(
    artifact_id: int,
    body: DocumentSave,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("write", user)
    with db.transaction():
        _require_document_policy(request, subject, viewer, "skein.rest.put.documents", artifact_id)
        return documents.save_document(artifact_id, body.content, body.base_revision, actor=user)


@router.get("/documents/{artifact_id}/revisions")
def get_document_revisions(
    artifact_id: int,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.read_transaction():
        _require_document_policy(
            request, subject, viewer, "skein.rest.get.documents.revisions", artifact_id
        )
        return documents.history(artifact_id, viewer)


@router.get("/documents/{artifact_id}/revisions/{revision}")
def get_document_revision(
    artifact_id: int,
    revision: int,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.read_transaction():
        _require_document_policy(
            request, subject, viewer, "skein.rest.get.documents.revisions", artifact_id
        )
        return documents.read_revision(artifact_id, revision, viewer)


@router.post("/documents/{artifact_id}/revisions/{revision}/restore")
def post_document_restore(
    artifact_id: int,
    revision: int,
    body: DocumentRestore,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("write", user)
    with db.transaction():
        _require_document_policy(
            request, subject, viewer, "skein.rest.post.documents.revisions.restore", artifact_id
        )
        return documents.restore_revision(artifact_id, revision, body.base_revision, actor=user)


def _bounded_read(stream) -> bytes:
    """The request body, refused past the cap instead of trusted to fit.

    Content-Length is a claim by the caller. Reading the stream to the cap and
    one byte further is what makes an oversized body cost the cap rather than
    the whole upload, and Starlette has already spooled a large part to disk
    by the time a route sees it.
    """
    chunks: list[bytes] = []
    total = 0
    while chunk := stream.read(64 * 1024):
        total += len(chunk)
        if total > uploads.MAX_UPLOAD_BYTES:
            raise ValueError(
                f"the file is larger than {uploads.MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
                " Attach a smaller file."
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/files")
def upload_file(user: CurrentUser, file: Annotated[UploadFile, File()]):
    """Attach one file. Owned by the uploader, private tier, never a report."""
    ratelimit.check("upload", user)
    return uploads.save_upload(file.filename or "file", _bounded_read(file.file), owner=user)


@router.get("/files")
def list_files(user: CurrentUser):
    """Your own attached files, and what they have spent of the quota."""
    return uploads.list_uploads(user)


@router.delete("/files/{artifact_id}")
def delete_file(artifact_id: int, user: CurrentUser):
    ratelimit.check("delete", user)
    return uploads.delete_upload(artifact_id, user)


@router.get("/my-data")
def get_my_data(user: StrongUser):
    """Counts, by kind, of what only you can read (services/my_data.py)."""
    return my_data.summary(user)


def _my_data_policy(request: Request, subject, viewer) -> projection_policy.ProjectionPolicy:
    """The per-row workplace gate the other composite reads apply: a rule
    that denies a project's rows on REST reads denies them in your data too."""
    return projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        "skein.rest.get.my-data",
        "rest",
        viewer,
    )


@router.get("/my-data/export")
def export_my_data(
    user: StrongUser, viewer: ViewerDep, request: Request, subject: PolicySubjectDep
):
    ratelimit.check("my_export", user)
    filename = f"skein-my-data-{db.today().isoformat()}.json"
    body = my_data.export(user, _my_data_policy(request, subject, viewer))
    return Response(
        content=json.dumps(body, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/my-data/{kind}")
def list_my_private(
    kind: str, user: StrongUser, viewer: ViewerDep, request: Request, subject: PolicySubjectDep
):
    return my_data.list_private(kind, user, _my_data_policy(request, subject, viewer))


@router.delete("/my-data/{kind}/{row_id}")
def delete_my_private(kind: str, row_id: int, user: StrongUser):
    ratelimit.check("delete", user)
    return my_data.delete_private(kind, row_id, actor=user)


@router.get("/files/{artifact_id}/download")
def download_file(artifact_id: int, user: CurrentUser):
    row = uploads.owned_upload(artifact_id, user)
    data = uploads.upload_bytes(row)
    # attachment and nosniff for every type: an .html file served inline runs
    # as script on this origin with the reader's session. RFC 5987, because a
    # quote or a comma in a filename ends the header value early.
    disposition = f"attachment; filename*=UTF-8''{quote(row['title'], safe='')}"
    return Response(
        content=data,
        media_type=row["mime"],
        headers={
            "Content-Disposition": disposition,
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/users")
def get_users(user: CurrentUser, request: Request, all: bool = False):
    # Deactivated rows are for an administrator, who can undo the deactivation:
    # for anyone else, the list says who left.
    return users.public_users(user, active_only=not (all and is_administrator(user, request)))


class UserRenameIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    new_name: str = Field(min_length=1, max_length=64)
    merge: bool | None = None


@router.post("/users/{name}/rename")
def post_user_rename(name: str, body: UserRenameIn, request: Request, user: AdminUser):
    # A merge moves what a person reads (rooms, crews, private rows), so this
    # is a named administrator. The trusted-header fallback makes every key
    # holder one.
    _require_named_admin(user, request, "rename or merge an account")
    return users.rename_user(name, body.new_name, actor=user, expected_merge=body.merge)


class UserActiveIn(BaseModel):
    active: bool


@router.post("/users/{name}/active")
def post_user_active(name: str, body: UserActiveIn, request: Request, user: AdminUser):
    # a named administrator: deactivation starts the erasure clock
    _require_named_admin(user, request, "deactivate or reactivate an account")
    return users.set_active(name, body.active, actor=user)


# Crew membership decides who reads every crew-tier row (docs/VISIBILITY.md). A
# steward or a named administrator edits it: services/crews.py::assert_steward
# decides inside the write's transaction.


class CrewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=crews.NAME_LEN)
    summary: str = Field("", max_length=crews.SUMMARY_LEN)


class CrewPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field("", max_length=crews.NAME_LEN)
    summary: str | None = Field(None, max_length=crews.SUMMARY_LEN)
    active: bool | None = None


class CrewMemberIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    person: str = Field(min_length=1, max_length=64)
    role: str = Field("member", max_length=16)
    expected_role: str | None = Field(None, max_length=16)


class CrewMemberOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    person: str = Field(min_length=1, max_length=64)


def _crew_admin_override(user: str, request: Request) -> bool:
    """The half of the crew-edit check that only a ROUTE can answer.

    Strong identity, and whether this caller is a named administrator. The
    steward test itself lives in the services (crews.assert_steward) and runs
    inside the write's own transaction - membership decides what every person
    reads, and a guard that lives only here is a guard the next caller does
    not have.

    Not AdminUser on the route: a crew whose membership only an administrator
    can edit is a crew nobody maintains. Not CurrentUser alone either - in
    trusted-header mode that is a self-asserted header.
    """
    from .deps import _require_strong, is_named_admin

    _require_strong(getattr(request.state, "strong_auth", False))
    # from current_user, not []: an administrator named only by
    # SKEIN_OIDC_ADMIN_GROUP is refused with an empty list
    groups = getattr(request.state, "auth_groups", [])
    # Not _is_admin: with nobody named, trusted-header mode makes every key
    # holder an administrator, who can then take a crew from its steward.
    return is_named_admin(user, groups)


def _crew_for(crew: dict, reader: str, admin: bool) -> dict:
    """Who is in a crew is shared inside it: members and named administrators
    read the list, everyone else the name and a count.
    `reader` is the strong viewer's name, as for crew-tier rows."""
    crew["member_count"] = len(crew["members"])
    if not admin and not any(m["person"] == reader for m in crew["members"]):
        crew["members"] = []
    return crew


def _named_admin_reader(user: str, request: Request) -> bool:
    """A strong administrator named in SKEIN_ADMINS or the OIDC group, never
    the trusted-header fallback that makes every key holder one: crew member
    lists and teammates' feedback are things a person READS (deps.is_named_admin)."""
    from .deps import is_named_admin

    return bool(getattr(request.state, "strong_auth", False)) and is_named_admin(
        user, getattr(request.state, "auth_groups", [])
    )


def _require_named_admin(user: str, request: Request, action: str) -> None:
    """Refuse an action on other people's data to anyone but a named
    administrator (_named_admin_reader). A teammate who is no administrator
    at all reads not_administrator: "not named in SKEIN_ADMINS" is the
    fallback administrator's refusal, and to anyone else it reads as though
    only the list were missing a name."""
    from .deps import is_administrator

    if not _named_admin_reader(user, request):
        detail = (
            wording.not_named_administrator(user, action)
            if is_administrator(user, request)
            else wording.not_administrator(user, action)
        )
        raise HTTPException(status_code=403, detail=detail)


@router.get("/crews")
def get_crews(user: CurrentUser, viewer: ViewerDep, request: Request, all: bool = False):
    admin = _named_admin_reader(user, request)
    return [_crew_for(c, viewer.name, admin) for c in crews.list_crews(active_only=not all)]


@router.get("/crews/mine")
def get_my_crews(viewer: ViewerDep):
    """The strong viewer's crews, the bar _crew_for holds for member lists.
    In trusted-header mode a weak X-User name is whatever the caller typed,
    and answering it rebuilt every crew's member list from the roster."""
    return list(viewer.crew_ids)


@router.get("/crews/{crew_id}")
def get_crew(crew_id: int, user: CurrentUser, viewer: ViewerDep, request: Request):
    return _crew_for(crews.get_crew(crew_id), viewer.name, _named_admin_reader(user, request))


@router.post("/crews")
def post_crew(body: CrewIn, user: StrongUser):
    # StrongUser: the creator becomes the first steward, and a typed name can
    # be someone else's
    ratelimit.check("write", user)
    return crews.create_crew(body.name, summary=body.summary, actor=user)


@router.patch("/crews/{crew_id}")
def patch_crew(crew_id: int, body: CrewPatch, user: CurrentUser, request: Request):
    admin = _crew_admin_override(user, request)
    ratelimit.check("write", user)
    return crews.update_crew(
        crew_id,
        name=body.name,
        summary=body.summary,
        active=body.active,
        actor=user,
        admin_override=admin,
    )


@router.post("/crews/{crew_id}/members")
def post_crew_member(crew_id: int, body: CrewMemberIn, user: CurrentUser, request: Request):
    admin = _crew_admin_override(user, request)
    ratelimit.check("write", user)
    return crews.add_member(
        crew_id,
        body.person,
        role=body.role,
        expected_role=body.expected_role,
        actor=user,
        admin_override=admin,
    )


@router.post("/crews/{crew_id}/members/remove")
def post_crew_member_remove(crew_id: int, body: CrewMemberOut, user: CurrentUser, request: Request):
    """The person travels in the BODY, not the path.

    A roster name may contain any character (ensure_user caps length and
    nothing else), and starlette's router does not match a path segment
    holding `/` even percent-encoded - `a/b` could be added to a crew and
    then never removed by any request the client could form. Removal is the
    only way out of a crew, so it must not be shaped by what the name is.
    """
    admin = _crew_admin_override(user, request)
    ratelimit.check("delete", user)
    return crews.remove_member(crew_id, body.person, actor=user, admin_override=admin)


class GrowthIn(BaseModel):
    interests: str = Field(max_length=500)


@router.post("/users/growth-interests")
def post_growth_interests(body: GrowthIn, user: CurrentUser):
    # you set only yours: this is planning data, never a score
    return users.set_growth_interests(user, body.interests, actor=user)


@router.get("/users/growth-interests")
def get_growth_interests(user: CurrentUser):
    return users.get_growth_interests(user)


class MergeRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str = Field(max_length=64)


# StrongUser on all four: a merge moves data that only its owner can read, so
# the request and the confirmation each need that account's own credential.
@router.get("/merge-requests")
def get_merge_requests(user: StrongUser):
    return merges.list_for(user)


@router.post("/merge-requests")
def post_merge_request(body: MergeRequestIn, user: StrongUser):
    ratelimit.check("write", user)
    return merges.request(body.target, actor=user)


@router.post("/merge-requests/{request_id}/confirm")
def confirm_merge_request(request_id: int, user: StrongUser):
    ratelimit.check("write", user)
    return merges.confirm(request_id, actor=user)


@router.post("/merge-requests/{request_id}/settle")
def settle_merge_request(request_id: int, user: StrongUser):
    """Cancel (the source) or decline (the target)."""
    ratelimit.check("write", user)
    return merges.settle(request_id, actor=user)


@router.post("/users/growth-interests/share")
def share_growth_interests(user: StrongUser):
    """StrongUser: a weak name must not publish somebody's interests."""
    ratelimit.check("write", user)
    try:
        return users.share_growth_interests(user)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


class ThemeIn(BaseModel):
    theme: str = Field(max_length=400)


@router.post("/users/theme")
def post_user_theme(body: ThemeIn, user: CurrentUser):
    try:
        return users.set_theme(user, body.theme)
    except db.NotFound:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/users/theme")
def get_user_theme(user: CurrentUser):
    return {"theme": users.get_theme(user), "team_default": users.get_team_default_theme()}


@router.post("/users/theme/default")
def post_team_theme(body: ThemeIn, user: AdminUser):
    try:
        return users.set_team_default_theme(body.theme, actor=user)
    except db.NotFound:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/search")
def get_search(
    q: str,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    kind: str = Query("", max_length=40),
):
    if kind and kind not in search.INDEXED_KINDS:
        raise HTTPException(
            status_code=400,
            detail=f"kind must be one of {', '.join(sorted(search.INDEXED_KINDS))}.",
        )
    fieldguide.mark(user, "search")
    policy = projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        "skein.rest.get.search",
        "rest",
        viewer,
    )
    with db.read_transaction():
        return search.search(
            q, viewer=viewer, row_filter=policy.filter_resources, reader=user, entity=kind
        )


@router.get("/ask")
def get_ask(
    q: str,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    fieldguide.mark(user, "search")
    policy = projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        "skein.rest.get.ask",
        "rest",
        viewer,
    )
    with db.read_transaction():
        return search.ask(q, viewer=viewer, row_filter=policy.filter_resources, reader=user)


@router.get("/field-guide")
def get_field_guide(user: CurrentUser):
    """Self-scoped by construction: the only person parameter is the caller.
    There is deliberately no way to read another person's guide."""
    return fieldguide.guide(user)


@router.get("/field-guide/hint")
def get_field_guide_hint(user: CurrentUser):
    return fieldguide.hint(user)


@router.get("/field-guide/first-watch")
def get_field_guide_first_watch(user: CurrentUser):
    return fieldguide.first_watch()


@router.post("/field-guide/first-watch")
def post_field_guide_first_watch(user: CurrentUser):
    ratelimit.check("write", user)
    fieldguide.mark(user, "first_watch")
    return {"started": True}


@router.get("/field-guide/for")
def get_field_guide_for(
    path: Annotated[str, Query(min_length=1, max_length=256)],
    user: CurrentUser,
):
    cards = fieldguide.cards_for_path(path)
    fieldguide.mark(user, "page_help")
    return {"cards": cards}


@router.post("/field-guide/notes")
def post_field_guide_notes(user: CurrentUser):
    # Its own route, because GET /api/notes also serves other pages. The fixed
    # knot id stops a client from marking any guide card.
    ratelimit.check("write", user)
    fieldguide.mark(user, "notes")


@router.post("/field-guide/calendar")
def post_field_guide_calendar(user: CurrentUser):
    # its own route, because agents and scripts also call GET /api/calendar
    ratelimit.check("write", user)
    fieldguide.mark(user, "calendar")


@router.post("/field-guide/todays-three")
def post_field_guide_todays_three(user: CurrentUser):
    ratelimit.check("write", user)
    fieldguide.mark(user, "todays_three")


class DismissKnot(BaseModel):
    knot: str = Field(min_length=1, max_length=64)


@router.post("/field-guide/dismiss")
def post_field_guide_dismiss(body: DismissKnot, user: CurrentUser):
    # capped: under a typed name, a loop adds users and rows without a limit
    ratelimit.check("write", user)
    try:
        return fieldguide.dismiss(user, body.knot)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/whoami")
def get_whoami(user: CurrentUser, request: Request):
    """Who the API thinks you are and how strongly - the Settings page uses
    this to validate a pasted key without the user needing to know anything."""
    from ..services import api_keys
    from .deps import _is_admin, is_named_admin

    strong = bool(getattr(request.state, "strong_auth", False))
    groups = getattr(request.state, "auth_groups", [])
    return {
        "user": user,
        "strong": strong,
        # The test that _crew_admin_override applies, so the UI shows the crew
        # controls that the server accepts. Only for a proven identity: a weak
        # one is whatever the caller typed.
        "admin": strong and is_named_admin(user, groups),
        # AdminUser also accepts the trusted-header fallback. Pages that use
        # AdminUser read this flag, or an accepted key holder is locked out.
        "can_administer": strong and _is_admin(user, groups, request),
        # Active keys only: after a revoke-all, Settings must show the
        # bootstrap command again. Zero for a weak caller, because the count is
        # a fact that GET /keys refuses to them.
        "keys_minted": api_keys.active_key_count(user) if strong else 0,
    }


@router.post("/keys/request")
def post_key_request(user: CurrentUser, request: Request):
    from ..services.api_keys import request_key

    # Above the try: RateLimited is a ValueError, so the handler below turns
    # the cap into a 400 without a Retry-After. tests/test_rate_limits.py
    # checks every route for this.
    ratelimit.check("keys_request", user)
    try:
        return request_key(user, strong=bool(getattr(request.state, "strong_auth", False)))
    except db.NotFound:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/briefing")
def get_briefing(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    policy = projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        "skein.rest.get.briefing",
        "rest",
        viewer,
    )
    review_policy = projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        "skein.rest.get.review",
        "rest",
        viewer,
    )

    def permits_review(entity: str, entity_id: int, attributes: dict[str, str]) -> bool:
        return policy.permits(entity, entity_id, attributes) and review_policy.permits(
            entity, entity_id, attributes
        )

    with db.read_transaction():
        return briefing.my_day(
            user,
            viewer,
            policy.filter_rows,
            policy.filter_resources,
            policy.allows_unclassified(),
            policy.permits,
            permits_review,
            policy.allows_unclassified() and review_policy.allows_unclassified(),
        )


@router.get("/attention")
def get_attention(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    # `count` is `yours`, not the Inbox total: `skein attention` prints it as
    # "waiting on you". The viewer is here because it must equal the number in
    # the /briefing header.
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.attention")
        briefing_policy = projection_policy.ProjectionPolicy(
            request.app.state.skein_registry.policy_engine,
            subject,
            "skein.rest.get.briefing",
            "rest",
            viewer,
        )
        review_policy = projection_policy.ProjectionPolicy(
            request.app.state.skein_registry.policy_engine,
            subject,
            "skein.rest.get.review",
            "rest",
            viewer,
        )

        def permits_review(entity: str, entity_id: int, attributes: dict[str, str]) -> bool:
            return briefing_policy.permits(entity, entity_id, attributes) and review_policy.permits(
                entity, entity_id, attributes
            )

        counts = briefing.attention_count(
            user,
            viewer,
            permits_review,
            briefing_policy.allows_unclassified() and review_policy.allows_unclassified(),
            row_filter=briefing_policy.filter_rows,
        )
        return {"count": counts["yours"], **counts}


class KeyIn(BaseModel):
    label: str = Field("", max_length=100)


# StrongUser on /keys: with X-User alone, anyone who can reach the API becomes
# anyone. A validated sign-in token can create its first key for the CLI. A
# browser session cannot, so Settings offers POST /api/keys/request. In
# trusted-header mode, use app.bootstrap_key.


@router.post("/keys")
def post_key(body: KeyIn, user: StrongUser, request: Request):
    # A key from a browser session is a permanent credential that injected
    # browser code can read. The session cookie is HttpOnly.
    if getattr(request.state, "auth_via_session", False):
        raise HTTPException(
            403,
            "Browser sessions cannot create API keys. Use an automation client or ask whoever runs the server.",
        )
    return api_keys.create_key(user, body.label)


@router.get("/keys")
def get_keys(user: StrongUser):
    return api_keys.list_keys(user)


@router.delete("/keys/{key_id}")
def delete_key(key_id: int, user: StrongUser):
    return api_keys.revoke_key(key_id, user)


class McpServerIn(BaseModel):
    name: str = Field(..., max_length=40)
    url: str = Field(..., max_length=2000)
    auth_token: str = Field("", max_length=4000)
    # Old clients send auth="token", the one mode left. Not a Literal:
    # post_mcp_server refuses another value with a 400 that names the fix.
    auth: str = Field("token", max_length=20)


# StrongUser on all three, as for /keys: a personal server has a credential and
# a private URL.


@router.get("/mcp/servers")
def get_mcp_servers(user: StrongUser):
    from ..agents.mcp_tools import status
    from ..services import credentials

    mine = mcp_servers.list_for(user)
    live = {row["server_id"]: row for row in status()}
    for row in mine:
        row["status"] = live.get(row["server_id"])
    # an env server's URL describes the deployment, so only its name and health
    # show
    return {
        "sealing": credentials.available(),
        "system": [row for row in live.values() if row["tier"] == "system"],
        "personal": mine,
    }


@router.post("/mcp/servers")
def post_mcp_server(body: McpServerIn, user: StrongUser):
    from ..agents.mcp_tools import personal_mcp_tools, status

    ratelimit.check("write", user)
    if body.auth != "token":
        raise ValueError("OAuth sign-in for MCP servers was removed. Add the server with a token.")
    row = mcp_servers.add(user, body.name, body.url, body.auth_token, actor=user)
    # Connects in the background: a slow remote server must not hold a REST
    # worker. GET /mcp/servers reports the result.
    personal_mcp_tools(user)
    row["status"] = next((s for s in status() if s["server_id"] == row["server_id"]), None)
    return row


@router.delete("/mcp/servers/{server_id}")
def delete_mcp_server(server_id: int, user: StrongUser):
    ratelimit.check("write", user)
    return mcp_servers.delete(server_id, user, actor=user)


@router.get("/admin/keys")
def get_all_keys(user: AdminUser, request: Request):
    # Owners, prefixes and last use of every key. A named administrator only:
    # the trusted-header fallback makes every key holder one.
    _require_named_admin(user, request, "list every person's keys")
    return api_keys.list_all_keys()


@router.post("/admin/keys/revoke-all")
def post_revoke_all_keys(user: AdminUser):
    return api_keys.revoke_all_keys(actor=user)


@router.get("/notifications")
def get_notifications(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    unread_only: bool = True,
):
    with db.read_transaction():
        policy = projection_policy.ProjectionPolicy(
            request.app.state.skein_registry.policy_engine,
            subject,
            "skein.rest.get.notifications",
            "rest",
            viewer,
        )
        return notifications.list_notifications_filtered(
            user,
            unread_only,
            policy.permits,
            allow_unclassified=policy.allows_unclassified(),
            viewer=viewer,
        )


class MarkReadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notification_id: int = 0  # 0 = mark all read
    # a source instead of an id: the task panel clears every notice about the
    # task it shows
    source_entity: str = Field("", max_length=40)
    source_id: int = 0


@router.post("/notifications/read")
def post_notifications_read(body: MarkReadIn, user: CurrentUser, viewer: ViewerDep):
    if body.source_entity or body.source_id:
        return notifications.mark_source_read(user, body.source_entity, body.source_id)
    return notifications.mark_read(user, body.notification_id, viewer=viewer)


@router.get("/memories")
def get_memories(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    q: str = "",
):
    # engagement_id=None lists every memory (services/memory.py::recall): a
    # filter here hides one that still steers the conversations about that
    # work.
    with db.read_transaction():
        rows = memory.recall(
            q, user=user, viewer=viewer, engagement_id=None, limit=memory.BROWSE_LIMIT
        )
        contexts = policy_context.engagement_linked_collection_contexts("memory", rows, viewer)
        return _permitted_collection(
            request,
            subject,
            rows,
            contexts,
            action="skein.rest.get.memories",
            resource_type="memory",
        )


@router.delete("/memories/{memory_id}")
def delete_memory(memory_id: int, user: CurrentUser):
    ratelimit.check("delete", user)
    try:
        return memory.forget(memory_id, actor=user)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


@router.post("/memories/{memory_id}/share")
def share_memory(memory_id: int, user: StrongUser):
    """StrongUser: the memory is addressed to the caller, and the proposal
    quotes it to the whole team."""
    ratelimit.check("memory", user)
    return memory.propose_team_memory(actor=user, memory_id=memory_id)


@router.get("/pulse")
def get_pulse(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.pulse")
        return pulse.pulse()


@router.get("/portfolio/health")
def get_portfolio_health(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    policy = projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        "skein.rest.get.portfolio.health",
        "rest",
        viewer,
    )
    with db.read_transaction():
        return policy.filter_rows(
            "engagement",
            portfolio.engagement_health(viewer, resource_filter=policy.permits),
        )


@router.get("/portfolio/conflicts")
def get_portfolio_conflicts(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.read_transaction():
        _require_opaque_project_policy(
            request, subject, viewer, "skein.rest.get.portfolio.conflicts"
        )
        return portfolio.allocation_conflicts(viewer)


@router.get("/portfolio/flow")
def get_portfolio_flow(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.portfolio.flow")
        return portfolio.flow_metrics()


@router.get("/portfolio/forecast")
def get_portfolio_forecast(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.read_transaction():
        _require_opaque_project_policy(
            request, subject, viewer, "skein.rest.get.portfolio.forecast"
        )
        return portfolio.slip_forecast()


@router.post("/portfolio/readout")
def post_portfolio_readout(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("artifact", user)
    with db.transaction():
        _require_opaque_project_policy(
            request,
            subject,
            viewer,
            "skein.rest.post.portfolio.readout",
        )
        return readout.exec_readout(actor=user)


class WhatIfIn(BaseModel):
    people: list[Annotated[str, Field(max_length=64)]] = Field(max_length=20)
    percent: int = 50


@router.post("/intake/{request_id}/what-if")
def post_what_if(
    request_id: int,
    body: WhatIfIn,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.read_transaction():
        _require_opaque_project_policy(
            request,
            subject,
            viewer,
            "skein.rest.post.intake.what-if",
        )
        return portfolio.what_if(request_id, body.people, body.percent, viewer)


@router.get("/planning")
def get_planning(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    weeks: int = 6,
):
    """The Monday cockpit: one read, in meeting order (services/planning.py).

    CurrentUser, not AdminUser: the manager controls this page hosts are
    ordinary CurrentUser writes today, and gating the READ would be a new
    authorization rule invented in a route rather than in routes/deps.py.
    The viewer carries the scope, so the page shows what its caller may see."""
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.planning")
        return planning.cockpit(viewer, ahead_weeks=weeks)


@router.get("/week")
def get_week(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    week: str = "",
):
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.week")
        return weekly.week_view(week)


@router.get("/week/draft")
def get_week_draft(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    week: str = "",
):
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.week.draft")
        return weekly.draft_plan(week)


class WeekPlanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    week: str = Field("", max_length=8)
    task_ids: list[int] = Field(max_length=200)


@router.post("/week/plan")
def post_week_plan(
    body: WeekPlanIn,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.transaction():
        # Every hold first, in id order: two plans with the same tasks in
        # different orders deadlock (tests/test_lock_order.py).
        for task_id in sorted(set(body.task_ids)):
            policy_context.hold_resource("task", task_id)
        permitted: list[int] = []
        for task_id in body.task_ids:
            try:
                # Judged on the actor's name, as the write is: a weak Viewer
                # cannot read the caller's own private task, and apply_plan
                # then writes an id that no rule judged.
                attributes = work.task_update_policy_context(task_id, {}, actor=user)
            except (db.NotFound, ValueError):
                continue
            enforce_decision(
                decide(
                    request,
                    subject,
                    "skein.rest.post.week.plan",
                    "task",
                    resource_id=str(task_id),
                    project_type=attributes.get("project_type", ""),
                    classification=attributes.get("classification", ""),
                    attributes=attributes,
                )
            )
            permitted.append(task_id)
        return weekly.apply_plan(body.week or weekly.current_week(), permitted, actor=user)


@router.get("/promises")
def get_promises(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    status: str = "",
    audience: str = "",
    direction: str = "",
):
    with db.read_transaction():
        rows = promises.list_promises(status, audience, viewer, direction)
        contexts = policy_context.engagement_linked_collection_contexts("promise", rows, viewer)
        return _permitted_collection(
            request,
            subject,
            rows,
            contexts,
            action="skein.rest.get.promises",
            resource_type="promise",
        )


class PromiseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    promise: str = Field(max_length=500)
    to_whom: str = Field("", max_length=120)
    due_date: str = Field("", max_length=10)
    engagement_id: int = 0
    audience: str = Field("external", max_length=20)
    # 'received' is a promise made to the team
    direction: str = Field("given", max_length=10)
    # `to_whom` is not a roster name (promises.add_promise).
    visibility: Tier = scope.WORKSPACE
    crew_id: int = 0


@router.post("/promises")
def post_promise(body: PromiseIn, user: CurrentUser):
    ratelimit.check("write", user)
    return promises.add_promise(**body.model_dump(), actor=user)


class PromiseStatusIn(BaseModel):
    # forbid: PolicyAPIRoute judges a body engagement_id as a new link
    # (extensions/fastapi.py), and this handler ignores the field
    model_config = ConfigDict(extra="forbid")
    status: str = Field(max_length=20)


class PromiseEditIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    promise: str = Field("", max_length=500)
    due_date: str = Field("", max_length=10)
    to_whom: str = Field("", max_length=120)


@router.patch("/promises/{promise_id}")
def patch_promise(promise_id: int, body: PromiseEditIn, user: CurrentUser):
    try:
        return promises.edit_promise(
            promise_id, body.promise, body.due_date, body.to_whom, actor=user
        )
    except db.NotFound:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/promises/{promise_id}/status")
def post_promise_status(promise_id: int, body: PromiseStatusIn, user: CurrentUser):
    return promises.update_promise(promise_id, body.status, actor=user)


class SupersedeIn(BaseModel):
    title: str = Field(max_length=200)
    decision: str = Field(max_length=2000)
    context: str = Field("", max_length=4000)
    review_by: str = Field("", max_length=10)


@router.post("/decisions/{decision_id}/supersede")
def post_supersede(decision_id: int, body: SupersedeIn, user: CurrentUser):
    # a supersede files a new decision, so it has the cap of a create
    ratelimit.check("write", user)
    return collab.supersede_decision(decision_id, **body.model_dump(), decided_by=user, actor=user)


class ReconfirmIn(BaseModel):
    review_by: str = Field("", max_length=10)


@router.post("/decisions/{decision_id}/reconfirm")
def post_reconfirm(decision_id: int, body: ReconfirmIn, user: CurrentUser):
    return collab.reconfirm_decision(decision_id, body.review_by, actor=user)


@router.get("/review/stranded")
def get_review_stranded(user: StrongUser, request: Request):
    """Pending proposals no active person can settle. A named administrator
    only (_named_admin_reader): the list names private proposals, so the
    trusted-header fallback that makes every key holder an administrator
    must not reach it."""
    from .deps import _app_setting

    _require_named_admin(user, request, "list stranded proposals")
    with db.read_transaction():
        return review.stranded_proposals(_app_setting(request, "auth_mode", config.AUTH_MODE))


@router.get("/review/stats")
def get_review_stats(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.review.stats")
        return review.review_stats(viewer, admin=_named_admin_reader(user, request))


@router.get("/review/season")
def get_review_season(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.review.season")
        return review.season_readout(user, admin=_named_admin_reader(user, request))


class FeedbackIn(BaseModel):
    kind: str = Field(max_length=40)
    input_text: str = Field("", max_length=2000)  # a pulse vote has no input text
    output: str = Field("", max_length=4000)
    verdict: str = Field("up", max_length=10)
    correction: str = Field("", max_length=2000)


@router.post("/feedback")
def post_feedback(body: FeedbackIn, user: CurrentUser):
    ratelimit.check("feedback", user)
    data = body.model_dump()
    if not data["input_text"]:
        if data["kind"] != "pulse":
            raise HTTPException(422, "input_text is required for non-pulse feedback")
        data["input_text"] = "weekly pulse"
    return feedback.record_feedback(**data, actor=user)


@router.get("/feedback")
def get_feedback(user: CurrentUser, request: Request, kind: str = ""):
    return feedback.list_feedback(kind, reader=user, admin=_named_admin_reader(user, request))


@router.delete("/feedback/{feedback_id}")
def delete_feedback(feedback_id: int, user: CurrentUser):
    ratelimit.check("delete", user)
    return feedback.delete_feedback(feedback_id, actor=user)


# It quotes the text of every teammate's misfiled captures.
@router.get("/eval/capture")
def get_eval_capture(user: AdminUser, request: Request):
    _require_named_admin(user, request, "read the capture replay")
    return feedback.eval_capture()


# Without `force`, a ritual runs once a week for the button and the scheduler
# together. With it, each click sends the whole roster the same notifications
# again, so it is off by default.
@router.post("/rituals/week-open")
def post_week_open(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    force: bool = False,
):
    ratelimit.check("ritual", user)  # each run notifies people - cap the amplifier
    # The brief quotes promises, decisions, questions and tasks of every
    # project, and it cannot leave a denied one out, so a rule closes it.
    # Outside the write transaction.
    with db.read_transaction():
        _require_opaque_project_policy(
            request, subject, viewer, "skein.rest.post.rituals.week-open"
        )
    return rituals.week_open(actor=user, force=force)


@router.post("/rituals/week-close")
def post_week_close(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    force: bool = False,
):
    ratelimit.check("ritual", user)
    with db.read_transaction():
        _require_opaque_project_policy(
            request, subject, viewer, "skein.rest.post.rituals.week-close"
        )
    return rituals.week_close(actor=user, force=force)


@router.get("/agents")
def get_agents(user: CurrentUser, request: Request):
    # Not is_administrator: another person's `-mcp` record is something that an
    # administrator reads (users.person_agent_visible), and the trusted-header
    # fallback makes every key holder one.
    admin = _named_admin_reader(user, request)
    return [
        row
        for row in delegation.mission_control()
        if users.person_agent_visible(row["agent"], user, admin=admin)
    ]


@router.get("/agents/status")
def get_agents_status(user: CurrentUser):
    """Plain-language state of the agent layer - the UI must never make mock
    mode look like a live model, or hide whether the review gate is on."""
    from .. import config

    return {
        "provider": config.MODEL_PROVIDER,
        # from the service, not config.MODEL_ID: an administrator's pick can be
        # in force
        "model": settings.model_pick_state()["model"],
        "provider_error": config.MODEL_PROVIDER_ERROR,
        "models_error": config.MODELS_ERROR,
        "review_gate": config.AGENT_REVIEW,
        # Why the trust card cannot fill. An empty card reads as "no data yet",
        # and with the gate off or weak identities it never fills
        # (services/delegation.py::trust_blocked).
        "trust_blocked": delegation.trust_blocked(),
        # The agents that the unattended runner can wake. An empty list is the
        # default, and the page must show it.
        "runner_agents": config.AGENT_RUNNER,
        "runner_daily_tokens": config.AGENT_DAILY_TOKENS,
        # empty on mock, which builds no Strands agent and has no strategy
        "context_strategy": (
            settings.effective_context_strategy() if config.EFFECTIVE_PROVIDER != "mock" else ""
        ),
        "context_error": config.CONTEXT_STRATEGY_ERROR,
    }


class _ClearableSettingIn(BaseModel):
    # extra=forbid, and no default on a subclass field: a mistyped name becomes
    # "" or None, which clears the setting for the whole team and answers 200
    model_config = ConfigDict(extra="forbid")


class ContextStrategyIn(_ClearableSettingIn):
    strategy: str = Field(max_length=20)


@router.get("/settings/context-strategy")
def get_context_strategy(user: CurrentUser):
    """Reads for everyone (the agent strip already shows it); writing is
    operator-only. `default` is what an empty override falls back to."""
    from .. import config

    return {
        "strategy": settings.effective_context_strategy(),
        "override": settings.context_strategy_override(),
        "default": config.CONTEXT_STRATEGY,
        "choices": list(config.CONTEXT_STRATEGIES),
        "applies": config.EFFECTIVE_PROVIDER != "mock",
    }


@router.post("/settings/context-strategy")
def post_context_strategy(body: ContextStrategyIn, user: AdminUser):
    """AdminUser: this changes what every chat costs for the whole team, so
    it needs an administrator, not just any credential holder. Rate-capped
    because each call appends to the activity ledger, which is never pruned."""
    ratelimit.check("write", user)
    try:
        return settings.set_context_strategy(body.strategy, actor=user)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


class ReasoningIn(_ClearableSettingIn):
    level: str = Field(max_length=20)


@router.get("/settings/reasoning")
def get_reasoning(user: CurrentUser):
    """Reads for named teammates, the GET /settings/model rule. Writing is
    admin-only."""
    if user == "anonymous":
        raise HTTPException(
            403,
            "A named identity is required. Select a name in Settings, then try again.",
        )
    return settings.reasoning_level_state()


@router.post("/settings/reasoning")
def post_reasoning(body: ReasoningIn, user: AdminUser):
    """AdminUser: a level changes what every chat turn costs for the whole
    team. Rate-capped because each call appends to the activity ledger, which
    is never pruned."""
    ratelimit.check("write", user)
    try:
        return settings.set_reasoning_level(body.level, actor=user)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


class AgentAutomationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


@router.get("/settings/agent-automation")
def get_agent_automation(user: CurrentUser):
    """Reads for everyone - Task Peek's wake wording depends on whether
    anything will drain the queue; writing is operator-only."""
    return {"enabled": settings.agent_automation_enabled()}


@router.post("/settings/agent-automation")
def post_agent_automation(body: AgentAutomationIn, user: AdminUser):
    """AdminUser, both directions: any administrator can pause every
    unattended turn, and any administrator can resume them. The switch stops
    automation only - no authority or review decision moves through it."""
    ratelimit.check("write", user)
    return settings.set_agent_automation(body.enabled, actor=user)


class ModelPickIn(_ClearableSettingIn):
    model: str = Field(max_length=200)


def _menu_price(model_id: str) -> tuple[float, float] | None:
    from ..services.usage import model_price

    return model_price(model_id)[0]


@router.get("/settings/model")
def get_model_pick(user: CurrentUser):
    """Reads for named teammates. Writing is admin-only."""
    from .. import config

    if user == "anonymous":
        raise HTTPException(
            403,
            "A named identity is required. Select a name in Settings, then try again.",
        )
    pick = settings.model_pick_state()
    return {
        **pick,
        # An entry's params are not served: the operator wrote them, and a
        # token in them must not reach every signed-in browser.
        "menu": [
            {
                **{k: e[k] for k in ("id", "label", "detail", "max_tokens", "context_tokens")},
                # the merged price, which is what accounting charges
                # (usage.model_price)
                "price": _menu_price(str(e["id"])),
                # the names only: a level's params are not served, as for the
                # entry's
                "reasoning": list(e.get("reasoning") or {}),
            }
            for e in config.MODELS.values()
        ],
        # A registry fault names parameter paths, which this response must not
        # hold. /api/health and /api/agents/status serve the full text.
        "menu_error": (
            "The model menu is not usable. Check /api/health for the configuration fault."
            if config.MODELS_ERROR
            else ""
        ),
        "applies": config.EFFECTIVE_PROVIDER != "mock" and bool(config.MODELS),
        "provider": config.MODEL_PROVIDER,
        # one read of the pick for both: a change between two reads returns a
        # model and a summary with different ids
        "summary": settings.model_configuration_summary(pick),
    }


@router.post("/settings/model")
def post_model_pick(body: ModelPickIn, user: AdminUser):
    """AdminUser: the pick changes what every chat costs for the whole team.
    Rate-capped because each call appends to the activity ledger, which is
    never pruned. The service refuses ids outside the menu - hiding the
    picker on a faulted registry is UI, this refusal is the enforcement."""
    ratelimit.check("write", user)
    try:
        return settings.set_model_pick(body.model, actor=user)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


class TuningIn(_ClearableSettingIn):
    name: str = Field(max_length=64)
    # null clears the override; the service checks the range
    value: int | None


@router.get("/settings/tuning")
def get_tuning(user: AdminUser):
    """AdminUser for the READ too, unlike the context strategy above. These
    numbers are the deployment's capacity limits, and listing them tells an
    ordinary caller exactly how much room is left before a cap refuses -
    which is reconnaissance, not a preference anyone needs to see."""
    return tuning.list_tunables()


@router.post("/settings/tuning")
def post_tuning(body: TuningIn, user: AdminUser):
    """Rate-capped for the reason the context strategy is: each call appends
    to the activity ledger, which is never pruned."""
    ratelimit.check("write", user)
    try:
        return tuning.set_tunable(body.name, body.value, actor=user)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/agents/trust")
def get_agents_trust(user: CurrentUser, request: Request):
    from ..services.users import MCP_SUFFIX

    # `<person>-mcp` is one person's agent, so its rejections are a judgment of
    # that person. Its owner and a named administrator see it.
    admin = _named_admin_reader(user, request)
    return [
        row
        for row in delegation.trust_scores()
        if not str(row["agent"]).endswith(MCP_SUFFIX)
        or admin
        or row["agent"] == f"{user}{MCP_SUFFIX}"
    ]


@router.get("/agents/entities")
def get_agent_entities(user: CurrentUser):
    from ..services.delegation import NO_AUTHORITY

    # The set that set_authority uses: with two sets, a direct POST stores a
    # grant that this picker cannot show.
    from ..services.lexicon import AUTHORITY_ONLY, entity_label
    from ..services.review import _registry
    from ..tools._gate import ALWAYS_REVIEW

    return {
        # The label names every capability of the grant: "a blocker" hides that
        # the same grant also resolves them.
        "entities": [
            {"entity": e, "label": entity_label(e)}
            for e in sorted(set(_registry()) | {e for e, _action in AUTHORITY_ONLY})
            if e not in NO_AUTHORITY
        ],
        # extensions/policy.py::CorePolicy reviews these at every level except
        # forbidden, so the card must not say "acts alone" for them.
        "always_review": sorted(ALWAYS_REVIEW),
    }


@router.get("/agents/authority")
def get_agents_authority(user: CurrentUser, agent: str = ""):
    return delegation.authority_matrix(agent)


class AuthorityIn(BaseModel):
    agent: str = Field(max_length=64)
    entity: str = Field(max_length=40)
    level: str = Field(max_length=20)


@router.post("/agents/authority")
def post_agents_authority(body: AuthorityIn, user: AdminUser):
    """Authority IS the kill switch - administrators only, and never a
    spoofable X-User."""
    return delegation.set_authority(body.agent, body.entity, body.level, actor=user)


@router.get("/agents/{agent}/inbox")
def get_agent_inbox(
    agent: str,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    # Another person's `<name>-mcp` inbox holds their rejected proposals and
    # the reviewers' notes. It answers as an absent agent does, and the error
    # does not repeat the name.
    if not users.is_agent(agent) or not users.person_agent_visible(
        agent, user, admin=_named_admin_reader(user, request)
    ):
        raise HTTPException(status_code=404, detail="no such agent. Check the name.")
    policy = projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        "skein.rest.get.agents.inbox",
        "rest",
        viewer,
    )
    with db.read_transaction():
        return delegation.agent_inbox(
            agent,
            viewer,
            task_filter=lambda task_id, attributes: policy.permits("task", task_id, attributes),
            resource_filter=policy.permits,
            allow_unclassified=policy.allows_unclassified(),
        )


class DelegateIn(BaseModel):
    agent: str = Field(max_length=64)
    sponsor: str = Field("", max_length=64)
    acceptance_criteria: str = Field("", max_length=1000)
    check_in_at: str = Field("", max_length=10)


@router.post("/tasks/{task_id}/delegate")
def post_delegate(
    task_id: int,
    body: DelegateIn,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    # capped as a content write: this updates a task and notifies the sponsor
    ratelimit.check("write", user)
    # A new name mints an agent identity, and every door refuses an agent's
    # name. A weak caller could register a teammate's name before they join and
    # lock them out, so only a strong one can mint. An agent that exists needs
    # no such check.
    with db.transaction():
        task = work.get_task(task_id, viewer)
        domain = work.task_read_policy_context(task, viewer)
        enforce_decision(
            decide(
                request,
                subject,
                "skein.rest.post.tasks.delegate",
                "task",
                resource_id=str(task_id),
                project_type=domain["project_type"],
                classification=domain["classification"],
                attributes=domain,
            )
        )
        if not users.is_agent(body.agent) and not getattr(request.state, "strong_auth", False):
            raise HTTPException(
                403,
                wording.strong_identity_required("Creating an agent identity")
                + " You can also delegate to an agent that already exists.",
            )
        return delegation.delegate_task(
            task_id,
            body.agent,
            body.sponsor or user,
            acceptance_criteria=body.acceptance_criteria,
            check_in_at=body.check_in_at,
            actor=user,
            mint_authorized=bool(getattr(request.state, "strong_auth", False)),
        )


@router.get("/context-pack")
def get_context_pack(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    engagement: int = 0,
    crew: int = 0,
    # "workspace" builds the pack as nobody: a repository file has more readers
    # than the caller, whose own view holds private and crew rows
    # (docs/VISIBILITY.md).
    tier: Literal["", "workspace"] = "",
):
    if tier:
        # a crew section is not for the whole team, and the file is
        crew = 0
    policy = projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        "skein.rest.get.context-pack",
        "rest",
        viewer,
    )
    if not engagement:
        # Before the snapshot: the first read publishes, and db._txn refuses a
        # ledger row inside db.read_transaction().
        context_pack.ensure_published(
            actor=user, crew_id=crew, viewer=viewer, resource_filter=policy.permits
        )
    with db.read_transaction():
        if engagement:
            attributes = policy_context.existing_scoped("engagement", engagement, viewer)
            if not attributes or not policy.permits("engagement", engagement, attributes):
                raise db.NotFound(f"no engagement #{engagement}")
            if tier and attributes.get("classification") != scope.WORKSPACE:
                # the caller can read it, so "no engagement #N" is false
                raise ValueError(
                    f"Engagement #{engagement} is not visible to the whole team. A context"
                    " file holds records for the whole team only. To read the pack, run"
                    f" skein context --engagement {engagement} without --write."
                )
            pack = {
                "engagement": engagement,
                "content": context_pack.build_engagement_pack(
                    engagement,
                    scope.NOBODY if tier else viewer,
                    policy.permits,
                ),
            }
        else:
            pack = context_pack.get_pack(
                actor=user,
                crew_id=crew,
                viewer=viewer,
                resource_filter=policy.permits,
            )
    # Only `skein context --write` sends a tier. After the read transaction,
    # for the lock order that get_artifact records.
    if tier:
        fieldguide.mark(user, "repo_pack")
    return pack


@router.post("/context-pack/publish")
def post_context_pack(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    crew: int = 0,
):
    with db.transaction():
        _require_opaque_project_policy(
            request,
            subject,
            viewer,
            "skein.rest.post.context-pack.publish",
        )
        return context_pack.publish_pack(actor=user, crew_id=crew, viewer=viewer)


@router.get("/onboarding")
def get_onboarding(user: CurrentUser):
    from ..services import onboarding

    return onboarding.checklist(user)


@router.get("/adoption")
def get_adoption(user: CurrentUser, weeks: int = 4):
    from ..services import adoption as adoption_svc

    return adoption_svc.adoption(weeks)


@router.get("/insights")
def get_insights(user: CurrentUser, viewer: ViewerDep, request: Request, subject: PolicySubjectDep):
    from ..services import insights as insights_svc

    # it holds the finding rows that GET /api/findings refuses
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.insights")
        return insights_svc.insights()


@router.get("/findings")
def get_findings(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    weeks: int = 4,
):
    from ..services import insights as insights_svc

    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.findings")
        return insights_svc.list_findings(weeks)


class FindingDispositionIn(BaseModel):
    disposition: str = Field(max_length=20)
    reason: str = Field("", max_length=500)
    deferred_until: str = Field("", max_length=10)


CHAIN_RULES = ("activity_chain_broken", "ledger_rows_adopted")


def _require_chain_finding_strong_identity(finding_id: int, request: Request) -> None:
    from ..services import insights as insights_svc
    from .deps import _require_strong

    # A disposition takes a finding out of the digest. With a weak identity,
    # whoever changed the ledger can silence the alert under any name.
    if insights_svc.finding_rule(finding_id) in CHAIN_RULES:
        _require_strong(getattr(request.state, "strong_auth", False))


@router.post("/findings/{finding_id}/disposition")
def post_finding_disposition(
    finding_id: int,
    body: FindingDispositionIn,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    from ..services import insights as insights_svc

    _require_chain_finding_strong_identity(finding_id, request)
    # to silence a finding must not pass where reading it is refused
    with db.read_transaction():
        _require_opaque_project_policy(
            request, subject, viewer, "skein.rest.post.findings.disposition"
        )
    return insights_svc.disposition_finding(
        finding_id, body.disposition, body.reason, body.deferred_until, actor=user
    )


class ConvertIn(BaseModel):
    kind: str = Field(max_length=20)
    title: str = Field("", max_length=200)


@router.post("/findings/{finding_id}/convert")
def post_finding_convert(
    finding_id: int,
    body: ConvertIn,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    from ..services import insights as insights_svc

    _require_chain_finding_strong_identity(finding_id, request)
    # The copy's title is the finding's message, and the copy has no project,
    # so no later check can withhold it. A workplace rule closes the
    # conversion.
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.post.findings.convert")
    return insights_svc.convert_finding(finding_id, body.kind, body.title, actor=user)


@router.post("/findings/run")
def post_findings_run(
    user: CurrentUser, viewer: ViewerDep, request: Request, subject: PolicySubjectDep
):
    from ..services import insights as insights_svc

    # it returns every finding of this week, and they quote rows of every
    # project
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.post.findings.run")
    return insights_svc.run_findings(actor=user)


@router.get("/usage")
def get_usage(user: CurrentUser, viewer: ViewerDep, request: Request, subject: PolicySubjectDep):
    """Token and estimated-cost accounting. Costs are estimates from the
    operator's price table; unpriced_calls says how much each sum cannot see."""
    # One window for the whole card, the calendar month in its header: a
    # section on another window shows a call count that does not add up.
    month_start = usage.month_start()
    # the split names every engagement that this reader can see, with its spend
    with db.read_transaction():
        _require_opaque_project_policy(
            request,
            subject,
            viewer,
            "skein.rest.get.usage",
            unclassified_inputs=False,
            resource_types=("engagement",),
        )
    return {
        "models": usage.usage_summary(since=month_start),
        "engagements": usage.engagement_costs(since=month_start, viewer=viewer),
        "month": usage.month_to_date(),
        "prices_error": config.MODEL_PRICES_ERROR,
    }


class MilestoneIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # the service's own limits: a second copy here goes out of step with the
    # agent tools
    title: str = Field(max_length=work.TITLE_LEN)
    description: str = Field("", max_length=work.DESCRIPTION_LEN)
    project: str = Field("default", max_length=120)
    owner: str = Field("", max_length=64)
    due_date: str = Field("", max_length=10)
    # No reader check: a milestone has an owner, not an assignee.
    visibility: Tier = scope.WORKSPACE
    crew_id: int = 0


@router.post("/milestones")
def post_milestone(body: MilestoneIn, user: CurrentUser):
    ratelimit.check("write", user)
    return work.create_milestone(**body.model_dump(), actor=user)


class MilestonePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # the caps of MilestoneIn (see TaskPatch)
    status: str = Field("", max_length=20)
    title: str = Field("", max_length=work.TITLE_LEN)
    description: str = Field("", max_length=work.DESCRIPTION_LEN)
    owner: str = Field("", max_length=64)
    due_date: str = Field("", max_length=10)
    engagement_id: int = 0  # relink (-1 unlinks)


@router.patch("/milestones/{milestone_id}")
def patch_milestone(milestone_id: int, body: MilestonePatch, user: CurrentUser):
    ratelimit.check("write", user)
    return work.update_milestone(milestone_id, **body.model_dump(), actor=user)


class TaskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(max_length=work.TITLE_LEN)
    description: str = Field("", max_length=work.DESCRIPTION_LEN)
    milestone_id: int = 0
    assignee: str = Field("", max_length=64)
    priority: str = Field("medium", max_length=10)
    due_date: str = Field("", max_length=10)
    engagement_id: int = 0
    # the service also checks that the assignee can read the task
    visibility: Tier = scope.WORKSPACE
    crew_id: int = 0


@router.post("/tasks")
def post_task(
    body: TaskIn,
    user: CurrentUser,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("write", user)
    values = body.model_dump()
    with db.transaction():
        domain = work.task_create_policy_context(
            milestone_id=body.milestone_id,
            engagement_id=body.engagement_id,
            visibility=body.visibility,
            crew_id=body.crew_id,
            actor=user,
        )
        enforce_decision(
            decide(
                request,
                subject,
                "skein.rest.post.tasks",
                "task",
                project_type=domain["project_type"],
                classification=domain["classification"],
                attributes=values,
            )
        )
        return work.create_task(**values, actor=user)


class TaskPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # A field that TaskIn also has carries the same cap
    # (tests/test_patch_cap_parity.py): a PATCH must not step around the limit
    # of a create.
    status: str = Field("", max_length=20)
    assignee: str = Field("", max_length=64)
    priority: str = Field("", max_length=10)
    due_date: str = Field("", max_length=10)
    description: str = Field("", max_length=work.DESCRIPTION_LEN)
    title: str = Field("", max_length=work.TITLE_LEN)
    committed_week: str = Field("", max_length=10)
    # a task, blocker, promise or question id; '-' clears it
    waiting_on: str = Field("", max_length=32)
    milestone_id: int = 0  # relink (-1 unlinks)
    engagement_id: int = 0  # relink (-1 unlinks)
    # the board's compare-and-set: a mismatch is a 409 that names the current
    # status (work._update_task_locked)
    expected_status: str = Field("", max_length=20)


@router.patch("/tasks/{task_id}")
def patch_task(
    task_id: int,
    body: TaskPatch,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    # an edit notifies each @mention, so it has the cap of a create
    ratelimit.check("write", user)
    changes = body.model_dump()
    # One transaction for the decision and the write, with the row held: a
    # concurrent change of project cannot pass between them. PolicyAPIRoute's
    # earlier check is only an early refusal.
    with db.transaction():
        policy_context.hold_resource("task", task_id)
        domain = work.task_update_policy_context(task_id, changes, actor=user)
        enforce_decision(
            decide(
                request,
                subject,
                "skein.rest.patch.tasks",
                "task",
                resource_id=str(task_id),
                project_type=str(domain.get("project_type") or ""),
                classification=str(domain.get("classification") or ""),
                attributes=domain,
            )
        )
        # viewer.name survives only for a proven identity. When a sponsor
        # closes a delegated task, the row records that proof.
        return work.update_task(
            task_id,
            **changes,
            actor=user,
            strong=bool(viewer.name),
        )


class RoutineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(max_length=work.TITLE_LEN)
    description: str = Field("", max_length=work.DESCRIPTION_LEN)
    priority: str = Field("medium", max_length=10)
    assignee: str = Field("", max_length=64)
    agent: str = Field("", max_length=64)
    acceptance_criteria: str = Field("", max_length=1000)
    # "1,4": ISO weekdays, Monday is 1
    weekdays: str = Field(max_length=13)
    at_time: str = Field(max_length=5)
    # strict: without it, `true` is read as 1
    every_weeks: int = Field(1, strict=True)
    starts_on: str = Field("", max_length=10)
    due_days: int | None = Field(None, strict=True)
    visibility: Tier = scope.WORKSPACE
    crew_id: int = 0


class RoutinePatch(BaseModel):
    # The caps of RoutineIn (tests/test_patch_cap_parity.py). No visibility or
    # crew_id: the tier is fixed at creation, and the tasks inherit it
    # (docs/intent/routines.md, D7).
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(None, max_length=work.TITLE_LEN)
    description: str | None = Field(None, max_length=work.DESCRIPTION_LEN)
    priority: str | None = Field(None, max_length=10)
    assignee: str | None = Field(None, max_length=64)
    agent: str | None = Field(None, max_length=64)
    acceptance_criteria: str | None = Field(None, max_length=1000)
    weekdays: str | None = Field(None, max_length=13)
    at_time: str | None = Field(None, max_length=5)
    every_weeks: int | None = Field(None, strict=True)
    starts_on: str | None = Field(None, max_length=10)
    due_days: int | None = Field(None, strict=True)


def _routine_view(row: dict, viewer: scope.Viewer, active: dict[str, bool]) -> dict:
    """A routine for its readers. Times go out as the team's wall time, so
    the browser never converts a zone (the calendar's rule). A task is never
    narrower than its routine, so any reader can open the open task."""
    out = {k: v for k, v in row.items() if not k.startswith("latest_task_")}
    open_task = row["latest_task_status"] not in (None, "done", "void")
    out["open_task_id"] = row["latest_task_id"] if open_task else None
    out["next_local"] = db.local_wall(row["next_at"]) if row["next_at"] else None
    out["last_local"] = db.local_wall(row["last_outcome_at"]) if row["last_outcome_at"] else None
    # a proven identity only: the StrongUser routes refuse a typed name
    owner = bool(viewer.name) and viewer.name == row["created_by"]
    out["can_edit"] = owner
    out["can_delete"] = owner or (bool(viewer.name) and not active[row["created_by"]])
    return out


@router.get("/routines")
def get_routines(user: CurrentUser, viewer: ViewerDep):
    rows = routines.list_routines(viewer)
    # once per owner: users.is_active reads the roster each time
    active = {owner: users.is_active(owner) for owner in {r["created_by"] for r in rows}}
    return {"zone": config.TZ_NAME, "routines": [_routine_view(r, viewer, active) for r in rows]}


@router.post("/routines", status_code=201)
def post_routine(
    body: RoutineIn,
    user: StrongUser,
    request: Request,
    subject: PolicySubjectDep,
):
    """A routine writes under its owner's name for months, so a typed
    trusted-header name must not create standing work for someone else."""
    ratelimit.check("write", user)
    values = body.model_dump()
    with db.transaction():
        # A workplace rule can refuse a standing delegation here. A firing is
        # not judged again.
        enforce_decision(
            decide(
                request,
                subject,
                "skein.rest.post.routines",
                "routine",
                classification=body.visibility,
                attributes=values,
            )
        )
        return routines.create_routine(values, actor=user)


def _routine_decision(request: Request, subject: Any, action: str):
    """The workplace decision on a routine's merged fields, made inside the
    service under its row hold (routines.update_routine, resume_routine).
    The generic route gate sees no fields for a routine
    (policy_context.for_route_scoped has no routine entry), so without this
    an edit could add the agent a rule refused at create."""

    def check(attributes: dict) -> None:
        enforce_decision(
            decide(
                request,
                subject,
                action,
                "routine",
                resource_id=str(attributes["id"]),
                classification=str(attributes["visibility"]),
                attributes=attributes,
            )
        )

    return check


@router.patch("/routines/{routine_id}")
def patch_routine(
    routine_id: int,
    body: RoutinePatch,
    user: StrongUser,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("write", user)
    return routines.update_routine(
        routine_id,
        body.model_dump(exclude_unset=True),
        actor=user,
        check=_routine_decision(request, subject, "skein.rest.patch.routines"),
    )


@router.post("/routines/{routine_id}/pause")
def post_routine_pause(routine_id: int, user: CurrentUser):
    # any reader: a pause writes nothing in anyone's name, and the owner can
    # resume
    ratelimit.check("write", user)
    return routines.pause_routine(routine_id, actor=user)


@router.post("/routines/{routine_id}/resume")
def post_routine_resume(
    routine_id: int, user: StrongUser, request: Request, subject: PolicySubjectDep
):
    ratelimit.check("write", user)
    return routines.resume_routine(
        routine_id,
        actor=user,
        check=_routine_decision(request, subject, "skein.rest.post.routines.resume"),
    )


@router.delete("/routines/{routine_id}")
def delete_routine(routine_id: int, user: StrongUser):
    ratelimit.check("delete", user)
    return routines.delete_routine(routine_id, actor=user)


class QuestionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(max_length=1000)
    assigned_to: str = Field("", max_length=64)
    # `assigned_to` must be able to read it (collab.ask_question).
    visibility: Tier = scope.WORKSPACE
    crew_id: int = 0


@router.post("/questions")
def post_question(body: QuestionIn, user: CurrentUser):
    ratelimit.check("write", user)
    return collab.ask_question(
        body.question,
        asked_by=user,
        assigned_to=body.assigned_to,
        actor=user,
        visibility=body.visibility,
        crew_id=body.crew_id,
    )


class QuestionPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assigned_to: str = Field(max_length=64)


@router.patch("/questions/{question_id}")
def patch_question(question_id: int, body: QuestionPatch, user: CurrentUser):
    # each assignment notifies the named person, so a loop floods their inbox
    ratelimit.check("write", user)
    return collab.assign_question(question_id, body.assigned_to, actor=user)


class AnswerIn(BaseModel):
    answer: str = Field(max_length=4000)


@router.post("/questions/{question_id}/answer")
def post_answer(question_id: int, body: AnswerIn, user: CurrentUser):
    # an answer notifies each @mention
    ratelimit.check("write", user)
    return collab.answer_question(question_id, body.answer, answered_by=user, actor=user)


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(max_length=200)
    decision: str = Field(max_length=2000)
    context: str = Field("", max_length=4000)
    review_by: str = Field("", max_length=10)
    category: str = Field("", max_length=40)
    visibility: Tier = scope.WORKSPACE
    crew_id: int = 0


@router.post("/decisions")
def post_decision(body: DecisionIn, user: CurrentUser):
    ratelimit.check("write", user)
    return collab.record_decision(
        body.title,
        body.decision,
        body.context,
        decided_by=user,
        review_by=body.review_by,
        category=body.category,
        actor=user,
        visibility=body.visibility,
        crew_id=body.crew_id,
    )


class StandupIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    yesterday: str = Field("", max_length=2000)
    today: str = Field("", max_length=2000)
    blockers: str = Field("", max_length=2000)
    # None: the default of _personal_default. The service also files the
    # standup's blocker, at this tier.
    visibility: Tier | None = None
    crew_id: int = 0


def _personal_default(request: Request) -> str:
    """The tier a personal record (a standup, a capture) gets when the request
    names none: "only you" for a strong caller. A weak one (a trusted-header
    name with no key) reads no private row (scope.Viewer), so "only you"
    would hide the record from its own author; it gets the roster, which is
    all that mode can keep private anyway."""
    strong = bool(getattr(request.state, "strong_auth", False))
    return scope.PRIVATE if strong else scope.WORKSPACE


@router.post("/standups")
def post_standup(body: StandupIn, user: CurrentUser, request: Request):
    ratelimit.check("write", user)
    return collab.post_standup(
        user,
        body.yesterday,
        body.today,
        body.blockers,
        actor=user,
        visibility=body.visibility or _personal_default(request),
        crew_id=body.crew_id,
    )


class NoteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: str = Field(max_length=200)
    content: str = Field(max_length=20_000)
    visibility: Tier = scope.WORKSPACE
    crew_id: int = 0


@router.post("/notes")
def post_note(body: NoteIn, user: CurrentUser):
    ratelimit.check("write", user)
    return collab.save_note(
        body.topic,
        body.content,
        author=user,
        actor=user,
        visibility=body.visibility,
        crew_id=body.crew_id,
    )


class OutcomeIn(BaseModel):
    outcome: str = Field(max_length=10)


@router.get("/stakeholders")
def get_stakeholders(
    user: CurrentUser, viewer: ViewerDep, request: Request, subject: PolicySubjectDep
):
    """Open threads with people outside the roster. Read-only: every row is
    already written by somebody doing ordinary work (services/stakeholders.py)."""
    with db.read_transaction():
        _require_opaque_project_policy(
            request,
            subject,
            viewer,
            "skein.rest.get.stakeholders",
            unclassified_inputs=False,
            resource_types=("promise", "intake"),
        )
        return stakeholders.open_threads(viewer)


@router.get("/events/{event_id}/stakeholders")
def get_event_stakeholders(
    event_id: int, user: CurrentUser, viewer: ViewerDep, request: Request, subject: PolicySubjectDep
):
    """What is open with the outside people attending this meeting - useful in
    the hour before you speak to them, which a digest of everything is not."""
    # PolicyAPIRoute judges the event only, and the brief holds promises,
    # requests and questions of every project that the attendees touch.
    with db.read_transaction():
        _require_opaque_project_policy(
            request,
            subject,
            viewer,
            "skein.rest.get.events.stakeholders",
            unclassified_inputs=False,
            resource_types=("promise", "intake"),
        )
        return stakeholders.brief_for_event(event_id, viewer)


@router.post("/events/{event_id}/outcome")
def post_event_outcome(event_id: int, body: OutcomeIn, user: CurrentUser):
    """What came out of a meeting. Set by a reader, never inferred: guessing
    from "was anything written near this time" is wrong in both directions -
    an outcome recorded an hour later reads as empty, an unrelated note reads
    as an outcome."""
    ratelimit.check("write", user)
    try:
        return schedule.record_outcome(event_id, body.outcome, actor=user)
    except db.NotFound:
        # db.NotFound is a ValueError, and the handler below makes it a 400. An
        # id in the path that is not there is a 404 (scope.missing_text).
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(max_length=200)
    starts_at: str = Field(max_length=25)
    ends_at: str = Field("", max_length=25)
    description: str = Field("", max_length=4000)
    attendees: str = Field("", max_length=500)
    # What the meeting is for, written before it runs. The question after the
    # meeting quotes it.
    agenda: str = Field("", max_length=2000)
    engagement_id: int = 0
    # No reader check: `attendees` is free text.
    visibility: Tier = scope.WORKSPACE
    crew_id: int = 0


class EventPatch(BaseModel):
    """Empty is unchanged, "-" clears (schedule.update_event). No tier: an
    update never changes one, and forbidding extras refuses a visibility
    field instead of ignoring it."""

    model_config = ConfigDict(extra="forbid")
    title: str = Field("", max_length=200)
    starts_at: str = Field("", max_length=25)
    ends_at: str = Field("", max_length=25)
    description: str = Field("", max_length=4000)
    attendees: str = Field("", max_length=500)
    agenda: str = Field("", max_length=2000)
    engagement_id: int = 0


@router.patch("/events/{event_id}")
def patch_event(event_id: int, body: EventPatch, user: CurrentUser):
    ratelimit.check("write", user)
    return schedule.update_event(event_id, **body.model_dump(), actor=user)


@router.post("/events")
def post_event(body: EventIn, user: CurrentUser):
    ratelimit.check("write", user)
    return schedule.schedule_event(**body.model_dump(), actor=user)


class BlockerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(max_length=200)
    detail: str = Field("", max_length=4000)
    owner: str = Field("", max_length=64)
    impact: str = Field("medium", max_length=10)
    task_id: int = 0
    # The owner must be able to read it (blockers.raise_blocker).
    # tests/test_visibility_writes.py checks that a create body offers each
    # tier that its service accepts.
    visibility: Tier = scope.WORKSPACE
    crew_id: int = 0


@router.post("/blockers")
def post_blocker(
    body: BlockerIn,
    user: CurrentUser,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("write", user)
    try:
        with db.transaction():
            domain = blockers.create_policy_context(
                body.task_id,
                body.visibility,
                body.crew_id,
                actor=user,
            )
            enforce_decision(
                decide(
                    request,
                    subject,
                    "skein.rest.post.blockers",
                    "blocker",
                    project_type=domain["project_type"],
                    classification=domain["classification"],
                    attributes=domain,
                )
            )
            return blockers.raise_blocker(**body.model_dump(), actor=user)
    except (db.NotFound, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


class ResolveIn(BaseModel):
    resolution: str = Field("", max_length=2000)


class BlockerEditIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field("", max_length=200)
    detail: str = Field("", max_length=4000)
    owner: str = Field("", max_length=64)
    impact: str = Field("", max_length=10)


@router.patch("/blockers/{blocker_id}")
def patch_blocker(
    blocker_id: int,
    body: BlockerEditIn,
    user: CurrentUser,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("write", user)
    try:
        with db.transaction():
            domain = blockers.existing_policy_context(blocker_id, actor=user)
            enforce_decision(
                decide(
                    request,
                    subject,
                    "skein.rest.patch.blockers",
                    "blocker",
                    resource_id=str(blocker_id),
                    project_type=domain["project_type"],
                    classification=domain["classification"],
                    attributes=domain,
                )
            )
            return blockers.edit_blocker(
                blocker_id, body.title, body.detail, body.owner, body.impact, actor=user
            )
    except db.NotFound:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/blockers/{blocker_id}/resolve")
def post_resolve_blocker(
    blocker_id: int,
    body: ResolveIn,
    user: CurrentUser,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.transaction():
        domain = blockers.existing_policy_context(blocker_id, actor=user)
        enforce_decision(
            decide(
                request,
                subject,
                "skein.rest.post.blockers.resolve",
                "blocker",
                resource_id=str(blocker_id),
                project_type=domain["project_type"],
                classification=domain["classification"],
                attributes=domain,
            )
        )
        return blockers.resolve_blocker(blocker_id, body.resolution, actor=user)


class IntakeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(max_length=200)
    detail: str = Field("", max_length=4000)
    project_class: str = Field("", max_length=40)
    visibility: Tier = scope.WORKSPACE
    crew_id: int = 0


@router.post("/intake")
def post_intake(body: IntakeIn, user: CurrentUser):
    ratelimit.check("write", user)
    return intake.submit_request(
        body.title,
        body.detail,
        requester=user,
        project_class=body.project_class,
        actor=user,
        visibility=body.visibility,
        crew_id=body.crew_id,
    )


class ScoreIn(BaseModel):
    reach: int
    impact: int
    confidence: int
    effort: int


class IntakeEditIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field("", max_length=200)
    detail: str = Field("", max_length=4000)


@router.patch("/intake/{request_id}")
def patch_intake(request_id: int, body: IntakeEditIn, user: CurrentUser):
    try:
        return intake.edit_request(request_id, body.title, body.detail, actor=user)
    except db.NotFound:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/intake/{request_id}/score")
def post_intake_score(request_id: int, body: ScoreIn, user: CurrentUser):
    return intake.score_request(request_id, **body.model_dump(), actor=user)


class DispositionIn(BaseModel):
    disposition: str = Field(max_length=20)
    reason: str = Field(max_length=2000)
    kind: str = Field("delivery", max_length=20)
    timebox_end: str = Field("", max_length=10)
    outcome: str = Field("", max_length=2000)
    lead: str = Field("", max_length=64)
    kill_criteria: str = Field("", max_length=500)


@router.post("/intake/{request_id}/disposition")
def post_intake_disposition(request_id: int, body: DispositionIn, user: CurrentUser):
    return intake.disposition_request(
        request_id,
        body.disposition,
        body.reason,
        kind=body.kind,
        timebox_end=body.timebox_end,
        outcome=body.outcome,
        lead=body.lead,
        kill_criteria=body.kill_criteria,
        actor=user,
    )


class ReviewActionIn(BaseModel):
    note: str = Field("", max_length=1000)


class RejectIn(ReviewActionIn):
    # task_completion only: queue one more turn for the delegate
    send_back: bool = False


def _execute_extension_review(request: Request, invocation: dict, _change_id: int) -> dict:
    """Resume an approved invocation through the current composed registry."""
    registry = request.app.state.skein_registry
    if invocation.get("kind") == "tool":
        from ..extensions.tools import execute_reviewed_tool

        tool = registry.tool(str(invocation.get("tool") or ""))
        tool_execution = asyncio.run(execute_reviewed_tool(tool, invocation, registry))
        if tool_execution.error_code == "approval_stale":
            raise PermissionError("the reviewed tool approval became stale")
        return tool_execution.model_dump(mode="json")
    if invocation.get("kind") == "public_command":
        from ..public.work import _execute_reviewed_command

        return _execute_reviewed_command(invocation, registry)
    if invocation.get("kind") == "mcp_tool":
        from ..agents.mcp_tools import execute_reviewed_mcp

        result = asyncio.run(execute_reviewed_mcp(invocation, registry))
        if result.get("status") == "approval_stale":
            raise PermissionError("the reviewed remote tool approval became stale")
        return result
    if invocation.get("kind") == "core_tool":
        from ..agents.core_tools import execute_reviewed_core

        result = asyncio.run(execute_reviewed_core(invocation, registry))
        if result.get("status") != "completed":
            raise PermissionError("the current policy did not permit the reviewed stock tool")
        return result
    if (
        invocation.get("kind") == "workflow"
        and invocation.get("workflow_kind") == "playbook_policy"
    ):
        from ..extensions.policy import (
            policy_subject_from_data,
        )
        from ..public.workflow import WorkflowEngine, _issue_workflow_context

        saved_subject = invocation.get("subject")
        if not isinstance(saved_subject, dict):
            raise ValueError("the reviewed playbook identity is invalid")
        subject = registry.refresh_subject(policy_subject_from_data(saved_subject))
        slug = str(invocation.get("playbook") or "")
        definition = _reviewed_playbook_definition(invocation)
        project_type = str(definition.get("project_class") or slug)
        # No second decision here: review.approve_change judged the current
        # policy and the reviewer just before this, and another decision can
        # name approvers whom nobody checked.
        workflow_engine = WorkflowEngine(
            registry.workflow_actions,
            registry.policy_engine,
        )
        workflow_context = _issue_workflow_context(
            workflow_engine,
            subject,
            "human",
            project_type=project_type,
            run_id=str(invocation.get("run_id") or uuid4().hex),
            values={"project_type": project_type},
        )
        workflow_result = playbooks.instantiate(
            slug,
            str(invocation.get("engagement_name") or ""),
            str(invocation.get("lead") or ""),
            str(invocation.get("start_date") or ""),
            actor=str(invocation.get("actor") or subject.name),
            origin="human",
            workflow_engine=workflow_engine,
            workflow_context=workflow_context,
            expected_definition_digest=str(invocation.get("definition_digest") or ""),
        )
        if workflow_result.get("workflow", {}).get("status") == "review_required":
            # The step resumes through the step branch below, with this
            # approval on record. As playbook_policy, it runs this branch again
            # without a grant and queues the same step again.
            return _queue_workflow_review(
                workflow_result,
                {
                    **invocation,
                    "workflow_kind": "",
                    "playbook_policy_approved": True,
                    "project_type": project_type,
                    "values": {"project_type": project_type},
                },
            )
        return workflow_result
    if invocation.get("kind") == "workflow":
        from ..extensions.policy import (
            policy_decision_from_data,
            policy_subject_from_data,
        )
        from ..public.workflow import WorkflowEngine, _issue_workflow_context

        subject_data = invocation.get("subject") or {}
        saved_subject = policy_subject_from_data(subject_data)
        subject = registry.refresh_subject(saved_subject)
        definition = _reviewed_playbook_definition(invocation)
        current_project_type = str(
            definition.get("project_class") or invocation.get("playbook") or ""
        )
        approval_grants = dict(invocation.get("approval_grants") or {})
        reviewed_key = str(invocation.get("reviewed_key") or "")
        reviewed_fingerprint = str(
            invocation.get("_approval_grant") or invocation.get("reviewed_fingerprint") or ""
        )
        if not reviewed_key or not reviewed_fingerprint:
            raise ValueError("the reviewed workflow grant is incomplete")
        decision_data = invocation.get("_approval_decision")
        if not isinstance(decision_data, dict):
            raise ValueError("the reviewed workflow decision is incomplete")
        approved_decision = policy_decision_from_data(decision_data)
        approval_grants[reviewed_key] = reviewed_fingerprint
        _require_current_playbook_create(
            registry,
            subject,
            str(invocation.get("playbook") or ""),
            definition,
            reviewed=bool(invocation.get("playbook_policy_approved")),
        )
        workflow_engine = WorkflowEngine(
            registry.workflow_actions,
            registry.policy_engine,
        )
        workflow_context = _issue_workflow_context(
            workflow_engine,
            subject,
            "human",
            project_type=current_project_type,
            resource_id=str(invocation.get("resource_id") or ""),
            run_id=str(invocation.get("run_id") or uuid4().hex),
            values={
                **dict(invocation.get("values") or {}),
                "project_type": current_project_type,
            },
            approval_grants=approval_grants,
            approval_decisions={reviewed_key: approved_decision},
        )
        workflow_result = playbooks.instantiate(
            str(invocation.get("playbook") or ""),
            str(invocation.get("engagement_name") or ""),
            str(invocation.get("lead") or ""),
            str(invocation.get("start_date") or ""),
            actor=str(invocation.get("actor") or subject.name),
            origin="human",
            workflow_engine=workflow_engine,
            workflow_context=workflow_context,
            expected_definition_digest=str(invocation.get("definition_digest") or ""),
        )
        workflow = workflow_result.get("workflow", {})
        if workflow.get("error_code") == "STALE_APPROVAL_GRANT":
            raise PermissionError("the reviewed workflow approval became stale")
        if workflow.get("status") == "review_required":
            return _queue_workflow_review(
                workflow_result,
                {**invocation, "approval_grants": approval_grants},
            )
        return workflow_result
    raise ValueError("the extension review kind is not supported")


def _require_current_playbook_create(
    registry, subject, slug: str, definition: dict, *, reviewed: bool
) -> None:
    """Re-decide playbook.create for the refreshed requester before a resumed
    workflow creates the engagement tree. A step reviewer qualifies for the
    step only: without this, a requester whose create right was revoked after
    filing (or a rule tightened to DENY) still got the engagement, its
    milestones, tasks and events, and the workflow's write actions."""
    from ..extensions.policy import PolicyInput, PolicyResource
    from ..services.policy_context import playbook_context

    domain = playbook_context(slug, definition)
    decision = registry.policy_engine.decide(
        PolicyInput(
            subject,
            "playbook.create",
            PolicyResource(
                "playbooks",
                "",
                domain.get("project_type", ""),
                domain.get("classification", ""),
                domain,
            ),
            "human",
        )
    )
    if decision.effect == PolicyEffect.DENY or (
        decision.effect == PolicyEffect.REVIEW and not reviewed
    ):
        raise PermissionError("The current workplace policy denies this reviewed action.")


def _reviewed_playbook_definition(invocation: dict) -> dict:
    """Load only the exact playbook content stored with a durable review."""
    slug = str(invocation.get("playbook") or "")
    expected = str(invocation.get("definition_digest") or "")
    if not expected:
        raise PermissionError("The reviewed playbook has no content digest. Request a new review.")
    definition = playbooks.get_playbook(slug)
    if not playbooks.definition_digest_matches(expected, definition):
        raise PermissionError("The reviewed playbook changed. Request a new review.")
    return definition


def _queue_workflow_review(result: dict, invocation: dict) -> dict:
    workflow = result.get("workflow") or {}
    review_policy = workflow.pop("_review_policy", {})
    saved_policy_input = None
    if isinstance(review_policy, dict) and review_policy:
        from ..extensions.policy import policy_input_from_data, policy_subject_from_data

        saved_subject = review_policy.get("subject")
        if not isinstance(saved_subject, dict):
            raise ValueError("the workflow review identity is invalid")
        saved_policy_input = policy_input_from_data(
            review_policy,
            policy_subject_from_data(saved_subject),
        )
    obligations = tuple(str(value) for value in workflow.get("obligations") or ())
    groups = tuple(
        value.removeprefix("approver-group:")
        for value in obligations
        if value.startswith("approver-group:")
    )
    capabilities = tuple(
        value.removeprefix("approver-capability:")
        for value in obligations
        if value.startswith("approver-capability:")
    )
    plain = tuple(
        value
        for value in obligations
        if not value.startswith(("approver-group:", "approver-capability:"))
    )
    checkpoint = str(workflow.get("checkpoint") or "")
    review_key = str(workflow.get("review_key") or "")
    review_fingerprint = str(workflow.get("review_fingerprint") or "")
    if not review_key or not review_fingerprint:
        raise ValueError("the workflow review grant is incomplete")
    proposal = review.propose_extension_invocation(
        "workflow",
        {
            "playbook": invocation["playbook"],
            "engagement_name": invocation["engagement_name"],
            "checkpoint": checkpoint,
        },
        {
            **invocation,
            "reviewed_key": review_key,
            "reviewed_fingerprint": review_fingerprint,
        },
        summary=f"Continue workflow {invocation['playbook']} at {checkpoint}",
        actor=str(invocation["actor"]),
        requested_by=str(invocation["actor"]),
        policy_obligations=plain,
        approver_groups=groups,
        approver_capabilities=capabilities,
        review_owner=str(invocation["actor"]),
        policy_input=saved_policy_input,
    )
    workflow["review_id"] = proposal["id"]
    result["workflow"] = workflow
    return result


def _queue_playbook_policy_review(
    body: "InstantiateIn",
    *,
    actor: str,
    subject,
    definition_digest: str,
    policy_input,
    decision,
) -> dict:
    from ..extensions.policy import (
        PolicyEffect,
        policy_subject_data,
    )

    if decision.effect != PolicyEffect.REVIEW:
        raise PermissionError("the playbook review is no longer required")
    proposal = review.propose_extension_invocation(
        "workflow",
        {
            "playbook": body.playbook,
            "engagement_name": body.engagement_name,
        },
        {
            "playbook": body.playbook,
            "engagement_name": body.engagement_name,
            "lead": body.lead or actor,
            "start_date": body.start_date,
            "actor": actor,
            "subject": policy_subject_data(subject),
            "workflow_kind": "playbook_policy",
            "definition_digest": definition_digest,
            "run_id": uuid4().hex,
        },
        summary=f"Start governed playbook {body.playbook}",
        actor=actor,
        requested_by=actor,
        policy_obligations=decision.obligations,
        approver_groups=decision.approver_groups,
        approver_capabilities=decision.approver_capabilities,
        review_owner=actor,
        policy_input=policy_input,
    )
    obligations = [*decision.obligations]
    obligations.extend(f"approver-group:{value}" for value in decision.approver_groups)
    obligations.extend(f"approver-capability:{value}" for value in decision.approver_capabilities)
    return {
        "workflow": {
            "status": "review_required",
            "checkpoint": "workplace-policy",
            "error_code": "REVIEW_REQUIRED",
            "obligations": list(dict.fromkeys(obligations)),
            "review_id": proposal["id"],
        }
    }


@router.post("/review/{change_id}/approve")
def post_approve(
    change_id: int,
    body: ReviewActionIn,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    strong = bool(getattr(request.state, "strong_auth", False))
    _require_verdict_policy(request, subject, viewer, change_id, "skein.rest.post.review.approve")
    return review.approve_change(
        change_id,
        body.note,
        actor=user,
        strong=strong,
        viewer=viewer,
        reviewer_groups=subject.groups,
        reviewer_capabilities=subject.capabilities,
        administrator=is_administrator(user, request),
        extension_executor=lambda invocation, change_id: _execute_extension_review(
            request, invocation, change_id
        ),
        policy_registry=request.app.state.skein_registry,
    )


def _require_verdict_policy(
    request: Request, subject: Any, viewer: scope.Viewer, change_id: int, action: str
) -> None:
    """A verdict writes the target row: judged on that row's project like the
    list and the diff, or a reader the rule denies approved what both
    withheld. A row the viewer cannot see at all is left to review's own
    tier checks; a create names no row yet."""
    entity, entity_id = review.change_target(change_id)
    if not entity_id or not policy_context.supports_resource(entity):
        return
    attributes = policy_context.existing_scoped(entity, entity_id, viewer)
    if attributes:
        enforce_decision(
            decide(
                request,
                subject,
                action,
                entity,
                resource_id=str(entity_id),
                project_type=attributes.get("project_type", ""),
                classification=attributes.get("classification", ""),
                attributes=attributes,
            )
        )


@router.post("/review/{change_id}/reject")
def post_reject(
    change_id: int,
    body: RejectIn,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    strong = bool(getattr(request.state, "strong_auth", False))
    _require_verdict_policy(request, subject, viewer, change_id, "skein.rest.post.review.reject")
    return review.reject_change(
        change_id,
        body.note,
        actor=user,
        strong=strong,
        viewer=viewer,
        reviewer_groups=subject.groups,
        reviewer_capabilities=subject.capabilities,
        administrator=is_administrator(user, request),
        policy_registry=request.app.state.skein_registry,
        send_back=body.send_back,
    )


class CaptureIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(max_length=10_000)  # one capture, not a document dump
    # None: "only you" for a strong caller, because a capture is personal until
    # it is shared (docs/VISIBILITY.md). _personal_default says why a weak one
    # gets the roster. Every kind that a capture can become keeps the tier.
    visibility: Tier | None = None
    crew_id: int = 0
    # The idempotency key: the CLI outbox sends a row again after a crash. A
    # repeated key files nothing and answers "duplicate".
    capture_key: str = Field("", max_length=64, pattern=r"^[A-Za-z0-9_-]*$")


def _capture_tier(body: CaptureIn, user: str, request: Request, assigned_to: str) -> str:
    """A question to a teammate cannot be private (scope.assert_readable_by),
    and the CLI outbox drops a refused capture for good. So with no tier sent,
    it goes to the roster."""
    if not body.visibility and (assigned_to or user) != user:
        return scope.WORKSPACE
    return body.visibility or _personal_default(request)


@router.post("/capture/preview")
def post_capture_preview(body: CaptureIn, user: CurrentUser, viewer: ViewerDep, request: Request):
    """What POST /capture would do with this body. It stores and logs nothing.

    The palette asks while the person types, because the date needs the team
    clock and the assignee needs the roster."""
    ratelimit.check("capture_preview", user)
    with db.read_transaction():
        _kind, _entity, payload = capture.plan(body.text, actor=user)
        tier = _capture_tier(body, user, request, str(payload.get("assigned_to") or ""))
        # Before the assignee: who is in a crew is shared inside it (_crew_for),
        # and the check of the assignee answers that for any name.
        if tier == scope.CREW and body.crew_id not in viewer.crew_ids:
            raise db.NotFound(f"no crew #{body.crew_id} for {user}")
        refusal = capture.refusal(payload, actor=user, visibility=tier, crew_id=body.crew_id)
    # None: this kind takes no date. "": it takes one, and the line names none.
    return {"due_date": payload.get("due_date"), "refusal": refusal}


@router.post("/capture")
def post_capture(
    body: CaptureIn,
    user: CurrentUser,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("capture", user)
    strong = bool(getattr(request.state, "strong_auth", False))
    visibility = body.visibility or _personal_default(request)
    with db.transaction():
        # First in the transaction: the insert of the claim row is the lock, so
        # a second request with the same key waits and reads the settled claim.
        # A capture that fails takes its claim back with it, so a retry files.
        if not capture.claim_capture(user, body.capture_key):
            return {"kind": "duplicate", "capture_key": body.capture_key}
        if not capture.is_private_feedback(body.text):
            _kind, entity, payload = capture.plan(body.text, actor=user)
            visibility = _capture_tier(body, user, request, str(payload.get("assigned_to") or ""))
            payload.update({"visibility": visibility, "crew_id": body.crew_id})
            attributes = policy_context.for_change(entity, 0, payload, actor=user)
            enforce_decision(
                decide(
                    request,
                    subject,
                    "skein.rest.post.capture",
                    entity,
                    project_type=attributes.get("project_type", ""),
                    classification=attributes.get("classification", ""),
                    attributes=attributes,
                )
            )
        return capture.capture(
            body.text,
            actor=user,
            strong_auth=strong,
            visibility=visibility,
            crew_id=body.crew_id,
        )


class IngestIn(BaseModel):
    # forbid: with the meeting under a wrong key, every line is filed without
    # its link and nobody is told
    model_config = ConfigDict(extra="forbid")
    text: str = Field(max_length=70_000)  # 422 at validation, before buffering costs
    # the meeting that the notes came from (ingest._meeting), or 0
    event_id: int = 0


@router.post("/ingest")
def post_ingest(
    body: IngestIn,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("ingest", user)
    if body.event_id:
        # the link files every record under the meeting's project, so the rule
        # judges the meeting
        with db.read_transaction():
            _require_resource_policy(
                request, subject, viewer, "skein.rest.post.ingest", "event", body.event_id
            )
    return ingest.ingest_notes(
        body.text,
        actor=user,
        private=_personal_default(request) == scope.PRIVATE,
        event_id=body.event_id,
    )


class BatchApproveIn(BaseModel):
    ids: list[int] = Field(max_length=200)  # matches GET /review's maximum page size


@router.get("/review/{change_id}/diff")
def get_review_diff(
    change_id: int,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    with db.read_transaction():
        # the decision of GET /api/review: a proposal that the queue withholds
        # must not show its diff
        policy = projection_policy.ProjectionPolicy(
            request.app.state.skein_registry.policy_engine,
            subject,
            "skein.rest.get.review.diff",
            "rest",
            viewer,
        )
        return review.change_diff(
            change_id,
            viewer,
            resource_filter=policy.permits,
            allow_unclassified=policy.allows_unclassified(),
        )


class SeenIn(BaseModel):
    ids: list[int] = Field(max_length=200)


@router.post("/review/seen")
def post_review_seen(body: SeenIn, user: CurrentUser, viewer: ViewerDep):
    return review.mark_seen(body.ids, actor=user, viewer=viewer)


@router.post("/review/approve-batch")
def post_approve_batch(
    body: BatchApproveIn,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    strong = bool(getattr(request.state, "strong_auth", False))
    results = []
    # BatchApproveIn.max_length is the only cap: a second one here drops ids
    # without a result row, and the caller never learns which.
    for cid in body.ids:
        try:
            _require_verdict_policy(request, subject, viewer, cid, "skein.rest.post.review.approve")
            r = review.approve_change(
                cid,
                actor=user,
                strong=strong,
                viewer=viewer,
                reviewer_groups=subject.groups,
                reviewer_capabilities=subject.capabilities,
                administrator=is_administrator(user, request),
                extension_executor=lambda invocation, change_id: _execute_extension_review(
                    request, invocation, change_id
                ),
                policy_registry=request.app.state.skein_registry,
            )
            result = {"id": cid, "status": r["status"]}
            if r.get("execution_status"):
                result["execution_status"] = r["execution_status"]
                result["execution_error_code"] = r.get("execution_error_code", "")
            results.append(result)
        except ValueError as exc:
            results.append({"id": cid, "status": "error", "detail": str(exc)})
        except PublicError as exc:
            # The detail of a fault that a retry can clear says when to retry
            # (agents/mcp_tools.py::MCPServerNotReady).
            results.append({"id": cid, "status": "error", "detail": exc.detail})
        except DirectoryOutage as exc:
            # before PermissionError, its parent class: a directory that cannot
            # answer is a retry, not a refusal
            results.append({"id": cid, "status": "error", "detail": str(exc)})
        except db.BUSY_ERRORS:
            results.append(
                {
                    "id": cid,
                    "status": "error",
                    "detail": "The database is busy. Wait 5 seconds, then approve this item again.",
                }
            )
        except PermissionError as exc:
            # Every fault is one item's result. Earlier ids are already
            # applied, so an error for the whole batch hides them and skips the
            # ids after it.
            if exc.errno is not None or exc.filename is not None:
                # a storage fault, and its text holds a server path
                # (main.py::permission_error_handler)
                logging.getLogger("skein").exception("storage permission failure")
                results.append(
                    {
                        "id": cid,
                        "status": "error",
                        "detail": "Skein cannot access its storage. Ask whoever runs"
                        " the server to check storage permissions.",
                    }
                )
            else:
                results.append({"id": cid, "status": "forbidden", "detail": str(exc)})
        except Exception:
            logging.getLogger("skein").exception("batch approve failed for #%s", cid)
            results.append(
                {
                    "id": cid,
                    "status": "error",
                    "detail": "Something failed on the server. Read the server log for the cause.",
                }
            )
    return {"results": results}


class EngagementIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=120)
    project_class: str = Field("general", max_length=40)
    summary: str = Field("", max_length=4000)
    lead: str = Field("", max_length=64)
    kind: str = Field("delivery", max_length=20)
    timebox_end: str = Field("", max_length=10)
    kill_criteria: str = Field("", max_length=500)
    outcome: str = Field("", max_length=2000)
    # the handoff, the ship-it note and the experiment lesson inherit it
    visibility: Tier = scope.WORKSPACE
    crew_id: int = 0


@router.post("/engagements")
def post_engagement(body: EngagementIn, user: CurrentUser):
    ratelimit.check("write", user)
    return engagements.create_engagement(**body.model_dump(), actor=user)


class EngagementPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str = Field("", max_length=20)
    name: str = Field("", max_length=120)  # rename propagates to milestone labels
    summary: str = Field("", max_length=4000)
    lead: str = Field("", max_length=64)
    conclusion: str = Field("", max_length=40)
    outcome: str = Field("", max_length=2000)
    timebox_end: str = Field("", max_length=10)
    kill_criteria: str = Field("", max_length=500)


@router.patch("/engagements/{engagement_id}")
def patch_engagement(engagement_id: int, body: EngagementPatch, user: CurrentUser):
    # Capped: a rename is refused against every engagement name, hidden ones
    # too, and a caller can test names with it (docs/VISIBILITY.md, engagement
    # names).
    ratelimit.check("write", user)
    return engagements.update_engagement(engagement_id, **body.model_dump(), actor=user)


@router.get("/engagements/{engagement_id}/plan-diff")
def get_plan_diff(
    engagement_id: int,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    """Planned versus what happened, for an engagement born from a playbook.

    `{}` for one created by hand - the close-out control renders nothing
    rather than an empty section, because "no variance" and "no plan to vary
    from" are different statements.
    """
    policy = projection_policy.ProjectionPolicy(
        request.app.state.skein_registry.policy_engine,
        subject,
        "skein.rest.get.engagements.plan-diff",
        "rest",
        viewer,
    )
    with db.read_transaction():
        return playbooks.close_out_diff(
            engagement_id,
            viewer,
            resource_filter=policy.permits,
        )


class AllocationIn(BaseModel):
    person: str = Field(max_length=64)
    percent: int = 100
    starts_on: str = Field("", max_length=10)
    ends_on: str = Field("", max_length=10)


@router.post("/engagements/{engagement_id}/allocate")
def post_allocate(engagement_id: int, body: AllocationIn, user: CurrentUser):
    ratelimit.check("write", user)
    return engagements.allocate(
        body.person, engagement_id, body.percent, body.starts_on, body.ends_on, actor=user
    )


class LessonIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lesson: str = Field(max_length=2000)
    recommendation: str = Field("", max_length=2000)
    engagement_id: int = 0
    project_class: str = Field("general", max_length=40)
    visibility: Tier = scope.WORKSPACE
    crew_id: int = 0


@router.post("/lessons")
def post_lesson(body: LessonIn, user: CurrentUser):
    ratelimit.check("write", user)
    return engagements.record_lesson(**body.model_dump(), actor=user)


class InstantiateIn(BaseModel):
    # the caps of EngagementIn, because this creates an engagement
    playbook: str = Field(max_length=40)
    engagement_name: str = Field(max_length=120)
    lead: str = Field("", max_length=64)
    start_date: str = Field("", max_length=10)


@router.post("/playbooks/instantiate")
def post_instantiate(
    body: InstantiateIn,
    user: CurrentUser,
    request: Request,
    subject: PolicySubjectDep,
):
    from ..extensions.policy import policy_subject_data
    from ..public.workflow import WorkflowEngine, _issue_workflow_context

    registry = request.app.state.skein_registry
    playbook = playbooks.get_playbook(body.playbook)
    project_type = str(playbook.get("project_class") or body.playbook)
    definition_digest = playbooks.definition_digest(playbook)
    evaluated = dict(getattr(request.state, "skein_playbook_policy_context", {}))
    if evaluated.get("definition_digest") != definition_digest:
        raise PublicError(
            "PLAYBOOK_CHANGED",
            "The selected playbook changed during this request. Retry the request.",
            status_code=409,
        )
    if getattr(request.state, "skein_playbook_policy_review", False):
        return _queue_playbook_policy_review(
            body,
            actor=user,
            subject=subject,
            definition_digest=definition_digest,
            policy_input=request.state.skein_playbook_policy_input,
            decision=request.state.skein_playbook_policy_decision,
        )
    workflow_engine = WorkflowEngine(registry.workflow_actions, registry.policy_engine)
    workflow_context = _issue_workflow_context(
        workflow_engine,
        subject,
        "human",
        values={"project_type": project_type},
        project_type=project_type,
    )
    result = playbooks.instantiate(
        body.playbook,
        body.engagement_name,
        body.lead or user,
        body.start_date,
        actor=user,
        workflow_engine=workflow_engine,
        workflow_context=workflow_context,
        expected_definition_digest=definition_digest,
    )
    if result.get("workflow", {}).get("status") != "review_required":
        return result
    return _queue_workflow_review(
        result,
        {
            "playbook": body.playbook,
            "engagement_name": body.engagement_name,
            "lead": body.lead or user,
            "start_date": body.start_date,
            "actor": user,
            "project_type": project_type,
            "resource_id": "",
            "run_id": workflow_context.run_id,
            "values": dict(workflow_context.values),
            "approval_grants": {},
            "subject": policy_subject_data(subject),
            "definition_digest": definition_digest,
        },
    )


@router.post("/engagements/{engagement_id}/handoff")
def post_handoff(engagement_id: int, user: CurrentUser, viewer: ViewerDep):
    ratelimit.check("artifact", user)
    return handoff.generate_handoff(engagement_id, actor=user, viewer=viewer)


@router.post("/digest")
def post_digest(user: CurrentUser, viewer: ViewerDep, request: Request, subject: PolicySubjectDep):
    ratelimit.check("artifact", user)
    # closed under a rule, as /api/portfolio/readout is; publish_digest calls a
    # model, so it stays outside a transaction
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.post.digest")
    return digest.publish_digest(actor=user)


@router.get("/calendar.ics")
def get_calendar_ics(request: Request, token: str = ""):
    """iCalendar feed of events + due dates (team-visible data only).
    Keep the feed inside the trusted network. Calendar clients can't send
    headers, so auth is a DEDICATED
    feed secret (?token=SKEIN_ICS_TOKEN) - never the API token, which
    would end up in calendar configs and access logs. Fully-open mode only
    when the whole API is open (trusted-header mode, no API_TOKEN);
    otherwise fail closed - the feed sits on the perimeter middleware's
    open-path list, so this check is its only gate."""
    import hmac

    from fastapi import HTTPException
    from fastapi.responses import Response

    from .. import config

    if config.ICS_TOKEN:
        # The token is the only gate on this path, so an address must not test
        # tokens at full speed.
        ratelimit.check("signin", ratelimit.client_addr(request))
        # as bytes: on a str, compare_digest raises for a non-ASCII token
        if not hmac.compare_digest(token.encode(), config.ICS_TOKEN.encode()):
            raise HTTPException(status_code=401, detail="token required")
    elif (
        request.app.state.skein_settings.api_token
        if request.app.state.skein_explicit_settings
        else config.API_TOKEN
    ) or (
        request.app.state.skein_settings.auth_mode
        if request.app.state.skein_explicit_settings
        else config.AUTH_MODE
    ) != "trusted-header":
        raise HTTPException(
            status_code=403,
            detail="calendar feed disabled - set SKEIN_ICS_TOKEN to enable it",
        )
    return Response(
        schedule.ics_feed(),
        media_type="text/calendar",
        headers={"Cache-Control": "private, no-store"},
    )


@router.post("/admin/backup")
def post_backup(user: AdminUser):
    ratelimit.check("backup", "database-backup")
    return admin.backup(actor=user)


def _require_export_policy(request: Request, subject: Any, user: str) -> None:
    # The export is one package and cannot leave a denied project out, so a
    # rule closes it. A named administrator has a role, not a clearance.
    with db.read_transaction():
        _require_opaque_project_policy(
            request, subject, admin.export_viewer(user), "skein.rest.get.admin.export"
        )


@router.get("/admin/export")
def get_export(response: Response, request: Request, user: AdminUser, subject: PolicySubjectDep):
    """Legacy metadata response for browser bundles that predate file downloads."""
    _require_export_policy(request, subject, user)
    ratelimit.check("export", "portable-export")
    result = admin.export(actor=user)
    result["path"] = result["path"].rsplit("/", 1)[-1]
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return result


@router.get("/admin/export/download")
def download_export(request: Request, user: AdminUser, subject: PolicySubjectDep):
    # the file holds the whole team's records, and the trusted-header fallback
    # makes every key holder an administrator
    _require_named_admin(user, request, "download the portable export")
    _require_export_policy(request, subject, user)
    if request.headers.get("range"):
        raise HTTPException(416, "This export cannot resume. Start a new download.")
    ratelimit.check("export", "portable-export")
    try:
        opened, _export_name = admin.export_download(actor=user)
    except admin.ExportTooLarge as exc:
        raise HTTPException(
            413,
            "The portable export is too large to download in a browser."
            " Use the database recovery dump.",
        ) from exc
    opened.seek(0, 2)
    size = opened.tell()
    opened.seek(0)

    def chunks():
        try:
            while chunk := opened.read(64 * 1024):
                yield chunk
        finally:
            opened.close()

    filename = f"skein-export-{db.today().isoformat()}.json"
    return StreamingResponse(
        chunks(),
        media_type="application/json",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(size),
            "X-Content-Type-Options": "nosniff",
            "X-Skein-Filename": filename,
        },
    )


@router.get("/interventions")
def get_interventions(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
    limit: int = 12,
):
    """The manager's ranked queue. Composition only - every row restates one
    an engine already produced (services/intervention.py)."""
    with db.read_transaction():
        policy = _require_opaque_project_policy(
            request,
            subject,
            viewer,
            "skein.rest.get.interventions",
            unclassified_inputs=False,
        )
        return intervention.interventions(viewer, limit, resource_filter=policy.permits)


@router.get("/engagements/{engagement_id}/brief")
def get_engagement_brief(
    engagement_id: int,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    """One engagement, whole. Composition only - every number keeps its own
    home (services/engagement_brief.py)."""
    with db.read_transaction():
        _require_resource_policy(
            request,
            subject,
            viewer,
            "skein.rest.get.engagements.brief",
            "engagement",
            engagement_id,
        )
        policy = projection_policy.ProjectionPolicy(
            request.app.state.skein_registry.policy_engine,
            subject,
            "skein.rest.get.engagements.brief",
            "rest",
            viewer,
        )
        return engagement_brief.brief(
            engagement_id,
            viewer,
            resource_filter=policy.permits,
        )


@router.get("/provenance/{entity}/{entity_id}")
def get_provenance(
    entity: str,
    entity_id: int,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    # capped: ids are dense, and without a limit a loop turns this into a data
    # set (app/ratelimit.py)
    """How one row came to exist, and what has happened to it since. Read-only
    composition over rows that already exist (services/provenance.py)."""
    ratelimit.check("provenance", user)
    # the panel writes nothing, so only this can mark its card
    # (services/fieldguide.py::mark)
    fieldguide.mark(user, "provenance")
    with db.read_transaction():
        if policy_context.supports_resource(entity):
            _require_resource_policy(
                request,
                subject,
                viewer,
                "skein.rest.get.provenance",
                entity,
                entity_id,
            )
        return provenance.lineage(entity, entity_id, viewer)


class EngagementMemoryIn(BaseModel):
    """What a conversation produced, filed against the engagement it was about.

    NOT `OutcomeIn`, which is already the meeting-outcome body above: two
    models with one name is a redefinition mypy catches and a reader does not.
    """

    content: str = Field(..., min_length=1, max_length=2000)
    topic: str = Field("", max_length=100)
    thread_id: str = Field("", max_length=120)


@router.post("/engagements/{engagement_id}/memory")
def post_engagement_memory(
    engagement_id: int, body: EngagementMemoryIn, user: StrongUser, viewer: ViewerDep
):
    """File what a conversation produced as this engagement's memory.

    StrongUser: the proposal quotes the text back to a reviewer and names the
    engagement, and in trusted-header mode a self-asserted name could file
    against any engagement it could read.
    """
    ratelimit.check("memory", user)
    return memory.propose_engagement_memory(
        engagement_id,
        body.content,
        body.topic,
        body.thread_id,
        actor=user,
        viewer=viewer,
    )


@router.get("/delta")
def get_delta(
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    """Read the recent summary. A preview never writes review state."""
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.delta")
        return delta.brief(user, viewer)


class DeltaAckIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    snapshot_id: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    review_revision: int = Field(ge=0)


@router.post("/delta/ack")
def post_delta_ack(
    body: DeltaAckIn,
    user: CurrentUser,
    viewer: ViewerDep,
    request: Request,
    subject: PolicySubjectDep,
):
    ratelimit.check("write", user)
    # Not in extensions/fastapi.py::_ATOMIC_POLICY: inside a write transaction,
    # read_transaction() joins it as READ COMMITTED, and the summary and its
    # decision read different snapshots. The write takes a new transaction
    # after this read.
    with db.read_transaction():
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.post.delta.ack")
        _require_opaque_project_policy(request, subject, viewer, "skein.rest.get.delta")
        snapshot = delta.brief(user, viewer)
    return delta.acknowledge(user, snapshot, body.snapshot_id, body.review_revision)
