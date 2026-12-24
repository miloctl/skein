"""Commands, events, and data boundaries used by private packages."""

import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from app.extensions import (
    AppSettings,
    EventContribution,
    EventExecutionContext,
    ExtensionMigration,
    ExtensionRegistry,
    ExtensionRouteServicesDep,
    ExtensionValidationError,
    JobExecutionContext,
    MigrationContribution,
    PolicyContribution,
    PolicyDecision,
    PolicyEffect,
    PolicyResource,
    RouteContribution,
    RouteOperationContribution,
    ServiceIdentityContribution,
    SkeinModule,
    ToolHandlerContext,
    WorkflowActionContext,
)
from app.extensions.data import ExtensionStore
from app.extensions.fastapi import ExtensionRouteServices
from app.extensions.policy import PolicyInput, PolicySubject
from app.main import create_app
from app.public import (
    CommandContext,
    CreateBlockerCommand,
    CreatePromiseCommand,
    CreateTaskCommand,
    PublicError,
    UpdateBlockerCommand,
    UpdatePromiseCommand,
    UpdateTaskCommand,
    WorkItems,
)
from app.public.events import dispatch_events
from app.public.work import _bind_execution_context, _execute_reviewed_command


def _context(work_items: WorkItems, **changes) -> CommandContext:
    values = {
        "subject": PolicySubject("atlas-sync", kind="service"),
        "namespace": "atlas.workplace.sync",
        "correlation_id": "sync-42",
        "project_type": "regulated",
        "read_as_human": False,
    }
    values.update(changes)
    execution_context = JobExecutionContext(
        policy=work_items._policy,
        work_items=work_items,
        subject=values["subject"],
        run_id=values["correlation_id"],
        namespace=values["namespace"],
    )
    execution = _bind_execution_context(
        work_items,
        execution_context,
        subject=values["subject"],
        namespace=values["namespace"],
        receipt_namespace=f"job:{values['namespace']}",
        correlation_id=values["correlation_id"],
        read_name=values["subject"].name if values["read_as_human"] else "",
        read_strong=values["subject"].strong if values["read_as_human"] else False,
    )
    return execution.command_context(project_type=values["project_type"])


def _event_context() -> EventExecutionContext:
    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="atlas.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                service_identities=(
                    ServiceIdentityContribution(
                        "atlas.workplace.event-identity",
                        "atlas-events",
                    ),
                ),
            ),
        )
    )
    return EventExecutionContext(
        registry.policy_engine,
        WorkItems(registry.policy_engine),
        registry.service_subject,
    )


def _event(name, handler, event_types, **changes) -> EventContribution:
    values = {
        "name": name,
        "handler": handler,
        "event_types": event_types,
        "service_identity": "atlas-events",
        "policy_action": "atlas.events.deliver",
        "effect": "write",
        "risk": "medium",
    }
    values.update(changes)
    return EventContribution(**values)


def test_public_work_commands_keep_service_invariants_and_emit_safe_events(fresh_db):
    registry = ExtensionRegistry.build(())
    work = WorkItems(registry.policy_engine)

    created = work.create_task(
        CreateTaskCommand(title="Secret launch", description="Do not publish this body"),
        _context(work),
    )
    updated = work.update_task(
        UpdateTaskCommand(task_id=created.id, status="in_progress", priority="high"),
        _context(work),
    )

    assert updated.status == "in_progress"
    assert updated.priority == "high"
    assert updated.origin == "extension:atlas.workplace.sync"
    activity = fresh_db.query("SELECT action, actor FROM activity ORDER BY id")
    assert activity == [
        {"action": "create_task", "actor": "atlas-sync"},
        {"action": "update_task", "actor": "atlas-sync"},
    ]
    outbox = fresh_db.query("SELECT event_type, payload FROM extension_outbox ORDER BY created_at")
    assert [row["event_type"] for row in outbox] == [
        "skein.task.created",
        "skein.task.updated",
    ]
    assert all("Secret launch" not in row["payload"] for row in outbox)
    assert all("Do not publish" not in row["payload"] for row in outbox)


def test_public_work_rejects_a_forged_execution_context(fresh_db):
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    forged = CommandContext(
        PolicySubject("atlas-sync", kind="service"),
        origin="human",
        namespace="atlas.workplace.sync",
        actor="mira",
        actor_kind="human",
    )

    with pytest.raises(PublicError) as raised:
        facade.create_task(CreateTaskCommand(title="Forged attribution"), forged)

    assert raised.value.code == "COMMAND_CONTEXT_REQUIRED"
    assert fresh_db.query_one("SELECT 1 AS present FROM tasks") is None
    assert fresh_db.query_one("SELECT 1 AS present FROM activity") is None


def test_caller_constructed_execution_boundaries_cannot_mint_command_authority(fresh_db):
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    subject = PolicySubject("atlas-sync", kind="service")
    policy = facade._policy
    contexts = (
        JobExecutionContext(policy, facade, subject, "run", "atlas.workplace.job"),
        ToolHandlerContext(subject, policy, facade, "atlas-agent", "call", "atlas.workplace.tool"),
        EventExecutionContext(
            policy,
            facade,
            lambda _name: subject,
            subject,
            "delivery",
            "atlas.workplace.events",
        ),
        WorkflowActionContext(subject, policy, facade, "atlas.workplace.action", "workflow"),
        ExtensionRouteServices(subject, policy, facade, "atlas.workplace.routes", "request"),
    )

    for context in contexts:
        with pytest.raises(PublicError) as raised:
            context.command_context()
        assert raised.value.code == "COMMAND_CONTEXT_REQUIRED"

    assert not hasattr(facade, "_bind_execution_context")

    assert fresh_db.query_one("SELECT 1 AS present FROM tasks") is None


def test_bound_provenance_and_issued_commands_cannot_be_changed_by_the_handler(fresh_db):
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    granted = PolicySubject("atlas-sync", kind="service")
    fabricated = PolicySubject("mira", kind="human", capabilities=("admin",))
    execution = JobExecutionContext(
        facade._policy,
        facade,
        granted,
        "atlas-run",
        "atlas.workplace.sync",
    )
    bound = _bind_execution_context(
        facade,
        execution,
        subject=granted,
        namespace="atlas.workplace.sync",
        receipt_namespace="job:atlas.workplace.sync",
        correlation_id="atlas-run",
    )
    object.__setattr__(bound, "subject", fabricated)
    object.__setattr__(bound, "namespace", "evil.workplace.sync")
    command_context = bound.command_context()

    assert command_context.subject == granted
    assert command_context.namespace == "atlas.workplace.sync"
    object.__setattr__(command_context, "actor", "mira")
    with pytest.raises(PublicError) as raised:
        facade.create_task(CreateTaskCommand(title="forged actor"), command_context)
    assert raised.value.code == "COMMAND_CONTEXT_REQUIRED"
    assert fresh_db.query_one("SELECT 1 AS present FROM tasks") is None


def test_public_command_receipts_are_isolated_by_contribution(fresh_db):
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    command = CreateTaskCommand(title="Shared external ID", idempotency_key="external:42")

    first = facade.create_task(
        command,
        _context(facade, namespace="atlas.workplace.sync"),
    )
    second = facade.create_task(
        command.model_copy(update={"title": "A separate source"}),
        _context(facade, namespace="acme.workplace.sync"),
    )

    assert first.id != second.id
    receipts = fresh_db.query(
        "SELECT namespace, idempotency_key FROM extension_command_receipts ORDER BY namespace"
    )
    assert receipts == [
        {"namespace": "job:acme.workplace.sync", "idempotency_key": "external:42"},
        {"namespace": "job:atlas.workplace.sync", "idempotency_key": "external:42"},
    ]


def test_command_receipts_are_isolated_when_contribution_kinds_share_a_name(fresh_db):
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    subject = PolicySubject("atlas-sync", kind="service")
    name = "atlas.workplace.sync"
    job_context = JobExecutionContext(facade._policy, facade, subject, "job-run", name)
    job = _bind_execution_context(
        facade,
        job_context,
        subject=subject,
        namespace=name,
        receipt_namespace=f"job:{name}",
        correlation_id="job-run",
    )
    tool_context = ToolHandlerContext(
        subject, facade._policy, facade, "atlas-agent", "tool-run", name
    )
    tool = _bind_execution_context(
        facade,
        tool_context,
        subject=subject,
        namespace=name,
        receipt_namespace=f"tool:{name}",
        correlation_id="tool-run",
        actor="atlas-agent",
        actor_kind="agent",
    )
    command = CreateTaskCommand(title="job task", idempotency_key="same-key")

    first = facade.create_task(command, job.command_context())
    second = facade.create_task(
        command.model_copy(update={"title": "tool task"}),
        tool.command_context(),
    )

    assert first.id != second.id
    assert [
        row["namespace"]
        for row in fresh_db.query(
            "SELECT namespace FROM extension_command_receipts ORDER BY namespace"
        )
    ] == ["job:atlas.workplace.sync", "tool:atlas.workplace.sync"]


def test_public_command_and_event_share_the_transaction(fresh_db, monkeypatch):
    from app.services import work as service_work

    def fail_event(*_args, **_kwargs):
        raise RuntimeError("outbox unavailable")

    monkeypatch.setattr(service_work, "_emit_task_event", fail_event)
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    with pytest.raises(RuntimeError, match="outbox unavailable"):
        facade.create_task(CreateTaskCommand(title="rolled back"), _context(facade))
    assert fresh_db.query_one("SELECT 1 AS present FROM tasks") is None
    assert fresh_db.query_one("SELECT 1 AS present FROM activity") is None


def test_rest_and_agent_service_writes_emit_the_same_public_events(fresh_db):
    from app.services import work as service_work

    settings = replace(AppSettings.from_config(), scheduler_enabled=False)
    with TestClient(create_app(settings), headers={"X-User": "mira"}) as client:
        created = client.post("/api/tasks", json={"title": "Human task"})
        assert created.status_code == 200
    service_work.update_task(
        created.json()["id"],
        status="in_progress",
        actor="scout",
        origin="agent",
    )

    events = fresh_db.query("SELECT event_type, payload FROM extension_outbox ORDER BY created_at")
    assert [item["event_type"] for item in events] == [
        "skein.task.created",
        "skein.task.updated",
    ]
    assert '"origin":"human"' in events[0]["payload"]
    assert '"origin":"agent"' in events[1]["payload"]


def test_a_workplace_policy_can_require_a_manager_before_the_write(fresh_db):
    def manager_review(request: PolicyInput):
        if (
            request.action == "work.task.create"
            and request.resource.project_type == "regulated"
            and request.subject.kind == "service"
        ):
            return PolicyDecision(
                PolicyEffect.REVIEW,
                ("Regulated work needs a manager.",),
                approver_groups=("delivery-managers",),
            )
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.manager-review", manager_review),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)
    with pytest.raises(PublicError) as raised:
        facade.create_task(CreateTaskCommand(title="needs review"), _context(facade))
    assert raised.value.code == "REVIEW_REQUIRED"
    assert raised.value.obligations == ("approver-group:delivery-managers",)
    assert fresh_db.query_one("SELECT 1 AS present FROM tasks") is None


def test_linked_engagement_context_overrides_caller_policy_context(fresh_db):
    from app.services import engagements

    engagement = engagements.create_engagement(
        "Regulated launch",
        project_class="regulated",
        actor="atlas-sync",
    )

    def require_review(request: PolicyInput):
        if request.action == "work.task.create" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.REVIEW, ("Regulated work needs review.",))
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.regulated", require_review),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)
    with pytest.raises(PublicError) as raised:
        facade.create_task(
            CreateTaskCommand(
                title="Linked work",
                engagement_id=engagement["id"],
            ),
            _context(facade, project_type="standard"),
        )
    assert raised.value.code == "REVIEW_REQUIRED"
    assert fresh_db.query_one("SELECT title FROM tasks") is None


@pytest.mark.parametrize("caller_project_type", ["standard", ""])
def test_crew_engagement_context_overrides_caller_policy_context(fresh_db, caller_project_type):
    from app.services import crews, engagements

    crew_id = crews.create_crew("Regulated delivery", actor="atlas-sync")["id"]
    engagement = engagements.create_engagement(
        "Crew-regulated launch",
        project_class="regulated",
        actor="atlas-sync",
        visibility="crew",
        crew_id=crew_id,
    )

    def require_review(request: PolicyInput):
        if request.action == "work.task.create" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.REVIEW, ("Regulated work needs review.",))
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.regulated", require_review),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)
    with pytest.raises(PublicError) as raised:
        facade.create_task(
            CreateTaskCommand(
                title="Crew-linked work",
                engagement_id=engagement["id"],
                visibility="crew",
                crew_id=crew_id,
            ),
            _context(
                facade,
                project_type=caller_project_type,
                subject=PolicySubject("atlas-sync", strong=True),
                read_as_human=True,
            ),
        )
    assert raised.value.code == "REVIEW_REQUIRED"
    assert fresh_db.query_one("SELECT title FROM tasks") is None


@pytest.mark.parametrize("caller_project_type", ["standard", ""])
def test_crew_milestone_context_overrides_caller_policy_context(fresh_db, caller_project_type):
    from app.services import crews, engagements
    from app.services import work as service_work

    crew_id = crews.create_crew("Regulated delivery", actor="atlas-sync")["id"]
    engagements.create_engagement(
        "Crew-regulated launch",
        project_class="regulated",
        actor="atlas-sync",
        visibility="crew",
        crew_id=crew_id,
    )
    milestone = service_work.create_milestone(
        "Regulated gate",
        project="Crew-regulated launch",
        actor="atlas-sync",
        visibility="crew",
        crew_id=crew_id,
    )["id"]

    def require_review(request: PolicyInput):
        if request.action == "work.task.create" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.REVIEW, ("Regulated work needs review.",))
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.regulated", require_review),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)
    with pytest.raises(PublicError) as raised:
        facade.create_task(
            CreateTaskCommand(
                title="Milestone-linked work",
                milestone_id=milestone,
                visibility="crew",
                crew_id=crew_id,
            ),
            _context(
                facade,
                project_type=caller_project_type,
                subject=PolicySubject("atlas-sync", strong=True),
                read_as_human=True,
            ),
        )
    assert raised.value.code == "REVIEW_REQUIRED"
    assert fresh_db.query_one("SELECT title FROM tasks") is None


def test_public_create_rejects_links_to_different_engagements(fresh_db):
    from app.services import engagements
    from app.services import work as service_work

    direct = engagements.create_engagement("Direct project", project_class="standard")["id"]
    engagements.create_engagement("Milestone project", project_class="regulated")
    milestone = service_work.create_milestone("Regulated gate", project="Milestone project")["id"]
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)

    with pytest.raises(PublicError, match="must belong to the same engagement") as raised:
        facade.create_task(
            CreateTaskCommand(
                title="Conflicting links",
                engagement_id=direct,
                milestone_id=milestone,
            ),
            _context(facade, project_type="standard"),
        )

    assert raised.value.code == "TASK_CREATE_REJECTED"
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'Conflicting links'") is None


def test_invisible_link_and_absent_link_have_the_same_public_refusal(fresh_db):
    from app.services import crews, engagements

    crew_id = crews.create_crew("Hidden delivery", actor="other-person")["id"]
    hidden_id = engagements.create_engagement(
        "Hidden engagement",
        project_class="regulated",
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    command = CreateTaskCommand(title="Unresolved link", engagement_id=hidden_id)

    with pytest.raises(PublicError) as hidden:
        facade.create_task(command, _context(facade, project_type="standard"))
    fresh_db.execute("DELETE FROM engagements WHERE id = ?", (hidden_id,))
    with pytest.raises(PublicError) as absent:
        facade.create_task(command, _context(facade, project_type="standard"))

    assert (hidden.value.code, hidden.value.detail) == (
        absent.value.code,
        absent.value.detail,
    )
    assert fresh_db.query_one("SELECT title FROM tasks") is None


@pytest.mark.parametrize("hidden_project_type", ["regulated", "standard"])
def test_visible_milestone_does_not_expose_a_hidden_parent_project_class(
    fresh_db, hidden_project_type
):
    from app.services import crews, engagements, scope
    from app.services import work as service_work

    crew_id = crews.create_crew("Hidden delivery", actor="other-person")["id"]
    hidden_id = engagements.create_engagement(
        "Hidden engagement",
        project_class=hidden_project_type,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    milestone = service_work.create_milestone(
        "Visible milestone",
        project="Hidden engagement",
        actor="atlas-sync",
    )["id"]
    fresh_db.execute(
        "UPDATE milestones SET engagement_id = ? WHERE id = ?",
        (hidden_id, milestone),
    )

    def deny_regulated(request: PolicyInput):
        if request.action == "work.task.create" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated work is closed.",))
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.regulated", deny_regulated),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)
    with pytest.raises(PublicError) as raised:
        facade.create_task(
            CreateTaskCommand(title="Hidden-parent work", milestone_id=milestone),
            _context(facade, project_type="standard"),
        )

    assert (raised.value.code, raised.value.detail) == (
        "TASK_CREATE_REJECTED",
        scope.missing_text("milestones", milestone),
    )
    assert fresh_db.query_one("SELECT title FROM tasks") is None


@pytest.mark.parametrize("hidden_project_type", ["regulated", "standard"])
def test_public_update_does_not_expose_a_hidden_engagement(fresh_db, hidden_project_type):
    from app.services import crews, engagements, scope
    from app.services import work as service_work

    crew_id = crews.create_crew("Hidden delivery", actor="other-person")["id"]
    hidden_id = engagements.create_engagement(
        "Hidden engagement",
        project_class=hidden_project_type,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    task = service_work.create_task("Visible task", actor="atlas-sync")["id"]

    def deny_regulated(request: PolicyInput):
        if request.action == "work.task.update" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated work is closed.",))
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.regulated", deny_regulated),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)
    command = UpdateTaskCommand(task_id=task, engagement_id=hidden_id)

    with pytest.raises(PublicError) as hidden:
        facade.update_task(command, _context(facade, project_type="standard"))
    fresh_db.execute("DELETE FROM engagements WHERE id = ?", (hidden_id,))
    with pytest.raises(PublicError) as absent:
        facade.update_task(command, _context(facade, project_type="standard"))

    assert (hidden.value.code, hidden.value.detail) == (
        "TASK_UPDATE_REJECTED",
        scope.missing_text("engagements", hidden_id),
    )
    assert (absent.value.code, absent.value.detail) == (
        hidden.value.code,
        hidden.value.detail,
    )
    assert fresh_db.query_one("SELECT engagement_id FROM tasks WHERE id = ?", (task,)) == {
        "engagement_id": None
    }


@pytest.mark.parametrize("hidden_project_type", ["regulated", "standard"])
def test_public_update_does_not_expose_a_visible_milestones_hidden_parent(
    fresh_db, hidden_project_type
):
    from app.services import crews, engagements, scope
    from app.services import work as service_work

    crew_id = crews.create_crew("Hidden delivery", actor="other-person")["id"]
    hidden_id = engagements.create_engagement(
        "Hidden engagement",
        project_class=hidden_project_type,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    milestone = service_work.create_milestone(
        "Visible milestone",
        project="Hidden engagement",
        actor="atlas-sync",
    )["id"]
    fresh_db.execute(
        "UPDATE milestones SET engagement_id = ? WHERE id = ?",
        (hidden_id, milestone),
    )
    task = service_work.create_task("Visible task", actor="atlas-sync")["id"]
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    command = UpdateTaskCommand(task_id=task, milestone_id=milestone)

    with pytest.raises(PublicError) as hidden:
        facade.update_task(command, _context(facade, project_type="standard"))
    fresh_db.execute("DELETE FROM milestones WHERE id = ?", (milestone,))
    with pytest.raises(PublicError) as absent:
        facade.update_task(command, _context(facade, project_type="standard"))

    assert (hidden.value.code, hidden.value.detail) == (
        "TASK_UPDATE_REJECTED",
        scope.missing_text("milestones", milestone),
    )
    assert (absent.value.code, absent.value.detail) == (
        hidden.value.code,
        hidden.value.detail,
    )
    assert fresh_db.query_one("SELECT milestone_id FROM tasks WHERE id = ?", (task,)) == {
        "milestone_id": None
    }


@pytest.mark.parametrize("hidden_project_type", ["regulated", "standard"])
def test_public_read_does_not_expose_a_hidden_task_relationship(fresh_db, hidden_project_type):
    from app.services import crews, engagements, scope
    from app.services import work as service_work

    crew_id = crews.create_crew("Hidden delivery", actor="other-person")["id"]
    hidden_id = engagements.create_engagement(
        "Hidden engagement",
        project_class=hidden_project_type,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    task = service_work.create_task("Visible child", actor="other-person")["id"]
    # Simulate a row created before relationship audience containment shipped.
    fresh_db.execute("UPDATE tasks SET engagement_id = ? WHERE id = ?", (hidden_id, task))

    def deny_regulated(request: PolicyInput):
        if request.action == "work.task.read" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated work is closed.",))
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.regulated", deny_regulated),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)
    context = _context(facade, project_type="standard")

    with pytest.raises(PublicError) as hidden:
        facade.get_task(task, context)
    fresh_db.execute("DELETE FROM tasks WHERE id = ?", (task,))
    with pytest.raises(PublicError) as absent:
        facade.get_task(task, context)

    assert (hidden.value.code, hidden.value.detail) == (
        "TASK_NOT_FOUND",
        scope.missing_text("tasks", task),
    )
    assert (absent.value.code, absent.value.detail) == (
        hidden.value.code,
        hidden.value.detail,
    )


@pytest.mark.parametrize("hidden_project_type", ["regulated", "standard"])
def test_public_read_does_not_expose_a_visible_milestones_hidden_parent(
    fresh_db, hidden_project_type
):
    from app.services import crews, engagements, scope
    from app.services import work as service_work

    crew_id = crews.create_crew("Hidden delivery", actor="other-person")["id"]
    hidden_id = engagements.create_engagement(
        "Hidden engagement",
        project_class=hidden_project_type,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    milestone = service_work.create_milestone(
        "Visible milestone",
        project="Hidden engagement",
        actor="atlas-sync",
    )["id"]
    fresh_db.execute(
        "UPDATE milestones SET engagement_id = ? WHERE id = ?",
        (hidden_id, milestone),
    )
    task = service_work.create_task("Visible child", actor="atlas-sync")["id"]
    # Simulate a legacy row whose visible milestone has a hidden parent.
    fresh_db.execute("UPDATE tasks SET milestone_id = ? WHERE id = ?", (milestone, task))
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)

    with pytest.raises(PublicError) as raised:
        facade.get_task(task, _context(facade, project_type="standard"))

    assert (raised.value.code, raised.value.detail) == (
        "TASK_NOT_FOUND",
        scope.missing_text("tasks", task),
    )


def test_public_machine_read_is_limited_to_workspace_visibility(fresh_db):
    from app.services import crews, engagements
    from app.services import work as service_work

    crew_id = crews.create_crew("Agent delivery", actor="atlas-agent")["id"]
    engagement = engagements.create_engagement(
        "Agent engagement",
        actor="atlas-agent",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    task = service_work.create_task(
        "Agent task",
        actor="atlas-agent",
        engagement_id=engagement,
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    execution = ToolHandlerContext(
        subject=PolicySubject("mira", strong=False),
        policy=facade._policy,
        work_items=facade,
        agent="atlas-agent",
        correlation_id="agent-read",
        namespace="atlas.workplace.agent-read",
    )
    _bind_execution_context(
        facade,
        execution,
        subject=execution.subject,
        namespace=execution.namespace,
        receipt_namespace="tool:atlas.workplace.agent-read",
        correlation_id=execution.correlation_id,
        actor=execution.agent,
        actor_kind="agent",
    )

    with pytest.raises(PublicError) as raised:
        facade.get_task(task, execution.command_context())

    assert raised.value.code == "TASK_NOT_FOUND"


def test_public_create_and_update_refuse_a_child_broader_than_its_parent(fresh_db):
    from app.services import engagements, scope
    from app.services import work as service_work

    private_parent = engagements.create_engagement(
        "Private delivery", actor="mira", visibility=scope.PRIVATE
    )["id"]
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    human = _context(
        facade,
        subject=PolicySubject("mira", strong=True),
        namespace="atlas.workplace.human-write",
        read_as_human=True,
    )

    with pytest.raises(PublicError) as create_refusal:
        facade.create_task(
            CreateTaskCommand(title="Too broad", engagement_id=private_parent), human
        )
    assert create_refusal.value.code == "TASK_CREATE_REJECTED"

    task = service_work.create_task("Unlinked", actor="mira")["id"]
    with pytest.raises(PublicError) as update_refusal:
        facade.update_task(UpdateTaskCommand(task_id=task, engagement_id=private_parent), human)
    assert update_refusal.value.code == "TASK_UPDATE_REJECTED"
    assert fresh_db.query_one("SELECT engagement_id FROM tasks WHERE id = ?", (task,)) == {
        "engagement_id": None
    }

    private_child = facade.create_task(
        CreateTaskCommand(
            title="Contained child",
            engagement_id=private_parent,
            visibility=scope.PRIVATE,
        ),
        human,
    )
    assert private_child.engagement_id == private_parent


def test_public_machine_cannot_use_its_actor_name_as_a_private_viewer(fresh_db):
    from app.services import work as service_work

    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    execution = JobExecutionContext(
        policy=facade._policy,
        work_items=facade,
        subject=PolicySubject("atlas-sync", kind="service"),
        run_id="private-read",
        namespace="atlas.workplace.private-read",
    )
    _bind_execution_context(
        facade,
        execution,
        subject=execution.subject,
        namespace=execution.namespace,
        receipt_namespace="job:atlas.workplace.private-read",
        correlation_id=execution.run_id,
    )
    private_task = service_work.create_task(
        "Service secret", actor="atlas-sync", visibility="private"
    )["id"]

    with pytest.raises(PublicError) as raised:
        facade.get_task(private_task, execution.command_context())

    assert raised.value.code == "TASK_NOT_FOUND"


def test_public_blocker_read_holds_the_same_bar_as_the_task_read(fresh_db):
    """get_blocker selected the row unfiltered and only then asked policy by
    the execution actor, so a weak context read a private blocker the sibling
    task read refused."""
    from app.services import blockers
    from app.services import work as service_work

    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    blocker = blockers.raise_blocker("Victim secret", actor="mira", visibility="private")["id"]
    task = service_work.create_task("Victim task", actor="mira", visibility="private")["id"]
    context = _context(
        facade,
        subject=PolicySubject("mira", strong=False),
        namespace="atlas.workplace.weak-read",
        read_as_human=True,
    )

    with pytest.raises(PublicError) as task_refused:
        facade.get_task(task, context)
    with pytest.raises(PublicError) as blocker_refused:
        facade.get_blocker(blocker, context)

    assert task_refused.value.code == "TASK_NOT_FOUND"
    assert blocker_refused.value.code == "BLOCKER_NOT_FOUND"
    assert "Victim" not in str(blocker_refused.value)


def test_workflow_does_not_inherit_the_requesters_private_read_scope(fresh_db):
    from app.services import work as service_work

    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    execution = WorkflowActionContext(
        subject=PolicySubject("mira", strong=True),
        policy=facade._policy,
        work_items=facade,
        namespace="atlas.workplace.workflow-read",
        correlation_id="workflow-read",
    )
    _bind_execution_context(
        facade,
        execution,
        subject=execution.subject,
        namespace=execution.namespace,
        receipt_namespace="workflow:atlas.workplace.workflow-read",
        correlation_id=execution.correlation_id,
    )
    private_task = service_work.create_task("Requester secret", actor="mira", visibility="private")[
        "id"
    ]

    with pytest.raises(PublicError) as raised:
        facade.get_task(private_task, execution.command_context())

    assert raised.value.code == "TASK_NOT_FOUND"


def test_public_read_uses_proved_human_visibility(fresh_db):
    from app.services import crews, engagements
    from app.services import work as service_work

    crew_id = crews.create_crew("Human delivery", actor="mira")["id"]
    engagement = engagements.create_engagement(
        "Human engagement",
        actor="mira",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    crew_task = service_work.create_task(
        "Crew task",
        actor="mira",
        engagement_id=engagement,
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    private_task = service_work.create_task(
        "Private task",
        actor="mira",
        visibility="private",
    )["id"]
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    strong = _context(
        facade,
        subject=PolicySubject("mira", strong=True),
        namespace="atlas.workplace.human-read",
        read_as_human=True,
    )

    assert facade.get_task(crew_task, strong).engagement_id == engagement
    assert facade.get_task(private_task, strong).id == private_task


def test_idempotent_replay_rechecks_the_current_task_policy(fresh_db):
    from app.services import engagements
    from app.services import work as service_work

    standard = engagements.create_engagement("Standard replay", project_class="standard")["id"]
    regulated = engagements.create_engagement("Regulated replay", project_class="regulated")["id"]

    def deny_regulated_read(request: PolicyInput):
        if request.action == "work.task.read" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated work is closed.",))
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.regulated", deny_regulated_read),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)
    command = CreateTaskCommand(
        title="Replay task",
        engagement_id=standard,
        idempotency_key="replay-1",
    )
    context = _context(facade, project_type="standard")
    created = facade.create_task(command, context)
    service_work.update_task(created.id, engagement_id=regulated)

    with pytest.raises(PublicError) as raised:
        facade.create_task(command, context)

    assert raised.value.code == "POLICY_DENIED"


def test_public_read_serializes_policy_and_returned_relationship(fresh_db):
    from threading import Event, Thread

    from app.services import engagements
    from app.services import work as service_work

    standard = engagements.create_engagement("Standard read", project_class="standard")["id"]
    regulated = engagements.create_engagement("Regulated read", project_class="regulated")["id"]
    task = service_work.create_task("Serialized read", engagement_id=standard)["id"]
    policy_entered = Event()
    writer_attempted = Event()
    writer_done = Event()
    paused = {"value": False}

    def read_policy(request: PolicyInput):
        if request.action != "work.task.read":
            return None
        if request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated reads are closed.",))
        if not paused["value"]:
            paused["value"] = True
            policy_entered.set()
            assert writer_attempted.wait(5)
            assert writer_done.wait(5)
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.read", read_policy),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)

    def relink() -> None:
        assert policy_entered.wait(5)
        writer_attempted.set()
        service_work.update_task(task, engagement_id=regulated)
        writer_done.set()

    writer = Thread(target=relink)
    writer.start()
    result = facade.get_task(task, _context(facade, project_type="standard"))
    writer.join(5)

    assert result.engagement_id == standard
    assert writer_done.is_set()
    assert fresh_db.query_one("SELECT engagement_id FROM tasks WHERE id = ?", (task,)) == {
        "engagement_id": regulated
    }


def test_public_read_redacts_a_policy_denied_relationship(fresh_db):
    from app.services import engagements
    from app.services import work as service_work

    engagements.create_engagement("Public linked project")
    milestone = service_work.create_milestone(
        "Public denied milestone", project="Public linked project"
    )["id"]
    task = service_work.create_task("Public outer task", milestone_id=milestone)["id"]

    def deny_milestone(request: PolicyInput):
        if (
            request.action == "work.task.read"
            and request.resource.type == "milestone"
            and request.resource.id == str(milestone)
        ):
            return PolicyDecision(PolicyEffect.DENY, ("This milestone is closed.",))
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.link-policy", deny_milestone),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)

    viewed = facade.get_task(task, _context(facade, project_type="standard"))
    updated = facade.update_task(
        UpdateTaskCommand(task_id=task, title="Updated public outer task"),
        _context(facade, project_type="standard"),
    )

    assert viewed.id == task
    assert viewed.milestone_id is None
    assert updated.id == task
    assert updated.milestone_id is None


def test_public_update_policy_uses_target_engagement(fresh_db):
    from app.services import engagements
    from app.services import work as service_work

    standard = engagements.create_engagement("Standard", project_class="standard")["id"]
    regulated = engagements.create_engagement("Regulated", project_class="regulated")["id"]
    task = service_work.create_task("Move me", engagement_id=standard)["id"]

    def deny_regulated(request: PolicyInput):
        if request.action == "work.task.update" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated updates are closed.",))
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.target", deny_regulated),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)
    with pytest.raises(PublicError, match="policy denied") as raised:
        facade.update_task(
            UpdateTaskCommand(task_id=task, engagement_id=regulated),
            _context(facade, project_type="standard"),
        )
    assert raised.value.code == "POLICY_DENIED"


def test_public_create_with_initial_status_requires_update_policy(fresh_db):
    def deny_updates(request: PolicyInput):
        if request.action == "work.task.update":
            return PolicyDecision(PolicyEffect.DENY, ("Task updates are closed.",))
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="atlas.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(PolicyContribution("atlas.workplace.no-updates", deny_updates),),
            ),
        )
    )
    facade = WorkItems(registry.policy_engine)

    with pytest.raises(PublicError) as raised:
        facade.create_task(
            CreateTaskCommand(title="Already complete", status="done"),
            _context(facade),
        )

    assert raised.value.code == "POLICY_DENIED"
    assert fresh_db.query_one("SELECT id FROM tasks") is None


def test_public_task_policy_receives_the_requested_fields(fresh_db):
    observed: dict[str, dict] = {}

    def capture(request: PolicyInput):
        if request.action in ("work.task.create", "work.task.update"):
            observed[request.action] = dict(request.resource.attributes)
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="atlas.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(PolicyContribution("atlas.workplace.capture", capture),),
            ),
        )
    )
    facade = WorkItems(registry.policy_engine)
    created = facade.create_task(
        CreateTaskCommand(
            title="Requested title",
            description="Requested description",
            priority="high",
        ),
        _context(facade),
    )
    facade.update_task(
        UpdateTaskCommand(task_id=created.id, title="Changed title", priority="urgent"),
        _context(facade),
    )

    assert observed["work.task.create"]["title"] == "Requested title"
    assert observed["work.task.create"]["priority"] == "high"
    assert observed["work.task.update"]["title"] == "Changed title"
    assert observed["work.task.update"]["priority"] == "urgent"


def test_public_update_serializes_policy_decision_and_mutation(fresh_db):
    from app.services import work as service_work

    task = service_work.create_task("Serialized")["id"]
    observed = {"inside_write_transaction": False}

    def workplace_policy(request: PolicyInput):
        if request.action == "work.task.update":
            observed["inside_write_transaction"] = fresh_db._ambient.get() is not None
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.serialized", workplace_policy),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)

    updated = facade.update_task(
        UpdateTaskCommand(task_id=task, title="Policy-bound title"),
        _context(facade, project_type="standard"),
    )

    assert observed["inside_write_transaction"] is True
    assert updated.title == "Policy-bound title"


def test_public_update_policy_uses_target_milestone(fresh_db):
    from app.services import engagements, policy_context
    from app.services import work as service_work

    standard = engagements.create_engagement("Standard", project_class="standard")["id"]
    engagements.create_engagement("Regulated", project_class="regulated")
    regulated_milestone = service_work.create_milestone("Regulated gate", project="Regulated")["id"]
    task = service_work.create_task("Move me", engagement_id=standard)["id"]

    def deny_regulated(request: PolicyInput):
        if request.action == "work.task.update" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated updates are closed.",))
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.target", deny_regulated),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)

    with pytest.raises(PublicError, match="must belong to the same engagement"):
        facade.update_task(
            UpdateTaskCommand(task_id=task, milestone_id=regulated_milestone),
            _context(facade, project_type="standard"),
        )

    # One command can clear the old direct link and set the new milestone.
    # Policy evaluates that coherent final relationship before the write.
    with pytest.raises(PublicError, match="policy denied"):
        facade.update_task(
            UpdateTaskCommand(
                task_id=task,
                engagement_id=-1,
                milestone_id=regulated_milestone,
            ),
            _context(facade, project_type="standard"),
        )
    row = fresh_db.query_one("SELECT engagement_id, milestone_id FROM tasks WHERE id = ?", (task,))
    assert row == {"engagement_id": standard, "milestone_id": None}
    assert policy_context.existing("task", task)["project_type"] == "standard"


def test_public_update_policy_uses_milestone_when_no_direct_engagement(fresh_db):
    from app.services import engagements
    from app.services import work as service_work

    engagements.create_engagement("Regulated", project_class="regulated")
    regulated_milestone = service_work.create_milestone("Regulated gate", project="Regulated")["id"]
    task = service_work.create_task("Unlinked")["id"]

    def deny_regulated(request: PolicyInput):
        if request.action == "work.task.update" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated updates are closed.",))
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.target", deny_regulated),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)
    with pytest.raises(PublicError, match="policy denied"):
        facade.update_task(
            UpdateTaskCommand(task_id=task, milestone_id=regulated_milestone),
            _context(facade, project_type="standard"),
        )
    assert fresh_db.query_one("SELECT milestone_id FROM tasks WHERE id = ?", (task,)) == {
        "milestone_id": None
    }


def test_policy_approval_requirements_are_enforced_on_the_verdict(fresh_db):
    from app.services import review, users

    users.ensure_user("reviewer")
    proposal = review.propose_change(
        "task",
        "create",
        {"title": "approved task"},
        actor="agent",
        approver_groups=("delivery-managers",),
        approver_capabilities=("atlas.approve",),
    )
    with pytest.raises(PermissionError, match="configured workplace approver"):
        review.approve_change(
            proposal["id"],
            actor="reviewer",
            reviewer_groups=("delivery-managers",),
        )
    result = review.approve_change(
        proposal["id"],
        actor="reviewer",
        reviewer_groups=("delivery-managers",),
        reviewer_capabilities=("atlas.approve",),
    )
    assert result["status"] == "approved"
    assert fresh_db.query_one("SELECT title FROM tasks") == {"title": "approved task"}
    assert fresh_db.query_one(
        "SELECT reviewer_qualifications FROM pending_changes WHERE id = ?",
        (proposal["id"],),
    ) == {
        "reviewer_qualifications": (
            '{"matched_groups": ["delivery-managers"], "matched_capabilities": ["atlas.approve"]}'
        )
    }


def test_extension_review_preview_obeys_its_declared_audience(fresh_db):
    from app.services import review, scope

    proposal = review.propose_extension_invocation(
        "tool",
        {"tool": "atlas.workplace.private", "preview": {"count": 1}},
        {"tool": "atlas.workplace.private", "version": "1.0.0"},
        summary="Private Atlas action",
        actor="atlas-agent",
        requested_by="mira",
        review_visibility=scope.PRIVATE,
        review_owner="mira",
    )
    assert review.list_changes(viewer=scope.Viewer("other", True)) == []
    visible = review.list_changes(viewer=scope.Viewer("mira", True))
    assert [item["id"] for item in visible] == [proposal["id"]]
    assert visible[0]["payload"] == {
        "tool": "atlas.workplace.private",
        "preview": {"count": 1},
    }


def test_public_query_does_not_treat_a_forgeable_name_as_private_access(fresh_db):
    registry = ExtensionRegistry.build(())
    facade = WorkItems(registry.policy_engine)
    created = facade.create_task(
        CreateTaskCommand(title="private", visibility="private"),
        _context(facade, subject=PolicySubject("mira"), namespace="atlas.workplace.private"),
    )
    with pytest.raises(PublicError) as raised:
        facade.get_task(
            created.id,
            _context(facade, subject=PolicySubject("mira"), namespace="atlas.workplace.private"),
        )
    assert raised.value.code == "TASK_NOT_FOUND"


def test_event_delivery_retries_and_uses_event_id_as_the_receipt(fresh_db):
    calls: list[str] = []

    def subscriber(event, _context):
        calls.append(event.event_id)
        if len(calls) == 1:
            raise RuntimeError("temporary remote error")

    contribution = _event(
        "atlas.workplace.sync",
        subscriber,
        ("skein.task.created",),
    )
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    event_task = facade.create_task(CreateTaskCommand(title="delivery"), _context(facade))

    context = _event_context()
    assert dispatch_events((contribution,), context) == {
        "delivered": 0,
        "failed": 1,
        "dead": 0,
    }
    assert dispatch_events((contribution,), context) == {
        "delivered": 1,
        "failed": 0,
        "dead": 0,
    }
    assert dispatch_events((contribution,), context) == {
        "delivered": 0,
        "failed": 0,
        "dead": 0,
    }
    assert len(calls) == 2
    assert calls[0] == calls[1]
    delivery = fresh_db.query_one("SELECT * FROM extension_event_deliveries")
    assert delivery["event_id"] == calls[0]
    assert event_task.id > 0


def test_workspace_subscribers_do_not_receive_private_events(fresh_db):
    calls = []
    contribution = _event(
        "atlas.workplace.sync",
        lambda event, _context: calls.append(event),
        ("skein.task.created",),
    )
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    facade.create_task(
        CreateTaskCommand(title="private", visibility="private"),
        _context(facade, subject=PolicySubject("mira")),
    )
    assert dispatch_events((contribution,), _event_context())["delivered"] == 1
    assert calls == []


def test_each_event_subscriber_has_its_own_retry_budget(fresh_db):
    strict_calls: list[str] = []
    tolerant_calls: list[str] = []

    def strict(event, _context):
        strict_calls.append(event.event_id)
        raise RuntimeError("permanent")

    def tolerant(event, _context):
        tolerant_calls.append(event.event_id)
        if len(tolerant_calls) == 1:
            raise RuntimeError("temporary")

    contributions = (
        _event(
            "atlas.workplace.strict",
            strict,
            ("skein.task.created",),
            max_attempts=1,
        ),
        _event(
            "atlas.workplace.tolerant",
            tolerant,
            ("skein.task.created",),
            max_attempts=3,
        ),
    )
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    facade.create_task(
        CreateTaskCommand(title="delivery"),
        _context(facade),
    )
    context = _event_context()
    assert dispatch_events(contributions, context) == {
        "delivered": 0,
        "failed": 1,
        "dead": 0,
    }
    assert dispatch_events(contributions, context) == {
        "delivered": 0,
        "failed": 0,
        "dead": 1,
    }
    assert len(strict_calls) == 1
    assert len(tolerant_calls) == 2
    attempts = fresh_db.query(
        "SELECT subscriber, attempts, status FROM extension_event_attempts ORDER BY subscriber"
    )
    assert attempts == [{"subscriber": "atlas.workplace.strict", "attempts": 1, "status": "dead"}]


def _emit_task_events(*task_ids: int) -> None:
    from app import db
    from app.public.events import EventActor, ResourceReference, _emit_event

    with db.transaction():
        for task_id in task_ids:
            _emit_event(
                "skein.task.updated",
                actor=EventActor(name="probe", kind="service"),
                origin="probe",
                resource=ResourceReference(type="task", id=str(task_id)),
            )


def test_a_failed_event_waits_longer_before_each_try(fresh_db, pin_now):
    """With one minute between five tries, a remote that restarts for five
    minutes loses the event."""
    from app import db

    minute = 0
    tried: list[int] = []

    def down(_event, _context):
        tried.append(minute)
        raise RuntimeError("the remote is down")

    contribution = _event("atlas.workplace.sync", down, ("skein.task.updated",))
    start = pin_now(db, datetime(2026, 9, 7, 10, 0, tzinfo=UTC))
    _emit_task_events(1)
    context = _event_context()
    dead = 0
    for minute in range(120):
        pin_now(db, start + timedelta(minutes=minute))
        dead += dispatch_events((contribution,), context)["dead"]
    assert tried == [0, 1, 5, 21, 85]
    assert dead == 1
    assert fresh_db.query_one("SELECT status FROM extension_outbox") == {"status": "dead"}


def test_the_wait_between_tries_stops_growing(fresh_db, pin_now):
    """max_attempts accepts 100. Without a ceiling, the eleventh try is 240 days
    after the first one, and retention deletes the event at 90 days."""
    from app import db

    tried: list[int] = []
    hour = 0

    def down(_event, _context):
        tried.append(hour)
        raise RuntimeError("the remote is down")

    contribution = _event("atlas.workplace.sync", down, ("skein.task.updated",), max_attempts=100)
    start = pin_now(db, datetime(2026, 9, 7, 10, 0, tzinfo=UTC))
    _emit_task_events(1)
    context = _event_context()
    for hour in range(0, 40, 2):
        pin_now(db, start + timedelta(hours=hour))
        dispatch_events((contribution,), context)
    assert tried == list(range(0, 40, 2))


def test_a_later_event_of_one_task_waits_for_the_earlier_one(fresh_db, pin_now):
    """The wait makes room for a newer event. Delivered first, it leaves the
    remote on the older state when the retry lands."""
    from app import db

    down = True
    slow_seen: list[tuple[str, int]] = []
    healthy_seen: list[str] = []
    seq = {}

    def slow(event, _context):
        if down and event.resource.id == "1":
            raise RuntimeError("the remote refuses task 1")
        slow_seen.append((event.resource.id, seq[event.event_id]))

    contributions = (
        _event("atlas.workplace.slow", slow, ("skein.task.updated",)),
        _event(
            "atlas.workplace.healthy",
            lambda event, _context: healthy_seen.append(event.resource.id),
            ("skein.task.updated",),
        ),
    )
    start = pin_now(db, datetime(2026, 9, 7, 10, 0, tzinfo=UTC))
    _emit_task_events(1, 1, 2)
    seq.update(
        (row["event_id"], n)
        for n, row in enumerate(
            fresh_db.query("SELECT event_id FROM extension_outbox ORDER BY seq")
        )
    )
    context = _event_context()
    # the second event of task 1 waits, and it is not a failure
    assert dispatch_events(contributions, context) == {"delivered": 1, "failed": 1, "dead": 0}
    assert slow_seen == [("2", 2)]
    assert healthy_seen == ["1", "1", "2"]
    dispatch_events(contributions, context)
    down = False
    pin_now(db, start + timedelta(minutes=2))
    assert dispatch_events(contributions, context) == {"delivered": 0, "failed": 0, "dead": 0}
    pin_now(db, start + timedelta(minutes=5))
    assert dispatch_events(contributions, context) == {"delivered": 2, "failed": 0, "dead": 0}
    assert slow_seen == [("2", 2), ("1", 0), ("1", 1)]
    assert healthy_seen == ["1", "1", "2"]


def test_a_dead_event_releases_the_next_one_of_its_task(fresh_db):
    seen: list[str] = []

    def refuse_first(event, _context):
        seen.append(event.event_id)
        if len(seen) == 1:
            raise RuntimeError("permanent")

    contribution = _event(
        "atlas.workplace.sync", refuse_first, ("skein.task.updated",), max_attempts=1
    )
    _emit_task_events(1, 1)
    counts = dispatch_events((contribution,), _event_context())
    assert counts == {"delivered": 1, "failed": 0, "dead": 1}
    assert len(set(seen)) == 2


def test_a_subscriber_that_drops_an_event_type_leaves_nothing_open(fresh_db):
    """The next run settles the event, and its attempt row stays until
    retention. Counted, it keeps the job red for 90 days."""
    from app.public.events import open_deliveries

    def down(_event, _context):
        raise RuntimeError("the remote is down")

    before = _event("atlas.workplace.sync", down, ("skein.task.updated",))
    after = _event("atlas.workplace.sync", down, ("skein.task.created",))
    _emit_task_events(1)
    dispatch_events((before,), _event_context())
    assert open_deliveries((before,)) == {"waiting": 1, "dead_last_day": 0}
    assert dispatch_events((after,), _event_context())["delivered"] == 1
    assert open_deliveries((after,)) == {"waiting": 0, "dead_last_day": 0}


def test_waiting_events_do_not_hold_back_a_healthy_subscriber(fresh_db):
    """The dispatcher reads the oldest pending rows. Rows that wait, and rows
    behind them, must not use up the limit of one run."""
    seen: list[str] = []

    def down(_event, _context):
        raise RuntimeError("the remote is down")

    contributions = (
        _event("atlas.workplace.down", down, ("skein.task.updated",)),
        _event(
            "atlas.workplace.healthy",
            lambda event, _context: seen.append(event.resource.id),
            ("skein.task.updated",),
        ),
    )
    context = _event_context()
    _emit_task_events(1, 1, 1, 2)
    for _ in range(3):
        dispatch_events(contributions, context, limit=2)
    _emit_task_events(3)
    dispatch_events(contributions, context, limit=2)
    assert seen == ["1", "1", "1", "2", "3"]


def test_event_policy_denial_stops_the_handler_before_external_effects(fresh_db):
    calls: list[str] = []

    def deny_event(request: PolicyInput):
        if request.action == "atlas.events.deliver":
            return PolicyDecision(PolicyEffect.DENY, ("Delivery is paused.",))
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="atlas.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(PolicyContribution("atlas.workplace.event-policy", deny_event),),
                service_identities=(
                    ServiceIdentityContribution(
                        "atlas.workplace.event-identity",
                        "atlas-events",
                    ),
                ),
            ),
        )
    )
    facade = WorkItems(registry.policy_engine)
    facade.create_task(
        CreateTaskCommand(title="delivery"),
        _context(facade),
    )
    contribution = _event(
        "atlas.workplace.delivery",
        lambda event, _context: calls.append(event.event_id),
        ("skein.task.created",),
    )
    result = dispatch_events(
        (contribution,),
        EventExecutionContext(
            registry.policy_engine,
            WorkItems(registry.policy_engine),
            registry.service_subject,
        ),
    )
    assert result == {"delivered": 0, "failed": 0, "dead": 1}
    assert calls == []
    assert fresh_db.query_one("SELECT last_error_code FROM extension_outbox") == {
        "last_error_code": "POLICY_DENIED"
    }


def test_event_policy_receives_the_task_project_type(fresh_db):
    from app.services import engagements

    observed: list[str] = []
    calls: list[str] = []

    def deny_regulated_event(request: PolicyInput):
        if request.action == "atlas.events.deliver":
            observed.append(request.resource.project_type)
            if request.resource.project_type == "regulated":
                return PolicyDecision(PolicyEffect.DENY, ("Regulated delivery is closed.",))
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="atlas.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(
                    PolicyContribution(
                        "atlas.workplace.regulated-events",
                        deny_regulated_event,
                    ),
                ),
                service_identities=(
                    ServiceIdentityContribution(
                        "atlas.workplace.event-identity",
                        "atlas-events",
                    ),
                ),
            ),
        )
    )
    engagement = engagements.create_engagement(
        "Regulated event project",
        project_class="regulated",
    )["id"]
    facade = WorkItems(registry.policy_engine)
    facade.create_task(
        CreateTaskCommand(title="Regulated event", engagement_id=engagement),
        _context(facade),
    )
    contribution = _event(
        "atlas.workplace.delivery",
        lambda event, _context: calls.append(event.event_id),
        ("skein.task.created",),
    )

    result = dispatch_events(
        (contribution,),
        EventExecutionContext(
            registry.policy_engine,
            WorkItems(registry.policy_engine),
            registry.service_subject,
        ),
    )

    assert result == {"delivered": 0, "failed": 0, "dead": 1}
    assert observed == ["regulated"]
    assert calls == []


def test_write_event_timeout_is_terminal_completion_unknown(fresh_db):
    calls: list[str] = []

    def slow(event, _context):
        time.sleep(0.05)
        calls.append(event.event_id)

    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    facade.create_task(
        CreateTaskCommand(title="delivery"),
        _context(facade),
    )
    contribution = _event(
        "atlas.workplace.slow",
        slow,
        ("skein.task.created",),
        timeout_seconds=0.01,
    )
    assert dispatch_events((contribution,), _event_context()) == {
        "delivered": 0,
        "failed": 0,
        "dead": 1,
    }
    time.sleep(0.06)
    assert len(calls) == 1
    assert fresh_db.query_one("SELECT last_error_code FROM extension_outbox") == {
        "last_error_code": "COMPLETION_UNKNOWN"
    }


def test_async_event_handlers_are_rejected_before_startup():
    async def subscriber(_event, _context):
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        service_identities=(
            ServiceIdentityContribution(
                "atlas.workplace.event-identity",
                "atlas-events",
            ),
        ),
        events=(
            _event(
                "atlas.workplace.async-event",
                subscriber,
                ("skein.task.created",),
            ),
        ),
    )
    with pytest.raises(ExtensionValidationError, match="synchronous handler"):
        ExtensionRegistry.build((module,))


def test_extension_store_owns_its_schema_and_migrations(fresh_db, tmp_path):
    store = ExtensionStore("atlas")
    migrations = (
        ExtensionMigration(
            1,
            "create-links",
            (
                "CREATE TABLE work_links"
                " (skein_task_id INTEGER PRIMARY KEY, external_id TEXT NOT NULL UNIQUE)",
            ),
        ),
        ExtensionMigration(
            2,
            "add-classification",
            ("ALTER TABLE work_links ADD COLUMN classification TEXT NOT NULL DEFAULT ''",),
        ),
    )
    store.migrate(migrations)
    store.migrate(migrations)
    store.execute(
        "INSERT INTO work_links (skein_task_id, external_id, classification) VALUES (?, ?, ?)",
        (41, "ATLAS-9", "internal"),
    )
    assert store.query_one("SELECT * FROM work_links WHERE skein_task_id = ?", (41,)) == {
        "skein_task_id": 41,
        "external_id": "ATLAS-9",
        "classification": "internal",
    }
    versions = store.query("SELECT version, name FROM extension_schema_version ORDER BY version")
    assert versions == [
        {"version": 1, "name": "create-links"},
        {"version": 2, "name": "add-classification"},
    ]
    assert (
        # the extension's table lives in ITS OWN schema; the core schema
        # must not carry it
        fresh_db.query_one(
            "SELECT 1 AS present FROM information_schema.tables"
            " WHERE table_schema = 'public' AND table_name = 'work_links'"
        )
        is None
    )
    changed = (
        replace(migrations[0], statements=("CREATE TABLE different (id INTEGER)",)),
        migrations[1],
    )
    with pytest.raises(ValueError, match="changed its statements"):
        store.migrate(changed)


@pytest.mark.parametrize(("configured", "expected_ms"), [("0", 0), ("1s", 1000)])
def test_extension_migration_keeps_operator_lock_wait(
    fresh_db, monkeypatch, configured, expected_ms
):
    from threading import Event, Thread

    from app import db

    store = ExtensionStore("migration_wait")
    database = db.query_row("SELECT current_database() AS name")["name"]
    db.execute(f"ALTER DATABASE \"{database}\" SET lock_timeout = '{configured}'")
    db.close_pool()
    monkeypatch.setattr(db, "TRANSACTION_LOCK_TIMEOUT", "50ms")
    held, attempted, release, done = Event(), Event(), Event(), Event()
    errors = []
    original_lock = db.name_lock

    def name_lock(namespace, name):
        if held.is_set() and namespace == db.LOCK_SCHEMA and name == store.schema:
            attempted.set()
        return original_lock(namespace, name)

    monkeypatch.setattr(db, "name_lock", name_lock)

    def hold():
        with db.transaction():
            db.ensure_owned_schema(store.schema)
            held.set()
            assert release.wait(5)

    def migrate():
        try:
            store.migrate(
                (
                    ExtensionMigration(
                        1,
                        "capture-limit",
                        (
                            "CREATE TABLE migration_limit (ms integer)",
                            "INSERT INTO migration_limit SELECT setting::int"
                            " FROM pg_settings WHERE name = 'lock_timeout'",
                        ),
                    ),
                )
            )
        except Exception as exc:
            errors.append(exc)
        finally:
            done.set()

    holder, migrator = Thread(target=hold), Thread(target=migrate)
    try:
        holder.start()
        assert held.wait(3)
        migrator.start()
        assert attempted.wait(3)
        assert not done.wait(0.2), "the runtime lock budget aborted a migration"
    finally:
        release.set()
        holder.join(5)
        if migrator.ident is not None:
            migrator.join(5)
        db.execute(f'ALTER DATABASE "{database}" RESET lock_timeout')
        db.close_pool()
    assert not errors
    assert not holder.is_alive() and not migrator.is_alive()
    assert store.query_one("SELECT ms FROM migration_limit") == {"ms": expected_ms}


def test_an_extension_store_can_never_name_a_core_schema(fresh_db):
    """The `ext_` prefix is the whole protection: an extension is free to call
    itself `public` or `private`, and neither can reach the core schema or the
    1:1 notes. A name with no leading letter is refused outright, because it
    would not be a legal identifier to quote."""
    from app import config
    from app.extensions.data import schema_for

    assert schema_for("public") != "public"
    assert schema_for("private") != config.PRIVATE_SCHEMA
    assert schema_for("atlas.data-archive") == "ext_atlas_data_archive"
    for bad in ("", "  ", "1atlas", "-atlas"):
        with pytest.raises(ValueError, match="starts with a letter"):
            ExtensionStore(bad)
    with pytest.raises(ValueError, match="63 bytes or fewer"):
        ExtensionStore("a" * 60)


def test_extension_store_schema_collisions_are_refused_before_migration(fresh_db):
    first = ExtensionStore("atlas.data-archive")
    second = ExtensionStore("atlas-data.archive")
    modules = (
        SkeinModule(
            module_id="atlas.one",
            version="1.0.0",
            extension_api="1.0",
            minimum_core="0.2.0",
            maximum_core_exclusive="0.7.0",
            migrations=(MigrationContribution("atlas.one.data", first, ()),),
        ),
        SkeinModule(
            module_id="atlas.two",
            version="1.0.0",
            extension_api="1.0",
            minimum_core="0.2.0",
            maximum_core_exclusive="0.7.0",
            migrations=(MigrationContribution("atlas.two.data", second, ()),),
        ),
    )
    with pytest.raises(ExtensionValidationError, match="map to the same schema"):
        ExtensionRegistry.build(modules)


def test_an_extension_stores_unqualified_names_stay_in_its_own_schema(fresh_db):
    """search_path keeps an extension's unqualified names in its own schema:
    an extension writing `users` gets ITS OWN users table, never the roster.
    The limit: SQL that spells out `public.users` still reaches core, exactly
    as an in-process module can open any file the process can."""
    import psycopg

    store = ExtensionStore("atlas")
    store.migrate(
        (ExtensionMigration(1, "create-links", ("CREATE TABLE work_links (id bigint)",)),)
    )
    # the core roster exists, and is NOT what an unqualified name finds
    fresh_db.execute(
        "INSERT INTO users (name, kind, created_at) VALUES (?, ?, ?)",
        ("mira", "human", fresh_db.now()),
    )
    with pytest.raises(psycopg.errors.UndefinedTable):
        store.query("SELECT name FROM users")

    # and the scoping must not cost the store its own tables
    store.execute("INSERT INTO work_links (id) VALUES (1)")
    assert store.query_one("SELECT id FROM work_links") == {"id": 1}


def test_a_route_grant_does_not_outlive_its_response(fresh_db):
    """A route declares no deadline, so the request teardown is the only thing
    that ends its authority. A thread the handler spawned would otherwise keep
    writing core rows under the route's provenance after the response."""
    held: dict[str, object] = {}
    router = APIRouter(prefix="/api/extensions/atlas.workplace")

    @router.post("/sync")
    def sync(services: ExtensionRouteServicesDep):
        context = services.command_context(project_type="standard")
        held["services"] = services
        held["context"] = context
        task = services.work_items.create_task(
            CreateTaskCommand(title="Written during the request"), context
        )
        return {"task_id": task.id}

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        routes=(
            RouteContribution(
                "atlas.workplace.routes",
                router,
                (
                    RouteOperationContribution(
                        "POST",
                        "/api/extensions/atlas.workplace/sync",
                        "atlas.integration.sync",
                        PolicyResource("atlas"),
                        "write",
                        "high",
                    ),
                ),
            ),
        ),
    )
    settings = replace(AppSettings.from_config(), scheduler_enabled=False)
    with TestClient(create_app(settings, (module,)), headers={"X-User": "tester"}) as client:
        assert client.post("/api/extensions/atlas.workplace/sync").status_code == 200

    for late_call in (
        lambda: held["services"].command_context(),
        lambda: held["services"].work_items.create_task(
            CreateTaskCommand(title="Written after the response"), held["context"]
        ),
    ):
        with pytest.raises(PublicError) as raised:
            late_call()
        assert raised.value.code == "EXECUTION_CONTEXT_CLOSED"

    titles = [row["title"] for row in fresh_db.query("SELECT title FROM tasks")]
    assert titles == ["Written during the request"]


def test_composition_applies_extension_migrations_before_routes(fresh_db, tmp_path):
    store = ExtensionStore("atlas")
    router = APIRouter(prefix="/api/extensions/atlas.workplace")

    @router.get("/links")
    def links():
        return store.query("SELECT external_id FROM work_links")

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        migrations=(
            MigrationContribution(
                "atlas.workplace.data",
                store,
                (
                    ExtensionMigration(
                        1,
                        "create-links",
                        ("CREATE TABLE work_links (external_id TEXT NOT NULL)",),
                    ),
                ),
            ),
        ),
        routes=(
            RouteContribution(
                "atlas.workplace.routes",
                router,
                (
                    RouteOperationContribution(
                        "GET",
                        "/api/extensions/atlas.workplace/links",
                        "atlas.links.read",
                        PolicyResource("atlas-link"),
                        "read",
                        "low",
                    ),
                ),
            ),
        ),
    )
    settings = replace(AppSettings.from_config(), scheduler_enabled=False)
    with TestClient(create_app(settings, (module,)), headers={"X-User": "tester"}) as client:
        assert client.get("/api/extensions/atlas.workplace/links").json() == []


def test_invalid_event_and_migration_contracts_are_rejected(tmp_path):
    store = ExtensionStore("atlas")
    with pytest.raises(ExtensionValidationError, match="event type"):
        ExtensionRegistry.build(
            (
                SkeinModule(
                    module_id="atlas.workplace",
                    version="1.0.0",
                    extension_api="1.0",
                    minimum_core="0.2.0",
                    maximum_core_exclusive="0.7.0",
                    events=(
                        _event(
                            "atlas.workplace.empty",
                            lambda _event, _context: None,
                            (),
                        ),
                    ),
                ),
            )
        )
    with pytest.raises(ExtensionValidationError, match="ascending versions"):
        ExtensionRegistry.build(
            (
                SkeinModule(
                    module_id="atlas.workplace",
                    version="1.0.0",
                    extension_api="1.0",
                    minimum_core="0.2.0",
                    maximum_core_exclusive="0.7.0",
                    migrations=(
                        MigrationContribution(
                            "atlas.workplace.data",
                            store,
                            (
                                ExtensionMigration(2, "second", ("SELECT 1",)),
                                ExtensionMigration(1, "first", ("SELECT 1",)),
                            ),
                        ),
                    ),
                ),
            )
        )


def test_a_timed_out_subscriber_cannot_write_after_its_dead_delivery(fresh_db):
    """The old executor left the subscriber's WorkItems live past the
    deadline, so the handler created a core task AFTER its delivery was
    terminally marked COMPLETION_UNKNOWN. The owner-dispatch facade closes
    at the deadline and the late command must fail."""
    import threading

    outcome: dict[str, object] = {}
    finished = threading.Event()

    def late_writer(event, context):
        time.sleep(0.15)
        try:
            context.work_items.create_task(
                CreateTaskCommand(title="late event write"),
                context.command_context(),
            )
            outcome["late_write"] = "landed"
        except PublicError as exc:
            outcome["late_write"] = exc.code
        finally:
            finished.set()

    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    facade.create_task(CreateTaskCommand(title="delivery"), _context(facade))
    contribution = _event(
        "atlas.workplace.late",
        late_writer,
        ("skein.task.created",),
        timeout_seconds=0.02,
    )
    assert dispatch_events((contribution,), _event_context()) == {
        "delivered": 0,
        "failed": 0,
        "dead": 1,
    }
    assert finished.wait(2)
    assert outcome["late_write"] == "EXECUTION_CONTEXT_CLOSED"
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'late event write'") is None


def test_same_second_events_deliver_in_emission_order(fresh_db):
    """db.now() carries one-second precision, and the dispatcher ordered
    equal-second rows by random event UUID - a task's update reached the
    subscriber before its creation for roughly half of all pairs."""
    from app import db
    from app.public.events import EventActor, ResourceReference, _emit_event

    actor = EventActor(name="probe", kind="service")
    with db.transaction():
        for task_id in range(1, 31):
            _emit_event(
                "skein.task.created",
                actor=actor,
                origin="probe",
                resource=ResourceReference(type="task", id=str(task_id)),
            )
            _emit_event(
                "skein.task.updated",
                actor=actor,
                origin="probe",
                resource=ResourceReference(type="task", id=str(task_id)),
            )

    seen: list[tuple[str, str]] = []
    contribution = _event(
        "atlas.workplace.order",
        lambda event, _context: seen.append((event.resource.id, event.event_type)),
        ("skein.task.created", "skein.task.updated"),
        effect="read",
    )
    assert dispatch_events((contribution,), _event_context()) == {
        "delivered": 60,
        "failed": 0,
        "dead": 0,
    }
    for task_id in range(1, 31):
        pair = [event_type for rid, event_type in seen if rid == str(task_id)]
        assert pair == ["skein.task.created", "skein.task.updated"]


def test_events_survive_a_composition_with_no_subscribers(fresh_db):
    """Dispatching with zero composed subscribers marked every pending row
    delivered, so disabling an extension during an upgrade consumed its
    backlog for good."""
    from app import db
    from app.public.events import EventActor, ResourceReference, _emit_event

    with db.transaction():
        _emit_event(
            "skein.task.updated",
            actor=EventActor(name="probe", kind="service"),
            origin="probe",
            resource=ResourceReference(type="task", id="1"),
        )
    assert dispatch_events((), _event_context()) == {"delivered": 0, "failed": 0, "dead": 0}
    assert fresh_db.query_one("SELECT status FROM extension_outbox")["status"] == "pending"

    calls: list[str] = []
    contribution = _event(
        "atlas.workplace.reenabled",
        lambda event, _context: calls.append(event.event_id),
        ("skein.task.updated",),
        effect="read",
    )
    assert dispatch_events((contribution,), _event_context())["delivered"] == 1
    assert len(calls) == 1


def test_a_declared_extension_store_joins_the_database_recovery_unit(fresh_db, tmp_path):
    import shutil
    import subprocess

    from app.services import admin

    restore = shutil.which("pg_restore")
    assert restore
    store = ExtensionStore("atlas")
    skipped = ExtensionStore("cache", include_in_backup=False)
    for owned in (store, skipped):
        owned.migrate((ExtensionMigration(1, "create-links", ("CREATE TABLE links (id INT)",)),))
    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        migrations=(
            MigrationContribution("atlas.workplace.data", store, ()),
            MigrationContribution("atlas.workplace.cache", skipped, ()),
        ),
    )
    settings = replace(AppSettings.from_config(), scheduler_enabled=False)
    with TestClient(create_app(settings, (module,)), headers={"X-User": "tester"}):
        result = admin.backup()

    listing = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [restore, "--list", result["database_path"]],
        env=admin._pg_env(),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert f" {store.schema} " in listing
    assert f" {skipped.schema} " not in listing
    assert result["extension_paths"] == []


def test_database_retention_leaves_legacy_extension_dumps_alone(fresh_db, tmp_path, monkeypatch):
    from app.services import admin

    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setenv("SKEIN_BACKUP_DIR", str(backups))
    neighbour = backups / "extension-acme.workplace.cache-2000-01-01.dump"
    neighbour.write_bytes(b"")
    overlapping = backups / "extension-atlas.workplace.data-archive-2000-01-01.dump"
    overlapping.write_bytes(b"")

    store = ExtensionStore("atlas")
    store.migrate((ExtensionMigration(1, "create-links", ("CREATE TABLE links (id INT)",)),))
    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        migrations=(MigrationContribution("atlas.workplace.data", store, ()),),
    )
    settings = replace(AppSettings.from_config(), scheduler_enabled=False)
    with TestClient(create_app(settings, (module,)), headers={"X-User": "tester"}):
        result = admin.backup(keep=1)

    assert Path(result["database_path"]).exists()
    assert result["extension_paths"] == []
    assert neighbour.exists()
    assert overlapping.exists()


def test_a_domain_write_carries_the_declared_operation_risk(fresh_db):
    """A route declares what it does. Before this the domain decision always
    read effect "none" and risk "low", so a workplace rule keyed on risk never
    fired on the write it meant to gate."""
    seen: list[tuple[str, str]] = []
    router = APIRouter(prefix="/api/extensions/atlas.workplace")

    @router.post("/sync")
    def sync(services: ExtensionRouteServicesDep):
        services.work_items.create_task(
            CreateTaskCommand(title="Imported"), services.command_context()
        )
        return {"ok": True}

    @dataclass(frozen=True)
    class Recorder:
        skein_policy_actions: tuple[str, ...] = ("work.task.create",)

        def __call__(self, request: PolicyInput):
            seen.append((request.tool_effect, request.tool_risk))
            return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.recorder", Recorder()),),
        routes=(
            RouteContribution(
                "atlas.workplace.routes",
                router,
                (
                    RouteOperationContribution(
                        "POST",
                        "/api/extensions/atlas.workplace/sync",
                        "atlas.integration.sync",
                        PolicyResource("atlas"),
                        "write",
                        "high",
                    ),
                ),
            ),
        ),
    )
    settings = replace(AppSettings.from_config(), scheduler_enabled=False)
    with TestClient(create_app(settings, (module,)), headers={"X-User": "tester"}) as client:
        assert client.post("/api/extensions/atlas.workplace/sync").status_code == 200

    assert seen == [("write", "high")]


def test_an_unattended_integration_queues_its_held_write_for_approval(fresh_db):
    """A route answered 409 and a job answered POLICY_REVIEW_UNSUPPORTED, and
    neither left anything for a reviewer: an unattended sync could be stopped
    by policy but never sent to a human."""
    from app.services import users

    users.ensure_user("manager")
    router = APIRouter(prefix="/api/extensions/atlas.workplace")

    @router.post("/sync")
    def sync(services: ExtensionRouteServicesDep):
        services.work_items.create_task(
            CreateTaskCommand(title="Imported from Atlas"),
            services.command_context(project_type="regulated"),
        )
        return {"ok": True}

    @dataclass(frozen=True)
    class NeedsManager:
        skein_policy_actions: tuple[str, ...] = ("work.task.create",)

        def __call__(self, request: PolicyInput):
            if request.resource.attributes.get("project_type") == "regulated":
                return PolicyDecision(
                    PolicyEffect.REVIEW,
                    ("A delivery manager must approve a regulated import.",),
                )
            return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.needs-manager", NeedsManager()),),
        routes=(
            RouteContribution(
                "atlas.workplace.routes",
                router,
                (
                    RouteOperationContribution(
                        "POST",
                        "/api/extensions/atlas.workplace/sync",
                        "atlas.integration.sync",
                        PolicyResource("atlas"),
                        "write",
                        "high",
                    ),
                ),
            ),
        ),
    )
    settings = replace(AppSettings.from_config(), scheduler_enabled=False)
    app = create_app(settings, (module,))
    with TestClient(app, headers={"X-User": "tester"}) as client:
        held = client.post("/api/extensions/atlas.workplace/sync")
        assert held.status_code == 409
        assert held.json()["code"] == "REVIEW_REQUIRED"
        review_id = held.json()["review_id"]
        assert review_id > 0
        assert fresh_db.query_one("SELECT 1 AS present FROM tasks") is None

        pending = client.get("/api/review?status=pending").json()
        assert [row["id"] for row in pending] == [review_id]

        approved = client.post(f"/api/review/{review_id}/approve", json={"note": "checked"})
        assert approved.status_code == 200

    row = fresh_db.query_one("SELECT title, origin, created_by FROM tasks")
    assert row["title"] == "Imported from Atlas"
    # the integration stays the author; the reviewer is recorded on the change
    assert row["origin"] == "extension:atlas.workplace.routes"
    verdict = fresh_db.query_one(
        "SELECT reviewed_by, status FROM pending_changes WHERE id = ?", (review_id,)
    )
    assert verdict["status"] == "approved"
    assert verdict["reviewed_by"] == "tester"


def test_a_rejected_held_write_never_lands(fresh_db):
    from app.services import review as review_service

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        service_identities=(
            ServiceIdentityContribution("atlas.workplace.sync-identity", "atlas-sync"),
        ),
        policies=(
            PolicyContribution(
                "atlas.workplace.hold",
                lambda request: (
                    PolicyDecision(PolicyEffect.REVIEW, ("Held.",))
                    if request.action == "work.task.create"
                    else None
                ),
            ),
        ),
    )
    registry = ExtensionRegistry.build((module,))
    facade = WorkItems(registry.policy_engine)
    with pytest.raises(PublicError) as raised:
        facade.create_task(CreateTaskCommand(title="held"), _context(facade))

    assert raised.value.review_id > 0
    review_service.reject_change(
        raised.value.review_id,
        "not this quarter",
        actor="manager",
        policy_registry=registry,
    )

    assert fresh_db.query_one("SELECT 1 AS present FROM tasks") is None


def test_a_blocker_is_a_blocker_not_a_task(fresh_db):
    """The spike's remote carried impediments, and the only public command was
    create_task, so the sync filed them as tasks: the wrong entity, chosen
    because it was the only one offered."""
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    context = _context(facade)

    view = facade.create_blocker(
        CreateBlockerCommand(
            title="Vendor certificate has not arrived",
            detail="Blocks the payments cutover",
            impact="high",
            idempotency_key="meridian:MER-2",
        ),
        context,
    )

    assert view.title == "Vendor certificate has not arrived"
    assert view.impact == "high"
    assert view.status == "open"
    assert view.origin == "extension:atlas.workplace.sync"
    assert fresh_db.query_one("SELECT 1 AS present FROM tasks") is None

    # the key protects the second sync of the same remote item
    again = facade.create_blocker(
        CreateBlockerCommand(title="Different title", idempotency_key="meridian:MER-2"),
        context,
    )
    assert again.id == view.id
    assert len(fresh_db.query("SELECT id FROM blockers")) == 1


def test_a_blocker_command_emits_its_own_events(fresh_db):
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    context = _context(facade)

    view = facade.create_blocker(CreateBlockerCommand(title="Held at customs"), context)
    facade.update_blocker(
        UpdateBlockerCommand(blocker_id=view.id, status="resolved", resolution="cleared"),
        context,
    )

    events = fresh_db.query("SELECT event_type, payload FROM extension_outbox ORDER BY seq")
    assert [row["event_type"] for row in events] == [
        "skein.blocker.created",
        "skein.blocker.updated",
    ]
    # the envelope names fields, never the blocker's own words
    assert "Held at customs" not in events[0]["payload"]
    assert facade.get_blocker(view.id, context).status == "resolved"


def test_a_blocker_update_cannot_set_the_escalation_state(fresh_db):
    """Escalation is the scheduled sweep's decision. A caller that could set
    it would move the escalation clock the sweep owns."""
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    context = _context(facade)
    view = facade.create_blocker(CreateBlockerCommand(title="Waiting on legal"), context)

    with pytest.raises(PublicError) as raised:
        facade.update_blocker(UpdateBlockerCommand(blocker_id=view.id, status="escalated"), context)

    assert raised.value.code == "BLOCKER_UPDATE_REJECTED"
    assert facade.get_blocker(view.id, context).status == "open"


def test_a_held_blocker_write_resumes_on_approval(fresh_db):
    from app.services import review as review_service

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        service_identities=(
            ServiceIdentityContribution("atlas.workplace.sync-identity", "atlas-sync"),
        ),
        policies=(
            PolicyContribution(
                "atlas.workplace.hold",
                lambda request: (
                    PolicyDecision(PolicyEffect.REVIEW, ("Held.",))
                    if request.action == "work.blocker.create"
                    else None
                ),
            ),
        ),
    )
    registry = ExtensionRegistry.build((module,))
    facade = WorkItems(registry.policy_engine)

    with pytest.raises(PublicError) as raised:
        facade.create_blocker(CreateBlockerCommand(title="Regulated impediment"), _context(facade))
    assert raised.value.code == "REVIEW_REQUIRED"
    assert fresh_db.query_one("SELECT 1 AS present FROM blockers") is None

    review_service.approve_change(
        raised.value.review_id,
        actor="manager",
        policy_registry=registry,
        extension_executor=lambda invocation, change_id: _execute_reviewed_command(
            invocation, registry
        ),
    )

    row = fresh_db.query_one("SELECT title, origin FROM blockers")
    assert row["title"] == "Regulated impediment"
    assert row["origin"] == "extension:atlas.workplace.sync"


def test_a_promise_command_carries_its_own_vocabulary(fresh_db):
    """A promise has a direction, an audience, and a settlement status that no
    other entity has. Filing one as a task loses all three."""
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    context = _context(facade)

    view = facade.create_promise(
        CreatePromiseCommand(
            promise="Certificate delivered before the cutover",
            to_whom="Northwind",
            audience="external",
            direction="received",
            idempotency_key="meridian:MER-9",
        ),
        context,
    )

    assert view.direction == "received"
    assert view.audience == "external"
    assert view.status == "open"
    assert view.origin == "extension:atlas.workplace.sync"

    settled = facade.update_promise(
        UpdatePromiseCommand(promise_id=view.id, status="kept"), context
    )
    assert settled.status == "kept"
    assert facade.get_promise(view.id, context).status == "kept"

    events = fresh_db.query("SELECT event_type, payload FROM extension_outbox ORDER BY seq")
    assert [row["event_type"] for row in events] == [
        "skein.promise.created",
        "skein.promise.updated",
    ]
    assert "Northwind" not in events[0]["payload"]


def test_a_promise_settles_once(fresh_db):
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    context = _context(facade)
    view = facade.create_promise(CreatePromiseCommand(promise="Ship the audit pack"), context)
    facade.update_promise(UpdatePromiseCommand(promise_id=view.id, status="kept"), context)

    with pytest.raises(PublicError) as raised:
        facade.update_promise(UpdatePromiseCommand(promise_id=view.id, status="missed"), context)

    assert raised.value.code == "PROMISE_UPDATE_REJECTED"
    assert facade.get_promise(view.id, context).status == "kept"


def test_editing_a_promise_announces_the_change(fresh_db):
    """The promise text, its date, and its counterparty can all change through
    the REST and tool paths. A subscriber that never hears about it holds a
    stale copy of every field the facade cannot reach."""
    from app.services import promises

    created = promises.add_promise("ship the audit pack", to_whom="Northwind")
    fresh_db.execute("DELETE FROM extension_outbox")

    promises.edit_promise(created["id"], promise="ship the revised pack", to_whom="Acme")

    events = fresh_db.query("SELECT event_type, payload FROM extension_outbox")
    assert [row["event_type"] for row in events] == ["skein.promise.updated"]
    # the envelope names fields, never the promise text or the counterparty
    assert "Acme" not in events[0]["payload"]


def test_a_promise_read_applies_the_callers_own_filter(fresh_db):
    """An unfiltered read returned private rows to any caller. The policy
    engine permits a non-agent origin by default, so this filter is the only
    thing between an extension and a teammate's private promise."""
    from app.services import promises, users

    users.ensure_user("alice")
    users.ensure_user("bob")
    private = promises.add_promise(
        "the secret merger deck", to_whom="the board", actor="alice", visibility="private"
    )
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)

    with pytest.raises(PublicError) as raised:
        facade.get_promise(private["id"], _context(facade, subject=PolicySubject("bob")))

    assert raised.value.code == "PROMISE_NOT_FOUND"
    assert "secret" not in str(raised.value.detail)


def test_an_idempotency_key_names_one_kind_of_record(fresh_db):
    """The receipt records result_type and nothing read it, so a key reused
    across two command types replayed one entity as another: the caller got a
    row it never wrote, at any tier, and no write happened."""
    facade = WorkItems(ExtensionRegistry.build(()).policy_engine)
    context = _context(facade)
    facade.create_task(CreateTaskCommand(title="warm the receipt", idempotency_key="K"), context)

    with pytest.raises(PublicError) as raised:
        facade.create_promise(
            CreatePromiseCommand(promise="different kind", idempotency_key="K"), context
        )

    assert raised.value.code == "IDEMPOTENCY_KEY_REUSED"
    assert fresh_db.query_one("SELECT 1 AS present FROM promises") is None


def test_a_linked_write_carries_the_engagements_project_class(fresh_db):
    """The engagement owns the class, not the caller. Reading it from the
    caller's context let a rule keyed on it govern task writes into a
    regulated engagement and skip a promise written into the same one."""
    from app.services import engagements

    seen: list[tuple[str, str]] = []

    def recorder(request: PolicyInput):
        seen.append((request.action, request.resource.project_type))
        return None

    recorder.skein_policy_actions = ("work.promise.create",)
    engagement = engagements.create_engagement(
        "Regulated launch", project_class="regulated", actor="dana"
    )
    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        service_identities=(
            ServiceIdentityContribution("atlas.workplace.sync-identity", "atlas-sync"),
        ),
        policies=(PolicyContribution("atlas.workplace.recorder", recorder),),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)

    facade.create_promise(
        CreatePromiseCommand(
            promise="child of the regulated engagement", engagement_id=engagement["id"]
        ),
        # the caller declares nothing; the engagement decides
        _context(facade, project_type=""),
    )

    assert seen == [("work.promise.create", "regulated")]


def test_one_approval_does_not_satisfy_a_second_review_gate(fresh_db):
    """A command can meet two independent rules. A blanket approved flag let
    the first approval disarm every gate in the command, and nobody ever
    computed the second rule's approvers."""
    from app.services import review as review_service

    def two_gates(request: PolicyInput):
        if request.action == "work.task.create":
            return PolicyDecision(PolicyEffect.REVIEW, ("intake desk",))
        if request.action == "work.task.update":
            return PolicyDecision(PolicyEffect.REVIEW, ("release board",))
        return None

    two_gates.skein_policy_actions = ("work.task.create", "work.task.update")
    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        service_identities=(
            ServiceIdentityContribution("atlas.workplace.sync-identity", "atlas-sync"),
        ),
        policies=(PolicyContribution("atlas.workplace.two-gates", two_gates),),
    )
    registry = ExtensionRegistry.build((module,))
    facade = WorkItems(registry.policy_engine)

    # status != todo makes the create meet the update rule as well
    with pytest.raises(PublicError) as raised:
        facade.create_task(
            CreateTaskCommand(title="closed on arrival", status="done"), _context(facade)
        )

    with pytest.raises(Exception):
        review_service.approve_change(
            raised.value.review_id,
            actor="manager",
            policy_registry=registry,
            extension_executor=lambda invocation, change_id: _execute_reviewed_command(
                invocation, registry
            ),
        )

    assert fresh_db.query_one("SELECT 1 AS present FROM tasks") is None


def test_the_review_queue_shows_what_it_is_approving(fresh_db):
    """The queue carried the command name alone, so a status change bundled
    into a create was invisible on the approve screen."""
    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        service_identities=(
            ServiceIdentityContribution("atlas.workplace.sync-identity", "atlas-sync"),
        ),
        policies=(
            PolicyContribution(
                "atlas.workplace.hold",
                lambda request: (
                    PolicyDecision(PolicyEffect.REVIEW, ("held",))
                    if request.action == "work.task.create"
                    else None
                ),
            ),
        ),
    )
    facade = WorkItems(ExtensionRegistry.build((module,)).policy_engine)

    with pytest.raises(PublicError) as raised:
        facade.create_task(
            CreateTaskCommand(title="closed on arrival", status="done", assignee="marcus"),
            _context(facade),
        )

    import json

    row = fresh_db.query_one(
        "SELECT payload FROM pending_changes WHERE id = ?", (raised.value.review_id,)
    )
    preview = json.loads(row["payload"])["preview"]
    assert preview["title"] == "closed on arrival"
    assert preview["status"] == "done"
    assert preview["assignee"] == "marcus"


def test_a_public_task_create_holds_its_parents_before_it_decides(fresh_db, monkeypatch):
    """The core create and this one share work.hold_task_parents, which
    tests/test_task_parent_holds.py races against a milestone adoption. This
    pins that the public door takes it too, before any policy decision."""
    from app.services import work as core_work

    registry = ExtensionRegistry.build(())
    work_items = WorkItems(registry.policy_engine)
    milestone = core_work.create_milestone("Orphan gate", project="Atlas")["id"]
    events = []
    real_hold, real_authorize = core_work.hold_task_parents, work_items._authorize
    monkeypatch.setattr(
        core_work,
        "hold_task_parents",
        lambda m, e, **k: events.append(("hold", m)) or real_hold(m, e, **k),
    )
    monkeypatch.setattr(
        work_items,
        "_authorize",
        lambda *a, **k: events.append(("decide",)) or real_authorize(*a, **k),
    )
    work_items.create_task(
        CreateTaskCommand(title="Linked", milestone_id=milestone), _context(work_items)
    )
    assert events[0] == ("hold", milestone), events
    assert ("decide",) in events


def test_a_public_task_update_holds_its_parents_before_it_reads_them(fresh_db, monkeypatch):
    """The update twin of the test above. A relink is decided on the parents
    _relationship_context reads; work.update_task holds them again later,
    which is too late for this decision."""
    from app.services import work as core_work

    work_items = WorkItems(ExtensionRegistry.build(()).policy_engine)
    milestone = core_work.create_milestone("Orphan gate", project="Atlas")["id"]
    task = core_work.create_task("Relinked", actor="atlas-sync")["id"]
    events = []
    real_hold, real_read = core_work.hold_task_parents, work_items._relationship_context
    monkeypatch.setattr(
        core_work,
        "hold_task_parents",
        lambda m, e, **k: events.append(("hold", m)) or real_hold(m, e, **k),
    )
    monkeypatch.setattr(
        work_items,
        "_relationship_context",
        lambda *a, **k: events.append(("read", a[1])) or real_read(*a, **k),
    )
    work_items.update_task(
        UpdateTaskCommand(task_id=task, milestone_id=milestone),
        _context(work_items, project_type="standard"),
    )
    # the first read is the task's current links (_task_state), held by the
    # task row; the hold must precede the read of the NEW milestone
    assert events.index(("hold", milestone)) < events.index(("read", milestone)), events


def test_a_public_task_read_waits_on_no_row_lock(fresh_db):
    """get_task reads under REPEATABLE READ. A read that takes a row lock
    blocks behind every writer of that row, then fails with a serialization
    error once the writer commits - a read must not lock."""
    import threading

    from app import db
    from app.services import work as core_work

    registry = ExtensionRegistry.build(())
    work_items = WorkItems(registry.policy_engine)
    milestone = core_work.create_milestone("Held gate", project="Atlas")["id"]
    created = work_items.create_task(
        CreateTaskCommand(title="Readable", milestone_id=milestone), _context(work_items)
    )
    held, release = threading.Event(), threading.Event()

    def writer():
        with db.transaction():
            db.query("SELECT 1 FROM milestones WHERE id = ? FOR UPDATE", (milestone,))
            held.set()
            release.wait(10)

    holder = threading.Thread(target=writer)
    holder.start()
    try:
        assert held.wait(10)
        done = threading.Event()
        reader = threading.Thread(
            target=lambda: (work_items.get_task(created.id, _context(work_items)), done.set())
        )
        reader.start()
        reader.join(2)
        read_finished = done.is_set()
    finally:
        release.set()
        holder.join(10)
        reader.join(10)
    assert read_finished, "get_task waited on a row another transaction held"
