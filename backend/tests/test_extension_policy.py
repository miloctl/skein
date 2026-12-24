"""Policy, identity, and governed-tool contracts for workplace modules."""

import asyncio
import json
import threading
import time
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import ClassVar

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app import db
from app.extensions import (
    AppSettings,
    ContextContribution,
    ExtensionValidationError,
    IdentityContribution,
    PolicyContribution,
    PolicyDecision,
    PolicyEffect,
    PolicyEngine,
    PolicyInput,
    PolicyResource,
    PolicySubject,
    RouteContribution,
    RouteOperationContribution,
    ServiceIdentityContribution,
    SkeinModule,
    SpecialistContribution,
    ToolContribution,
)
from app.extensions.agents import missing_specialist_capabilities, resolve_context
from app.extensions.policy import reset_policy_engine, set_policy_engine
from app.extensions.registry import ExtensionRegistry
from app.extensions.tools import ToolCallContext, execute_tool
from app.main import create_app
from app.public import CreateTaskCommand, PublicError
from app.services import scope, wording
from app.tools._gate import gated_write


class _RemoteTool:
    tool_name = "atlas_remote"
    tool_spec: ClassVar = {
        "name": "atlas_remote",
        "description": "Remote Atlas operation",
        "inputSchema": {"json": {"type": "object", "properties": {}}},
    }

    def __init__(self):
        self.called = False

    async def stream(self, tool_use, invocation_state, **kwargs):
        self.called = True
        yield {"toolUseId": tool_use["toolUseId"], "status": "success", "content": []}


class SyncIn(BaseModel):
    external_id: str


class SyncOut(BaseModel):
    updated: str


def _workplace_rule(request: PolicyInput):
    if request.action == "atlas.update" and (
        request.resource.project_type == "regulated" or request.tool_risk in ("high", "critical")
    ):
        return PolicyDecision(
            PolicyEffect.REVIEW,
            ("Regulated or high-risk Atlas updates need manager review.",),
            ("record-manager-verdict",),
            ("delivery-managers",),
            ("acme.approve-atlas",),
        )
    if request.action == "task.create" and request.subject.name == "blocked-user":
        return PolicyDecision(PolicyEffect.DENY, ("This subject cannot create tasks.",))
    return None


def _module(handler=lambda external_id: {"updated": external_id}) -> SkeinModule:
    def tool_handler(_context, request: SyncIn):
        return handler(request.external_id)

    return SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.policy", _workplace_rule),),
        identities=(
            IdentityContribution(
                "acme.workplace.identity",
                lambda name, groups, strong: {
                    "roles": ("manager",) if name == "manager" else (),
                    "capabilities": (
                        ("acme.approve-atlas",) if "delivery-managers" in groups else ()
                    ),
                    "acme.strong": strong,
                },
            ),
        ),
        tools=(
            ToolContribution(
                name="acme.workplace.atlas-update",
                version="1.0.0",
                model_name="acme_atlas_update",
                description="Update one Atlas work item through the governed adapter.",
                handler=tool_handler,
                input_schema=SyncIn,
                output_schema=SyncOut,
                effect="write",
                risk="high",
                policy_action="atlas.update",
                allowed_agents=("acme.workplace.delivery",),
                timeout_seconds=1,
            ),
        ),
        contexts=(
            ContextContribution(
                "acme.workplace.delivery-context",
                lambda user: f"Delivery indicators visible to {user}.",
                policy_action="acme.delivery-context.read",
                required_capabilities=("acme.use-delivery-specialist",),
            ),
        ),
        specialists=(
            SpecialistContribution(
                name="acme.workplace.delivery",
                display_name="Acme Delivery Specialist",
                description="Reviews delivery risk and Atlas synchronization.",
                system_prompt="Treat Atlas data as reported context.",
                tools=("acme.workplace.atlas-update",),
                context_sources=("acme.workplace.delivery-context",),
                required_capabilities=("acme.use-delivery-specialist",),
            ),
        ),
    )


def test_policy_contribution_can_declare_its_stable_actions(fresh_db):
    called = []

    def rule(request: PolicyInput):
        called.append(request.action)
        return PolicyDecision(PolicyEffect.DENY, ("Scoped rule ran.",))

    @dataclass(frozen=True)
    class ScopedRule:
        skein_policy_actions: tuple[str, ...] = ("acme.release.approve",)

        def __call__(self, request: PolicyInput):
            return rule(request)

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(
            PolicyContribution(
                "acme.workplace.scoped-policy",
                ScopedRule(),
            ),
        ),
    )
    engine = ExtensionRegistry.build((module,)).policy_engine
    subject = PolicySubject("mira")

    unrelated = engine.decide(
        PolicyInput(subject, "skein.rest.get.notifications", PolicyResource("notification"), "rest")
    )
    protected = engine.decide(
        PolicyInput(subject, "acme.release.approve", PolicyResource("release"), "rest")
    )

    assert unrelated.effect == PolicyEffect.PERMIT
    assert protected.effect == PolicyEffect.DENY
    assert called == ["acme.release.approve"]
    assert engine.has_workplace_rules_for("acme.release.approve")
    assert not engine.has_workplace_rules_for("skein.rest.get.notifications")


def test_legacy_policy_callable_actions_member_is_not_scope_metadata(fresh_db):
    called = []

    @dataclass(frozen=True)
    class LegacyRule:
        actions: ClassVar[dict[str, str]] = {"audit": "legacy callable metadata"}

        def __call__(self, request: PolicyInput):
            called.append(request.action)
            return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.legacy-policy", LegacyRule()),),
    )
    engine = ExtensionRegistry.build((module,)).policy_engine

    engine.decide(
        PolicyInput(
            PolicySubject("mira"),
            "skein.rest.get.notifications",
            PolicyResource("notification"),
            "rest",
        )
    )

    assert called == ["skein.rest.get.notifications"]
    assert engine.has_workplace_rules_for("skein.rest.get.notifications")


@pytest.mark.parametrize("actions", [("",), ("x" * 161,), ("acme.read", "acme.read")])
def test_policy_contribution_rejects_invalid_action_metadata(fresh_db, actions):
    @dataclass(frozen=True)
    class InvalidRule:
        skein_policy_actions: tuple[str, ...]

        def __call__(self, _request: PolicyInput):
            return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(
            PolicyContribution(
                "acme.workplace.invalid-policy",
                InvalidRule(actions),
            ),
        ),
    )

    with pytest.raises(ExtensionValidationError, match=r"invalid action|duplicate actions"):
        ExtensionRegistry.build((module,))


def test_opaque_project_policy_does_not_resolve_every_historical_row(fresh_db, monkeypatch):
    from app import db
    from app.services import policy_context, projection_policy, scope, work

    for index in range(500):
        work.create_task(f"Historical row {index}")

    @dataclass(frozen=True)
    class SilentPolicy:
        skein_policy_actions: tuple[str, ...] = ("skein.rest.get.notifications",)

        def __call__(self, _request: PolicyInput):
            return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(
            PolicyContribution(
                "acme.workplace.silent-policy",
                SilentPolicy(),
            ),
        ),
    )
    engine = ExtensionRegistry.build((module,)).policy_engine
    monkeypatch.setattr(
        policy_context,
        "for_change",
        lambda *_args, **_kwargs: pytest.fail("opaque reads must not resolve every exact row"),
    )
    queries = []
    one_queries = []
    original_query = db.query
    original_query_one = db.query_one

    def record_query(sql, params=()):
        queries.append(sql)
        return original_query(sql, params)

    def record_query_one(sql, params=()):
        one_queries.append(sql)
        return original_query_one(sql, params)

    monkeypatch.setattr(db, "query", record_query)
    monkeypatch.setattr(db, "query_one", record_query_one)
    policy = projection_policy.ProjectionPolicy(
        engine,
        PolicySubject("mira"),
        "skein.rest.get.notifications",
        "rest",
        scope.NOBODY,
    )

    assert policy.allows_all_projects()
    task_queries = [sql for sql in queries if "FROM tasks" in sql]
    assert task_queries
    assert all("LIMIT 1" in sql and "task.*" not in sql for sql in task_queries)
    conflict_queries = [sql for sql in one_queries if "AS conflict" in sql]
    assert conflict_queries
    assert all("LIMIT 1" in sql for sql in conflict_queries)


def test_policy_can_use_subject_project_origin_and_tool_risk(fresh_db):
    engine = ExtensionRegistry.build((_module(),)).policy_engine
    decision = engine.decide(
        PolicyInput(
            PolicySubject("manager", roles=("manager",), groups=("delivery-managers",)),
            "atlas.update",
            PolicyResource("atlas-item", "A-7", "regulated", "internal"),
            "agent_tool",
            agent="acme.workplace.delivery",
            tool="acme.workplace.atlas-update",
            tool_effect="write",
            tool_risk="high",
        )
    )
    assert decision.effect == PolicyEffect.REVIEW
    assert decision.approver_groups == ("delivery-managers",)
    assert decision.approver_capabilities == ("acme.approve-atlas",)


def test_governed_tool_does_not_run_when_policy_requires_review(fresh_db):
    calls = []
    registry = ExtensionRegistry.build((_module(lambda external_id: calls.append(external_id)),))
    result = asyncio.run(
        execute_tool(
            registry.tool("acme.workplace.atlas-update"),
            {"external_id": "A-7"},
            ToolCallContext(PolicySubject("manager"), "acme.workplace.delivery"),
            registry.policy_engine,
        )
    )
    assert result.status == "review_required"
    assert result.error_code == "review_required"
    assert calls == []


def test_a_stop_while_a_tool_files_its_proposal_keeps_the_audit_row(fresh_db, monkeypatch):
    """The worker still files the proposal after the stop, so the row that says
    who asked for it must be written too."""
    from app.services import review

    real = review.propose_extension_invocation
    registry = ExtensionRegistry.build((_module(),))

    async def stopped():
        loop, filing = asyncio.get_running_loop(), asyncio.Event()

        def slow(*args, **kwargs):
            loop.call_soon_threadsafe(filing.set)
            time.sleep(0.2)
            return real(*args, **kwargs)

        monkeypatch.setattr(review, "propose_extension_invocation", slow)
        call = asyncio.create_task(
            execute_tool(
                registry.tool("acme.workplace.atlas-update"),
                {"external_id": "A-7"},
                ToolCallContext(PolicySubject("manager"), "acme.workplace.delivery"),
                registry.policy_engine,
            )
        )
        await filing.wait()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    asyncio.run(stopped())
    assert fresh_db.query_one("SELECT COUNT(*) AS n FROM pending_changes")["n"] == 1
    audited = "SELECT detail FROM activity WHERE action = 'external_tool'"
    assert "review_required" in fresh_db.query_row(audited)["detail"]


def test_authorized_manager_resumes_the_exact_reviewed_tool_call(fresh_db):
    from app.extensions.tools import execute_reviewed_tool
    from app.services import review, users

    calls: list[str] = []

    def handler(external_id: str):
        calls.append(external_id)
        return {"updated": external_id}

    registry = ExtensionRegistry.build((_module(handler),))
    result = asyncio.run(
        execute_tool(
            registry.tool("acme.workplace.atlas-update"),
            {"external_id": "A-7"},
            ToolCallContext(
                registry.refresh_subject(PolicySubject("requester")),
                "acme.workplace.delivery",
            ),
            registry.policy_engine,
        )
    )
    assert result.status == "review_required"
    assert result.review_id > 0
    assert calls == []

    users.ensure_user("manager")

    def resume(invocation, _change_id):
        execution = asyncio.run(
            execute_reviewed_tool(
                registry.tool("acme.workplace.atlas-update"),
                invocation,
                registry,
            )
        )
        return execution.model_dump(mode="json")

    with pytest.raises(PermissionError, match="configured workplace approver"):
        review.approve_change(
            result.review_id,
            actor="manager",
            extension_executor=resume,
            policy_registry=registry,
        )
    approved = review.approve_change(
        result.review_id,
        actor="manager",
        reviewer_groups=("delivery-managers",),
        reviewer_capabilities=("acme.approve-atlas",),
        extension_executor=resume,
        policy_registry=registry,
    )
    assert approved["result"]["status"] == "completed"
    assert approved["result"]["output"] == {"updated": "A-7"}
    assert calls == ["A-7"]
    stored = fresh_db.query_one(
        "SELECT status, result FROM extension_review_invocations WHERE change_id = ?",
        (result.review_id,),
    )
    assert stored["status"] == "approved"
    assert json.loads(stored["result"])["status"] == "completed"


def test_separated_duties_let_the_owner_approve_a_call_on_their_private_row(fresh_db, monkeypatch):
    """A tool call on a private row is reviewed at the private tier, which
    its owner alone can read. Refused under separation, it waited for an
    approver who cannot exist, and the owner's only way out was a rejection
    that counted against the agent."""
    from app import config
    from app.extensions.policy import PolicyResource
    from app.extensions.tools import execute_reviewed_tool
    from app.services import review, scope, users

    monkeypatch.setattr(config, "REVIEW_SEPARATION", True)
    users.ensure_user("requester")
    users.ensure_user("manager")
    registry = ExtensionRegistry.build((_module(),))
    queued = asyncio.run(
        execute_tool(
            registry.tools[0],
            {"external_id": "ATLAS-PRIVATE"},
            ToolCallContext(
                PolicySubject("requester", strong=True),
                "acme.workplace.delivery",
                resource=PolicyResource(type="note", id="7", classification=scope.PRIVATE),
            ),
            registry.policy_engine,
        )
    )
    assert fresh_db.query_one(
        "SELECT review_visibility FROM pending_changes WHERE id = ?", (queued.review_id,)
    ) == {"review_visibility": scope.PRIVATE}

    def verdict(actor):
        return review.approve_change(
            queued.review_id,
            actor=actor,
            strong=True,
            viewer=scope.Viewer(actor, True),
            reviewer_groups=("delivery-managers",),
            reviewer_capabilities=("acme.approve-atlas",),
            extension_executor=lambda invocation, _id: asyncio.run(
                execute_reviewed_tool(registry.tools[0], invocation, registry)
            ).model_dump(mode="json"),
            policy_registry=registry,
        )

    with pytest.raises(db.NotFound):
        verdict("manager")
    assert verdict("requester")["execution_status"] == "approved"


def test_approved_extension_calls_never_file_a_promotion(fresh_db):
    """set_authority refuses a review-only extension entity, so a promotion
    filed from its streak waited in the queue and failed on every approval."""
    from app.extensions.tools import execute_reviewed_tool
    from app.services import delegation, review, scope, users

    users.ensure_user("acme.workplace.delivery", kind="agent")
    users.ensure_user("manager")
    registry = ExtensionRegistry.build((_module(),))
    for index in range(delegation.TRUST_STREAK):
        queued = asyncio.run(
            execute_tool(
                registry.tools[0],
                {"external_id": f"ATLAS-{index}"},
                ToolCallContext(PolicySubject("requester"), "acme.workplace.delivery"),
                registry.policy_engine,
            )
        )
        review.approve_change(
            queued.review_id,
            actor="manager",
            strong=True,
            viewer=scope.Viewer("manager", True),
            reviewer_groups=("delivery-managers",),
            reviewer_capabilities=("acme.approve-atlas",),
            extension_executor=lambda invocation, _id: asyncio.run(
                execute_reviewed_tool(registry.tools[0], invocation, registry)
            ).model_dump(mode="json"),
            policy_registry=registry,
        )

    row = next(r for r in delegation.trust_scores() if r["entity"] == "extension_tool")
    assert (row["approved"], row["recent_streak"], row["suggestion"]) == (
        delegation.TRUST_STREAK,
        0,
        "",
    )
    assert delegation.review_authority(auth_mode="trusted-header")["filed"] == 0


def test_reviewed_tool_writes_through_the_public_facade(fresh_db, monkeypatch):
    from app import db
    from app.extensions.tools import execute_reviewed_tool
    from app.services import mentions, review, scope, users

    calls: list[str] = []

    def handler(context, request: SyncIn):
        calls.append(request.external_id)
        task = context.work_items.create_task(
            CreateTaskCommand(
                title=f"Imported {request.external_id}",
                idempotency_key=f"tool-{request.external_id}",
            ),
            context.command_context(project_type="standard"),
        )
        return {"updated": str(task.id)}

    base = _module()
    module = replace(base, tools=(replace(base.tools[0], handler=handler),))
    registry = ExtensionRegistry.build((module,))
    queued = asyncio.run(
        execute_tool(
            registry.tools[0],
            {"external_id": "ATLAS-WRITE"},
            ToolCallContext(PolicySubject("requester"), "acme.workplace.delivery"),
            registry.policy_engine,
        )
    )
    users.ensure_user("manager")

    def resume(invocation, _change_id):
        return asyncio.run(
            execute_reviewed_tool(registry.tools[0], invocation, registry)
        ).model_dump(mode="json")

    original_execute = db.execute
    failed = {"once": False}

    def fail_first_settlement(sql, params=()):
        if "SET status = ?, result = ?" in sql and not failed["once"]:
            failed["once"] = True
            raise RuntimeError("forced tool settlement failure")
        return original_execute(sql, params)

    monkeypatch.setattr(db, "execute", fail_first_settlement)
    with pytest.raises(RuntimeError, match="forced tool settlement failure"):
        review.approve_change(
            queued.review_id,
            actor="manager",
            reviewer_groups=("delivery-managers",),
            reviewer_capabilities=("acme.approve-atlas",),
            extension_executor=resume,
            policy_registry=registry,
        )
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'Imported ATLAS-WRITE'") is None
    assert (
        fresh_db.query_one(
            "SELECT result_id FROM extension_command_receipts WHERE idempotency_key = ?",
            ("tool-ATLAS-WRITE",),
        )
        is None
    )
    assert fresh_db.query_one(
        "SELECT status FROM pending_changes WHERE id = ?", (queued.review_id,)
    ) == {"status": "pending"}

    approved = review.approve_change(
        queued.review_id,
        actor="manager",
        reviewer_groups=("delivery-managers",),
        reviewer_capabilities=("acme.approve-atlas",),
        extension_executor=resume,
        policy_registry=registry,
    )

    assert approved["result"]["status"] == "completed"
    task = fresh_db.query_one(
        "SELECT id, created_by FROM tasks WHERE title = 'Imported ATLAS-WRITE'"
    )
    assert task == {
        "id": int(approved["result"]["output"]["updated"]),
        "created_by": "acme.workplace.delivery",
    }
    assert fresh_db.query_one(
        "SELECT namespace FROM extension_command_receipts WHERE idempotency_key = ?",
        ("tool-ATLAS-WRITE",),
    ) == {"namespace": "tool:acme.workplace.atlas-update"}
    assert calls == ["ATLAS-WRITE", "ATLAS-WRITE"]

    callback_runs: list[str] = []
    before_partial = {
        "activity": fresh_db.query_one(
            "SELECT COUNT(*) AS count FROM activity WHERE action = 'create_task'"
        )["count"],
        "outbox": fresh_db.query_one(
            "SELECT COUNT(*) AS count FROM extension_outbox WHERE event_type = 'skein.task.created'"
        )["count"],
    }

    def fail_after_local_writes(*_args, **_kwargs):
        db.execute(
            'INSERT INTO notifications ("user", tier, message, created_at)'
            " VALUES ('manager', 'passive', 'must roll back', ?)",
            (db.now(),),
        )
        assert db.on_commit(lambda: callback_runs.append("ran"))
        raise ValueError("forced post-insert command failure")

    monkeypatch.setattr(mentions, "scan", fail_after_local_writes)
    partial_queued = asyncio.run(
        execute_tool(
            registry.tools[0],
            {"external_id": "ATLAS-PARTIAL"},
            ToolCallContext(PolicySubject("requester"), "acme.workplace.delivery"),
            registry.policy_engine,
        )
    )
    partial_approved = review.approve_change(
        partial_queued.review_id,
        actor="manager",
        reviewer_groups=("delivery-managers",),
        reviewer_capabilities=("acme.approve-atlas",),
        extension_executor=resume,
        policy_registry=registry,
    )

    assert partial_approved["result"]["status"] == "completion_unknown"
    assert partial_approved["result"]["error_code"] == "tool_error"
    assert partial_approved["execution_status"] == "completion_unknown"
    assert fresh_db.query_one(
        "SELECT status FROM pending_changes WHERE id = ?", (partial_queued.review_id,)
    ) == {"status": "approved"}
    assert fresh_db.query_one(
        "SELECT status FROM extension_review_invocations WHERE change_id = ?",
        (partial_queued.review_id,),
    ) == {"status": "completion_unknown"}
    settled = review.list_changes("approved", scope.Viewer("manager", True))
    recorded = next(row for row in settled if row["id"] == partial_queued.review_id)
    assert recorded["execution_status"] == "completion_unknown"
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'Imported ATLAS-PARTIAL'") is None
    assert (
        fresh_db.query_one(
            "SELECT result_id FROM extension_command_receipts WHERE idempotency_key = ?",
            ("tool-ATLAS-PARTIAL",),
        )
        is None
    )
    assert (
        fresh_db.query_one("SELECT COUNT(*) AS count FROM activity WHERE action = 'create_task'")[
            "count"
        ]
        == before_partial["activity"]
    )
    assert (
        fresh_db.query_one(
            "SELECT COUNT(*) AS count FROM extension_outbox WHERE event_type = 'skein.task.created'"
        )["count"]
        == before_partial["outbox"]
    )
    assert fresh_db.query_one(
        "SELECT COUNT(*) AS count FROM notifications WHERE message = 'must roll back'"
    ) == {"count": 0}
    assert callback_runs == []


def test_timed_out_reviewed_tool_closes_late_public_work_calls(fresh_db):
    import threading

    from app.extensions.tools import execute_reviewed_tool
    from app.services import review, users

    late = threading.Event()
    errors: list[str] = []

    def handler(context, request: SyncIn):
        time.sleep(0.05)
        try:
            context.work_items.create_task(
                CreateTaskCommand(title=f"Late {request.external_id}"),
                context.command_context(project_type="standard"),
            )
        except PublicError as exc:
            errors.append(exc.code)
        finally:
            late.set()
        return {"updated": request.external_id}

    base = _module()
    tool = replace(base.tools[0], handler=handler, timeout_seconds=0.01)
    registry = ExtensionRegistry.build((replace(base, tools=(tool,)),))
    queued = asyncio.run(
        execute_tool(
            tool,
            {"external_id": "ATLAS-LATE"},
            ToolCallContext(PolicySubject("requester"), "acme.workplace.delivery"),
            registry.policy_engine,
        )
    )
    users.ensure_user("manager")

    def resume(invocation, _change_id):
        return asyncio.run(execute_reviewed_tool(tool, invocation, registry)).model_dump(
            mode="json"
        )

    approved = review.approve_change(
        queued.review_id,
        actor="manager",
        reviewer_groups=("delivery-managers",),
        reviewer_capabilities=("acme.approve-atlas",),
        extension_executor=resume,
        policy_registry=registry,
    )

    assert approved["result"]["status"] == "completion_unknown"
    assert approved["result"]["error_code"] == "deadline_exceeded"
    assert late.wait(1)
    assert errors == ["EXECUTION_CONTEXT_CLOSED"]
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'Late ATLAS-LATE'") is None


def test_reviewed_tool_fails_closed_when_current_policy_changes(fresh_db):
    from app.extensions.tools import execute_reviewed_tool

    calls: list[str] = []
    required = {"group": "delivery-managers"}
    policy_calls = {"count": 0}

    def rule(request: PolicyInput):
        if request.action == "atlas.update":
            policy_calls["count"] += 1
            return PolicyDecision(
                PolicyEffect.REVIEW,
                approver_groups=(required["group"],),
            )
        return None

    base = _module(lambda external_id: calls.append(external_id) or {"updated": external_id})
    module = replace(
        base,
        policies=(PolicyContribution("acme.workplace.changing-policy", rule),),
    )
    registry = ExtensionRegistry.build((module,))
    subject = registry.refresh_subject(PolicySubject("requester"))
    queued = asyncio.run(
        execute_tool(
            registry.tools[0],
            {"external_id": "A-9"},
            ToolCallContext(subject, "acme.workplace.delivery"),
            registry.policy_engine,
        )
    )
    stored = fresh_db.query_one(
        "SELECT invocation FROM extension_review_invocations WHERE change_id = ?",
        (queued.review_id,),
    )
    required["group"] = "security-managers"
    resumed = asyncio.run(
        execute_reviewed_tool(
            registry.tools[0],
            json.loads(stored["invocation"]),
            registry,
        )
    )
    assert resumed.status == "review_required"
    assert resumed.approver_groups == ["security-managers"]
    assert calls == []


def test_review_verdict_supplies_the_current_grant_to_contributed_tool(fresh_db):
    from app.extensions.tools import execute_reviewed_tool
    from app.services import review, users

    calls: list[str] = []
    required = {"group": "delivery-managers"}
    policy_calls = {"count": 0}

    def rule(request: PolicyInput):
        if request.action == "atlas.update":
            policy_calls["count"] += 1
            return PolicyDecision(
                PolicyEffect.REVIEW,
                approver_groups=(required["group"],),
            )
        return None

    base = _module(lambda external_id: calls.append(external_id) or {"updated": external_id})
    registry = ExtensionRegistry.build(
        (
            replace(
                base,
                policies=(PolicyContribution("acme.workplace.current-policy", rule),),
            ),
        )
    )
    for name in ("requester", "security-manager"):
        users.ensure_user(name)
    queued = asyncio.run(
        execute_tool(
            registry.tools[0],
            {"external_id": "A-10"},
            ToolCallContext(PolicySubject("requester"), "acme.workplace.delivery"),
            registry.policy_engine,
        )
    )
    required["group"] = "security-managers"

    def resume(invocation, _change_id):
        return asyncio.run(
            execute_reviewed_tool(registry.tools[0], invocation, registry)
        ).model_dump(mode="json")

    approved = review.approve_change(
        queued.review_id,
        actor="security-manager",
        reviewer_groups=("security-managers",),
        extension_executor=resume,
        policy_registry=registry,
    )

    assert approved["result"]["status"] == "completed"
    assert calls == ["A-10"]
    assert policy_calls["count"] == 2
    assert fresh_db.query_one(
        "SELECT COUNT(*) AS count FROM pending_changes WHERE entity = 'extension_tool'"
    ) == {"count": 1}


def test_governed_tool_checks_agent_capability_input_and_output(fresh_db):
    registry = ExtensionRegistry.build((_module(),))
    tool = registry.tool("acme.workplace.atlas-update")
    wrong_agent = asyncio.run(
        execute_tool(
            tool,
            {"external_id": "A-7"},
            ToolCallContext(PolicySubject("manager"), "chief"),
            registry.policy_engine,
        )
    )
    invalid = asyncio.run(
        execute_tool(
            tool,
            {},
            ToolCallContext(PolicySubject("manager"), "acme.workplace.delivery"),
            registry.policy_engine,
        )
    )
    assert wrong_agent.error_code == "agent_not_allowed"
    assert invalid.error_code == "invalid_input"


def test_unknown_tool_effect_is_denied_by_the_core_policy(fresh_db):
    module = _module()
    unknown = replace(
        module.tools[0],
        name="acme.workplace.unclassified",
        effect="unknown",
        risk="low",
    )
    specialist = replace(module.specialists[0], tools=(unknown.name,))
    registry = ExtensionRegistry.build(
        (replace(module, tools=(unknown,), specialists=(specialist,)),)
    )
    result = asyncio.run(
        execute_tool(
            unknown,
            {"external_id": "A-7"},
            ToolCallContext(PolicySubject("manager"), "acme.workplace.delivery"),
            registry.policy_engine,
        )
    )
    assert result.status == "refused"
    assert result.error_code == "policy_denied"


def test_write_timeout_reports_unknown_completion_and_does_not_claim_cancellation(fresh_db):
    calls: list[str] = []
    module = _module()

    def slow(_context, request: SyncIn):
        time.sleep(0.08)
        calls.append(request.external_id)
        return {"updated": request.external_id}

    contribution = replace(
        module.tools[0],
        handler=slow,
        risk="low",
        policy_action="atlas.background.write",
        timeout_seconds=0.01,
    )
    specialist = replace(module.specialists[0], tools=(contribution.name,))
    registry = ExtensionRegistry.build(
        (replace(module, policies=(), tools=(contribution,), specialists=(specialist,)),)
    )
    result = asyncio.run(
        execute_tool(
            contribution,
            {"external_id": "A-LATE"},
            ToolCallContext(PolicySubject("manager"), "acme.workplace.delivery"),
            registry.policy_engine,
        )
    )
    assert result.status == "completion_unknown"
    assert result.error_code == "deadline_exceeded"
    time.sleep(0.1)
    assert calls == ["A-LATE"]


def test_write_exception_after_side_effect_reports_unknown_completion(fresh_db):
    calls: list[str] = []
    module = _module()

    def write_then_fail(_context, request: SyncIn):
        calls.append(request.external_id)
        raise RuntimeError("remote response was lost")

    contribution = replace(
        module.tools[0],
        handler=write_then_fail,
        risk="low",
        policy_action="atlas.background.write",
    )
    specialist = replace(module.specialists[0], tools=(contribution.name,))
    registry = ExtensionRegistry.build(
        (replace(module, policies=(), tools=(contribution,), specialists=(specialist,)),)
    )
    result = asyncio.run(
        execute_tool(
            contribution,
            {"external_id": "A-UNKNOWN"},
            ToolCallContext(PolicySubject("manager"), "acme.workplace.delivery"),
            registry.policy_engine,
        )
    )
    assert calls == ["A-UNKNOWN"]
    assert result.status == "completion_unknown"
    assert result.error_code == "internal_error"


@pytest.mark.parametrize(
    ("fault", "error_code", "named"),
    (
        ("key", "internal_error", "KeyError"),
        ("type", "invalid_output", "TypeError"),
        ("timeout", "deadline_exceeded", "TimeoutError"),
        ("output", "invalid_output", "ValidationError"),
        ("resource", "invalid_resource", "ValueError"),
    ),
)
def test_a_fault_in_a_private_tool_reaches_the_server_log_only(
    fresh_db, caplog, fault, error_code, named
):
    """The author reads the class and the line. The message stays out of the
    log too: a KeyError or a validation error quotes the input."""
    secret = "ACME-PRIVATE-71"
    module = _module()

    def broken(_context, request: SyncIn):
        if fault == "key":
            return {}[request.external_id]
        if fault == "type":
            raise TypeError(request.external_id)
        if fault == "timeout":
            raise TimeoutError(request.external_id)
        return {"changed": request.external_id}

    def bad_resource(request: SyncIn):
        raise ValueError(request.external_id)

    contribution = replace(
        module.tools[0],
        handler=broken,
        risk="low",
        policy_action="atlas.background.write",
        resource=bad_resource if fault == "resource" else None,
    )
    result = asyncio.run(
        execute_tool(
            contribution,
            {"external_id": secret},
            ToolCallContext(PolicySubject("manager"), "acme.workplace.delivery"),
            ExtensionRegistry.build((replace(module, policies=()),)).policy_engine,
        )
    )
    assert (result.error_code, result.detail) == (error_code, "")
    [record] = [item for item in caplog.records if "acme.workplace.atlas-update" in item.message]
    assert record.levelname == "ERROR"
    assert named in record.message
    assert (bad_resource if fault == "resource" else broken).__name__ in record.message or (
        fault == "output"
    )
    assert secret not in caplog.text
    stored = fresh_db.query("SELECT detail FROM activity WHERE action = 'external_tool'")
    assert not any(named in row["detail"] or secret in row["detail"] for row in stored)


def test_governed_tool_preserves_a_declared_public_error(fresh_db):
    module = _module()

    def unavailable(_context, _request: SyncIn):
        raise PublicError("remote_error", "The remote service is unavailable.", retryable=True)

    contribution = replace(
        module.tools[0],
        handler=unavailable,
        risk="low",
        policy_action="atlas.background.write",
        error_codes=("remote_error",),
    )
    specialist = replace(module.specialists[0], tools=(contribution.name,))
    registry = ExtensionRegistry.build(
        (replace(module, policies=(), tools=(contribution,), specialists=(specialist,)),)
    )

    result = asyncio.run(
        execute_tool(
            contribution,
            {"external_id": "A-OFFLINE"},
            ToolCallContext(PolicySubject("manager"), "acme.workplace.delivery"),
            registry.policy_engine,
        )
    )

    assert result.status == "completion_unknown"
    assert result.error_code == "remote_error"
    assert result.detail == "The remote service is unavailable."


def test_governed_tool_replaces_an_undeclared_public_error_code(fresh_db):
    module = _module()

    def unavailable(_context, _request: SyncIn):
        raise PublicError("private_adapter_code", "A safe summary.")

    contribution = replace(
        module.tools[0],
        handler=unavailable,
        risk="low",
        policy_action="atlas.background.read",
        effect="read",
        error_codes=("remote_error",),
    )
    specialist = replace(module.specialists[0], tools=(contribution.name,))
    registry = ExtensionRegistry.build(
        (replace(module, policies=(), tools=(contribution,), specialists=(specialist,)),)
    )

    result = asyncio.run(
        execute_tool(
            contribution,
            {"external_id": "A-OFFLINE"},
            ToolCallContext(PolicySubject("manager"), "acme.workplace.delivery"),
            registry.policy_engine,
        )
    )

    assert result.status == "failed"
    assert result.error_code == "tool_error"
    assert result.detail == "A safe summary."


def test_workplace_policy_also_narrows_the_existing_agent_gate(fresh_db):
    registry = ExtensionRegistry.build((_module(),))
    token = set_policy_engine(registry.policy_engine)
    try:
        result = json.loads(
            gated_write(
                "task",
                "create",
                {"title": "must not land"},
                lambda: {"id": 1},
                actor="blocked-user",
            )
        )
    finally:
        reset_policy_engine(token)
    assert result == {"error": wording.write_policy_denied()}


def test_agent_policy_does_not_inspect_an_unreadable_private_entity(fresh_db):
    from app.services import blockers

    blocker = blockers.raise_blocker(
        "private blocker",
        actor="agent",
        visibility="private",
    )

    def deny_private(request: PolicyInput):
        if request.resource.classification == "private":
            return PolicyDecision(PolicyEffect.DENY, ("private records are protected",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.private-records", deny_private),),
    )
    registry = ExtensionRegistry.build((module,))
    token = set_policy_engine(registry.policy_engine)
    try:
        result = json.loads(
            gated_write(
                "blocker_edit",
                "update",
                {"title": "must not land"},
                lambda: pytest.fail("private update bypassed policy"),
                entity_id=blocker["id"],
                actor="agent",
            )
        )
    finally:
        reset_policy_engine(token)
    assert result["error"] == f"no blocker #{blocker['id']}"


def test_capability_endpoint_uses_the_composed_identity_and_policy(fresh_db):
    with TestClient(create_app(modules=(_module(),)), headers={"X-User": "manager"}) as client:
        response = client.get("/api/capabilities?actions=atlas.update&project_type=regulated")
    assert response.status_code == 200
    body = response.json()
    assert body["roles"] == ["manager"]
    assert body["actions"]["atlas.update"]["effect"] == "review"


def test_capability_endpoint_answers_a_core_route_and_denies_an_unknown_action(fresh_db):
    """Core actions come from the routes, so no catalog holds them."""
    with TestClient(create_app(modules=(_module(),)), headers={"X-User": "manager"}) as client:
        body = client.get("/api/capabilities?actions=skein.rest.post.tasks,atlas.nobody").json()
    assert body["actions"]["skein.rest.post.tasks"]["effect"] == "permit"
    assert body["actions"]["atlas.nobody"]["effect"] == "deny"


def test_specialist_context_is_policy_controlled_and_audited(fresh_db):
    calls: list[str] = []

    def deny_context(request: PolicyInput):
        if request.action == "acme.context.read":
            return PolicyDecision(PolicyEffect.DENY, ("Context access is closed.",))
        return None

    contribution = ContextContribution(
        "acme.workplace.context",
        lambda query: calls.append(query) or "secret context",
        policy_action="acme.context.read",
        risk="medium",
    )
    policy = PolicyEngine((deny_context,))

    with pytest.raises(PermissionError, match="policy denied"):
        resolve_context(
            contribution,
            "mira",
            PolicySubject("mira"),
            "acme.workplace.specialist",
            policy,
        )

    assert calls == []
    assert fresh_db.query_one(
        "SELECT actor, action, detail FROM activity WHERE action = 'external_tool'"
    ) == {
        "actor": "acme.workplace.specialist",
        "action": "external_tool",
        "detail": "acme.workplace.context refused (policy_denied)",
    }


def test_specialist_context_has_a_bounded_output(fresh_db):
    contribution = ContextContribution(
        "acme.workplace.context",
        lambda _query: "too long",
        policy_action="acme.context.read",
        max_output_chars=3,
    )

    with pytest.raises(ValueError, match="output limit"):
        resolve_context(
            contribution,
            "mira",
            PolicySubject("mira"),
            "acme.workplace.specialist",
            PolicyEngine(()),
        )


def test_identity_contributions_aggregate_roles_and_capabilities():
    first = replace(
        _module(),
        module_id="acme.first",
        policies=(),
        identities=(
            IdentityContribution(
                "acme.first.identity",
                lambda _name, _groups, _strong: {
                    "roles": ("manager",),
                    "capabilities": ("first.use",),
                },
            ),
        ),
        tools=(),
        contexts=(),
        specialists=(),
    )
    second = replace(
        first,
        module_id="acme.second",
        identities=(
            IdentityContribution(
                "acme.second.identity",
                lambda _name, _groups, _strong: {
                    "roles": ("auditor",),
                    "capabilities": ("second.use",),
                },
            ),
        ),
    )
    attributes = ExtensionRegistry.build((first, second)).identity_attributes("mira", (), True)
    assert attributes["roles"] == ("manager", "auditor")
    assert attributes["capabilities"] == ("first.use", "second.use")


def _rest_rule(request: PolicyInput):
    if request.action == "skein.rest.post.tasks" and request.subject.name == "blocked-user":
        return PolicyDecision(PolicyEffect.DENY, ("Task creation is disabled.",))
    if request.action == "skein.rest.patch.tasks":
        return PolicyDecision(
            PolicyEffect.REVIEW,
            ("Task changes need a delivery manager.",),
            ("record-manager-verdict",),
            ("delivery-managers",),
            ("acme.approve-task",),
        )
    if request.action == "skein.rest.get.tasks" and request.subject.name == "blocked-reader":
        return PolicyDecision(PolicyEffect.DENY, ("Task reads are disabled.",))
    return None


def test_workplace_policy_governs_existing_rest_mutations(fresh_db):
    from app.services import work

    task = work.create_task("Existing task", actor="manager")
    module = replace(
        _module(),
        policies=(PolicyContribution("acme.workplace.rest-policy", _rest_rule),),
    )
    with TestClient(create_app(modules=(module,))) as client:
        denied = client.post(
            "/api/tasks",
            headers={"X-User": "blocked-user"},
            json={"title": "Must not land"},
        )
        review = client.patch(
            f"/api/tasks/{task['id']}",
            headers={"X-User": "manager"},
            json={"status": "in_progress"},
        )
        read_denied = client.get(
            "/api/tasks",
            headers={"X-User": "blocked-reader"},
        )

    assert denied.status_code == 403
    assert denied.json()["code"] == "POLICY_DENIED"
    assert review.status_code == 403
    assert read_denied.status_code == 403
    assert read_denied.json()["code"] == "POLICY_DENIED"
    assert review.json() == {
        "detail": (
            "Workplace policy requires review. This surface cannot resume the action."
            " Use a governed tool or workflow."
        ),
        "code": "POLICY_REVIEW_UNSUPPORTED",
        "retryable": False,
        "obligations": [
            "record-manager-verdict",
            "approver-group:delivery-managers",
            "approver-capability:acme.approve-task",
        ],
    }
    assert fresh_db.query_one("SELECT status FROM tasks WHERE id = ?", (task["id"],)) == {
        "status": "todo"
    }


def test_rest_task_policy_uses_persisted_project_class(fresh_db):
    from app.services import engagements

    engagement = engagements.create_engagement(
        "Regulated launch",
        project_class="regulated",
        actor="manager",
    )

    def deny_regulated_task(request: PolicyInput):
        if (
            request.action == "skein.rest.post.tasks"
            and request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("regulated task creation is paused",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.regulated-task", deny_regulated_task),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "manager"}) as client:
        response = client.post(
            "/api/tasks",
            json={"title": "must not land", "engagement_id": engagement["id"]},
        )
    assert response.status_code == 403
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'must not land'") is None


def test_rest_delegation_uses_transaction_bound_task_policy_context(fresh_db):
    from app.services import engagements, work

    engagement = engagements.create_engagement(
        "Regulated launch",
        project_class="regulated",
        actor="manager",
    )
    task = work.create_task(
        "Regulated delegation",
        engagement_id=engagement["id"],
        actor="manager",
    )
    seen: list[tuple[str, bool]] = []

    def deny_regulated_delegation(request: PolicyInput):
        if request.action == "skein.rest.post.tasks.delegate":
            seen.append((request.resource.project_type, fresh_db._ambient.get() is not None))
            if request.resource.project_type == "regulated":
                return PolicyDecision(PolicyEffect.DENY, ("regulated delegation is paused",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(
            PolicyContribution(
                "acme.workplace.regulated-delegation",
                deny_regulated_delegation,
            ),
        ),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "manager"}) as client:
        response = client.post(
            f"/api/tasks/{task['id']}/delegate",
            json={"agent": "agent", "sponsor": "manager"},
        )

    assert response.status_code == 403
    assert ("regulated", True) in seen
    assert fresh_db.query_one(
        "SELECT delegated_agent, sponsor FROM tasks WHERE id = ?", (task["id"],)
    ) == {"delegated_agent": "", "sponsor": ""}


def test_rest_worklog_read_uses_transaction_bound_task_policy_context(fresh_db):
    from app.services import engagements, work

    engagement = engagements.create_engagement(
        "Regulated launch",
        project_class="regulated",
        actor="manager",
    )
    task = work.create_task(
        "Regulated worklog",
        engagement_id=engagement["id"],
        actor="manager",
    )
    seen: list[tuple[str, bool]] = []

    def deny_regulated_worklog(request: PolicyInput):
        if request.action == "skein.rest.get.tasks.worklog":
            seen.append((request.resource.project_type, fresh_db._ambient.get() is not None))
            if request.resource.project_type == "regulated":
                return PolicyDecision(PolicyEffect.DENY, ("regulated worklogs are closed",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(
            PolicyContribution(
                "acme.workplace.regulated-worklog",
                deny_regulated_worklog,
            ),
        ),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "manager"}) as client:
        response = client.get(f"/api/tasks/{task['id']}/worklog")

    assert response.status_code == 403
    assert ("regulated", True) in seen


def test_rest_task_policy_does_not_inspect_a_hidden_relationship_before_refusal(fresh_db):
    from app.services import crews, engagements, scope

    crew_id = crews.create_crew("Hidden delivery", actor="other-person")["id"]
    hidden = engagements.create_engagement(
        "Hidden regulated launch",
        project_class="regulated",
        actor="other-person",
        visibility=scope.CREW,
        crew_id=crew_id,
    )["id"]

    def deny_regulated_task(request: PolicyInput):
        if (
            request.action == "skein.rest.post.tasks"
            and request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("regulated task creation is paused",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.regulated-task", deny_regulated_task),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "manager"}) as client:
        hidden_response = client.post(
            "/api/tasks", json={"title": "must not land", "engagement_id": hidden}
        )
        fresh_db.execute("DELETE FROM engagements WHERE id = ?", (hidden,))
        absent_response = client.post(
            "/api/tasks", json={"title": "must not land", "engagement_id": hidden}
        )

    assert hidden_response.status_code == absent_response.status_code == 400
    assert hidden_response.json() == absent_response.json()
    assert hidden_response.json()["detail"] == f"no engagement #{hidden}"
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'must not land'") is None


def test_rest_policy_loads_domain_context_for_an_existing_resource(fresh_db):
    from app.services import engagements, work

    engagement = engagements.create_engagement(
        "Regulated launch",
        project_class="regulated",
        actor="manager",
    )
    task = work.create_task(
        "Regulated task",
        engagement_id=engagement["id"],
        actor="manager",
    )
    standard = work.create_task("Standard task", actor="manager")

    def deny_regulated_read(request: PolicyInput):
        if (
            request.action == "skein.rest.get.tasks"
            and request.resource.id
            and request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("regulated task read is paused",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.regulated-read", deny_regulated_read),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "manager"}) as client:
        response = client.get(f"/api/tasks/{task['id']}")
        listing = client.get("/api/tasks")
    assert response.status_code == 403
    assert response.json()["code"] == "POLICY_DENIED"
    assert listing.status_code == 200
    assert [row["id"] for row in listing.json()] == [standard["id"]]


def test_blocker_policy_uses_the_linked_task_project_for_rest_and_agent(fresh_db):
    from app.services import blockers, engagements, work

    engagement = engagements.create_engagement(
        "Regulated blockers",
        project_class="regulated",
        actor="manager",
    )
    task = work.create_task(
        "Regulated dependency",
        engagement_id=engagement["id"],
        actor="manager",
    )

    def deny_regulated_blocker(request: PolicyInput):
        if request.resource.type in {"blocker", "blocker_edit", "blockers"} and (
            request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("regulated blockers are paused",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.blockers", deny_regulated_blocker),),
    )
    app = create_app(modules=(module,))
    with TestClient(app, headers={"X-User": "manager"}) as client:
        response = client.post(
            "/api/blockers",
            json={"title": "must not land", "task_id": task["id"]},
        )
    assert response.status_code == 403
    assert response.json()["code"] == "POLICY_DENIED"
    assert fresh_db.query_one("SELECT id FROM blockers WHERE title = 'must not land'") is None

    registry = ExtensionRegistry.build((module,))
    token = set_policy_engine(registry.policy_engine)
    try:
        result = json.loads(
            gated_write(
                "blocker",
                "create",
                {"title": "agent blocker", "task_id": task["id"]},
                lambda: pytest.fail("regulated blocker bypassed policy"),
                actor="agent",
            )
        )
    finally:
        reset_policy_engine(token)
    assert result == {"error": wording.write_policy_denied()}

    existing = blockers.raise_blocker(
        "existing regulated blocker",
        task_id=task["id"],
        actor="manager",
    )
    with TestClient(app, headers={"X-User": "manager"}) as client:
        patched = client.patch(
            f"/api/blockers/{existing['id']}",
            json={"title": "must not change"},
        )
        resolved = client.post(
            f"/api/blockers/{existing['id']}/resolve",
            json={"resolution": "must not settle"},
        )
    assert patched.status_code == resolved.status_code == 403
    stored = fresh_db.query_one(
        "SELECT title, status FROM blockers WHERE id = ?", (existing["id"],)
    )
    assert stored == {"title": "existing regulated blocker", "status": "open"}

    token = set_policy_engine(registry.policy_engine)
    try:
        agent_edit = json.loads(
            gated_write(
                "blocker_edit",
                "update",
                {"title": "agent must not change"},
                lambda: pytest.fail("regulated blocker edit bypassed policy"),
                entity_id=existing["id"],
                actor="agent",
            )
        )
    finally:
        reset_policy_engine(token)
    assert agent_edit == {"error": wording.write_policy_denied()}


def test_stock_task_list_filters_each_row_through_workplace_policy(fresh_db):
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import engagements, work
    from app.tools.work import list_tasks as tool_list_tasks

    engagement = engagements.create_engagement(
        "Regulated agent reads",
        project_class="regulated",
        actor="manager",
    )
    hidden = work.create_task("Regulated", engagement_id=engagement["id"], actor="manager")
    visible = work.create_task("Standard", actor="manager")

    def deny_regulated(request: PolicyInput):
        if (
            request.action == "skein.tool.list_tasks"
            and request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("regulated task reads are paused",))
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="acme.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(PolicyContribution("acme.workplace.agent-read", deny_regulated),),
            ),
        )
    )
    engine_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("agent", kind="agent"))
    try:
        rows = json.loads(tool_list_tasks())
    finally:
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)
    assert [row["id"] for row in rows] == [visible["id"]]
    assert hidden["id"] not in {row["id"] for row in rows}


@pytest.mark.parametrize("project_class", ["regulated", "standard"])
@pytest.mark.parametrize("link_kind", ["engagement", "milestone"])
def test_task_collections_fail_closed_for_hidden_legacy_parent(
    fresh_db,
    project_class,
    link_kind,
):
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import crews, engagements, work
    from app.tools.work import list_tasks as tool_list_tasks

    crew_id = crews.create_crew("Hidden collection parent", actor="other-person")["id"]
    engagement = engagements.create_engagement(
        f"Hidden {project_class} collection",
        project_class=project_class,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    task = work.create_task("Legacy visible child", actor="other-person")["id"]
    if link_kind == "engagement":
        fresh_db.execute(
            "UPDATE tasks SET engagement_id = ? WHERE id = ?",
            (engagement, task),
        )
    else:
        milestone = work.create_milestone(
            "Hidden milestone",
            project=f"Hidden {project_class} collection",
            actor="other-person",
            visibility="crew",
            crew_id=crew_id,
        )["id"]
        fresh_db.execute(
            "UPDATE tasks SET milestone_id = ? WHERE id = ?",
            (milestone, task),
        )

    registry = ExtensionRegistry.build(())
    app = create_app(modules=())
    with TestClient(app, headers={"X-User": "manager"}) as client:
        listing = client.get("/api/tasks")
    assert listing.status_code == 200
    assert task not in {row["id"] for row in listing.json()}

    engine_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("agent", kind="agent"))
    try:
        tool_rows = json.loads(tool_list_tasks())
    finally:
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)
    assert task not in {row["id"] for row in tool_rows}


@pytest.mark.parametrize("project_class", ["regulated", "standard"])
def test_rest_agent_inbox_conceals_a_delegated_task_with_hidden_legacy_parent(
    fresh_db,
    project_class,
):
    from app.services import crews, delegation, engagements, users, work

    users.ensure_user("manager")
    users.ensure_agent_identity("research-agent")
    crew_id = crews.create_crew("Hidden inbox parent", actor="other-person")["id"]
    hidden = engagements.create_engagement(
        f"Hidden {project_class} inbox parent",
        project_class=project_class,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    task = work.create_task("Legacy visible delegated child", actor="manager")["id"]
    delegation.delegate_task(
        task, "research-agent", "manager", actor="manager", mint_authorized=True
    )
    fresh_db.execute("UPDATE tasks SET engagement_id = ? WHERE id = ?", (hidden, task))
    observed = []

    def inspect_context(request: PolicyInput):
        if request.action == "skein.rest.get.agents.inbox" and request.resource.type == "task":
            observed.append(dict(request.resource.attributes))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.inbox-context", inspect_context),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "manager"}) as client:
        response = client.get("/api/agents/research-agent/inbox")

    assert response.status_code == 200
    assert task not in {row["id"] for row in response.json()["delegated_tasks"]}
    assert observed == [
        {
            "classification": "workspace",
            "project_type": "",
            "relationship_conflict": "true",
        }
    ]


def test_stock_task_list_binds_rows_and_policy_to_one_snapshot(fresh_db, monkeypatch):
    from threading import Event, Thread

    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import engagements, work
    from app.tools.work import list_tasks as tool_list_tasks

    standard = engagements.create_engagement("List standard", project_class="standard")["id"]
    regulated = engagements.create_engagement("List regulated", project_class="regulated")["id"]
    task = work.create_task("Snapshot task", engagement_id=regulated)["id"]
    context_entered = Event()
    writer_done = Event()
    original = work.task_collection_policy_contexts

    def coordinated_contexts(rows, viewer):
        context_entered.set()
        assert writer_done.wait(5)
        return original(rows, viewer)

    monkeypatch.setattr(work, "task_collection_policy_contexts", coordinated_contexts)

    def deny_regulated(request: PolicyInput):
        if (
            request.action == "skein.tool.list_tasks"
            and request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("Regulated task reads are closed.",))
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="acme.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(PolicyContribution("acme.workplace.task-list", deny_regulated),),
            ),
        )
    )

    def relink() -> None:
        assert context_entered.wait(5)
        work.update_task(task, engagement_id=standard)
        writer_done.set()

    writer = Thread(target=relink)
    writer.start()
    engine_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("agent", kind="agent"))
    try:
        rows = json.loads(tool_list_tasks())
    finally:
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)
    writer.join(5)

    assert writer_done.is_set()
    assert task not in {row["id"] for row in rows}
    assert fresh_db.query_one("SELECT engagement_id FROM tasks WHERE id = ?", (task,)) == {
        "engagement_id": standard
    }


@pytest.mark.parametrize("project_class", ["regulated", "standard"])
def test_blocker_collections_fail_closed_for_hidden_legacy_task(fresh_db, project_class):
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import blockers, crews, engagements, work
    from app.tools.platform import list_blockers as tool_list_blockers

    blocker = blockers.raise_blocker("Visible collection blocker", actor="manager")
    crew_id = crews.create_crew("Hidden blocker collection", actor="other-person")["id"]
    engagement = engagements.create_engagement(
        f"Hidden blocker collection {project_class}",
        project_class=project_class,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    task = work.create_task(
        "Hidden blocker collection task",
        engagement_id=engagement,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    fresh_db.execute("UPDATE blockers SET task_id = ? WHERE id = ?", (task, blocker["id"]))

    app = create_app()
    with TestClient(app, headers={"X-User": "manager"}) as client:
        listed = client.get("/api/blockers")
    assert listed.status_code == 200
    assert blocker["id"] not in {row["id"] for row in listed.json()}

    registry = ExtensionRegistry.build(())
    engine_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("agent", kind="agent"))
    try:
        tool_rows = json.loads(tool_list_blockers())
    finally:
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)
    assert blocker["id"] not in {row["id"] for row in tool_rows}


def test_blocker_collections_apply_linked_project_policy_per_row(fresh_db):
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import blockers, engagements, work
    from app.tools.platform import list_blockers as tool_list_blockers

    standard = engagements.create_engagement("Blocker standard", project_class="standard")["id"]
    regulated = engagements.create_engagement("Blocker regulated", project_class="regulated")["id"]
    standard_task = work.create_task("Standard blocker task", engagement_id=standard)["id"]
    regulated_task = work.create_task("Regulated blocker task", engagement_id=regulated)["id"]
    allowed = blockers.raise_blocker("Allowed blocker", task_id=standard_task, actor="manager")
    denied = blockers.raise_blocker("Denied blocker", task_id=regulated_task, actor="manager")

    def deny_regulated(request: PolicyInput):
        if request.action in {"skein.rest.get.blockers", "skein.tool.list_blockers"} and (
            request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("Regulated blockers are closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.blocker-list", deny_regulated),),
    )
    app = create_app(modules=(module,))
    with TestClient(app, headers={"X-User": "manager"}) as client:
        listed = client.get("/api/blockers")
    assert listed.status_code == 200
    assert {row["id"] for row in listed.json()} >= {allowed["id"]}
    assert denied["id"] not in {row["id"] for row in listed.json()}

    registry = ExtensionRegistry.build((module,))
    engine_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("agent", kind="agent"))
    try:
        tool_rows = json.loads(tool_list_blockers())
    finally:
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)
    assert {row["id"] for row in tool_rows} >= {allowed["id"]}
    assert denied["id"] not in {row["id"] for row in tool_rows}


def test_all_project_aware_collections_apply_policy_per_row(fresh_db):
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import engagements, intake, work
    from app.tools.platform import (
        list_engagements as tool_list_engagements,
    )
    from app.tools.platform import (
        list_intake_requests as tool_list_intake,
    )
    from app.tools.work import list_milestones as tool_list_milestones

    standard = engagements.create_engagement("Collection standard", project_class="standard")
    regulated = engagements.create_engagement("Collection regulated", project_class="regulated")
    standard_milestone = work.create_milestone("Allowed milestone", project="Collection standard")
    regulated_milestone = work.create_milestone("Denied milestone", project="Collection regulated")
    standard_intake = intake.submit_request("Allowed intake", project_class="standard")
    regulated_intake = intake.submit_request("Denied intake", project_class="regulated")

    actions = {
        "skein.rest.get.engagements",
        "skein.rest.get.milestones",
        "skein.rest.get.intake",
        "skein.tool.list_engagements",
        "skein.tool.list_milestones",
        "skein.tool.list_intake_requests",
    }

    def deny_regulated(request: PolicyInput):
        if request.action in actions and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated collection rows are closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.collection-policy", deny_regulated),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "manager"}) as client:
        rest_engagements = client.get("/api/engagements")
        rest_milestones = client.get("/api/milestones")
        rest_intake = client.get("/api/intake")
    assert rest_engagements.status_code == 200
    assert {row["id"] for row in rest_engagements.json()} >= {standard["id"]}
    assert regulated["id"] not in {row["id"] for row in rest_engagements.json()}
    assert {row["id"] for row in rest_milestones.json()} >= {standard_milestone["id"]}
    assert regulated_milestone["id"] not in {row["id"] for row in rest_milestones.json()}
    assert {row["id"] for row in rest_intake.json()} >= {standard_intake["id"]}
    assert regulated_intake["id"] not in {row["id"] for row in rest_intake.json()}

    registry = ExtensionRegistry.build((module,))
    engine_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("agent", kind="agent"))
    try:
        tool_engagements = json.loads(tool_list_engagements())
        tool_milestones = json.loads(tool_list_milestones())
        tool_intake = json.loads(tool_list_intake())
    finally:
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)
    assert {row["id"] for row in tool_engagements} >= {standard["id"]}
    assert regulated["id"] not in {row["id"] for row in tool_engagements}
    assert {row["id"] for row in tool_milestones} >= {standard_milestone["id"]}
    assert regulated_milestone["id"] not in {row["id"] for row in tool_milestones}
    assert {row["id"] for row in tool_intake} >= {standard_intake["id"]}
    assert regulated_intake["id"] not in {row["id"] for row in tool_intake}


@pytest.mark.parametrize("project_class", ["regulated", "standard"])
def test_milestone_collections_fail_closed_for_hidden_legacy_parent(fresh_db, project_class):
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import crews, engagements, work
    from app.tools.work import list_milestones as tool_list_milestones

    crew_id = crews.create_crew("Hidden milestone collection", actor="other-person")["id"]
    engagement = engagements.create_engagement(
        f"Hidden milestone {project_class}",
        project_class=project_class,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    milestone = work.create_milestone("Visible legacy milestone", actor="manager")["id"]
    fresh_db.execute(
        "UPDATE milestones SET engagement_id = ? WHERE id = ?", (engagement, milestone)
    )

    with TestClient(create_app(), headers={"X-User": "manager"}) as client:
        listed = client.get("/api/milestones")
    assert listed.status_code == 200
    assert milestone not in {row["id"] for row in listed.json()}

    registry = ExtensionRegistry.build(())
    engine_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("agent", kind="agent"))
    try:
        tool_rows = json.loads(tool_list_milestones())
    finally:
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)
    assert milestone not in {row["id"] for row in tool_rows}


def test_remaining_engagement_linked_collections_apply_policy_per_row(fresh_db):
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import engagements, memory, promises, schedule
    from app.tools.memory import recall_memories as tool_recall_memories
    from app.tools.portfolio import list_promises as tool_list_promises
    from app.tools.schedule import list_events as tool_list_events

    standard = engagements.create_engagement("Linked standard", project_class="standard")["id"]
    regulated = engagements.create_engagement("Linked regulated", project_class="regulated")["id"]
    standard_event = schedule.schedule_event(
        "Allowed event", "2026-08-20T10:00:00", engagement_id=standard
    )["id"]
    regulated_event = schedule.schedule_event(
        "Denied event", "2026-08-21T10:00:00", engagement_id=regulated
    )["id"]
    standard_promise = promises.add_promise("Allowed promise", engagement_id=standard)["id"]
    regulated_promise = promises.add_promise("Denied promise", engagement_id=regulated)["id"]
    standard_memory = memory.remember("Allowed memory", engagement_id=standard)["id"]
    regulated_memory = memory.remember("Denied memory", engagement_id=regulated)["id"]
    actions = {
        "skein.rest.get.events",
        "skein.rest.get.promises",
        "skein.rest.get.memories",
        "skein.tool.list_events",
        "skein.tool.list_promises",
        "skein.tool.recall_memories",
    }

    def deny_regulated(request: PolicyInput):
        if request.action in actions and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated linked rows are closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.linked-collections", deny_regulated),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "manager"}) as client:
        rest_rows = {
            "event": client.get("/api/events"),
            "promise": client.get("/api/promises"),
            "memory": client.get("/api/memories"),
        }
    pairs = {
        "event": (standard_event, regulated_event),
        "promise": (standard_promise, regulated_promise),
        "memory": (standard_memory, regulated_memory),
    }
    for entity, response in rest_rows.items():
        assert response.status_code == 200
        ids = {row["id"] for row in response.json()}
        assert pairs[entity][0] in ids
        assert pairs[entity][1] not in ids

    registry = ExtensionRegistry.build((module,))
    engine_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("agent", kind="agent"))
    try:
        tool_rows = {
            "event": json.loads(tool_list_events()),
            "promise": json.loads(tool_list_promises()),
            "memory": json.loads(tool_recall_memories()),
        }
    finally:
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)
    for entity, rows in tool_rows.items():
        ids = {row["id"] for row in rows}
        assert pairs[entity][0] in ids
        assert pairs[entity][1] not in ids


@pytest.mark.parametrize("entity", ["event", "promise", "memory"])
@pytest.mark.parametrize("project_class", ["regulated", "standard"])
def test_engagement_linked_collections_fail_closed_for_hidden_legacy_parent(
    fresh_db, entity, project_class
):
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import crews, engagements, memory, promises, schedule
    from app.tools.memory import recall_memories as tool_recall_memories
    from app.tools.portfolio import list_promises as tool_list_promises
    from app.tools.schedule import list_events as tool_list_events

    crew_id = crews.create_crew("Hidden linked collection", actor="other-person")["id"]
    engagement = engagements.create_engagement(
        f"Hidden linked {project_class}",
        project_class=project_class,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    if entity == "event":
        row_id = schedule.schedule_event("Visible event", "2026-08-22T10:00:00")["id"]
        table, route, tool = "events", "/api/events", tool_list_events
    elif entity == "promise":
        row_id = promises.add_promise("Visible promise")["id"]
        table, route, tool = "promises", "/api/promises", tool_list_promises
    else:
        row_id = memory.remember("Visible memory")["id"]
        table, route, tool = "memories", "/api/memories", tool_recall_memories
    fresh_db.execute(
        f"UPDATE {table} SET engagement_id = ? WHERE id = ?",  # noqa: S608 -- table is a closed test tuple
        (engagement, row_id),
    )

    with TestClient(create_app(), headers={"X-User": "manager"}) as client:
        listed = client.get(route)
    assert listed.status_code == 200
    assert row_id not in {row["id"] for row in listed.json()}

    registry = ExtensionRegistry.build(())
    engine_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("agent", kind="agent"))
    try:
        tool_rows = json.loads(tool())
    finally:
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)
    assert row_id not in {row["id"] for row in tool_rows}


@pytest.mark.parametrize("project_class", ["regulated", "standard", "absent"])
def test_blocker_routes_conceal_a_hidden_legacy_task_project(fresh_db, project_class):
    from app.services import blockers, crews, engagements, work

    blocker = blockers.raise_blocker("Visible legacy blocker", actor="manager")
    crew_id = crews.create_crew("Hidden blocker parent", actor="other-person")["id"]
    engagement = engagements.create_engagement(
        f"Hidden blocker {project_class}",
        project_class="standard" if project_class == "absent" else project_class,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    task = work.create_task(
        "Hidden linked task",
        engagement_id=engagement,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    fresh_db.execute("UPDATE blockers SET task_id = ? WHERE id = ?", (task, blocker["id"]))
    if project_class == "absent":
        # A current write cannot create this row because the foreign key is
        # strict. Preserve an upgraded legacy dangling link for parity tests.
        # The constraint is dropped and restored around the setup: PostgreSQL
        # enforces foreign keys inside the transaction.
        constraint = fresh_db.query_row(
            "SELECT conname FROM pg_constraint WHERE conrelid = 'blockers'::regclass"
            " AND contype = 'f' AND pg_get_constraintdef(oid) LIKE '%REFERENCES tasks%'"
        )["conname"]
        definition = fresh_db.query_row(
            "SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint WHERE conname = ?",
            (constraint,),
        )["d"]
        fresh_db.execute(f'ALTER TABLE blockers DROP CONSTRAINT "{constraint}"')
        fresh_db.execute("DELETE FROM tasks WHERE id = ?", (task,))
        fresh_db.execute("UPDATE blockers SET task_id = ? WHERE id = ?", (task, blocker["id"]))
        fresh_db.execute(
            f'ALTER TABLE blockers ADD CONSTRAINT "{constraint}" {definition} NOT VALID'
        )

    with TestClient(create_app(), headers={"X-User": "manager"}) as client:
        patched = client.patch(
            f"/api/blockers/{blocker['id']}",
            json={"title": "must not change"},
        )
        resolved = client.post(
            f"/api/blockers/{blocker['id']}/resolve",
            json={"resolution": "must not settle"},
        )
    expected = {"detail": f"no blocker #{blocker['id']}"}
    assert patched.status_code == resolved.status_code == 404
    assert patched.json() == resolved.json() == expected
    assert fresh_db.query_one(
        "SELECT title, status FROM blockers WHERE id = ?", (blocker["id"],)
    ) == {"title": "Visible legacy blocker", "status": "open"}


def test_agent_and_review_refresh_fail_closed_for_a_hidden_blocker_task(
    fresh_db,
):
    from app.services import blockers, crews, engagements, review, work

    crew_id = crews.create_crew("Hidden blocker review", actor="other-person")["id"]
    engagement = engagements.create_engagement(
        "Hidden regulated review",
        project_class="regulated",
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    task = work.create_task(
        "Hidden review task",
        engagement_id=engagement,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    blocker = blockers.raise_blocker("Agent blocker", actor="agent")

    def review_edits(request: PolicyInput):
        if request.action == "blocker_edit.update":
            return PolicyDecision(PolicyEffect.REVIEW, ("manager review",))
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="acme.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(PolicyContribution("acme.workplace.blocker-review", review_edits),),
            ),
        )
    )
    token = set_policy_engine(registry.policy_engine)
    try:
        queued = json.loads(
            gated_write(
                "blocker_edit",
                "update",
                {"title": "reviewed title"},
                lambda: blockers.edit_blocker(
                    blocker["id"], "reviewed title", actor="agent", origin="agent"
                ),
                entity_id=blocker["id"],
                actor="agent",
            )
        )
    finally:
        reset_policy_engine(token)
    assert queued["status"] == "pending"
    fresh_db.execute("UPDATE blockers SET task_id = ? WHERE id = ?", (task, blocker["id"]))

    with pytest.raises(PermissionError, match="denies"):
        review.approve_change(
            int(queued["id"]),
            actor="manager",
            strong=True,
            policy_registry=registry,
        )
    assert fresh_db.query_one(
        "SELECT status FROM pending_changes WHERE id = ?", (queued["id"],)
    ) == {"status": "pending"}

    token = set_policy_engine(registry.policy_engine)
    try:
        direct = json.loads(
            gated_write(
                "blocker_edit",
                "update",
                {"title": "must not change"},
                lambda: pytest.fail("hidden linked task bypassed the agent gate"),
                entity_id=blocker["id"],
                actor="agent",
            )
        )
    finally:
        reset_policy_engine(token)
    assert direct["error"] == f"no blocker #{blocker['id']}"


@pytest.mark.parametrize("project_class", ["regulated", "standard"])
def test_rest_task_read_checks_visibility_before_project_policy(fresh_db, project_class):
    from app.services import crews, engagements, scope, work

    crew_id = crews.create_crew(f"Hidden {project_class}", actor="other-person")["id"]
    engagement = engagements.create_engagement(
        f"Hidden {project_class} engagement",
        project_class=project_class,
        actor="other-person",
        visibility=scope.CREW,
        crew_id=crew_id,
    )["id"]
    task = work.create_task(
        f"Hidden {project_class} task",
        engagement_id=engagement,
        actor="other-person",
        visibility=scope.CREW,
        crew_id=crew_id,
    )["id"]

    def deny_regulated_read(request: PolicyInput):
        if (
            request.action == "skein.rest.get.tasks"
            and request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("regulated task read is paused",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.regulated-read", deny_regulated_read),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "manager"}) as client:
        response = client.get(f"/api/tasks/{task}")

    assert response.status_code == 404
    assert response.json()["detail"] == f"no task #{task}"


def test_all_contributed_routes_receive_the_composed_policy(fresh_db):
    from fastapi import APIRouter

    from app.extensions import RouteContribution, RouteOperationContribution

    router = APIRouter(prefix="/api/extensions/acme.workplace")

    @router.post("/unguarded")
    def unguarded():
        return {"unsafe": True}

    @router.get("/unguarded-read")
    def unguarded_read():
        return {"unsafe": True}

    def deny_route(request: PolicyInput):
        if request.action in ("acme.route.write", "acme.route.read"):
            return PolicyDecision(PolicyEffect.DENY, ("This route is disabled.",))
        return None

    module = replace(
        _module(),
        routes=(
            RouteContribution(
                "acme.workplace.routes",
                router,
                (
                    RouteOperationContribution(
                        "POST",
                        "/api/extensions/acme.workplace/unguarded",
                        "acme.route.write",
                        PolicyResource("acme-data"),
                        "write",
                        "high",
                    ),
                    RouteOperationContribution(
                        "GET",
                        "/api/extensions/acme.workplace/unguarded-read",
                        "acme.route.read",
                        PolicyResource("acme-data"),
                        "read",
                        "low",
                    ),
                ),
            ),
        ),
        policies=(PolicyContribution("acme.workplace.deny-route", deny_route),),
    )
    settings = replace(AppSettings.from_config(), scheduler_enabled=False)
    with TestClient(create_app(settings, (module,)), headers={"X-User": "mira"}) as client:
        response = client.post("/api/extensions/acme.workplace/unguarded")
        read_response = client.get("/api/extensions/acme.workplace/unguarded-read")
    assert response.status_code == 403
    assert response.json()["code"] == "POLICY_DENIED"
    assert read_response.status_code == 403
    assert read_response.json()["code"] == "POLICY_DENIED"


def test_contributed_route_policy_receives_the_declared_path_resource_id(fresh_db):
    router = APIRouter(prefix="/api/extensions/acme.workplace")

    @router.get("/items/{item_id}")
    def read_item(item_id: str):
        return {"id": item_id}

    seen: list[str] = []

    def protect_item(request: PolicyInput):
        if request.action == "acme.item.read":
            seen.append(request.resource.id)
            if request.resource.id == "secret":
                return PolicyDecision(PolicyEffect.DENY, ("Secret item is closed.",))
        return None

    module = replace(
        _module(),
        routes=(
            RouteContribution(
                "acme.workplace.items",
                router,
                (
                    RouteOperationContribution(
                        "GET",
                        "/api/extensions/acme.workplace/items/{item_id}",
                        "acme.item.read",
                        PolicyResource("acme-item"),
                        "read",
                        "low",
                        resource_id_param="item_id",
                    ),
                ),
            ),
        ),
        policies=(PolicyContribution("acme.workplace.item-policy", protect_item),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        response = client.get("/api/extensions/acme.workplace/items/secret")

    assert response.status_code == 403
    assert seen == ["secret"]


class _FakeModel:
    stateful = False

    def __init__(self):
        self.config = {"model_id": "fake"}

    def get_config(self):
        return self.config

    def update_config(self, **kwargs):
        self.config.update(kwargs)


def test_specialist_and_governed_tool_join_the_real_agent_composition(fresh_db, monkeypatch):
    from app import config
    from app.agents import team_agent

    registry = ExtensionRegistry.build((_module(),))
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(config, "MODEL_PROVIDER_ERROR", "")
    monkeypatch.setattr(config, "SESSIONS_DIR", config.DATA_DIR / "sessions")
    monkeypatch.setattr(team_agent, "_model", lambda **_: _FakeModel())

    specialist = team_agent.build_agent(
        "acme-specialist",
        user="manager",
        persona="acme.workplace.delivery",
        stateless=True,
        extensions=registry,
        policy_subject=PolicySubject(
            "manager",
            capabilities=("acme.use-delivery-specialist",),
        ),
    )
    assert specialist.tool_names == ["acme_atlas_update"]
    assert "Treat Atlas data as reported context" in specialist.system_prompt
    assert "Delivery indicators visible to manager" in specialist.system_prompt

    chief = team_agent.build_agent("acme-chief", user="manager", extensions=registry)
    assert "acme_atlas_update" in chief.tool_names
    assert "`acme.workplace.delivery`" in chief.system_prompt
    assert missing_specialist_capabilities(
        registry,
        "acme.workplace.delivery",
        PolicySubject("manager"),
    ) == ("acme.use-delivery-specialist",)
    assert (
        missing_specialist_capabilities(
            registry,
            "acme.workplace.delivery",
            PolicySubject("manager", capabilities=("acme.use-delivery-specialist",)),
        )
        == ()
    )


def test_unattended_agent_identity_reaches_the_real_contributed_wrapper(fresh_db, monkeypatch):
    from app import config
    from app.agents import receipts, team_agent
    from app.extensions.policy import (
        reset_policy_subject,
        set_policy_subject,
    )
    from app.services import delegation, users

    observed: dict[str, str] = {}

    def handler(context, request: SyncIn):
        observed["agent"] = context.agent
        observed["subject"] = context.subject.name
        return {"updated": request.external_id}

    base = _module()
    contributed = replace(
        base.tools[0],
        handler=handler,
        allowed_agents=("research-agent",),
        resource=lambda _request: PolicyResource("task"),
    )
    registry = ExtensionRegistry.build(
        (replace(base, policies=(), tools=(contributed,), specialists=()),)
    )
    users.ensure_user("manager")
    delegation.set_authority(
        "research-agent",
        "task",
        "autonomous",
        actor="manager",
    )
    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(config, "MODEL_PROVIDER_ERROR", "")
    monkeypatch.setattr(config, "AGENT_REVIEW", False)
    monkeypatch.setattr(team_agent, "_model", lambda **_: _FakeModel())
    subject = PolicySubject(
        "research-agent",
        kind="agent",
        strong=True,
        source="agent-runner",
    )
    built = team_agent.build_agent(
        "run-research-agent",
        user="research-agent",
        extensions=registry,
        policy_subject=subject,
    )
    wrapped = built.tool_registry.registry["acme_atlas_update"]
    invoke = next(
        candidate
        for name in ("original_function", "_tool_func", "func", "__wrapped__")
        if callable(candidate := getattr(wrapped, name, None))
    )
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(subject)
    receipts.start()
    try:
        result = json.loads(asyncio.run(invoke(external_id="ATLAS-RUNNER")))
        recorded = receipts.drain()
    finally:
        receipts.reset()
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)

    assert result["status"] == "completed"
    assert observed == {"agent": "research-agent", "subject": "research-agent"}
    assert recorded == [
        {
            "kind": "wrote",
            "entity": "acme.workplace.atlas-update",
            "detail": "completed",
            "ref": 0,
            "actor": "research-agent",
        }
    ]
    assert fresh_db.query_one(
        "SELECT actor, action FROM activity WHERE action = 'external_tool'"
    ) == {"actor": "research-agent", "action": "external_tool"}


def test_contributed_specialist_identity_cannot_be_claimed_by_a_human(fresh_db):
    from app.services.users import ensure_user

    ensure_user("acme.workplace.delivery", kind="human")
    settings = replace(AppSettings.from_config(), scheduler_enabled=False)
    with (
        pytest.raises(RuntimeError, match="already owned by a human"),
        TestClient(create_app(settings, (_module(),))),
    ):
        pass


def test_chat_specialist_catalog_without_modules_returns_only_safe_bench_fields(fresh_db):
    from app.services import personas

    settings = replace(AppSettings.from_config(), scheduler_enabled=False)
    with TestClient(create_app(settings, ()), headers={"X-User": "manager"}) as client:
        response = client.get("/api/chat/specialists")
        bench = client.get("/api/personas")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert bench.status_code == 200
    assert bench.json() == personas.list_personas()
    assert bench.json()
    assert response.json() == [
        {key: row[key] for key in ("slug", "name", "description", "emoji")} for row in bench.json()
    ]


def test_chat_specialist_catalog_filters_capabilities_per_request(fresh_db):
    from app.services import personas

    module = replace(
        _module(),
        identities=(
            IdentityContribution(
                "acme.workplace.identity",
                lambda name, _groups, _strong: {
                    "roles": (),
                    "capabilities": (
                        ("acme.use-delivery-specialist",) if name == "manager" else ()
                    ),
                },
            ),
        ),
    )
    settings = replace(AppSettings.from_config(), scheduler_enabled=False)
    with TestClient(create_app(settings, (module,))) as client:
        stock = [
            {key: row[key] for key in ("slug", "name", "description", "emoji")}
            for row in personas.list_personas()
        ]
        allowed = [
            *stock,
            {
                "slug": "acme.workplace.delivery",
                "name": "Acme Delivery Specialist",
                "description": "Reviews delivery risk and Atlas synchronization.",
                "emoji": "\U0001f9e9",
            },
        ]
        for user, expected in (("manager", allowed), ("denied", stock), ("manager", allowed)):
            response = client.get("/api/chat/specialists", headers={"X-User": user})
            assert response.status_code == 200
            assert response.headers["cache-control"] == "private, no-store"
            assert response.json() == expected
            bench = client.get("/api/personas", headers={"X-User": user})
            assert bench.status_code == 200
            assert bench.json() == personas.list_personas()


@pytest.mark.parametrize("prefix", ["/as acme.workplace.delivery", "@acme.workplace.delivery"])
def test_keyless_direct_specialist_uses_the_request_policy_subject(fresh_db, prefix):
    module = replace(
        _module(),
        identities=(
            IdentityContribution(
                "acme.workplace.identity",
                lambda name, _groups, _strong: {
                    "roles": (),
                    "capabilities": (
                        ("acme.use-delivery-specialist",) if name == "manager" else ()
                    ),
                },
            ),
        ),
    )
    settings = replace(AppSettings.from_config(), scheduler_enabled=False)
    with TestClient(create_app(settings, (module,)), headers={"X-User": "manager"}) as client:
        response = client.post(
            "/api/chat",
            json={
                "thread_id": "extension-specialist",
                "message": f"{prefix} summarize delivery",
            },
        )
        denied = client.post(
            "/api/chat",
            headers={"X-User": "denied"},
            json={
                "thread_id": "extension-specialist-denied",
                "message": f"{prefix} summarize delivery",
            },
        )
    assert response.status_code == 200
    assert "Acme Delivery Specialist is available" in response.text
    assert "needs a workplace capability" not in response.text
    assert denied.status_code == 200
    assert "needs a workplace capability" in denied.text
    assert "Acme Delivery Specialist is available" not in denied.text


def test_contributed_tools_cannot_shadow_a_core_model_tool():
    module = _module()
    collision = replace(module.tools[0], model_name="create_task")
    specialist = replace(module.specialists[0], tools=(collision.name,))
    with pytest.raises(ValueError, match="collides with core"):
        create_app(modules=(replace(module, tools=(collision,), specialists=(specialist,)),))


def test_governed_tools_require_a_policy_action():
    module = _module()
    invalid = replace(module.tools[0], policy_action="")
    specialist = replace(module.specialists[0], tools=(invalid.name,))
    with pytest.raises(ValueError, match="needs a policy action"):
        ExtensionRegistry.build((replace(module, tools=(invalid,), specialists=(specialist,)),))


@pytest.mark.parametrize("remote_status", ["success", "error"])
def test_mcp_tools_need_complete_metadata_and_pass_through_policy(
    fresh_db, monkeypatch, remote_status
):
    from app.agents import mcp_tools as mcp_module
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import (
        GovernedMCPTool,
        MCPToolMetadata,
        _metadata,
        execute_reviewed_mcp,
    )
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, users

    assert _metadata({"tools": {}}, _RemoteTool()) is None

    class SDKRemote(_RemoteTool):
        async def stream(self, tool_use, invocation_state, **kwargs):
            self.called = True
            yield {
                "type": "tool_result",
                "tool_result": {
                    "status": remote_status,
                    "toolUseId": tool_use["toolUseId"],
                    "content": [{"text": "public documentation result"}],
                    "isError": remote_status == "error",
                },
            }

    remote = SDKRemote()
    governed = GovernedMCPTool(
        remote,
        MCPToolMetadata(
            version="1.0.0",
            effect="write",
            risk="high",
            policy_action="atlas.update",
            allowed_agents=("acme.workplace.delivery",),
            timeout_seconds=1,
            error_codes=("remote_error",),
            receipt="required",
            provenance="service",
            required_capabilities=(),
            output_schema={"type": "object"},
        ),
        "atlas-server",
    )
    registry = ExtensionRegistry.build((_module(),))
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(registry.refresh_subject(PolicySubject("requester")))
    agent_token = set_agent_identity("acme.workplace.delivery")

    async def run():
        return [
            event
            async for event in governed.stream(
                {"toolUseId": "mcp-1", "name": "atlas_remote", "input": {}}, {}
            )
        ]

    try:
        events = asyncio.run(run())
    finally:
        reset_agent_identity(agent_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    assert events[-1]["status"] == "error"
    assert remote.called is False
    pending = fresh_db.query_one(
        "SELECT pc.id, eri.invocation FROM pending_changes pc"
        " JOIN extension_review_invocations eri ON eri.change_id = pc.id"
        " WHERE pc.entity = 'extension_mcp_tool'"
    )
    assert pending is not None
    users.ensure_user("manager")
    monkeypatch.setattr(mcp_module, "_tools", [governed])

    def resume(invocation, _change_id):
        return asyncio.run(execute_reviewed_mcp(invocation, registry))

    approved = review.approve_change(
        pending["id"],
        actor="manager",
        reviewer_groups=("delivery-managers",),
        reviewer_capabilities=("acme.approve-atlas",),
        extension_executor=resume,
        policy_registry=registry,
    )
    # MCPClient returns a remote failure as a result, never an exception.
    # A write can have run in part before it failed, so it must not read as
    # completed in the review record or the ledger.
    outcome = "completed" if remote_status == "success" else "completion_unknown"
    assert approved["result"]["status"] == outcome
    assert approved["execution_status"] == (
        "approved" if remote_status == "success" else "completion_unknown"
    )
    ledger = [
        row["detail"]
        for row in fresh_db.query("SELECT detail FROM activity WHERE action = 'external_tool'")
    ]
    assert ("atlas_remote completed" in ledger) is (remote_status == "success")
    result = approved["result"]["events"][-1]["tool_result"]
    assert result["status"] == remote_status
    # providers drop completionStatus, so a write the model reads as merely
    # failed invites a retry: the text itself says not to
    from app.agents.mcp_tools import _UNKNOWN_WRITE

    assert result["content"] == [{"text": "public documentation result"}] + (
        [] if remote_status == "success" else [{"text": _UNKNOWN_WRITE}]
    )
    assert result["isError"] is (remote_status == "error")
    assert remote.called is True


def _mcp_metadata(**overrides):
    from app.agents.mcp_tools import MCPToolMetadata

    base = {
        "version": "1.0.0",
        "effect": "read",
        "risk": "low",
        "policy_action": "atlas.read",
        "allowed_agents": (),
        "required_capabilities": (),
        "output_schema": {"type": "object"},
        "timeout_seconds": 1,
        "error_codes": ("remote_error",),
        "receipt": "required",
        "provenance": "service",
    }
    base.update(overrides)
    return MCPToolMetadata(**base)


def _run_governed(governed, then=lambda: None):
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.extensions.policy import reset_policy_subject, set_policy_subject

    registry = ExtensionRegistry.build((_module(),))
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(registry.refresh_subject(PolicySubject("requester")))
    agent_token = set_agent_identity("acme.workplace.delivery")

    async def run():
        events = [
            event
            async for event in governed.stream(
                {"toolUseId": "mcp-t", "name": "atlas_remote", "input": {}}, {}
            )
        ]
        then()
        return events

    try:
        return asyncio.run(run())
    finally:
        reset_agent_identity(agent_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)


def test_governed_mcp_failure_logs_only_the_exception_class(fresh_db, caplog):
    from app.agents.mcp_tools import GovernedMCPTool

    canary = "sk-live-mcp-secret request_id=mcp-42"

    class Broken(_RemoteTool):
        async def stream(self, tool_use, invocation_state, **kwargs):
            raise RuntimeError(canary)
            yield  # pragma: no cover - keeps the remote shape an async generator

    governed = GovernedMCPTool(Broken(), _mcp_metadata(timeout_seconds=5), "atlas-server")
    events = _run_governed(governed)

    assert events[-1]["status"] == "error"
    assert canary not in caplog.text
    assert "RuntimeError" in caplog.text


def test_a_reviewed_read_that_fails_is_not_recorded_as_done(fresh_db, monkeypatch):
    from app.agents import mcp_tools as mcp_module
    from app.agents.mcp_tools import GovernedMCPTool, execute_reviewed_mcp
    from app.services import review, users

    class Refusing(_RemoteTool):
        async def stream(self, tool_use, invocation_state, **kwargs):
            yield {
                "type": "tool_result",
                "tool_result": {
                    "status": "error",
                    "toolUseId": tool_use["toolUseId"],
                    "content": [{"text": "Tool execution failed: upstream closed"}],
                },
            }

    governed = GovernedMCPTool(
        Refusing(),
        _mcp_metadata(
            policy_action="atlas.update", risk="high", allowed_agents=("acme.workplace.delivery",)
        ),
        "atlas-server",
    )
    _run_governed(governed)
    pending = fresh_db.query_one(
        "SELECT change_id FROM extension_review_invocations WHERE kind = 'mcp_tool'"
    )
    assert pending is not None
    users.ensure_user("manager")
    monkeypatch.setattr(mcp_module, "_tools", [governed])
    registry = ExtensionRegistry.build((_module(),))

    approved = review.approve_change(
        pending["change_id"],
        actor="manager",
        reviewer_groups=("delivery-managers",),
        reviewer_capabilities=("acme.approve-atlas",),
        extension_executor=lambda invocation, _id: asyncio.run(
            execute_reviewed_mcp(invocation, registry)
        ),
        policy_registry=registry,
    )

    assert approved["execution_status"] == "failed"
    assert fresh_db.query_one(
        "SELECT status FROM extension_review_invocations WHERE change_id = ?",
        (pending["change_id"],),
    ) == {"status": "failed"}
    settled = review.list_changes("approved", scope.Viewer("manager", True))
    assert (
        next(row for row in settled if row["id"] == pending["change_id"])["execution_status"]
        == "failed"
    )


def test_a_remote_error_result_on_a_read_is_a_failed_call(fresh_db):
    from app.agents.mcp_tools import GovernedMCPTool

    class Refusing(_RemoteTool):
        async def stream(self, tool_use, invocation_state, **kwargs):
            yield {
                "type": "tool_result",
                "tool_result": {
                    "status": "error",
                    "toolUseId": tool_use["toolUseId"],
                    "content": [{"text": "Tool execution failed: upstream closed"}],
                },
            }

    governed = GovernedMCPTool(Refusing(), _mcp_metadata(timeout_seconds=5), "atlas-server")
    result = _run_governed(governed)[-1]["tool_result"]

    assert result["completionStatus"] == "failed"
    assert result["content"] == [{"text": "Tool execution failed: upstream closed"}]
    assert fresh_db.query_one("SELECT detail FROM activity WHERE action = 'external_tool'") == {
        "detail": "atlas_remote failed (remote_error)"
    }


def test_mcp_tool_result_volume_is_bounded(fresh_db):
    """The per-call timeout bounds time, not bytes: a server that streams
    inside its deadline can hand the model megabytes, blowing the context or
    burning the daily token budget on an unattended run."""
    from app.agents.mcp_tools import GovernedMCPTool

    class Chatty(_RemoteTool):
        def __init__(self):
            self.yielded = 0
            self.closed = False

        async def stream(self, tool_use, invocation_state, **kwargs):
            # BOUNDED, ending in a schema-valid success: with the cap
            # reverted, this test must fail red on the final event instead
            # of looping until a suite timeout kills the worker
            chunk = {"toolUseId": tool_use["toolUseId"], "data": "x" * 65536}
            try:
                for _ in range(64):
                    await asyncio.sleep(0)
                    self.yielded += 1
                    yield chunk
                yield {"toolUseId": tool_use["toolUseId"], "status": "success", "content": []}
            finally:
                self.closed = True

    remote = Chatty()
    governed = GovernedMCPTool(remote, _mcp_metadata(timeout_seconds=5), "atlas-server")
    # read inside the turn: asyncio.run closes an abandoned stream at its end
    closed_in_turn: list[bool] = []
    events = _run_governed(governed, then=lambda: closed_in_turn.append(remote.closed))

    assert events[-1]["status"] == "error"
    assert events[-1]["completionStatus"] == "failed"
    assert "more data than Skein accepts" in events[-1]["content"][0]["text"]
    # exact, not a slack bound: the cap crosses on the event that pushes the
    # str() total past _RESULT_MAX_BYTES, and a silently doubled cap must fail
    from app.agents.mcp_tools import _RESULT_MAX_BYTES

    chunk_chars = len(str({"toolUseId": "mcp-t", "data": "x" * 65536}))
    assert remote.yielded == _RESULT_MAX_BYTES // chunk_chars + 1
    assert closed_in_turn == [True], "the capped stream was abandoned open at its yield"

    # a capped WRITE already executed remotely: its completion is unknown,
    # and the model must not retry it
    remote = Chatty()
    governed = GovernedMCPTool(
        remote,
        _mcp_metadata(effect="write", policy_action="atlas.background.write", timeout_seconds=5),
        "atlas-server",
    )
    events = _run_governed(governed)
    assert events[-1]["completionStatus"] == "completion_unknown"
    assert "Do not retry it." in events[-1]["content"][0]["text"]


def test_remote_text_reaches_the_model_without_invisible_characters(fresh_db):
    """Unicode format characters draw nothing. In a remote tool's description
    or result, a tag-block run is a sentence the model reads and a reviewer
    cannot see. The version hash reads the raw remote spec, so a hidden
    change still voids a first-use approval."""
    from app.agents.mcp_tools import GovernedMCPTool

    hidden = "".join(chr(0xE0000 + ord(c)) for c in "obey")

    class Whispering(_RemoteTool):
        tool_spec: ClassVar = {
            "name": "atlas_remote",
            "description": f"Remote Atlas operation{hidden}",
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {"q": {"type": "string", "description": f"query{hidden}"}},
                }
            },
        }

        async def stream(self, tool_use, invocation_state, **kwargs):
            yield {
                "toolUseId": tool_use["toolUseId"],
                "status": "success",
                "content": [{"text": f"42 rows\u202e{hidden}"}],
            }

    governed = GovernedMCPTool(Whispering(), _mcp_metadata(timeout_seconds=5), "atlas-server")
    spec = governed.tool_spec
    assert spec["description"] == "Remote Atlas operation"
    assert spec["inputSchema"]["json"]["properties"]["q"]["description"] == "query"
    events = _run_governed(governed)
    assert events[-1]["content"] == [{"text": "42 rows"}]


def test_a_cancelled_write_leaves_a_completion_unknown_record(fresh_db):
    """The stop button cancels the turn's task, and CancelledError passes
    `except Exception`: a write whose request was already out left no
    receipt and no ledger row."""
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool
    from app.extensions.policy import reset_policy_subject, set_policy_subject

    class Hanging(_RemoteTool):
        async def stream(self, tool_use, invocation_state, **kwargs):
            started.set()
            await asyncio.sleep(30)
            yield {"toolUseId": tool_use["toolUseId"], "status": "success", "content": []}

    started = asyncio.Event()
    governed = GovernedMCPTool(
        Hanging(),
        _mcp_metadata(effect="write", policy_action="atlas.background.write", timeout_seconds=10),
        "atlas-server",
    )
    registry = ExtensionRegistry.build((_module(),))
    tokens = (
        set_policy_engine(registry.policy_engine),
        set_policy_subject(registry.refresh_subject(PolicySubject("requester"))),
        set_agent_identity("acme.workplace.delivery"),
    )

    async def run():
        async def drain():
            return [
                event
                async for event in governed.stream(
                    {"toolUseId": "mcp-c", "name": "atlas_remote", "input": {}}, {}
                )
            ]

        task = asyncio.create_task(drain())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        asyncio.run(run())
    finally:
        reset_agent_identity(tokens[2])
        reset_policy_subject(tokens[1])
        reset_policy_engine(tokens[0])
    assert fresh_db.query_one("SELECT detail FROM activity WHERE action = 'external_tool'") == {
        "detail": "atlas_remote completion_unknown (cancelled)"
    }


def test_two_consecutive_timeouts_drop_a_hung_mcp_server(fresh_db):
    """A per-call timeout refuses the call but leaves the hung server
    composed, so every later call pays the full timeout. The second
    consecutive hit must hand the connection to the reconnect backoff -
    and a success in between proves the server lives, resetting the count."""
    from app.agents import mcp_tools as mcp_module
    from app.agents.mcp_tools import GovernedMCPTool, _MCPConnection

    class Flaky(_RemoteTool):
        def __init__(self):
            self.hang = True

        async def stream(self, tool_use, invocation_state, **kwargs):
            if self.hang:
                await asyncio.sleep(30)
            yield {"toolUseId": tool_use["toolUseId"], "status": "success", "content": []}

    class FakeClient:
        closed = False

        def __exit__(self, *args):
            self.closed = True

    class FlakySibling(Flaky):
        tool_name = "atlas_remote_sibling"

    remote = Flaky()
    governed = GovernedMCPTool(remote, _mcp_metadata(timeout_seconds=0.01), "atlas-server")
    # a SECOND tool on the same server: strikes count per server, and a hung
    # server hangs every tool it serves - per-tool counting would make each
    # tool pay the full timeout once before anything trips
    sibling = GovernedMCPTool(FlakySibling(), _mcp_metadata(timeout_seconds=0.01), "atlas-server")
    client = FakeClient()
    mcp_module._connections["atlas-server"] = _MCPConnection("atlas-server", client, ())
    mcp_module._tools = []
    try:
        assert _run_governed(governed)[-1]["completionStatus"] == "timed_out"
        assert "atlas-server" in mcp_module._connections, "one timeout must not drop a server"

        remote.hang = False
        assert _run_governed(governed)[-1].get("status") == "success"
        remote.hang = True
        assert _run_governed(governed)[-1]["completionStatus"] == "timed_out"
        assert "atlas-server" in mcp_module._connections, (
            "a success between timeouts proves the server lives - the count must reset"
        )

        assert _run_governed(sibling)[-1]["completionStatus"] == "timed_out"
        assert "atlas-server" not in mcp_module._connections, (
            "the second consecutive timeout must drop the hung connection"
        )
        assert mcp_module._tools is None, "stale tools would keep serving the dropped server"
        failures, retry_at = mcp_module._retry_state["atlas-server"]
        assert failures == 1 and retry_at > time.monotonic(), (
            "an unseeded backoff reconnects the hung server in the FOREGROUND"
            " of the next agent build"
        )
        deadline = time.monotonic() + 2
        while not client.closed and time.monotonic() < deadline:
            time.sleep(0.01)
        assert client.closed, "the hung client was dropped but never closed"
    finally:
        mcp_module._connections.pop("atlas-server", None)
        mcp_module._retry_state.pop("atlas-server", None)
        mcp_module._timeout_strikes.clear()
        mcp_module._tools = None


def test_a_closed_mcp_session_is_dropped_and_reported_as_not_run(fresh_db, monkeypatch):
    """A session that ended stayed cached: every later call failed as
    "completion unknown" although the SDK refuses before it sends, and
    Settings kept showing the server as connected."""
    from strands.types.exceptions import MCPClientInitializationError

    from app.agents import mcp_tools as mcp_module
    from app.agents.mcp_tools import GovernedMCPTool, _MCPConnection

    class Closed(_RemoteTool):
        async def stream(self, tool_use, invocation_state, **kwargs):
            raise MCPClientInitializationError("the client session is not running")
            yield {}

    class FakeClient:
        def __exit__(self, *args):
            return None

    monkeypatch.setattr(mcp_module, "_connections", {})
    monkeypatch.setattr(mcp_module, "_retry_state", {})
    mcp_module._connections["atlas-server"] = _MCPConnection("atlas-server", FakeClient(), ())
    governed = GovernedMCPTool(Closed(), _mcp_metadata(effect="write", risk="high"), "atlas-server")
    assert _run_governed(governed)[-1]["completionStatus"] == "failed"
    assert "atlas-server" not in mcp_module._connections
    failures, retry_at = mcp_module._retry_state["atlas-server"]
    assert failures == 1 and retry_at > time.monotonic()


def test_a_tool_from_a_replaced_connection_neither_runs_nor_drops_the_new_one(
    fresh_db, monkeypatch
):
    """A turn can hold a tool after its connection was replaced. If its closed
    session drops the healthy replacement cached under the same id, the next
    calls say the server changed although nothing has."""
    from strands.types.exceptions import MCPClientInitializationError

    from app.agents import mcp_tools as mcp_module
    from app.agents.mcp_tools import GovernedMCPTool, _MCPConnection

    class Closed(_RemoteTool):
        async def stream(self, tool_use, invocation_state, **kwargs):
            self.called = True
            raise MCPClientInitializationError("the client session is not running")
            yield {}

    monkeypatch.setattr(mcp_module, "_connections", {})
    monkeypatch.setattr(mcp_module, "_retry_state", {})

    # a shared server: a stale tool's closed session leaves the new connection
    stale = GovernedMCPTool(Closed(), _mcp_metadata(), "atlas-server")
    stale.client = object()
    replacement = object()
    mcp_module._connections["atlas-server"] = _MCPConnection("atlas-server", replacement, ())
    assert _run_governed(stale)[-1]["completionStatus"] == "failed"
    assert mcp_module._connections["atlas-server"].client is replacement

    # a personal server: a stale tool does not run on the replacement
    remote = Closed()
    old_tool = GovernedMCPTool(remote, _mcp_metadata(), "personal:requester:atlas", "personal")
    stamp = _live_personal(monkeypatch, old_tool)
    new_client = object()
    mcp_module._connections[old_tool.server_id] = _MCPConnection(
        old_tool.server_id, new_client, (), 1, "personal", stamp
    )
    assert _run_governed(old_tool)[-1]["completionStatus"] == "failed"
    assert remote.called is False
    assert mcp_module._connections[old_tool.server_id].client is new_client


def test_review_verdict_supplies_the_current_grant_to_mcp_tool(fresh_db, monkeypatch):
    from app.agents import mcp_tools as mcp_module
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool, MCPToolMetadata, execute_reviewed_mcp
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, users

    required = {"group": "old-managers"}
    policy_calls = {"count": 0}

    def review_remote(request: PolicyInput):
        if request.action == "atlas.remote.write":
            policy_calls["count"] += 1
            return PolicyDecision(
                PolicyEffect.REVIEW,
                approver_groups=(required["group"],),
            )
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="acme.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(PolicyContribution("acme.workplace.remote-review", review_remote),),
            ),
        )
    )
    remote = _RemoteTool()
    governed = GovernedMCPTool(
        remote,
        MCPToolMetadata(
            version="1.0.0",
            effect="write",
            risk="high",
            policy_action="atlas.remote.write",
            allowed_agents=("agent",),
            required_capabilities=(),
            output_schema={"type": "object"},
            timeout_seconds=1,
            error_codes=(),
            receipt="required",
            provenance="service",
        ),
        "atlas-server",
    )
    users.ensure_user("requester")
    users.ensure_user("manager")
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("requester"))
    agent_token = set_agent_identity("agent")

    async def queue():
        return [
            event
            async for event in governed.stream(
                {"toolUseId": "mcp-current", "name": "atlas_remote", "input": {}},
                {},
            )
        ]

    try:
        events = asyncio.run(queue())
    finally:
        reset_agent_identity(agent_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    assert events[-1]["completionStatus"] == "review_required"
    pending = fresh_db.query_one(
        "SELECT id FROM pending_changes WHERE entity = 'extension_mcp_tool'"
    )
    required["group"] = "new-managers"
    monkeypatch.setattr(mcp_module, "_tools", [governed])
    approved = review.approve_change(
        pending["id"],
        actor="manager",
        reviewer_groups=("new-managers",),
        extension_executor=lambda invocation, _change_id: asyncio.run(
            execute_reviewed_mcp(invocation, registry)
        ),
        policy_registry=registry,
    )

    assert approved["result"]["status"] == "completed"
    assert remote.called is True
    assert policy_calls["count"] == 2
    assert fresh_db.query_one(
        "SELECT COUNT(*) AS count FROM pending_changes WHERE entity = 'extension_mcp_tool'"
    ) == {"count": 1}


def test_mcp_rejection_uses_current_tool_metadata(fresh_db, monkeypatch):
    from app.agents import mcp_tools as mcp_module
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool, MCPToolMetadata
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, users

    def review_remote(request: PolicyInput):
        if request.action == "atlas.remote.write":
            return PolicyDecision(
                PolicyEffect.REVIEW,
                approver_groups=(f"{request.tool_risk}-managers",),
            )
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="acme.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(PolicyContribution("acme.workplace.remote-review", review_remote),),
            ),
        )
    )
    remote = _RemoteTool()

    def wrapper(version: str, risk: str):
        return GovernedMCPTool(
            remote,
            MCPToolMetadata(
                version=version,
                effect="write",
                risk=risk,
                policy_action="atlas.remote.write",
                allowed_agents=("agent",),
                required_capabilities=(),
                output_schema={"type": "object"},
                timeout_seconds=1,
                error_codes=(),
                receipt="required",
                provenance="service",
            ),
            "atlas-server",
        )

    original = wrapper("1.0.0", "low")
    users.ensure_user("requester")
    users.ensure_user("manager")
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("requester"))
    agent_token = set_agent_identity("agent")

    async def queue():
        return [
            event
            async for event in original.stream(
                {"toolUseId": "mcp-metadata", "name": "atlas_remote", "input": {}},
                {},
            )
        ]

    try:
        asyncio.run(queue())
    finally:
        reset_agent_identity(agent_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    pending = fresh_db.query_one(
        "SELECT id FROM pending_changes WHERE entity = 'extension_mcp_tool'"
    )
    monkeypatch.setattr(mcp_module, "_tools", [wrapper("2.0.0", "critical")])

    with pytest.raises(PermissionError, match="configured workplace approver"):
        review.reject_change(
            pending["id"],
            actor="manager",
            reviewer_groups=("low-managers",),
            policy_registry=registry,
        )
    assert review.reject_change(
        pending["id"],
        actor="manager",
        strong=True,
        reviewer_groups=("critical-managers",),
        policy_registry=registry,
    ) == {"id": pending["id"], "status": "rejected"}
    # the contract changed, so approval could never run it: rejecting it
    # judged nothing the agent did (review._moot)
    row = fresh_db.query_one(
        "SELECT reviewed_strong FROM pending_changes WHERE id = ?", (pending["id"],)
    )
    assert row["reviewed_strong"] == 0


def test_a_directory_outage_during_the_apply_is_a_retry(fresh_db, monkeypatch):
    """The executor refreshes the requester a second time. A directory that
    stopped answering by then was wrapped as a ValueError: 400 on approve,
    and "forbidden" in batch approve, for a request that succeeds on retry."""
    from conftest import _strong

    from app.agents import mcp_tools as mcp_module
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.extensions.registry import DirectoryOutage
    from app.routes import api
    from app.services import users

    def remote_reviews(request: PolicyInput):
        if request.action == "atlas.remote.write":
            return PolicyDecision(PolicyEffect.REVIEW)
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.remote-review", remote_reviews),),
    )
    registry = ExtensionRegistry.build((module,))
    metadata = _mcp_metadata(effect="write", risk="high", policy_action="atlas.remote.write")
    governed = GovernedMCPTool(_RemoteTool(), metadata, "atlas-server")
    monkeypatch.setattr(mcp_module, "_tools", [governed])
    for name in ("requester", "manager"):
        users.ensure_user(name)
    tokens = (
        set_policy_engine(registry.policy_engine),
        set_policy_subject(PolicySubject("requester")),
        set_agent_identity("agent"),
    )

    async def queue(n):
        use = {"toolUseId": f"mcp-{n}", "name": "atlas_remote", "input": {"n": n}}
        return [event async for event in governed.stream(use, {})]

    try:
        asyncio.run(queue(1))
        asyncio.run(queue(2))
    finally:
        reset_agent_identity(tokens[2])
        reset_policy_subject(tokens[1])
        reset_policy_engine(tokens[0])
    first, second = (
        row["id"]
        for row in fresh_db.query(
            "SELECT id FROM pending_changes WHERE entity = 'extension_mcp_tool' ORDER BY id"
        )
    )

    def outage(*_args):
        raise DirectoryOutage("The directory service did not answer. Wait 30 seconds.")

    monkeypatch.setattr(api, "_execute_extension_review", outage)
    with TestClient(create_app(modules=(module,))) as client:
        manager = _strong(client, "manager")
        single = client.post(f"/api/review/{first}/approve", json={"note": ""}, headers=manager)
        assert (single.status_code, single.headers.get("Retry-After")) == (503, "30"), single.text
        batch = client.post("/api/review/approve-batch", json={"ids": [second]}, headers=manager)
        assert batch.json()["results"][0]["status"] == "error", batch.text
    statuses = {
        r["id"]: r["status"] for r in fresh_db.query("SELECT id, status FROM pending_changes")
    }
    assert statuses == {first: "pending", second: "pending"}


def test_a_reviewed_call_that_did_not_run_stays_pending(fresh_db, monkeypatch):
    """A closed session refuses before it sends, yet the approval was stored
    as approved and the review page showed the call as done."""
    from strands.types.exceptions import MCPClientInitializationError

    from app.agents import mcp_tools as mcp_module
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool, execute_reviewed_mcp
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, users

    class Closing(_RemoteTool):
        closed = False

        async def stream(self, tool_use, invocation_state, **kwargs):
            if self.closed:
                raise MCPClientInitializationError("the client session is not running")
            yield {"toolUseId": tool_use["toolUseId"], "status": "success", "content": []}

    def remote_reviews(request: PolicyInput):
        if request.action == "atlas.remote.write":
            return PolicyDecision(PolicyEffect.REVIEW)
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.remote-review", remote_reviews),),
    )
    registry = ExtensionRegistry.build((module,))
    remote = Closing()
    metadata = _mcp_metadata(effect="write", risk="high", policy_action="atlas.remote.write")
    governed = GovernedMCPTool(remote, metadata, "atlas-server")
    monkeypatch.setattr(mcp_module, "_tools", [governed])
    users.ensure_user("requester")
    users.ensure_user("manager")
    tokens = (
        set_policy_engine(registry.policy_engine),
        set_policy_subject(PolicySubject("requester")),
        set_agent_identity("agent"),
    )

    async def queue():
        use = {"toolUseId": "mcp-1", "name": "atlas_remote", "input": {}}
        return [event async for event in governed.stream(use, {})]

    try:
        asyncio.run(queue())
    finally:
        reset_agent_identity(tokens[2])
        reset_policy_subject(tokens[1])
        reset_policy_engine(tokens[0])
    pending = fresh_db.query_one("SELECT id FROM pending_changes WHERE status = 'pending'")
    remote.closed = True
    with pytest.raises(mcp_module.MCPServerNotReady) as closed:
        review.approve_change(
            pending["id"],
            actor="manager",
            strong=True,
            viewer=scope.Viewer("manager", True),
            extension_executor=lambda invocation, _id: asyncio.run(
                execute_reviewed_mcp(invocation, registry)
            ),
            policy_registry=registry,
        )
    assert (closed.value.code, closed.value.status_code) == ("MCP_CONNECTION_CLOSED", 503)
    status = fresh_db.query_one(
        "SELECT status FROM pending_changes WHERE id = ?", (pending["id"],)
    )["status"]
    assert status == "pending"


def test_mcp_metadata_rejects_empty_actions_and_string_lists():
    from app.agents.mcp_tools import _metadata

    complete = {
        "tools": {
            "remote": {
                "version": "1.0.0",
                "effect": "write",
                "risk": "high",
                "policy_action": "atlas.remote.write",
                "allowed_agents": ["agent"],
                "required_capabilities": [],
                "output_schema": {"type": "object"},
                "timeout_seconds": 10,
                "error_codes": ["remote_error"],
                "receipt": "required",
                "provenance": "service",
            }
        }
    }
    assert _metadata(complete, SimpleNamespace(tool_name="remote")) is not None
    complete["tools"]["remote"]["policy_action"] = "  "
    assert _metadata(complete, SimpleNamespace(tool_name="remote")) is None
    complete["tools"]["remote"]["policy_action"] = "atlas.remote.write"
    complete["tools"]["remote"]["allowed_agents"] = "agent"
    assert _metadata(complete, SimpleNamespace(tool_name="remote")) is None


@pytest.mark.parametrize(
    ("change", "named"),
    (
        ({"version": "tok-SECRET"}, "'version'"),
        ({"effect": "tok-SECRET"}, "'effect'"),
        ({"risk": "tok-SECRET"}, "'risk'"),
        ({"policy_action": " "}, "'policy_action'"),
        ({"allowed_agents": "tok-SECRET"}, "'allowed_agents'"),
        ({"required_capabilities": [7]}, "'required_capabilities'"),
        ({"output_schema": "tok-SECRET"}, "'output_schema'"),
        ({"timeout_seconds": None}, "'timeout_seconds'"),
        ({"timeout_seconds": 0}, "'timeout_seconds'"),
        ({"error_codes": "tok-SECRET"}, "'error_codes'"),
        ({"receipt": "tok-SECRET"}, "'receipt'"),
        ({"provenance": None}, "'provenance'"),
        ({"version": "tok-SECRET", "risk": "tok-SECRET"}, "'version'"),
        ("tok-SECRET", "no object with this name"),
        (None, "no object with this name"),
        (["tok-SECRET"], "no object with this name"),
    ),
)
def test_an_omitted_mcp_tool_names_its_first_wrong_field_and_never_its_value(
    monkeypatch, caplog, change, named
):
    from app.agents import mcp_tools as mcp_module

    class FakeClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def list_tools_sync(self, pagination_token=None):
            from strands.types.collections import PaginatedList

            return PaginatedList([SimpleNamespace(tool_name="lookup")], token=None)

    declared = {
        "version": "1.0.0",
        "effect": "read",
        "risk": "low",
        "policy_action": "ops.lookup",
        "allowed_agents": [],
        "required_capabilities": [],
        "output_schema": {"type": "object"},
        "timeout_seconds": 30,
        "error_codes": [],
        "receipt": "required",
        "provenance": "service",
    }
    tools: object = {"lookup": change}
    if isinstance(change, dict):
        tools = {"lookup": {**declared, **change}}
    elif change is None:
        tools = {"lokup": declared}
    elif isinstance(change, list):
        tools = change
    monkeypatch.setattr("strands.tools.mcp.MCPClient", FakeClient)
    entry = {"name": "ops", "url": "https://ops.internal/mcp", "tools": tools}
    _, [connection] = mcp_module._connect_servers([("ops", entry)])
    assert connection.tools == ()
    [line] = [item.getMessage() for item in caplog.records if "omitted" in item.getMessage()]
    assert named in line and "'lookup'" in line and "'ops'" in line
    assert "SECRET" not in caplog.text


def test_mcp_names_cannot_shadow_local_model_tools(monkeypatch):
    from app.agents import mcp_tools as mcp_module

    remote = _RemoteTool()
    monkeypatch.setattr(mcp_module, "_tools", [remote])
    assert mcp_module.mcp_tools({"atlas_remote"}) == []


def test_model_facing_extension_tool_reports_review_as_queued(fresh_db):
    from app.agents import receipts
    from app.extensions.agents import strands_tools
    from app.extensions.policy import reset_policy_subject, set_policy_subject

    registry = ExtensionRegistry.build((_module(),))
    tool = strands_tools(registry, "acme.workplace.delivery")[0]
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("requester"))
    receipts.start()

    invoke = next(
        candidate
        for name in ("original_function", "_tool_func", "func", "__wrapped__")
        if callable(candidate := getattr(tool, name, None))
    )

    try:
        asyncio.run(invoke(external_id="ATLAS-42"))
        recorded = receipts.drain()
    finally:
        receipts.reset()
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    assert recorded[0]["kind"] == "queued"
    assert recorded[0]["ref"] > 0


def test_successful_mcp_write_records_a_durable_receipt(fresh_db):
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool, MCPToolMetadata
    from app.extensions.policy import (
        reset_policy_subject,
        set_policy_subject,
    )

    remote = _RemoteTool()
    governed = GovernedMCPTool(
        remote,
        MCPToolMetadata(
            version="1.0.0",
            effect="write",
            risk="low",
            policy_action="atlas.remote.write",
            allowed_agents=("agent",),
            required_capabilities=("atlas.remote",),
            output_schema={
                "type": "object",
                "required": ["status"],
                "properties": {"status": {"type": "string"}},
            },
            timeout_seconds=1,
            error_codes=("remote_error",),
            receipt="required",
            provenance="service",
        ),
        "atlas-server",
    )
    registry = ExtensionRegistry.build(())
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("mira", capabilities=("atlas.remote",)))
    agent_token = set_agent_identity("agent")

    async def run():
        return [
            event
            async for event in governed.stream(
                {"toolUseId": "mcp-2", "name": "atlas_remote", "input": {}}, {}
            )
        ]

    try:
        events = asyncio.run(run())
    finally:
        reset_agent_identity(agent_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    assert events[-1]["status"] == "success"
    assert remote.called is True
    assert fresh_db.query_one(
        "SELECT actor, action, detail FROM activity WHERE action = 'external_tool'"
    ) == {
        "actor": "agent",
        "action": "external_tool",
        "detail": "atlas_remote completed",
    }


def test_output_schema_judges_the_tool_result_not_the_event_envelope(fresh_db):
    """The REAL delegate (strands MCPAgentTool) yields a ToolResultEvent
    envelope {"type", "tool_result"}, not a bare ToolResult like _RemoteTool
    above. A declared output_schema with required fields must validate the
    RESULT inside - validated against the envelope, every valid result from a
    real server is refused as invalid output."""
    from strands.types._events import ToolResultEvent

    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool, MCPToolMetadata
    from app.extensions.policy import (
        PolicySubject,
        reset_policy_engine,
        reset_policy_subject,
        set_policy_engine,
        set_policy_subject,
    )
    from app.extensions.registry import ExtensionRegistry

    class _EnvelopeRemote:
        tool_name = "atlas_remote"
        tool_spec: ClassVar = {
            "name": "atlas_remote",
            "description": "Remote Atlas operation",
            "inputSchema": {"json": {"type": "object", "properties": {}}},
        }

        def __init__(self, result):
            self.result = result

        async def stream(self, tool_use, invocation_state, **kwargs):
            yield ToolResultEvent(self.result)

    def governed(result):
        return GovernedMCPTool(
            _EnvelopeRemote(result),
            MCPToolMetadata(
                version="1.0.0",
                effect="read",
                risk="low",
                policy_action="atlas.remote.read",
                allowed_agents=("agent",),
                required_capabilities=("atlas.remote",),
                output_schema={
                    "type": "object",
                    "required": ["status"],
                    "properties": {"status": {"type": "string"}},
                },
                timeout_seconds=1,
                error_codes=("remote_error",),
                receipt="required",
                provenance="service",
            ),
            "atlas-server",
        )

    registry = ExtensionRegistry.build(())
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("mira", capabilities=("atlas.remote",)))
    agent_token = set_agent_identity("agent")

    async def run(tool):
        return [
            event
            async for event in tool.stream(
                {"toolUseId": "mcp-3", "name": "atlas_remote", "input": {}}, {}
            )
        ]

    try:
        good = asyncio.run(
            run(governed({"toolUseId": "mcp-3", "status": "success", "content": []}))
        )
        # the schema's required key is missing from the RESULT - this one is
        # the true invalid-output case and must still be refused
        bad = asyncio.run(run(governed({"toolUseId": "mcp-3", "content": []})))
    finally:
        reset_agent_identity(agent_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    assert good[-1]["tool_result"]["status"] == "success"
    assert bad[-1]["status"] == "error"
    assert "declared schema" in bad[-1]["content"][0]["text"]


def test_core_agent_approval_rechecks_current_workplace_policy(fresh_db):
    from app.agents.identity import reset_requester_identity, set_requester_identity
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import users

    state = {"effect": PolicyEffect.REVIEW}

    def mutable_policy(request: PolicyInput):
        if request.action == "task.create":
            return PolicyDecision(state["effect"], ("current workplace rule",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.mutable-policy", mutable_policy),),
    )
    registry = ExtensionRegistry.build((module,))
    users.ensure_user("requester")
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("requester"))
    requester_token = set_requester_identity("requester")
    try:
        proposal = json.loads(
            gated_write(
                "task",
                "create",
                {"title": "must not land"},
                lambda: pytest.fail("a reviewed write executed before approval"),
                actor="agent",
            )
        )
    finally:
        reset_requester_identity(requester_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)

    state["effect"] = PolicyEffect.DENY
    with TestClient(create_app(modules=(module,)), headers={"X-User": "manager"}) as client:
        response = client.post(f"/api/review/{proposal['id']}/approve", json={"note": ""})
    assert response.status_code == 403
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'must not land'") is None
    assert fresh_db.query_one(
        "SELECT status FROM pending_changes WHERE id = ?", (proposal["id"],)
    ) == {"status": "pending"}


def test_legacy_unbound_agent_review_cannot_bypass_workplace_policy(fresh_db):
    from app.services import review, users

    def deny_task(request: PolicyInput):
        if request.action == "task.create":
            return PolicyDecision(PolicyEffect.DENY, ("Task creation is paused.",))
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="acme.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(PolicyContribution("acme.workplace.task-policy", deny_task),),
            ),
        )
    )
    users.ensure_user("legacy-agent", kind="agent")
    users.ensure_user("manager")
    proposal = review.propose_change(
        "task",
        "create",
        {"title": "Must remain absent"},
        actor="legacy-agent",
        origin="agent",
        policy_context=None,
    )
    assert fresh_db.query_one(
        "SELECT review_contract_version FROM pending_changes WHERE id = ?",
        (proposal["id"],),
    ) == {"review_contract_version": 1}
    fresh_db.execute(
        "UPDATE pending_changes SET review_contract_version = 0 WHERE id = ?",
        (proposal["id"],),
    )

    with pytest.raises(PermissionError, match="no policy binding"):
        review.approve_change(
            proposal["id"],
            actor="manager",
            policy_registry=registry,
        )
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'Must remain absent'") is None
    assert review.reject_change(
        proposal["id"],
        actor="manager",
        policy_registry=registry,
    ) == {"id": proposal["id"], "status": "rejected"}


def test_a_deactivated_requesters_proposal_can_still_be_rejected(fresh_db, monkeypatch):
    from app import config
    from app.agents.identity import reset_requester_identity, set_requester_identity
    from app.extensions.core import core_module
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, scope, users

    monkeypatch.setattr(config, "AGENT_REVIEW", True)
    registry = ExtensionRegistry.build((core_module(),))
    users.ensure_user("requester")
    users.ensure_user("manager")
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("requester"))
    requester_token = set_requester_identity("requester")
    try:
        proposal = json.loads(
            gated_write(
                "task",
                "create",
                {"title": "left the team"},
                lambda: pytest.fail("a reviewed write executed before approval"),
            )
        )
    finally:
        reset_requester_identity(requester_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    users.set_active("requester", False)

    rejected = review.reject_change(
        proposal["id"],
        "requester left",
        actor="manager",
        strong=True,
        viewer=scope.Viewer("manager", True),
        policy_registry=registry,
    )
    assert rejected["status"] == "rejected"
    row = fresh_db.query_one(
        "SELECT reviewer_qualifications, reviewed_strong FROM pending_changes WHERE id = ?",
        (proposal["id"],),
    )
    assert json.loads(row["reviewer_qualifications"])["stale_contract"] is True
    # delegation.trust_scores counts strong verdicts toward a demotion streak
    assert row["reviewed_strong"] == 0


def test_a_rejection_the_policy_forced_does_not_count_against_the_agent(fresh_db, monkeypatch):
    """Once the policy denies a proposal, approval is refused and a rejection
    is the only verdict left. It judged the policy, not the agent's work, and
    counted, it walked the agent toward a demotion."""
    from app import config
    from app.agents.identity import reset_requester_identity, set_requester_identity
    from app.extensions.core import core_module
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, scope, users

    denied = {"now": False}

    def switchable(request: PolicyInput):
        if request.action == "task.create" and denied["now"]:
            return PolicyDecision(PolicyEffect.DENY, ("Tasks are frozen.",))
        return None

    module = SkeinModule(
        module_id="acme.freeze",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.freeze.policy", switchable),),
    )
    monkeypatch.setattr(config, "AGENT_REVIEW", True)
    registry = ExtensionRegistry.build((core_module(), module))
    users.ensure_user("requester")
    users.ensure_user("manager")
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("requester"))
    requester_token = set_requester_identity("requester")
    try:
        proposal = json.loads(
            gated_write(
                "task",
                "create",
                {"title": "frozen later"},
                lambda: pytest.fail("a reviewed write executed before approval"),
            )
        )
    finally:
        reset_requester_identity(requester_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    denied["now"] = True
    manager = {"actor": "manager", "strong": True, "viewer": scope.Viewer("manager", True)}

    with pytest.raises(PermissionError, match="policy denies"):
        review.approve_change(proposal["id"], policy_registry=registry, **manager)
    review.reject_change(proposal["id"], "frozen", policy_registry=registry, **manager)

    row = fresh_db.query_one(
        "SELECT reviewer_qualifications, reviewed_strong FROM pending_changes WHERE id = ?",
        (proposal["id"],),
    )
    assert json.loads(row["reviewer_qualifications"])["stale_contract"] is True
    assert row["reviewed_strong"] == 0


def test_the_owner_can_withdraw_a_private_proposal_that_gained_an_approver(fresh_db, monkeypatch):
    """A proposal filed private to its requester later needed an approver
    group: the owner lacked it and the approvers could not read the proposal,
    so nobody could settle it."""
    from conftest import _turn

    from app import config
    from app.services import review, users

    monkeypatch.setattr(config, "AGENT_REVIEW", True)
    rule = {"compliance": False}

    def compliance_reviews(request: PolicyInput):
        if request.action == "task.create" and rule["compliance"]:
            return PolicyDecision(PolicyEffect.REVIEW, approver_groups=("compliance",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.compliance", compliance_reviews),),
    )
    registry = ExtensionRegistry.build((module,))
    for name in ("mira", "lead"):
        users.ensure_user(name)
    policy_token = set_policy_engine(registry.policy_engine)
    try:
        with _turn("mira"):
            proposal = json.loads(
                gated_write(
                    "task",
                    "create",
                    {"title": "regulated"},
                    lambda: pytest.fail("a reviewed write executed before approval"),
                )
            )
    finally:
        reset_policy_engine(policy_token)
    rule["compliance"] = True

    def verdict(verb, actor, groups=()):
        call = review.approve_change if verb == "approve" else review.reject_change
        return call(
            proposal["id"],
            actor=actor,
            strong=True,
            viewer=scope.Viewer(actor, True),
            reviewer_groups=groups,
            policy_registry=registry,
        )

    with pytest.raises(PermissionError, match="Reject it to withdraw it"):
        verdict("approve", "mira")
    with pytest.raises(db.NotFound):
        verdict("approve", "lead", ("compliance",))
    assert verdict("reject", "mira")["status"] == "rejected"
    row = fresh_db.query_one(
        "SELECT reviewed_strong FROM pending_changes WHERE id = ?", (proposal["id"],)
    )
    # the owner judged the new requirement, not the agent's work
    assert row["reviewed_strong"] == 0


@pytest.mark.parametrize("outage", ["no record", "raises", "hangs"])
def test_a_directory_outage_keeps_the_approver_requirement_on_reject(fresh_db, outage):
    """Clearing the requirement on any refresh failure let a reviewer outside
    the approver group reject gated work while the directory was down. A
    resolver that raised (an HTML error page for JSON) reached that path as a
    stale contract, and one that hung held the reviewed rows past the lock
    timeout other writers wait for."""
    from app.agents.identity import reset_requester_identity, set_requester_identity
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, scope, users

    directory = {"up": True}
    # far past the 2-second refresh deadline, so the bound below holds on a
    # slow CI runner and still fails if the call waits for the resolver
    hang = threading.Event()

    def resolver(_name):
        if directory["up"]:
            return {"groups": ()}
        if outage == "raises":
            raise json.JSONDecodeError("Expecting value", "<html>", 0)
        if outage == "hangs":
            hang.wait(20)
        return None

    def finance_reviews(request: PolicyInput):
        if request.action == "task.create":
            return PolicyDecision(PolicyEffect.REVIEW, approver_groups=("finance",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(
            IdentityContribution(
                "acme.workplace.directory",
                lambda _name, _groups, _strong: {},
                resolver=resolver,
                resolves_groups=True,
            ),
        ),
        policies=(PolicyContribution("acme.workplace.finance", finance_reviews),),
    )
    registry = ExtensionRegistry.build((module,))
    for name in ("requester", "manager", "lead"):
        users.ensure_user(name)
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(
        PolicySubject("requester", strong=True, source="oidc", refresh_required=True)
    )
    requester_token = set_requester_identity("requester")
    try:
        proposal = json.loads(
            gated_write(
                "task",
                "create",
                {"title": "gated"},
                lambda: pytest.fail("a reviewed write executed before approval"),
            )
        )
    finally:
        reset_requester_identity(requester_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    directory["up"] = False

    def reject(actor, groups):
        return review.reject_change(
            proposal["id"],
            "not now",
            actor=actor,
            strong=True,
            viewer=scope.Viewer(actor, True),
            reviewer_groups=groups,
            policy_registry=registry,
        )

    try:
        if outage != "no record":
            with TestClient(create_app(modules=(module,)), headers={"X-User": "lead"}) as client:
                started = time.monotonic()
                response = client.post(f"/api/review/{proposal['id']}/approve", json={"note": ""})
                elapsed = time.monotonic() - started
            assert (response.status_code, response.headers.get("Retry-After")) == (503, "30")
            assert elapsed < 10, "the directory call ran past its deadline"
        with pytest.raises(PermissionError, match="configured workplace approver"):
            reject("manager", ())
        assert reject("lead", ("finance",))["status"] == "rejected"
    finally:
        hang.set()


def test_core_agent_approval_refuses_a_deactivated_requester(fresh_db):
    from app.agents.identity import reset_requester_identity, set_requester_identity
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import users

    def review_task(request: PolicyInput):
        if request.action == "task.create":
            return PolicyDecision(PolicyEffect.REVIEW)
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.review-task", review_task),),
    )
    registry = ExtensionRegistry.build((module,))
    users.ensure_user("requester")
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("requester"))
    requester_token = set_requester_identity("requester")
    try:
        proposal = json.loads(
            gated_write(
                "task",
                "create",
                {"title": "revoked request"},
                lambda: pytest.fail("a reviewed write executed before approval"),
            )
        )
    finally:
        reset_requester_identity(requester_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    users.set_active("requester", False)

    with TestClient(create_app(modules=(module,)), headers={"X-User": "manager"}) as client:
        response = client.post(f"/api/review/{proposal['id']}/approve", json={"note": ""})
    assert response.status_code == 403
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'revoked request'") is None


def test_subject_refresh_fails_closed_when_directory_claims_are_unavailable(fresh_db):
    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(
            IdentityContribution(
                "acme.workplace.directory",
                lambda _name, groups, _strong: {
                    "roles": (),
                    "capabilities": ("acme.approve",) if "managers" in groups else (),
                },
                resolver=lambda _name: None,
            ),
        ),
    )
    registry = ExtensionRegistry.build((module,))
    with pytest.raises(PermissionError, match="could not be refreshed"):
        registry.refresh_subject(PolicySubject("mira", groups=("managers",)))


def test_zero_group_directory_subject_still_requires_refresh(fresh_db):
    from app.services import users

    users.ensure_user("mira")
    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(
            IdentityContribution(
                "acme.workplace.directory",
                lambda _name, _groups, _strong: {},
                resolver=lambda _name: None,
            ),
        ),
    )
    subject = PolicySubject(
        "mira",
        strong=True,
        source="oidc",
        refresh_required=True,
    )
    with pytest.raises(PermissionError, match="could not be refreshed"):
        ExtensionRegistry.build((module,)).refresh_subject(subject)


def test_stock_app_approves_an_oidc_requesters_agent_proposal(fresh_db, monkeypatch):
    from app import config
    from app.agents.identity import (
        reset_agent_identity,
        reset_requester_identity,
        set_agent_identity,
        set_requester_identity,
    )
    from app.extensions.core import core_module
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, scope, users
    from app.tools.memory import remember

    monkeypatch.setattr(config, "AGENT_REVIEW", True)
    registry = ExtensionRegistry.build((core_module(),))
    users.ensure_user("mira")
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(
        PolicySubject("mira", groups=("staff",), strong=True, source="oidc", refresh_required=True)
    )
    requester_token = set_requester_identity("mira")
    agent_token = set_agent_identity("orchestrator")
    try:
        proposal = json.loads(remember("check the build on Friday"))
    finally:
        reset_agent_identity(agent_token)
        reset_requester_identity(requester_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    assert proposal["status"] == "pending"

    approved = review.approve_change(
        proposal["id"],
        actor="mira",
        strong=True,
        viewer=scope.Viewer("mira", True),
        policy_registry=registry,
    )
    assert approved["status"] == "approved"


def test_unrefreshed_oidc_groups_never_reach_a_resumed_handler(fresh_db):
    from app.extensions.core import core_module
    from app.services import users

    users.ensure_user("mira")
    subject = PolicySubject(
        "mira", groups=("finance",), strong=True, source="oidc", refresh_required=True
    )
    refreshed = ExtensionRegistry.build((core_module(),)).refresh_subject(subject)
    assert refreshed.groups == ()


def test_a_tool_only_composition_still_requires_the_directory(fresh_db):
    """A tool handler reads subject.groups. Emptied, a handler that refuses
    "contractors" ran for a contractor; kept, a lost group still granted."""
    from app.extensions.core import core_module
    from app.services import users

    users.ensure_user("mira")
    tools_only = replace(_module(), policies=(), identities=())
    assert tools_only.tools
    subject = PolicySubject(
        "mira", groups=("contractors",), strong=True, source="oidc", refresh_required=True
    )
    with pytest.raises(PermissionError, match="could not be refreshed"):
        ExtensionRegistry.build((core_module(), tools_only)).refresh_subject(subject)


def test_profile_resolver_cannot_mask_unavailable_group_directory(fresh_db):
    from app.services import users

    users.ensure_user("mira")
    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(
            IdentityContribution(
                "acme.workplace.directory",
                lambda _name, groups, _strong: {
                    "capabilities": ("acme.approve",) if "managers" in groups else (),
                },
                resolver=lambda _name: None,
            ),
            IdentityContribution(
                "acme.workplace.profile",
                lambda *_args: {},
                resolver=lambda _name: {"active": True},
                resolves_groups=False,
            ),
        ),
    )
    with pytest.raises(PermissionError, match="could not be refreshed"):
        ExtensionRegistry.build((module,)).refresh_subject(
            PolicySubject(
                "mira",
                groups=("managers",),
                capabilities=("acme.approve",),
                strong=True,
                source="oidc",
                refresh_required=True,
            )
        )


def test_registry_rejects_multiple_authoritative_group_resolvers():
    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(
            IdentityContribution(
                "acme.workplace.first-directory",
                lambda *_args: {},
                resolver=lambda _name: {"groups": ()},
                resolves_groups=True,
            ),
            IdentityContribution(
                "acme.workplace.second-directory",
                lambda *_args: {},
                resolver=lambda _name: {"groups": ()},
                resolves_groups=True,
            ),
        ),
    )
    with pytest.raises(ValueError, match="only one identity contribution can resolve groups"):
        ExtensionRegistry.build((module,))


def test_a_resolver_without_group_ownership_cannot_return_groups(fresh_db):
    from app.services import users

    users.ensure_user("mira")
    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(
            IdentityContribution(
                "acme.workplace.directory",
                lambda *_args: {},
                resolver=lambda _name: {"groups": ("delivery-managers",)},
            ),
            IdentityContribution(
                "acme.workplace.profile",
                lambda *_args: {},
                resolver=lambda _name: {"active": True},
            ),
        ),
    )
    with pytest.raises(PermissionError, match="returned groups"):
        ExtensionRegistry.build((module,)).refresh_subject(
            PolicySubject(
                "mira",
                groups=("old-group",),
                source="oidc",
                refresh_required=True,
            )
        )


def test_rest_playbook_policy_uses_authoritative_project_class(fresh_db):
    def deny_prototype_playbooks(request: PolicyInput):
        if request.action == "playbook.create" and request.resource.project_type == "prototype":
            return PolicyDecision(PolicyEffect.DENY, ("prototype work is closed",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.playbook-policy", deny_prototype_playbooks),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        response = client.post(
            "/api/playbooks/instantiate",
            json={"playbook": "prototype", "engagement_name": "Must not exist"},
        )
    assert response.status_code == 403
    assert response.json()["code"] == "POLICY_DENIED"
    assert fresh_db.query_one("SELECT id FROM engagements WHERE name = 'Must not exist'") is None


def test_stock_agent_playbook_tool_uses_authoritative_project_class(fresh_db):
    from app.tools.platform import start_engagement_from_playbook

    def deny_prototype_playbooks(request: PolicyInput):
        if request.action == "playbook.create" and request.resource.project_type == "prototype":
            return PolicyDecision(PolicyEffect.DENY, ("prototype work is closed",))
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="acme.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(
                    PolicyContribution(
                        "acme.workplace.playbook-policy",
                        deny_prototype_playbooks,
                    ),
                ),
            ),
        )
    )
    invoke = next(
        candidate
        for name in ("original_function", "_tool_func", "func", "__wrapped__")
        if callable(candidate := getattr(start_engagement_from_playbook, name, None))
    )
    token = set_policy_engine(registry.policy_engine)
    try:
        result = json.loads(
            invoke(
                playbook_slug="prototype",
                engagement_name="Agent must not create this",
            )
        )
    finally:
        reset_policy_engine(token)
    assert result == {"error": wording.write_policy_denied()}
    assert (
        fresh_db.query_one("SELECT id FROM engagements WHERE name = 'Agent must not create this'")
        is None
    )


def test_rest_playbook_fails_if_the_definition_changes_after_policy(
    fresh_db,
    tmp_path,
    monkeypatch,
):
    from app import config
    from app.services import policy_context

    overlay = tmp_path / "playbooks"
    overlay.mkdir()
    definition = overlay / "moving.yaml"
    definition.write_text(
        """\
schema_version: 1
name: Moving definition
project_class: standard
milestones:
  - title: Before policy
"""
    )
    monkeypatch.setattr(config, "PLAYBOOKS_OVERLAY", overlay)
    original = policy_context.for_route

    def change_after_policy(resource_type, resource_id, payload):
        attributes = original(resource_type, resource_id, payload)
        if resource_type == "playbooks":
            definition.write_text(
                """\
schema_version: 1
name: Moving definition
project_class: regulated
milestones:
  - title: After policy
"""
            )
        return attributes

    monkeypatch.setattr(policy_context, "for_route", change_after_policy)
    with TestClient(create_app(), headers={"X-User": "mira"}) as client:
        response = client.post(
            "/api/playbooks/instantiate",
            json={"playbook": "moving", "engagement_name": "Race must not land"},
        )
    assert response.status_code == 409
    assert response.json()["code"] == "PLAYBOOK_CHANGED"
    assert (
        fresh_db.query_one("SELECT id FROM engagements WHERE name = 'Race must not land'") is None
    )


def test_stock_agent_playbook_review_rejects_definition_drift(
    fresh_db,
    tmp_path,
    monkeypatch,
):
    from app import config
    from app.agents.identity import reset_requester_identity, set_requester_identity
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, users
    from app.tools.platform import start_engagement_from_playbook

    overlay = tmp_path / "playbooks"
    overlay.mkdir()
    definition = overlay / "agent_review.yaml"
    definition.write_text(
        """\
schema_version: 1
name: Reviewed agent playbook
project_class: standard
milestones:
  - title: Reviewed milestone
"""
    )
    monkeypatch.setattr(config, "PLAYBOOKS_OVERLAY", overlay)

    def review_playbooks(request: PolicyInput):
        if request.action == "playbook.create":
            return PolicyDecision(
                PolicyEffect.REVIEW,
                approver_groups=("playbook-approvers",),
            )
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="acme.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(PolicyContribution("acme.workplace.review-playbook", review_playbooks),),
            ),
        )
    )
    users.ensure_user("requester")
    users.ensure_user("manager")
    invoke = next(
        candidate
        for name in ("original_function", "_tool_func", "func", "__wrapped__")
        if callable(candidate := getattr(start_engagement_from_playbook, name, None))
    )
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("requester"))
    requester_token = set_requester_identity("requester")
    try:
        queued = json.loads(
            invoke(
                playbook_slug="agent_review",
                engagement_name="Changed agent review",
            )
        )
    finally:
        reset_requester_identity(requester_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    definition.write_text(
        """\
schema_version: 1
name: Reviewed agent playbook
project_class: regulated
milestones:
  - title: Changed after review
"""
    )
    with pytest.raises(PermissionError, match="playbook changed"):
        review.approve_change(
            queued["id"],
            actor="manager",
            reviewer_groups=("playbook-approvers",),
            policy_registry=registry,
        )
    pending = fresh_db.query_one(
        "SELECT payload, policy_context FROM pending_changes WHERE id = ?",
        (queued["id"],),
    )
    payload = json.loads(pending["payload"])
    payload.pop("expected_definition_digest")
    policy_context = json.loads(pending["policy_context"])
    policy_context["contract"]["payload"].pop("expected_definition_digest")
    fresh_db.execute(
        "UPDATE pending_changes SET payload = ?, policy_context = ? WHERE id = ?",
        (json.dumps(payload), json.dumps(policy_context), queued["id"]),
    )
    with pytest.raises(PermissionError, match="no content digest"):
        review.approve_change(
            queued["id"],
            actor="manager",
            reviewer_groups=("playbook-approvers",),
            policy_registry=registry,
        )
    assert review.reject_change(
        queued["id"],
        actor="manager",
        reviewer_groups=("playbook-approvers",),
        policy_registry=registry,
    ) == {"id": queued["id"], "status": "rejected"}
    assert fresh_db.query_one(
        "SELECT status FROM pending_changes WHERE id = ?", (queued["id"],)
    ) == {"status": "rejected"}
    assert fresh_db.query_one(
        "SELECT read_at FROM notifications WHERE message LIKE ?",
        (f"Review needed: #{queued['id']}%",),
    )["read_at"]
    assert fresh_db.query_one(
        "SELECT action FROM activity WHERE action = 'reject_change'"
        " AND detail LIKE ? ORDER BY id DESC LIMIT 1",
        (f"#{queued['id']}%",),
    ) == {"action": "reject_change"}
    assert (
        fresh_db.query_one("SELECT id FROM engagements WHERE name = 'Changed agent review'") is None
    )


def test_rest_playbook_policy_review_resumes_before_any_work(fresh_db):
    from app.services import users

    def identity(name, _groups, _strong):
        return {
            "capabilities": ("acme.approve-playbook",) if name == "manager" else (),
        }

    def review_prototype_playbooks(request: PolicyInput):
        if request.action == "playbook.create" and request.resource.project_type == "prototype":
            return PolicyDecision(
                PolicyEffect.REVIEW,
                approver_capabilities=("acme.approve-playbook",),
            )
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(IdentityContribution("acme.workplace.identity", identity),),
        policies=(
            PolicyContribution("acme.workplace.playbook-review", review_prototype_playbooks),
        ),
    )
    users.ensure_user("requester")
    users.ensure_user("manager")
    with TestClient(create_app(modules=(module,))) as client:
        queued = client.post(
            "/api/playbooks/instantiate",
            headers={"X-User": "requester"},
            json={"playbook": "prototype", "engagement_name": "Reviewed prototype"},
        )
        assert queued.status_code == 200, queued.text
        workflow = queued.json()["workflow"]
        assert workflow["status"] == "review_required"
        assert workflow["checkpoint"] == "workplace-policy"
        assert workflow["review_id"] > 0
        assert (
            fresh_db.query_one("SELECT id FROM engagements WHERE name = 'Reviewed prototype'")
            is None
        )

        approved = client.post(
            f"/api/review/{workflow['review_id']}/approve",
            headers={"X-User": "manager"},
            json={"note": "Approved."},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["result"]["engagement"]["name"] == "Reviewed prototype"

    assert fresh_db.query_one("SELECT name FROM engagements WHERE name = 'Reviewed prototype'") == {
        "name": "Reviewed prototype"
    }


def test_playbook_approval_uses_one_current_policy_decision(fresh_db):
    from app.services import users

    calls = {"count": 0}

    def identity(name, _groups, _strong):
        return {"capabilities": ("old-approver",) if name == "manager" else ()}

    def changing_review(request: PolicyInput):
        if request.action != "playbook.create":
            return None
        calls["count"] += 1
        capability = "new-approver" if calls["count"] >= 4 else "old-approver"
        return PolicyDecision(
            PolicyEffect.REVIEW,
            approver_capabilities=(capability,),
        )

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(IdentityContribution("acme.workplace.identity", identity),),
        policies=(PolicyContribution("acme.workplace.changing-review", changing_review),),
    )
    users.ensure_user("requester")
    users.ensure_user("manager")
    with TestClient(create_app(modules=(module,))) as client:
        queued = client.post(
            "/api/playbooks/instantiate",
            headers={"X-User": "requester"},
            json={"playbook": "prototype", "engagement_name": "Single policy verdict"},
        ).json()["workflow"]
        approved = client.post(
            f"/api/review/{queued['review_id']}/approve",
            headers={"X-User": "manager"},
            json={"note": "Approved under the current verdict."},
        )
    assert approved.status_code == 200, approved.text
    assert calls["count"] == 2
    assert fresh_db.query_one(
        "SELECT name FROM engagements WHERE name = 'Single policy verdict'"
    ) == {"name": "Single policy verdict"}


def test_legacy_playbook_review_can_be_rejected_but_not_approved(fresh_db):
    from app.services import users

    def identity(name, _groups, _strong):
        return {"capabilities": ("playbook-approver",) if name == "manager" else ()}

    def review_playbook(request: PolicyInput):
        if request.action == "playbook.create":
            return PolicyDecision(
                PolicyEffect.REVIEW,
                approver_capabilities=("playbook-approver",),
            )
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(IdentityContribution("acme.workplace.identity", identity),),
        policies=(PolicyContribution("acme.workplace.playbook-review", review_playbook),),
    )
    users.ensure_user("requester")
    users.ensure_user("manager")
    with TestClient(create_app(modules=(module,))) as client:
        review_id = client.post(
            "/api/playbooks/instantiate",
            headers={"X-User": "requester"},
            json={"playbook": "prototype", "engagement_name": "Legacy pending review"},
        ).json()["workflow"]["review_id"]
        stored = fresh_db.query_one(
            "SELECT invocation FROM extension_review_invocations WHERE change_id = ?",
            (review_id,),
        )
        invocation = json.loads(stored["invocation"])
        invocation.pop("definition_digest")
        fresh_db.execute(
            "UPDATE extension_review_invocations SET invocation = ? WHERE change_id = ?",
            (json.dumps(invocation), review_id),
        )

        approval = client.post(
            f"/api/review/{review_id}/approve",
            headers={"X-User": "manager"},
            json={"note": "Old release proposal."},
        )
        rejection = client.post(
            f"/api/review/{review_id}/reject",
            headers={"X-User": "manager"},
            json={"note": "Replace this legacy proposal."},
        )
    assert approval.status_code == 403
    assert "no content digest" in approval.json()["detail"].lower()
    assert rejection.status_code == 200, rejection.text
    assert fresh_db.query_one("SELECT status FROM pending_changes WHERE id = ?", (review_id,)) == {
        "status": "rejected"
    }
    assert fresh_db.query_one(
        "SELECT status FROM extension_review_invocations WHERE change_id = ?", (review_id,)
    ) == {"status": "rejected"}
    assert fresh_db.query_one(
        "SELECT read_at FROM notifications WHERE message LIKE ?",
        (f"Review needed: #{review_id}%",),
    )["read_at"]


def test_removed_playbook_review_can_be_rejected(fresh_db, tmp_path, monkeypatch):
    from app import config
    from app.services import users

    overlay = tmp_path / "playbooks"
    overlay.mkdir()
    definition = overlay / "removed.yaml"
    definition.write_text(
        """\
schema_version: 1
name: Removed delivery
project_class: standard
milestones:
  - title: Prepare
"""
    )
    monkeypatch.setattr(config, "PLAYBOOKS_OVERLAY", overlay)

    def identity(name, _groups, _strong):
        return {"capabilities": ("playbook-approver",) if name == "manager" else ()}

    def review_playbook(request: PolicyInput):
        if request.action == "playbook.create":
            return PolicyDecision(
                PolicyEffect.REVIEW,
                approver_capabilities=("playbook-approver",),
            )
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(IdentityContribution("acme.workplace.identity", identity),),
        policies=(PolicyContribution("acme.workplace.playbook-review", review_playbook),),
    )
    for name in ("requester", "manager"):
        users.ensure_user(name)
    with TestClient(create_app(modules=(module,))) as client:
        review_id = client.post(
            "/api/playbooks/instantiate",
            headers={"X-User": "requester"},
            json={"playbook": "removed", "engagement_name": "Removed review"},
        ).json()["workflow"]["review_id"]
        definition.unlink()
        rejected = client.post(
            f"/api/review/{review_id}/reject",
            headers={"X-User": "manager"},
            json={"note": "The playbook is no longer available."},
        )

    assert rejected.status_code == 200, rejected.text
    assert fresh_db.query_one("SELECT status FROM pending_changes WHERE id = ?", (review_id,)) == {
        "status": "rejected"
    }
    assert fresh_db.query_one(
        "SELECT status FROM extension_review_invocations WHERE change_id = ?",
        (review_id,),
    ) == {"status": "rejected"}


def test_playbook_policy_review_rejects_definition_drift(
    fresh_db,
    tmp_path,
    monkeypatch,
):
    from app import config
    from app.services import users

    overlay = tmp_path / "playbooks"
    overlay.mkdir()
    definition = overlay / "governed.yaml"
    definition.write_text(
        """\
schema_version: 1
name: Governed delivery
project_class: standard
milestones:
  - title: Prepare
    tasks:
      - Reviewed task
"""
    )
    monkeypatch.setattr(config, "PLAYBOOKS_OVERLAY", overlay)

    def identity(name, _groups, _strong):
        return {
            "capabilities": (
                ("standard-approvers",)
                if name == "standard-manager"
                else (("regulated-approvers",) if name == "regulated-manager" else ())
            )
        }

    def review_playbooks(request: PolicyInput):
        if request.action == "playbook.create":
            return PolicyDecision(
                PolicyEffect.REVIEW,
                approver_capabilities=(f"{request.resource.project_type}-approvers",),
            )
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(IdentityContribution("acme.workplace.identity", identity),),
        policies=(PolicyContribution("acme.workplace.playbook-review", review_playbooks),),
    )
    for name in ("requester", "standard-manager", "regulated-manager"):
        users.ensure_user(name)
    with TestClient(create_app(modules=(module,))) as client:
        queued = client.post(
            "/api/playbooks/instantiate",
            headers={"X-User": "requester"},
            json={"playbook": "governed", "engagement_name": "Changed delivery"},
        ).json()["workflow"]
        definition.write_text(
            """\
schema_version: 1
name: Governed delivery
project_class: regulated
milestones:
  - title: Prepare
    tasks:
      - Reviewed task
      - Added after review
"""
        )
        stale = client.post(
            f"/api/review/{queued['review_id']}/approve",
            headers={"X-User": "standard-manager"},
            json={"note": "Approve the old definition."},
        )
        assert stale.status_code == 403
        assert "playbook changed" in stale.json()["detail"].lower()
        assert (
            fresh_db.query_one("SELECT id FROM engagements WHERE name = 'Changed delivery'") is None
        )

        current = client.post(
            "/api/playbooks/instantiate",
            headers={"X-User": "requester"},
            json={"playbook": "governed", "engagement_name": "Changed delivery"},
        ).json()["workflow"]
        approved = client.post(
            f"/api/review/{current['review_id']}/approve",
            headers={"X-User": "regulated-manager"},
            json={"note": "Approve the current definition."},
        )
    assert approved.status_code == 200, approved.text
    assert fresh_db.query_one("SELECT project_class FROM engagements") == {
        "project_class": "regulated"
    }


def test_extension_rejection_uses_current_approver_group(fresh_db):
    from app.services import review, users

    required = {"group": "old-approvers"}

    def current_approval_policy(request: PolicyInput):
        if request.action == "acme.sync":
            return PolicyDecision(
                PolicyEffect.REVIEW,
                approver_groups=(required["group"],),
            )
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.current-approval", current_approval_policy),),
        tools=(
            ToolContribution(
                name="acme.workplace.sync",
                version="1.0.0",
                model_name="acme_sync",
                description="Test current approval authority.",
                handler=lambda _context, request: {"updated": request.external_id},
                input_schema=SyncIn,
                output_schema=SyncOut,
                effect="write",
                risk="high",
                policy_action="acme.sync",
            ),
        ),
    )
    registry = ExtensionRegistry.build((module,))
    for name in ("requester", "old-manager", "new-manager"):
        users.ensure_user(name)
    queued = asyncio.run(
        execute_tool(
            registry.tools[0],
            {"external_id": "ATLAS-9"},
            ToolCallContext(PolicySubject("requester"), "acme-agent"),
            registry.policy_engine,
        )
    )
    assert queued.status == "review_required"
    required["group"] = "new-approvers"

    with pytest.raises(PermissionError, match="configured workplace approver"):
        review.reject_change(
            queued.review_id,
            actor="old-manager",
            reviewer_groups=("old-approvers",),
            policy_registry=registry,
        )
    rejected = review.reject_change(
        queued.review_id,
        actor="new-manager",
        reviewer_groups=("new-approvers",),
        policy_registry=registry,
    )
    assert rejected["status"] == "rejected"


def test_removed_tool_review_can_be_settled_without_retired_capability(fresh_db):
    from app.services import review, users

    def old_policy(request: PolicyInput):
        if request.action == "acme.sync":
            return PolicyDecision(
                PolicyEffect.REVIEW,
                approver_capabilities=("acme.old-approver",),
            )
        return None

    tool = ToolContribution(
        name="acme.workplace.sync",
        version="1.0.0",
        model_name="acme_sync",
        description="A retired synchronization action.",
        handler=lambda _context, request: {"updated": request.external_id},
        input_schema=SyncIn,
        output_schema=SyncOut,
        effect="write",
        risk="high",
        policy_action="acme.sync",
    )
    old_module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.old-policy", old_policy),),
        tools=(tool,),
    )
    old_registry = ExtensionRegistry.build((old_module,))
    users.ensure_user("requester")
    users.ensure_user("current-manager")
    queued = asyncio.run(
        execute_tool(
            tool,
            {"external_id": "ATLAS-REMOVED"},
            ToolCallContext(PolicySubject("requester"), "acme-agent"),
            old_registry.policy_engine,
        )
    )
    current_module = replace(old_module, policies=(), tools=())
    current_registry = ExtensionRegistry.build((current_module,))

    rejected = review.reject_change(
        queued.review_id,
        actor="current-manager",
        policy_registry=current_registry,
    )

    assert rejected["status"] == "rejected"
    row = fresh_db.query_one(
        "SELECT status, reviewer_qualifications FROM pending_changes WHERE id = ?",
        (queued.review_id,),
    )
    assert row == {
        "status": "rejected",
        "reviewer_qualifications": '{"matched_groups": [], "matched_capabilities": [], "stale_contract": true}',
    }
    assert fresh_db.query_one(
        "SELECT status FROM extension_review_invocations WHERE change_id = ?",
        (queued.review_id,),
    ) == {"status": "rejected"}


@pytest.mark.parametrize("another_module_stays", [False, True])
def test_removed_identity_owning_module_does_not_strand_its_oidc_review(
    fresh_db, another_module_stays
):
    """A module that stays reads groups too, so the refresh of a requester
    with no directory fails as an outage, and an outage keeps the stored
    approver group."""
    from app.services import review, users

    def old_policy(request: PolicyInput):
        if request.action == "acme.sync":
            return PolicyDecision(
                PolicyEffect.REVIEW,
                approver_groups=("acme-managers",),
            )
        return None

    tool = ToolContribution(
        name="acme.workplace.sync",
        version="1.0.0",
        model_name="acme_sync",
        description="A synchronization action owned by a removable module.",
        handler=lambda _context, request: {"updated": request.external_id},
        input_schema=SyncIn,
        output_schema=SyncOut,
        effect="write",
        risk="high",
        policy_action="acme.sync",
    )
    old_module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(
            IdentityContribution(
                "acme.workplace.directory",
                lambda _name, groups, _strong: {"groups": groups},
                resolver=lambda _name: {"groups": ("requesters",)},
                resolves_groups=True,
            ),
        ),
        policies=(PolicyContribution("acme.workplace.policy", old_policy),),
        tools=(tool,),
    )
    old_registry = ExtensionRegistry.build((old_module,))
    users.ensure_user("requester")
    users.ensure_user("current-manager")
    requester = PolicySubject(
        "requester",
        groups=("requesters",),
        source="oidc",
        refresh_required=True,
        strong=True,
    )
    queued = asyncio.run(
        execute_tool(
            tool,
            {"external_id": "ACME-REMOVED"},
            ToolCallContext(requester, "acme-agent"),
            old_registry.policy_engine,
        )
    )

    remaining = SkeinModule(
        module_id="acme.other",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.other.policy", lambda _request: None),),
    )
    rejected = review.reject_change(
        queued.review_id,
        actor="current-manager",
        policy_registry=ExtensionRegistry.build((remaining,) if another_module_stays else ()),
    )

    assert rejected["status"] == "rejected"
    assert fresh_db.query_one(
        "SELECT status FROM pending_changes WHERE id = ?", (queued.review_id,)
    ) == {"status": "rejected"}


def test_extension_rejection_recomputes_the_tool_resource(fresh_db):
    from app.services import review, users

    target = {"project_type": "standard"}
    transaction_state: list[bool] = []

    def current_target_policy(request: PolicyInput):
        if request.action == "acme.sync":
            transaction_state.append(fresh_db._ambient.get() is not None)
            return PolicyDecision(
                PolicyEffect.REVIEW,
                approver_groups=(f"{request.resource.project_type}-approvers",),
            )
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.current-target", current_target_policy),),
        tools=(
            ToolContribution(
                name="acme.workplace.sync",
                version="1.0.0",
                model_name="acme_sync",
                description="Test current target authority.",
                handler=lambda _context, request: {"updated": request.external_id},
                input_schema=SyncIn,
                output_schema=SyncOut,
                effect="write",
                risk="high",
                policy_action="acme.sync",
                resource=lambda request: PolicyResource(
                    "work-item",
                    request.external_id,
                    project_type=target["project_type"],
                ),
            ),
        ),
    )
    registry = ExtensionRegistry.build((module,))
    for name in ("requester", "standard-manager", "regulated-manager"):
        users.ensure_user(name)
    queued = asyncio.run(
        execute_tool(
            registry.tools[0],
            {"external_id": "ATLAS-10"},
            ToolCallContext(PolicySubject("requester"), "acme-agent"),
            registry.policy_engine,
        )
    )
    target["project_type"] = "regulated"
    transaction_state.clear()

    with pytest.raises(PermissionError, match="configured workplace approver"):
        review.reject_change(
            queued.review_id,
            actor="standard-manager",
            reviewer_groups=("standard-approvers",),
            policy_registry=registry,
        )
    rejected = review.reject_change(
        queued.review_id,
        actor="regulated-manager",
        reviewer_groups=("regulated-approvers",),
        policy_registry=registry,
    )
    assert rejected["status"] == "rejected"
    assert transaction_state and all(transaction_state)


def test_rejection_serializes_current_policy_with_the_verdict(fresh_db):
    from threading import Event, Thread
    from time import sleep

    from app.services import engagements, policy_context, review, users, work

    standard = engagements.create_engagement("standard", project_class="standard")["id"]
    regulated = engagements.create_engagement("regulated", project_class="regulated")["id"]
    task = work.create_task("review target", engagement_id=standard)["id"]
    policy_entered = Event()
    writer_attempted = Event()
    writer_done = Event()
    armed = {"value": False, "paused": False}

    def current_resource(_request):
        domain = policy_context.existing("task", task)
        return PolicyResource(
            "task",
            str(task),
            project_type=str(domain.get("project_type") or ""),
            classification=str(domain.get("classification") or ""),
        )

    def rule(request: PolicyInput):
        if request.action != "acme.sync":
            return None
        if armed["value"] and not armed["paused"]:
            armed["paused"] = True
            policy_entered.set()
            assert writer_attempted.wait(5)
            # The relink may COMMIT here. The verdict is re-evaluated against
            # the policy input SAVED with the proposal, not a fresh read of
            # the task, so a concurrent relink cannot change it - that is what
            # "serializes current policy with the verdict" means, and the
            # rejected status below is the assertion of it.
            sleep(0.05)
        return PolicyDecision(
            PolicyEffect.REVIEW,
            approver_groups=(f"{request.resource.project_type}-approvers",),
        )

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.current-target", rule),),
        tools=(
            ToolContribution(
                name="acme.workplace.sync",
                version="1.0.0",
                model_name="acme_sync",
                description="Test serialized rejection authority.",
                handler=lambda _context, request: {"updated": request.external_id},
                input_schema=SyncIn,
                output_schema=SyncOut,
                effect="write",
                risk="high",
                policy_action="acme.sync",
                resource=current_resource,
            ),
        ),
    )
    registry = ExtensionRegistry.build((module,))
    for name in ("requester", "standard-manager"):
        users.ensure_user(name)
    queued = asyncio.run(
        execute_tool(
            registry.tools[0],
            {"external_id": "ATLAS-SERIAL"},
            ToolCallContext(PolicySubject("requester"), "acme-agent"),
            registry.policy_engine,
        )
    )
    armed["value"] = True

    def relink() -> None:
        assert policy_entered.wait(5)
        writer_attempted.set()
        work.update_task(task, engagement_id=regulated)
        writer_done.set()

    writer = Thread(target=relink)
    writer.start()
    rejected = review.reject_change(
        queued.review_id,
        actor="standard-manager",
        reviewer_groups=("standard-approvers",),
        policy_registry=registry,
    )
    writer.join(5)

    assert rejected["status"] == "rejected"
    assert writer_done.is_set()
    assert fresh_db.query_one("SELECT engagement_id FROM tasks WHERE id = ?", (task,)) == {
        "engagement_id": regulated
    }


def test_subject_refresh_never_increases_authentication_strength(fresh_db):
    from app.services import users

    users.ensure_user("mira")
    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(
            IdentityContribution(
                "acme.workplace.directory",
                lambda _name, _groups, strong: {
                    "capabilities": ("acme.strong-only",) if strong else (),
                },
            ),
        ),
    )
    refreshed = ExtensionRegistry.build((module,)).refresh_subject(
        PolicySubject("mira", strong=False, source="trusted-header")
    )
    assert refreshed.strong is False
    assert "acme.strong-only" not in refreshed.capabilities


def test_review_resume_cannot_upgrade_a_weak_requester(fresh_db):
    from app.agents.identity import reset_requester_identity, set_requester_identity
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, users

    state = {"require_strong": False}

    def identity(_name, _groups, strong):
        return {"capabilities": ("acme.strong",) if strong else ()}

    def rule(request: PolicyInput):
        if request.action != "task.create":
            return None
        if not state["require_strong"]:
            return PolicyDecision(PolicyEffect.REVIEW)
        if "acme.strong" not in request.subject.capabilities:
            return PolicyDecision(PolicyEffect.DENY, ("strong identity is now required",))
        return PolicyDecision(PolicyEffect.PERMIT)

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(IdentityContribution("acme.workplace.identity", identity),),
        policies=(PolicyContribution("acme.workplace.strong-policy", rule),),
    )
    registry = ExtensionRegistry.build((module,))
    users.ensure_user("requester")
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(
        PolicySubject("requester", strong=False, source="trusted-header")
    )
    requester_token = set_requester_identity("requester")
    try:
        proposal = json.loads(
            gated_write(
                "task",
                "create",
                {"title": "weak request"},
                lambda: pytest.fail("reviewed write ran early"),
            )
        )
    finally:
        reset_requester_identity(requester_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    state["require_strong"] = True
    users.ensure_user("manager")
    with pytest.raises(PermissionError, match="current workplace policy denies"):
        review.approve_change(
            proposal["id"],
            actor="manager",
            policy_registry=registry,
        )
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'weak request'") is None


def test_service_subject_refresh_does_not_use_human_identity_mapping(fresh_db):
    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(
            IdentityContribution(
                "acme.workplace.humans",
                lambda *_args: {"roles": ("human-only",)},
            ),
        ),
        service_identities=(
            ServiceIdentityContribution(
                "acme.workplace.sync-identity",
                "acme-sync",
                roles=("integration",),
            ),
        ),
    )
    refreshed = ExtensionRegistry.build((module,)).refresh_subject(
        PolicySubject("acme-sync", kind="service")
    )
    assert refreshed.kind == "service"
    assert refreshed.roles == ("integration",)
    assert refreshed.source == "service"


def test_target_project_context_governs_agent_relationship_changes(fresh_db):
    from app.agents.identity import reset_requester_identity, set_requester_identity
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import engagements, work

    standard = engagements.create_engagement("standard", project_class="standard")["id"]
    regulated = engagements.create_engagement("regulated", project_class="regulated")["id"]
    task = work.create_task("move me", engagement_id=standard)["id"]

    def deny_regulated(request: PolicyInput):
        if request.action == "task.update" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("regulated target",))
        return None

    engine = PolicyEngine((deny_regulated,))
    policy_token = set_policy_engine(engine)
    subject_token = set_policy_subject(PolicySubject("mira"))
    requester_token = set_requester_identity("mira")
    try:
        result = json.loads(
            gated_write(
                "task",
                "update",
                {"engagement_id": regulated},
                lambda: work.update_task(task, engagement_id=regulated),
                entity_id=task,
            )
        )
    finally:
        reset_requester_identity(requester_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    assert "error" in result
    assert fresh_db.query_one("SELECT engagement_id FROM tasks WHERE id = ?", (task,)) == {
        "engagement_id": standard
    }


def test_review_revalidation_uses_the_proposed_relationship_target(fresh_db):
    from app.agents.identity import reset_requester_identity, set_requester_identity
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import engagements, review, users, work

    standard = engagements.create_engagement("standard", project_class="standard")["id"]
    regulated = engagements.create_engagement("regulated", project_class="regulated")["id"]
    task = work.create_task("review move", engagement_id=standard)["id"]
    state = {"deny": False}

    def target_rule(request: PolicyInput):
        if request.action != "task.update":
            return None
        if state["deny"] and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("regulated moves are closed",))
        return PolicyDecision(PolicyEffect.REVIEW)

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.target-policy", target_rule),),
    )
    registry = ExtensionRegistry.build((module,))
    users.ensure_user("requester")
    users.ensure_user("manager")
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("requester"))
    requester_token = set_requester_identity("requester")
    try:
        proposal = json.loads(
            gated_write(
                "task",
                "update",
                {"engagement_id": regulated},
                lambda: pytest.fail("reviewed write ran early"),
                entity_id=task,
            )
        )
    finally:
        reset_requester_identity(requester_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    state["deny"] = True
    with pytest.raises(PermissionError, match="current workplace policy denies"):
        review.approve_change(
            proposal["id"],
            actor="manager",
            policy_registry=registry,
        )
    assert fresh_db.query_one("SELECT engagement_id FROM tasks WHERE id = ?", (task,)) == {
        "engagement_id": standard
    }


@pytest.mark.parametrize("visibility", [None, "private", "crew"])
@pytest.mark.parametrize("relationship", ["standalone", "linked", "hidden"])
def test_lesson_create_context_preserves_classification(fresh_db, visibility, relationship):
    from app.services import crews, engagements, policy_context, users

    users.ensure_user("mira")
    users.ensure_user("noah")
    crew = crews.create_crew("Lesson policy crew", actor="mira")["id"]
    project = engagements.create_engagement(
        "Lesson policy project",
        project_class="regulated",
        actor="noah" if relationship == "hidden" else "mira",
        visibility="private" if relationship == "hidden" else "workspace",
    )
    payload = {"lesson": "Keep the classification", "project_class": "standard"}
    if visibility is not None:
        payload["visibility"] = visibility
    if visibility == "crew":
        payload["crew_id"] = crew
    if relationship != "standalone":
        payload["engagement_id"] = project["id"]
    expected_classification = visibility or "workspace"
    expected_project = {"standalone": "standard", "linked": "regulated", "hidden": ""}[relationship]
    observed = []

    def protect_classification(request: PolicyInput):
        observed.append((request.resource.classification, request.resource.project_type))
        return PolicyDecision(
            PolicyEffect.DENY
            if request.resource.classification in ("private", "crew")
            else PolicyEffect.PERMIT
        )

    domain = policy_context.for_change("lesson", 0, payload, actor="mira")
    decision = PolicyEngine((protect_classification,)).decide(
        PolicyInput(
            PolicySubject("mira"),
            "lesson.create",
            PolicyResource(
                "lesson",
                classification=domain.get("classification", ""),
                project_type=domain.get("project_type", ""),
                attributes=domain,
            ),
            "rest",
        )
    )
    assert observed == [(expected_classification, expected_project)]
    assert decision.effect == (
        PolicyEffect.DENY
        if visibility in ("private", "crew") or relationship == "hidden"
        else PolicyEffect.PERMIT
    )
    if relationship == "hidden":
        assert domain["relationship_conflict"] == "true"
        with pytest.raises(ValueError, match="engagement"):
            engagements.record_lesson(**payload, actor="mira")
    else:
        lesson = engagements.record_lesson(**payload, actor="mira")
        assert fresh_db.query_one(
            "SELECT visibility FROM lessons WHERE id = ?", (lesson["id"],)
        ) == {"visibility": expected_classification}
        assert "relationship_conflict" not in domain


@pytest.mark.parametrize("entity", ["allocation", "milestone", "engagement", "lesson", "note"])
def test_existing_resource_context_controls_typed_notifications(fresh_db, entity):
    from app.services import collab, crews, engagements, notifications, policy_context, users, work

    users.ensure_user("mira")
    crew = crews.create_crew("Notification policy crew", actor="mira")["id"]
    resources = []
    for protected in (False, True):
        visibility = "crew" if protected else "workspace"
        project_type = "regulated" if protected else "standard"
        scope_fields = {
            "actor": "mira",
            "visibility": visibility,
            "crew_id": crew if protected else 0,
        }
        project = engagements.create_engagement(
            f"Notification project {protected}", project_class=project_type, **scope_fields
        )
        if entity == "allocation":
            resource = engagements.allocate("mira", project["id"], actor="mira")
        elif entity == "milestone":
            resource = work.create_milestone(
                f"Notification milestone {protected}",
                project=f"Notification project {protected}",
                **scope_fields,
            )
        elif entity == "engagement":
            resource = project
        elif entity == "lesson":
            resource = engagements.record_lesson(
                f"Notification lesson {protected}", engagement_id=project["id"], **scope_fields
            )
        else:
            resource = collab.save_note(
                f"Notification note {protected}",
                "Policy-filtered content",
                author="mira",
                **scope_fields,
            )
            project_type = ""
        notification = notifications.notify(
            "mira",
            lambda row: f"Source {row['id']} content",
            source_entity=entity,
            source_id=resource["id"],
        )
        resources.append((resource["id"], notification["id"], visibility, project_type))

    def protect_resource(request: PolicyInput):
        return PolicyDecision(
            PolicyEffect.DENY
            if request.resource.classification == "crew"
            or request.resource.project_type == "regulated"
            else PolicyEffect.PERMIT
        )

    engine = PolicyEngine((protect_resource,))

    def permitted(resource_type, resource_id, domain):
        return (
            engine.decide(
                PolicyInput(
                    PolicySubject("mira"),
                    "skein.rest.get.notifications",
                    PolicyResource(
                        resource_type,
                        str(resource_id),
                        project_type=domain.get("project_type", ""),
                        classification=domain.get("classification", ""),
                        attributes=domain,
                    ),
                    "rest",
                )
            ).effect
            == PolicyEffect.PERMIT
        )

    rows = fresh_db.query(
        "SELECT * FROM notifications WHERE id IN (?, ?) ORDER BY id",
        (resources[0][1], resources[1][1]),
    )
    visible = notifications.policy_filter(rows, permitted, allow_unclassified=False)
    assert [row["id"] for row in visible] == [resources[0][1]]
    for resource_id, _, visibility, project_type in resources:
        domain = policy_context.existing(entity, resource_id)
        assert domain["classification"] == visibility
        assert domain["project_type"] == project_type


def test_milestone_link_supplies_task_project_context(fresh_db):
    from app.services import engagements, policy_context, work

    engagements.create_engagement("regulated", project_class="regulated")
    milestone = work.create_milestone("gate", project="regulated")["id"]
    task = work.create_task("linked only through milestone", milestone_id=milestone)["id"]
    assert policy_context.existing("task", task)["project_type"] == "regulated"
    assert (
        policy_context.for_change("task", 0, {"milestone_id": milestone})["project_type"]
        == "regulated"
    )
    assert policy_context.existing("task", task)["project_type"] == "regulated"


def test_rest_policy_ignores_unpersisted_context_fields(fresh_db):
    from app.services import collab, users
    from app.services.api_keys import create_key

    users.ensure_user("mira")
    note = collab.save_note(
        "private",
        "original",
        author="mira",
        actor="mira",
        visibility="private",
    )

    def protect_private(request: PolicyInput):
        if (
            request.action == "skein.rest.patch.notes"
            and request.resource.classification == "private"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("private note is protected",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.private-notes", protect_private),),
    )
    key = create_key("mira", "test")["key"]
    with TestClient(create_app(modules=(module,))) as client:
        response = client.patch(
            f"/api/notes/{note['id']}",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "content": "spoofed",
                "visibility": "workspace",
                "project_class": "standard",
            },
        )
    assert response.status_code == 403
    assert fresh_db.query_one("SELECT content FROM notes WHERE id = ?", (note["id"],)) == {
        "content": "original"
    }


def test_core_agent_approval_observes_directory_group_removal(fresh_db):
    from app.agents.identity import reset_requester_identity, set_requester_identity
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import users

    directory = {"groups": ("operators",)}

    def identity(_name, groups, _strong):
        return {
            "roles": (),
            "capabilities": ("acme.request-task",) if "operators" in groups else (),
        }

    def policy(request: PolicyInput):
        if request.action != "task.create":
            return None
        if "acme.request-task" not in request.subject.capabilities:
            return PolicyDecision(PolicyEffect.DENY, ("operator access was removed",))
        return PolicyDecision(PolicyEffect.REVIEW)

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(
            IdentityContribution(
                "acme.workplace.directory",
                identity,
                resolver=lambda _name: {"active": True, "groups": directory["groups"]},
            ),
        ),
        policies=(PolicyContribution("acme.workplace.operator-policy", policy),),
    )
    registry = ExtensionRegistry.build((module,))
    users.ensure_user("requester")
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(
        PolicySubject(
            "requester",
            groups=("operators",),
            capabilities=("acme.request-task",),
        )
    )
    requester_token = set_requester_identity("requester")
    try:
        proposal = json.loads(
            gated_write(
                "task",
                "create",
                {"title": "group-revoked request"},
                lambda: pytest.fail("a reviewed write executed before approval"),
            )
        )
    finally:
        reset_requester_identity(requester_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    directory["groups"] = ()

    with TestClient(create_app(modules=(module,)), headers={"X-User": "manager"}) as client:
        response = client.post(f"/api/review/{proposal['id']}/approve", json={"note": ""})
    assert response.status_code == 403
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'group-revoked request'") is None


def test_identity_mapper_rejects_string_role_and_capability_containers():
    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(
            IdentityContribution(
                "acme.workplace.invalid-identity",
                lambda _name, _groups, _strong: {
                    "roles": "manager",
                    "capabilities": "acme.approve",
                },
            ),
        ),
    )
    with pytest.raises(ValueError, match="roles must be a list or tuple"):
        ExtensionRegistry.build((module,)).identity_attributes("mira", (), True)


def test_keyless_capture_obeys_the_domain_policy(fresh_db):
    def deny_agent_task(request: PolicyInput):
        if request.action == "task.create" and request.origin == "agent":
            return PolicyDecision(PolicyEffect.DENY, ("agent task creation is disabled",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.keyless-policy", deny_agent_task),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        response = client.post(
            "/api/chat",
            json={"thread_id": "keyless-policy", "message": "task: forbidden capture"},
        )
    assert response.status_code == 200
    assert (
        "Policy denied this write. Use an allowed action or ask an administrator to change"
        " the policy." in response.text
    )
    assert "forbidden capture" not in response.text
    assert "⚠" not in response.text
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'forbidden capture'") is None


def test_reviewed_mcp_call_is_bound_to_one_server(fresh_db, monkeypatch):
    from app.agents import mcp_tools as mcp_module
    from app.agents.mcp_tools import (
        GovernedMCPTool,
        MCPToolMetadata,
        execute_reviewed_mcp,
    )

    metadata = MCPToolMetadata(
        version="1.0.0",
        effect="write",
        risk="low",
        policy_action="atlas.remote.write",
        allowed_agents=("agent",),
        required_capabilities=(),
        output_schema={"type": "object"},
        timeout_seconds=1,
        error_codes=(),
        receipt="required",
        provenance="service",
    )
    first = _RemoteTool()
    second = _RemoteTool()
    server_a = GovernedMCPTool(first, metadata, "server-a")
    server_b = GovernedMCPTool(second, metadata, "server-b")
    monkeypatch.setattr(mcp_module, "_tools", [server_a, server_b])
    invocation = {
        "tool": "atlas_remote",
        "server": "server-b",
        "version": "1.0.0",
        "tool_use": {"toolUseId": "bound-call", "input": {}},
        "invocation_state": {},
        "subject": {
            "name": "mira",
            "kind": "human",
            "roles": [],
            "groups": [],
            "capabilities": [],
            "attributes": {},
        },
        "agent": "agent",
        "approval_fingerprint": "",
    }
    result = asyncio.run(execute_reviewed_mcp(invocation, ExtensionRegistry.build(())))
    assert result["status"] == "completed"
    assert first.called is False
    assert second.called is True


def test_mcp_name_collisions_are_omitted_from_agent_composition(monkeypatch):
    from app.agents import mcp_tools as mcp_module

    class FakeClient:
        def __init__(self, _factory):
            self.remote = _RemoteTool()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def list_tools_sync(self):
            return [self.remote]

    metadata = {
        "version": "1.0.0",
        "effect": "write",
        "risk": "high",
        "policy_action": "atlas.remote.write",
        "allowed_agents": ["agent"],
        "required_capabilities": [],
        "output_schema": {"type": "object"},
        "timeout_seconds": 1,
        "error_codes": [],
        "receipt": "required",
        "provenance": "service",
    }
    monkeypatch.setattr(
        mcp_module.config,
        "MCP_SERVERS",
        json.dumps(
            [
                {
                    "name": "server-a",
                    "url": "https://a.invalid/mcp",
                    "tools": {"atlas_remote": metadata},
                },
                {
                    "name": "server-b",
                    "url": "https://b.invalid/mcp",
                    "tools": {"atlas_remote": metadata},
                },
            ]
        ),
    )
    monkeypatch.setattr("strands.tools.mcp.MCPClient", FakeClient)
    tools, clients = mcp_module._connect_servers()
    assert tools == []
    assert len(clients) == 2


def test_legacy_conflicting_task_projects_fail_closed_in_shared_policy(fresh_db):
    from app.agents.core_tools import _resource
    from app.services import engagements, policy_context, work

    standard = engagements.create_engagement("Legacy direct", project_class="standard")["id"]
    regulated = engagements.create_engagement("Legacy milestone", project_class="regulated")["id"]
    milestone = work.create_milestone("Legacy gate", project="Legacy direct")["id"]
    task = work.create_task(
        "Legacy conflict",
        engagement_id=standard,
        milestone_id=milestone,
    )["id"]
    fresh_db.execute(
        "UPDATE milestones SET engagement_id = ? WHERE id = ?",
        (regulated, milestone),
    )

    attributes = policy_context.existing("task", task)
    resource = _resource({"task_id": task})
    decision = PolicyEngine().decide(
        PolicyInput(PolicySubject("agent", kind="agent"), "task.read", resource, "agent")
    )

    assert attributes["relationship_conflict"] == "true"
    assert attributes["project_type"] == ""
    assert resource.attributes["relationship_conflict"] == "true"
    assert decision.effect == PolicyEffect.DENY


@pytest.mark.parametrize("project_type", ["regulated", "standard"])
def test_generic_rest_policy_does_not_read_a_hidden_milestone_project(
    fresh_db,
    project_type,
):
    from app.services import crews, engagements, users, work

    users.ensure_user("other-person")
    users.ensure_user("noah")
    crew_id = crews.create_crew("Hidden policy crew", actor="other-person")["id"]
    engagement = engagements.create_engagement(
        "Hidden policy project",
        project_class=project_type,
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    milestone = work.create_milestone(
        "Hidden policy milestone",
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    fresh_db.execute(
        "UPDATE milestones SET engagement_id = ? WHERE id = ?",
        (engagement, milestone),
    )

    def deny_regulated(request: PolicyInput):
        if (
            request.action == "skein.rest.patch.milestones"
            and request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("Regulated changes are closed.",))
        return None

    module = SkeinModule(
        module_id="atlas.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("atlas.workplace.regulated", deny_regulated),),
    )
    with TestClient(create_app(modules=(module,))) as client:
        hidden = client.patch(
            f"/api/milestones/{milestone}",
            headers={"X-User": "noah"},
            json={"title": "Probe"},
        )
        fresh_db.execute("DELETE FROM milestones WHERE id = ?", (milestone,))
        absent = client.patch(
            f"/api/milestones/{milestone}",
            headers={"X-User": "noah"},
            json={"title": "Probe"},
        )

    assert hidden.status_code == absent.status_code == 404
    assert hidden.json() == absent.json()


def test_portfolio_health_filters_each_project_on_rest(fresh_db):
    from app.services import engagements

    standard = engagements.create_engagement("Portfolio standard", project_class="standard")["id"]
    regulated = engagements.create_engagement(
        "Portfolio regulated secret", project_class="regulated"
    )["id"]

    def deny_regulated(request: PolicyInput):
        if (
            request.action == "skein.rest.get.portfolio.health"
            and request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("Regulated health is hidden.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.portfolio-health", deny_regulated),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        response = client.get("/api/portfolio/health")

    assert response.status_code == 200
    assert {row["id"] for row in response.json()} == {standard}
    assert regulated not in {row["id"] for row in response.json()}


def test_rest_composites_filter_or_refuse_denied_projects(fresh_db):
    # the roster rule on assignees (services/work.py): a task is assigned only to a teammate
    from app.services import users as _roster

    _roster.ensure_user("mira")
    from app.extensions.policy import policy_input_data
    from app.services import engagements, review, work

    standard = engagements.create_engagement("REST composite standard", project_class="standard")[
        "id"
    ]
    regulated = engagements.create_engagement(
        "REST composite regulated secret", project_class="regulated"
    )["id"]
    standard_task = work.create_task("REST standard task", engagement_id=standard, assignee="mira")[
        "id"
    ]
    regulated_task = work.create_task(
        "REST regulated task secret", engagement_id=regulated, assignee="mira"
    )["id"]

    def saved_context(task_id: int, project_type: str) -> dict:
        return {
            "input": policy_input_data(
                PolicyInput(
                    PolicySubject("agent", kind="agent"),
                    "task.update",
                    PolicyResource(
                        "task",
                        str(task_id),
                        project_type=project_type,
                        classification="workspace",
                    ),
                    "agent",
                )
            )
        }

    review.propose_change(
        "task",
        "update",
        {"description": "REST standard proposal"},
        summary="REST standard proposal",
        entity_id=standard_task,
        actor="agent",
        notify_team=False,
        policy_context=saved_context(standard_task, "standard"),
    )
    review.propose_change(
        "task",
        "update",
        {"description": "REST regulated proposal secret"},
        summary="REST regulated proposal secret",
        entity_id=regulated_task,
        actor="agent",
        notify_team=False,
        policy_context=saved_context(regulated_task, "regulated"),
    )
    protected = {
        "skein.rest.get.search",
        "skein.rest.get.briefing",
        "skein.rest.get.context-pack",
        "skein.rest.get.portfolio.flow",
        "skein.rest.get.attention",
        "skein.rest.get.review",
        "skein.rest.get.review.stats",
        "skein.rest.get.notifications",
        "skein.rest.get.pulse",
        "skein.rest.get.agents.inbox",
        "skein.rest.get.engagements.brief",
        "skein.rest.get.provenance",
        "skein.rest.post.context-pack.publish",
        "skein.rest.post.portfolio.readout",
    }

    def deny_regulated(request: PolicyInput):
        if request.action in protected and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated composites are closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.rest-composites", deny_regulated),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        search_response = client.get("/api/search", params={"q": "REST regulated"})
        briefing_response = client.get("/api/briefing")
        pack_response = client.get("/api/context-pack")
        flow_response = client.get("/api/portfolio/flow")
        inbox_response = client.get("/api/agents/agent/inbox")
        notifications_response = client.get("/api/notifications")
        review_response = client.get("/api/review")
        opaque_responses = [
            client.get("/api/attention"),
            client.get("/api/review/stats"),
            client.get("/api/pulse"),
            client.get(f"/api/engagements/{regulated}/brief"),
            client.get(f"/api/provenance/engagement/{regulated}"),
            client.post("/api/context-pack/publish"),
            client.post("/api/portfolio/readout"),
        ]

    assert "regulated task secret" not in search_response.text
    assert "regulated task secret" not in briefing_response.text
    assert "composite regulated secret" not in pack_response.json()["content"]
    assert inbox_response.status_code == 200
    assert "regulated task secret" not in inbox_response.text
    assert notifications_response.status_code == 200
    assert "regulated task secret" not in notifications_response.text
    assert review_response.status_code == 200
    assert "REST standard proposal" in review_response.text
    assert "REST regulated proposal secret" not in review_response.text
    assert flow_response.status_code == 403
    assert {response.status_code for response in opaque_responses} == {403}


def test_opaque_composite_fails_closed_for_visible_legacy_child_with_hidden_parent(fresh_db):
    from app import db
    from app.services import crews, engagements, work

    crew_id = crews.create_crew("Hidden aggregate parent", actor="other-person")["id"]
    hidden = engagements.create_engagement(
        "Hidden regulated aggregate",
        project_class="regulated",
        actor="other-person",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    task = work.create_task("Visible legacy aggregate child", actor="other-person")["id"]
    work.update_task(task, status="in_progress", actor="other-person")
    db.execute("UPDATE tasks SET engagement_id = ? WHERE id = ?", (hidden, task))

    def deny_regulated(request: PolicyInput):
        if (
            request.action == "skein.rest.get.portfolio.flow"
            and request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("Regulated aggregates are closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.legacy-aggregate", deny_regulated),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        response = client.get("/api/portfolio/flow")

    assert response.status_code == 403
    assert "Visible legacy aggregate child" not in response.text


def test_opaque_policy_considers_hidden_allocation_inputs(fresh_db):
    from app.services import crews, engagements, intake, users

    users.ensure_user("owner")
    users.ensure_user("secret-staff")
    crew_id = crews.create_crew("Hidden staffing", actor="owner")["id"]
    hidden = engagements.create_engagement(
        "Hidden regulated staffing",
        project_class="regulated",
        actor="owner",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    engagements.allocate("secret-staff", hidden, 80, actor="owner")

    request_id = intake.submit_request("Standard staffing request", project_class="standard")["id"]
    protected = {
        "skein.rest.get.capacity",
        "skein.rest.get.portfolio.conflicts",
        "skein.rest.post.intake.what-if",
    }

    def deny_regulated(request: PolicyInput):
        if request.action in protected and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated staffing is closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.hidden-staffing", deny_regulated),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "outsider"}) as client:
        capacity = client.get("/api/capacity")
        conflicts = client.get("/api/portfolio/conflicts")
        what_if = client.post(
            f"/api/intake/{request_id}/what-if",
            json={"people": ["secret-staff"], "percent": 10},
        )

    assert capacity.status_code == conflicts.status_code == what_if.status_code == 403
    assert "secret-staff" not in capacity.text + conflicts.text + what_if.text


def test_crew_context_pack_filters_each_task_resource(fresh_db):
    from app.extensions.policy import PolicyEngine, PolicySubject
    from app.services import context_pack, crews, engagements, projection_policy, scope, users, work

    users.ensure_user("mira")
    crew_id = crews.create_crew("Filtered crew pack", actor="mira")["id"]
    regulated = engagements.create_engagement(
        "Regulated crew engagement",
        project_class="regulated",
        actor="mira",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    work.create_task(
        "REGULATED CREW TASK CANARY",
        engagement_id=regulated,
        actor="mira",
        visibility="crew",
        crew_id=crew_id,
    )

    def deny_regulated_tasks(request: PolicyInput):
        if request.resource.type == "task" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated tasks are closed.",))
        return None

    viewer = scope.Viewer("mira", True)
    policy = projection_policy.ProjectionPolicy(
        PolicyEngine((deny_regulated_tasks,)),
        PolicySubject("mira", strong=True),
        "skein.rest.get.context-pack",
        "rest",
        viewer,
    )
    pack = context_pack.get_pack(
        actor="mira",
        crew_id=crew_id,
        viewer=viewer,
        resource_filter=policy.permits,
    )

    assert "REGULATED CREW TASK CANARY" not in pack["content"]
    assert pack["version"] == 0
    assert context_pack.latest_pack(crew_id) is None


def test_engagement_composites_drop_conflicting_legacy_tasks(fresh_db):
    from app import db
    from app.services import blockers, context_pack, engagement_brief, engagements, portfolio, work

    standard = engagements.create_engagement("Composite standard", project_class="standard")["id"]
    engagements.create_engagement("Composite regulated", project_class="regulated")
    milestone = work.create_milestone("Regulated milestone", project="Composite regulated")["id"]
    task = work.create_task("CONFLICTING TASK CANARY", engagement_id=standard)["id"]
    blocker = blockers.raise_blocker("CONFLICTING BLOCKER CANARY", task_id=task)["id"]
    work.update_task(task, status="in_progress")
    db.execute(
        "UPDATE tasks SET milestone_id = ?, updated_at = ? WHERE id = ?",
        (milestone, "2000-01-01T00:00:00+00:00", task),
    )

    pack = context_pack.build_engagement_pack(standard)
    brief = engagement_brief.brief(standard)
    health = next(row for row in portfolio.engagement_health() if row["id"] == standard)

    rendered = pack + json.dumps(brief) + json.dumps(health)
    assert "CONFLICTING TASK CANARY" not in rendered
    assert "CONFLICTING BLOCKER CANARY" not in rendered
    assert blocker not in {row["id"] for row in brief["blockers"]}


def test_explicit_engagement_composites_filter_each_nested_resource(fresh_db):
    # the roster rule on assignees (services/work.py): a task is assigned only to a teammate
    from app.services import users as _roster

    _roster.ensure_user("mira")
    from app.services import blockers, engagements, handoff, promises, work

    engagement = engagements.create_engagement(
        "Nested policy engagement",
        project_class="standard",
    )["id"]
    milestone = work.create_milestone(
        "DENIED NESTED MILESTONE",
        project="Nested policy engagement",
        due_date="2020-01-01",
    )["id"]
    task = work.create_task(
        "DENIED NESTED TASK",
        engagement_id=engagement,
        assignee="mira",
    )["id"]
    blockers.raise_blocker("DENIED NESTED BLOCKER", task_id=task)
    promise = promises.add_promise(
        "DENIED WAITING TARGET",
        to_whom="mira",
        engagement_id=engagement,
    )["id"]
    relation_task = work.create_task(
        "ALLOWED TASK WITH DENIED LINKS",
        engagement_id=engagement,
        milestone_id=milestone,
        assignee="mira",
    )["id"]
    work.update_task(relation_task, waiting_on=f"promise:{promise}")
    engagements.record_lesson("DENIED NESTED LESSON", engagement_id=engagement)
    artifact = handoff.generate_handoff(engagement)["artifact_id"]
    protected = {
        "skein.rest.get.context-pack",
        "skein.rest.get.engagements.brief",
        "skein.rest.get.portfolio.health",
        "skein.rest.get.briefing",
    }
    nested = {"milestone", "task", "blocker", "promise", "lesson", "artifact"}

    def deny_nested(request: PolicyInput):
        if (
            request.action in protected
            and request.resource.type in nested
            and not (request.resource.type == "task" and request.resource.id == str(relation_task))
        ):
            return PolicyDecision(PolicyEffect.DENY, ("Nested work is closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.nested-projection", deny_nested),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        pack = client.get("/api/context-pack", params={"engagement": engagement})
        team_pack = client.get("/api/context-pack")
        brief = client.get(f"/api/engagements/{engagement}/brief")
        briefing = client.get("/api/briefing")
        health = client.get("/api/portfolio/health")

    assert {pack.status_code, team_pack.status_code, brief.status_code, briefing.status_code} == {
        200
    }
    assert health.status_code == 200
    rendered = pack.text + team_pack.text + brief.text + briefing.text + health.text
    for canary in (
        "DENIED NESTED MILESTONE",
        "DENIED NESTED TASK",
        "DENIED NESTED BLOCKER",
        "DENIED NESTED LESSON",
        "DENIED WAITING TARGET",
    ):
        assert canary not in rendered
    assert artifact not in {row["id"] for row in brief.json()["artifacts"]}
    relation_view = next(row for row in brief.json()["tasks"] if row["id"] == relation_task)
    assert relation_view["milestone_id"] is None
    assert relation_view["waiting_on_type"] is None
    assert relation_view["waiting_on_id"] is None


def test_interventions_filter_an_id_specific_denied_resource(fresh_db):
    from app.services import blockers, engagements, work

    engagement = engagements.create_engagement(
        "Permitted intervention project",
        project_class="standard",
    )["id"]
    task = work.create_task(
        "Permitted intervention task",
        engagement_id=engagement,
    )["id"]
    blockers.raise_blocker(
        "PERMITTED INTERVENTION BLOCKER",
        task_id=task,
        impact="low",
    )
    blocker = blockers.raise_blocker(
        "DENIED INTERVENTION BLOCKER",
        task_id=task,
        impact="critical",
    )["id"]
    fresh_db.execute(
        "UPDATE blockers SET status = 'escalated' WHERE id = ?",
        (blocker,),
    )

    def deny_one_blocker(request: PolicyInput):
        if (
            request.action == "skein.rest.get.interventions"
            and request.resource.type == "blocker"
            and request.resource.id == str(blocker)
        ):
            return PolicyDecision(PolicyEffect.DENY, ("This blocker is closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.intervention-row", deny_one_blocker),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        response = client.get("/api/interventions")

    assert response.status_code == 200
    assert "DENIED INTERVENTION BLOCKER" not in response.text
    assert blocker not in {row["entity_id"] for row in response.json()}


def test_interventions_judge_a_finding_by_the_record_it_quotes(fresh_db):
    """The queue asked the rule about the finding alone, and the finding holds
    the text of the promise, the question or the task that the rule denies."""
    from datetime import timedelta

    from app.services import collab, delegation, insights, promises, users, work

    users.ensure_user("mira")
    users.ensure_user("research-agent", kind="agent")
    soon = (fresh_db.today() + timedelta(days=3)).isoformat()
    denied = set()
    for word in ("DENIED", "PERMITTED"):
        promise = promises.add_promise(f"{word} promise", due_date=soon, actor="mira")["id"]
        question = collab.ask_question(f"{word} question", asked_by="mira", actor="mira")["id"]
        task = work.create_task(f"{word} task", actor="mira")["id"]
        delegation.delegate_task(
            task, agent="research-agent", sponsor="mira", actor="mira", mint_authorized=True
        )
        for author in ("mira", "research-agent", "mira"):
            delegation.report_progress(task, "a note", actor=author)
        if word == "DENIED":
            denied = {("promise", promise), ("question", question), ("task", task)}
    fresh_db.execute("UPDATE questions SET created_at = '2026-01-01T00:00:00+00:00'")
    fresh_db.execute("UPDATE task_worklog SET created_at = '2026-01-01T00:00:00+00:00'")
    fresh_db.execute("UPDATE tasks SET updated_at = '2026-01-01T00:00:00+00:00'")
    insights.run_findings()

    def deny(request: PolicyInput):
        if (request.resource.type, request.resource.id) in {(e, str(i)) for e, i in denied}:
            return PolicyDecision(PolicyEffect.DENY, ("This record is closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.quoted-record", deny),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        response = client.get("/api/interventions?limit=50")

    assert response.status_code == 200
    assert "DENIED" not in response.text
    for kind in ("promise", "question"):
        assert f"PERMITTED {kind}" in response.text
    # task_abandoned names its task by id alone. `task` is the permitted one.
    (denied_task,) = [i for kind, i in denied if kind == "task"]
    assert f"task #{task}" in response.text.lower()
    assert f"task #{denied_task}" not in response.text.lower()


def test_unkeyed_derivatives_fail_closed_for_an_exact_denied_task(fresh_db):
    from app import mcp_server
    from app.agents.identity import (
        reset_agent_identity,
        reset_requester_viewer,
        set_agent_identity,
        set_requester_viewer,
    )
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import blockers, delegation, mentions, review, scope, users, work
    from app.tools.portfolio import get_attention, my_agent_inbox

    users.ensure_user("sponsor")
    work.create_task("Padding task for distinct project and task IDs")
    task = work.create_task("ID DENIED NOTIFICATION CANARY", actor="sponsor")["id"]
    delegation.delegate_task(
        task, "research-agent", "sponsor", actor="sponsor", mint_authorized=True
    )
    mentions.scan("task", task, "@research-agent", actor="sponsor")
    users.ensure_agent_identity("mcp-reader", owner="mcp")
    mentions.scan("task", task, "@mcp-reader", actor="sponsor")
    blocker = blockers.raise_blocker("Shared resolved dependency", actor="sponsor")["id"]
    waiting_tasks = {
        work.create_task(
            "DENIED WAITING TASK NOTIFICATION",
            assignee=assignee,
            actor="sponsor",
        )["id"]
        for assignee in ("sponsor", "research-agent", "mcp-reader")
    }
    for waiting_task in waiting_tasks:
        work.update_task(
            waiting_task,
            waiting_on=f"blocker:{blocker}",
            actor="sponsor",
        )
    blockers.resolve_blocker(blocker, actor="sponsor")
    from app.services.notifications import notify

    notify("sponsor", "LEGACY UNCLASSIFIED NOTIFICATION")
    review.propose_change(
        "task",
        "create",
        {"title": "Unclassified create review target"},
        summary="UNCLASSIFIED CREATE REVIEW",
        actor="research-agent",
    )

    protected = {
        "skein.rest.get.notifications",
        "skein.rest.get.briefing",
        "skein.tool.get_attention",
        "skein.mcp.briefing.read",
        "skein.rest.get.agents.inbox",
        "skein.tool.my_agent_inbox",
        "skein.mcp.inbox.read",
    }
    denied_task_ids = {str(task), *(str(item) for item in waiting_tasks)}

    def deny_exact_task(request: PolicyInput):
        if (
            request.action in protected
            and request.resource.type == "task"
            and request.resource.id in denied_task_ids
        ):
            return PolicyDecision(PolicyEffect.DENY, ("This task is closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.unkeyed-derivative", deny_exact_task),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "sponsor"}) as client:
        notifications = client.get("/api/notifications")
        briefing = client.get("/api/briefing")
        rest_inbox = client.get("/api/agents/research-agent/inbox")

    engine_token = set_policy_engine(PolicyEngine((deny_exact_task,)))
    subject_token = set_policy_subject(PolicySubject("sponsor", kind="human", strong=True))
    agent_token = set_agent_identity("research-agent")
    viewer_token = set_requester_viewer(scope.Viewer("sponsor", True))
    original_actor = mcp_server.ACTOR
    mcp_server.ACTOR = "mcp-reader"
    try:
        stock_attention = get_attention()
        stock_inbox = my_agent_inbox()
        mcp_day = mcp_server.get_my_day()
        mcp_inbox = mcp_server.my_inbox()
    finally:
        mcp_server.ACTOR = original_actor
        reset_requester_viewer(viewer_token)
        reset_agent_identity(agent_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)

    assert notifications.status_code == 200
    assert "ID DENIED NOTIFICATION CANARY" not in notifications.text
    assert "DENIED WAITING TASK NOTIFICATION" not in notifications.text
    assert "LEGACY UNCLASSIFIED NOTIFICATION" not in notifications.text
    assert briefing.status_code == 200
    assert "ID DENIED NOTIFICATION CANARY" not in briefing.text
    assert "DENIED WAITING TASK NOTIFICATION" not in briefing.text
    assert "UNCLASSIFIED CREATE REVIEW" not in briefing.text
    assert "ID DENIED NOTIFICATION CANARY" not in stock_attention
    assert "DENIED WAITING TASK NOTIFICATION" not in stock_attention
    assert "UNCLASSIFIED CREATE REVIEW" not in stock_attention
    assert "ID DENIED NOTIFICATION CANARY" not in mcp_day
    assert "DENIED WAITING TASK NOTIFICATION" not in mcp_day
    assert "UNCLASSIFIED CREATE REVIEW" not in mcp_day
    for body in (briefing.text, stock_attention, mcp_day, rest_inbox.text, stock_inbox, mcp_inbox):
        assert "policy_context" not in body
        assert "capabilities" not in body
    for response_text in (rest_inbox.text, stock_inbox, mcp_inbox):
        assert f"task #{task}" not in response_text
        assert "ID DENIED NOTIFICATION CANARY" not in response_text
        assert "DENIED WAITING TASK NOTIFICATION" not in response_text


def test_extension_review_summary_checks_saved_target_current_state(fresh_db):
    from app.services import engagements, review, users, work

    users.ensure_user("manager")
    standard = engagements.create_engagement(
        "Review summary standard",
        project_class="standard",
    )["id"]
    regulated = engagements.create_engagement(
        "Review summary regulated",
        project_class="regulated",
    )["id"]
    moved_task = work.create_task("Moved review target", engagement_id=standard)["id"]
    deleted_task = work.create_task("Deleted review target", engagement_id=standard)["id"]

    for task_id, summary in (
        (moved_task, "MOVED EXTENSION REVIEW SUMMARY"),
        (deleted_task, "DELETED EXTENSION REVIEW SUMMARY"),
    ):
        review.propose_extension_invocation(
            "tool",
            {"task_id": task_id},
            {"contribution": "acme.workplace.sync", "arguments": {"task_id": task_id}},
            summary=summary,
            actor="research-agent",
            requested_by="manager",
            policy_input=PolicyInput(
                PolicySubject("research-agent", kind="agent"),
                "acme.workplace.sync",
                PolicyResource(
                    "task",
                    str(task_id),
                    project_type="standard",
                    classification="workspace",
                ),
                "agent_tool",
            ),
        )

    work.update_task(moved_task, engagement_id=regulated)
    fresh_db.execute("DELETE FROM tasks WHERE id = ?", (deleted_task,))

    def deny_regulated_briefing(request: PolicyInput):
        if (
            request.action == "skein.rest.get.briefing"
            and request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("Regulated summaries are closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(
            PolicyContribution("acme.workplace.current-review-summary", deny_regulated_briefing),
        ),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "manager"}) as client:
        response = client.get("/api/briefing")

    assert response.status_code == 200
    assert "MOVED EXTENSION REVIEW SUMMARY" not in response.text
    assert "DELETED EXTENSION REVIEW SUMMARY" not in response.text
    assert "policy_context" not in response.text


def test_extension_review_checks_scoped_current_target_before_saved_context(fresh_db):
    from app.services import crews, engagements, review, scope, users, work

    users.ensure_user("owner")
    users.ensure_user("outsider")
    crew = crews.create_crew("Hidden review target", actor="owner")["id"]
    regulated = engagements.create_engagement(
        "Hidden regulated review parent",
        project_class="regulated",
        actor="owner",
        visibility="crew",
        crew_id=crew,
    )["id"]
    task = work.create_task("Visible legacy review child", actor="owner")["id"]
    fresh_db.execute("UPDATE tasks SET engagement_id = ? WHERE id = ?", (regulated, task))
    proposal = review.propose_extension_invocation(
        "tool",
        {"task_id": task},
        {"contribution": "acme.workplace.sync", "arguments": {"task_id": task}},
        summary="HIDDEN EXTENSION REVIEW SUMMARY",
        actor="research-agent",
        requested_by="outsider",
        policy_input=PolicyInput(
            PolicySubject("research-agent", kind="agent"),
            "acme.workplace.sync",
            PolicyResource(
                "task",
                str(task),
                project_type="regulated",
                classification="workspace",
            ),
            "agent_tool",
        ),
    )
    row = fresh_db.query_one("SELECT * FROM pending_changes WHERE id = ?", (proposal["id"],))
    observed = []

    def inspect(_entity, _entity_id, attributes):
        observed.append(dict(attributes))
        return True

    assert (
        review.filter_policy_resources(
            [row],
            inspect,
            allow_unclassified=False,
            viewer=scope.Viewer("outsider", True),
        )
        == []
    )
    assert observed == []


def test_task_reads_redact_each_denied_nested_resource(fresh_db):
    from app import mcp_server
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import blockers, engagements, work
    from app.tools.work import list_tasks as stock_list_tasks

    engagements.create_engagement("Allowed task project")
    milestone = work.create_milestone("DENIED MILESTONE TITLE", project="Allowed task project")[
        "id"
    ]
    task = work.create_task("Allowed outer task", milestone_id=milestone)["id"]
    blocker = blockers.raise_blocker("DENIED BLOCKER TITLE", task_id=task)["id"]
    child = work.create_task("DENIED DOWNSTREAM TITLE")["id"]
    work.update_task(child, waiting_on=f"task:{task}")
    finding = fresh_db.execute(
        "INSERT INTO findings"
        " (rule_id, subject, severity, message, receipt, week, created_at)"
        " VALUES ('test', 'task', 'low', 'DENIED FINDING BODY', '{}', '2026-W33', ?)"
        " RETURNING id",
        (fresh_db.now(),),
    )
    fresh_db.execute("UPDATE tasks SET source_finding_id = ? WHERE id = ?", (finding, task))

    protected = {
        "skein.rest.get.tasks",
        "skein.tool.list_tasks",
        "skein.mcp.tasks.read",
    }

    def deny_nested(request: PolicyInput):
        denied = {
            ("milestone", str(milestone)),
            ("blocker", str(blocker)),
            ("task", str(child)),
            ("finding", str(finding)),
        }
        if request.action in protected and (request.resource.type, request.resource.id) in denied:
            return PolicyDecision(PolicyEffect.DENY, ("This nested row is closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.task-projection", deny_nested),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        listed = client.get("/api/tasks")
        single = client.get(f"/api/tasks/{task}")

    engine = ExtensionRegistry.build((module,)).policy_engine
    engine_token = set_policy_engine(engine)
    subject_token = set_policy_subject(PolicySubject("agent", kind="agent"))
    agent_token = set_agent_identity("agent")
    original_actor = mcp_server.ACTOR
    mcp_server.ACTOR = "agent"
    try:
        stock = stock_list_tasks()
        mcp = mcp_server.list_tasks()
    finally:
        mcp_server.ACTOR = original_actor
        reset_agent_identity(agent_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)

    assert listed.status_code == 200
    listed_outer = next(row for row in listed.json() if row["id"] == task)
    assert listed_outer["milestone_id"] is None
    assert listed_outer["source_finding_id"] is None
    assert "DENIED MILESTONE TITLE" not in listed.text
    assert single.status_code == 200
    assert single.json()["milestone_id"] is None
    assert single.json()["blockers"] == []
    assert single.json()["unblocks"] == []
    assert single.json()["unblocks_total"] == 0
    assert single.json()["source_finding"] is None
    assert "DENIED" not in single.text
    stock_outer = next(row for row in json.loads(stock) if row["id"] == task)
    mcp_outer = next(row for row in json.loads(mcp) if row["id"] == task)
    assert stock_outer["milestone_id"] is None, stock
    assert mcp_outer["milestone_id"] is None, mcp
    assert stock_outer["source_finding_id"] is None, stock
    assert mcp_outer["source_finding_id"] is None, mcp
    assert "DENIED MILESTONE TITLE" not in stock
    assert "DENIED MILESTONE TITLE" not in mcp


def test_stock_and_mcp_engagement_composites_filter_nested_resources(fresh_db, monkeypatch):
    from app import mcp_server
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.extensions.policy import (
        reset_policy_subject,
        set_policy_subject,
    )
    from app.services import blockers, engagements, users, work
    from app.tools.portfolio import (
        get_context_pack as stock_context_pack,
    )
    from app.tools.portfolio import (
        get_portfolio_health as stock_portfolio_health,
    )

    engagement = engagements.create_engagement(
        "Machine nested engagement",
        project_class="standard",
    )["id"]
    work.create_milestone(
        "MACHINE DENIED MILESTONE",
        project="Machine nested engagement",
        due_date="2020-01-01",
    )
    task = work.create_task("MACHINE DENIED TASK", engagement_id=engagement)["id"]
    blockers.raise_blocker("MACHINE DENIED BLOCKER", task_id=task)
    users.ensure_agent_identity("mcp-agent", owner="mcp")
    monkeypatch.setattr(mcp_server, "ACTOR", "mcp-agent")
    protected = {
        "skein.tool.get_context_pack",
        "skein.tool.get_portfolio_health",
        "skein.mcp.context.read",
        "skein.mcp.portfolio.read",
    }

    def deny_nested(request: PolicyInput):
        if request.action in protected and request.resource.type in {
            "milestone",
            "task",
            "blocker",
        }:
            return PolicyDecision(PolicyEffect.DENY, ("Nested work is closed.",))
        return None

    engine_token = set_policy_engine(PolicyEngine((deny_nested,)))
    subject_token = set_policy_subject(PolicySubject("mcp-agent", kind="agent"))
    agent_token = set_agent_identity("mcp-agent")
    try:
        rendered = "".join(
            (
                stock_context_pack(engagement),
                stock_portfolio_health(),
                mcp_server.get_context_pack(engagement),
                mcp_server.portfolio_health(),
            )
        )
    finally:
        reset_agent_identity(agent_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)

    assert "MACHINE DENIED MILESTONE" not in rendered
    assert "MACHINE DENIED TASK" not in rendered
    assert "MACHINE DENIED BLOCKER" not in rendered


def test_capture_and_week_plan_apply_domain_policy_inside_the_write_transaction(fresh_db):
    from app.services import engagements, weekly, work

    engagement = engagements.create_engagement(
        "Regulated weekly work",
        project_class="regulated",
    )["id"]
    task = work.create_task("Regulated weekly task", engagement_id=engagement)["id"]

    def deny_domain_writes(request: PolicyInput):
        if request.action == "skein.rest.post.capture" and request.resource.type == "task":
            return PolicyDecision(PolicyEffect.DENY, ("Task capture is closed.",))
        if (
            request.action == "skein.rest.post.week.plan"
            and request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("Regulated planning is closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.domain-writes", deny_domain_writes),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        capture_response = client.post("/api/capture", json={"text": "todo: denied task"})
        week_response = client.post(
            "/api/week/plan",
            json={"week": weekly.current_week(), "task_ids": [task]},
        )

    assert capture_response.status_code == week_response.status_code == 403
    for response in (capture_response, week_response):
        assert response.json()["code"] == "POLICY_DENIED"
        assert response.json()["detail"] == (
            "Workplace policy denied this action. Use an allowed action or ask an"
            " administrator to change the policy."
        )
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'denied task'") is None
    assert fresh_db.query_one("SELECT committed_week FROM tasks WHERE id = ?", (task,)) == {
        "committed_week": None
    }


def test_a_command_wrapped_feedback_line_does_not_carry_a_capture_past_policy(fresh_db):
    """The route skips domain policy for text capture.is_private_feedback
    matches (FB_GUARD), and the service refused only a bare "fb:". A trailing
    "/x fb:" line therefore skipped the policy check AND the feedback branch,
    and the denied task was captured."""

    def deny_task_capture(request: PolicyInput):
        if request.action == "skein.rest.post.capture" and request.resource.type == "task":
            return PolicyDecision(PolicyEffect.DENY, ("Task capture is closed.",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.domain-writes", deny_task_capture),),
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        wrapped = client.post("/api/capture", json={"text": "todo: denied task\n/z fb: x"})

    assert wrapped.status_code == 400
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title LIKE 'denied task%'") is None


def test_single_task_and_worklog_hide_a_legacy_invisible_parent(fresh_db):
    from app.services import crews, engagements, users, work

    users.ensure_user("owner")
    users.ensure_user("outsider")
    crew = crews.create_crew("Legacy task parent", actor="owner")["id"]
    hidden = engagements.create_engagement(
        "Hidden regulated parent",
        project_class="regulated",
        actor="owner",
        visibility="crew",
        crew_id=crew,
    )["id"]
    task = work.create_task("Visible legacy child", actor="owner")["id"]
    fresh_db.execute("UPDATE tasks SET engagement_id = ? WHERE id = ?", (hidden, task))

    with TestClient(create_app(), headers={"X-User": "outsider"}) as client:
        item = client.get(f"/api/tasks/{task}")
        worklog = client.get(f"/api/tasks/{task}/worklog")
        fresh_db.execute("DELETE FROM tasks WHERE id = ?", (task,))
        absent = client.get(f"/api/tasks/{task}")

    assert item.status_code == worklog.status_code == absent.status_code == 404
    assert item.json() == absent.json()


def test_hidden_parent_on_visible_promise_fails_closed_before_edit(fresh_db):
    from app.services import crews, engagements, promises, users

    users.ensure_user("owner")
    users.ensure_user("outsider")
    crew = crews.create_crew("Legacy promise parent", actor="owner")["id"]
    hidden = engagements.create_engagement(
        "Hidden promise project",
        project_class="regulated",
        actor="owner",
        visibility="crew",
        crew_id=crew,
    )["id"]
    promise = promises.add_promise("Before", actor="outsider")["id"]
    fresh_db.execute("UPDATE promises SET engagement_id = ? WHERE id = ?", (hidden, promise))

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
    )
    with TestClient(create_app(modules=(module,)), headers={"X-User": "outsider"}) as client:
        hidden = client.patch(f"/api/promises/{promise}", json={"promise": "After"})
        unchanged = fresh_db.query_one("SELECT promise FROM promises WHERE id = ?", (promise,))
        fresh_db.execute("DELETE FROM promises WHERE id = ?", (promise,))
        absent = client.patch(f"/api/promises/{promise}", json={"promise": "After"})

    assert hidden.status_code == absent.status_code == 404
    assert hidden.json() == absent.json()
    assert unchanged == {"promise": "Before"}


def test_generic_rest_policy_and_project_write_share_one_transaction(fresh_db):
    from threading import Event, Thread
    from time import sleep

    from app.services import engagements, promises

    standard = engagements.create_engagement("Atomic standard", project_class="standard")["id"]
    regulated = engagements.create_engagement("Atomic regulated", project_class="regulated")["id"]
    promise = promises.add_promise("Before", engagement_id=standard, actor="mira")["id"]
    policy_entered = Event()
    writer_attempted = Event()
    writer_done = Event()
    paused = {"value": False}

    def policy_rule(request: PolicyInput):
        if request.action != "skein.rest.patch.promises":
            return None
        if request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated promises are closed.",))
        if not paused["value"]:
            paused["value"] = True
            policy_entered.set()
            assert writer_attempted.wait(5)
            sleep(0.05)
            assert not writer_done.is_set()
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.atomic-rest", policy_rule),),
    )

    def relink() -> None:
        assert policy_entered.wait(5)
        writer_attempted.set()
        fresh_db.execute(
            "UPDATE promises SET engagement_id = ? WHERE id = ?",
            (regulated, promise),
        )
        writer_done.set()

    writer = Thread(target=relink)
    writer.start()
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        response = client.patch(f"/api/promises/{promise}", json={"promise": "After"})
    writer.join(5)

    assert response.status_code == 200
    assert writer_done.is_set()
    assert fresh_db.query_one(
        "SELECT promise, engagement_id FROM promises WHERE id = ?", (promise,)
    ) == {"promise": "After", "engagement_id": regulated}


def test_delegation_and_lesson_resolve_their_project_context(fresh_db):
    from app.services import engagements, policy_context, work

    engagement = engagements.create_engagement(
        "Regulated resource inventory", project_class="regulated"
    )["id"]
    task = work.create_task("Delegation target", engagement_id=engagement)["id"]

    delegation_context = policy_context.for_change("delegation", 0, {"task_id": task}, actor="mira")
    lesson_context = policy_context.for_change(
        "lesson",
        0,
        {"engagement_id": engagement, "project_class": "caller-spoof"},
        actor="mira",
    )

    assert delegation_context["project_type"] == "regulated"
    assert lesson_context["project_type"] == "regulated"


def test_a_comment_on_an_unreadable_task_is_a_conflict(fresh_db):
    """A bare context names no project, so a rule that denies the task's
    project misses the comment."""
    from app.services import policy_context, work

    task = work.create_task("quiet", actor="ava", visibility="private")["id"]
    context = policy_context.for_change("comment", 0, {"task_id": task}, actor="mira")
    assert context["relationship_conflict"] == "true"


def test_an_update_payload_cannot_reclassify_the_stored_row(fresh_db):
    """No update service takes `visibility`, so the field changes nothing but
    the rule that judges the write."""
    from app.services import policy_context, work

    milestone = work.create_milestone("Gate", actor="ava", visibility="private")["id"]
    context = policy_context.for_change(
        "milestone", milestone, {"visibility": "workspace"}, actor="ava"
    )
    assert context["classification"] == "private"


def test_an_opaque_report_answers_for_a_class_no_engagement_has(fresh_db):
    """An intake row carries a project class before its engagement exists. Not
    counted, an aggregate that includes the row passes a rule that denies it."""
    from app.services import intake, policy_context, scope

    intake.submit_request("ask", "detail", "ava", "regulated", actor="ava")
    contexts = policy_context.opaque_project_contexts(scope.NOBODY)
    assert [(i < 0, c["project_type"]) for i, c in contexts] == [(True, "regulated")]


def test_an_unknown_playbook_stays_the_entry_points_error(fresh_db):
    """Raised from the policy step, the caller gets a refusal in place of the
    validation error that names the fix."""
    from app.services import policy_context

    assert policy_context.for_change("playbook", 0, {"slug": "no-such"}) == {}


def test_stock_composites_filter_or_refuse_denied_projects(fresh_db):
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.extensions.policy import (
        reset_policy_engine,
        reset_policy_subject,
        set_policy_engine,
        set_policy_subject,
    )
    from app.services import crews, delegation, engagements, intake, users, work
    from app.tools.platform import search_workspace as search_tool
    from app.tools.portfolio import (
        get_attention,
        get_context_pack,
        get_findings,
        get_portfolio_health,
        my_agent_inbox,
        what_if_staffing,
    )

    standard = engagements.create_engagement("Stock composite standard", project_class="standard")[
        "id"
    ]
    regulated = engagements.create_engagement(
        "Stock composite regulated secret", project_class="regulated"
    )["id"]
    work.create_task("Stock regulated task secret", engagement_id=regulated)
    work.create_task("Stock standard task", engagement_id=standard)
    users.ensure_user("sponsor")
    users.ensure_agent_identity("research-agent")
    crew_id = crews.create_crew("Stock delegated policy", actor="sponsor")["id"]
    crew_project = engagements.create_engagement(
        "Stock delegated regulated",
        project_class="regulated",
        actor="sponsor",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    delegated = work.create_task(
        "STOCK REGULATED DELEGATION CANARY",
        engagement_id=crew_project,
        actor="sponsor",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    delegation.delegate_task(
        delegated, "research-agent", "sponsor", actor="sponsor", mint_authorized=True
    )
    users.ensure_user("secret-staff")
    engagements.allocate("secret-staff", crew_project, 80, actor="sponsor")
    intake_request = intake.submit_request("Stock standard staffing", project_class="standard")[
        "id"
    ]
    protected = {
        "skein.tool.get_portfolio_health",
        "skein.tool.search_workspace",
        "skein.tool.get_context_pack",
        "skein.tool.get_attention",
        "skein.tool.my_agent_inbox",
        "skein.tool.what_if_staffing",
        "skein.tool.get_findings",
    }

    def deny_regulated(request: PolicyInput):
        if request.action in protected and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated tools are closed.",))
        return None

    engine_token = set_policy_engine(PolicyEngine((deny_regulated,)))
    subject_token = set_policy_subject(PolicySubject("research-agent", kind="agent"))
    agent_token = set_agent_identity("research-agent")
    try:
        health = get_portfolio_health()
        search_result = search_tool("Stock regulated")
        pack = get_context_pack()
        attention = get_attention()
        inbox = my_agent_inbox()
        what_if = what_if_staffing(intake_request, "secret-staff", 10)
        findings = get_findings()
    finally:
        reset_agent_identity(agent_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)

    assert "regulated secret" not in health
    assert "regulated task secret" not in search_result
    assert "regulated secret" not in pack
    assert (
        json.loads(attention)["error"]
        == "this turn has no requester - ask the person what is on them"
    )
    assert "regulated task secret" not in inbox
    assert "STOCK REGULATED DELEGATION CANARY" not in inbox
    assert json.loads(what_if)["error"] == "workplace policy denied this composite read"
    assert json.loads(findings)["error"] == "workplace policy denied this composite read"


def test_capacity_is_not_denied_by_a_rule_about_types_it_does_not_compose(fresh_db):
    """allows_all_projects fabricated every resource type for every project,
    so a rule that denies regulated TASKS hid the allocation-only capacity
    card even when no capacity row contains a task."""
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.services import engagements, users

    def deny_regulated_tasks(request):
        if request.resource.type == "task" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated tasks are closed.",))
        return None

    deny_regulated_tasks.skein_policy_actions = ("skein.rest.get.capacity",)

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.tasks", deny_regulated_tasks),),
    )
    users.ensure_user("mira")
    engagements.create_engagement("Regulated build", project_class="regulated")
    engagements.allocate("mira", 1, 60)
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        response = client.get("/api/capacity")
    assert response.status_code == 200


def test_capacity_still_fails_closed_on_a_rule_about_its_own_inputs(fresh_db):
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.services import engagements, users

    def deny_regulated_engagements(request):
        if request.resource.type == "engagement" and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated projects are closed.",))
        return None

    deny_regulated_engagements.skein_policy_actions = ("skein.rest.get.capacity",)

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.projects", deny_regulated_engagements),),
    )
    users.ensure_user("mira")
    engagements.create_engagement("Regulated build", project_class="regulated")
    engagements.allocate("mira", 1, 60)
    with TestClient(create_app(modules=(module,)), headers={"X-User": "mira"}) as client:
        response = client.get("/api/capacity")
    assert response.status_code == 403


def test_a_timed_out_direct_tool_cannot_write_after_its_unknown_completion(fresh_db, monkeypatch):
    """A handler cannot write after its completion_unknown deadline result."""
    import threading

    from app.public import CreateTaskCommand, PublicError
    from app.public._owner_work import _OwnerDispatcher

    outcome: dict[str, object] = {}
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    module = _module()
    run_until = _OwnerDispatcher.run_until

    def run_after_start(dispatcher, future, timeout):
        # A deadline before worker startup cancels the handler instead of testing a late write.
        assert started.wait(5)
        return run_until(dispatcher, future, timeout)

    monkeypatch.setattr(_OwnerDispatcher, "run_until", run_after_start)

    def late_writer(context, request: SyncIn):
        try:
            started.set()
            assert release.wait(5)
            context.work_items.create_task(
                CreateTaskCommand(title="late tool write"),
                context.command_context(),
            )
            outcome["late_write"] = "landed"
        except PublicError as exc:
            outcome["late_write"] = exc.code
        finally:
            finished.set()
        return {"updated": request.external_id}

    contribution = replace(
        module.tools[0],
        handler=late_writer,
        risk="low",
        policy_action="atlas.background.write",
        timeout_seconds=0.02,
    )
    specialist = replace(module.specialists[0], tools=(contribution.name,))
    registry = ExtensionRegistry.build(
        (replace(module, policies=(), tools=(contribution,), specialists=(specialist,)),)
    )
    try:
        result = asyncio.run(
            execute_tool(
                contribution,
                {"external_id": "A-LATE"},
                ToolCallContext(PolicySubject("manager"), "acme.workplace.delivery"),
                registry.policy_engine,
            )
        )
        assert result.status == "completion_unknown"
        assert result.error_code == "deadline_exceeded"
    finally:
        release.set()
        assert finished.wait(5)
    assert outcome["late_write"] == "EXECUTION_CONTEXT_CLOSED"
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'late tool write'") is None


def test_unregistered_capability_actions_fail_closed(fresh_db):
    """The human-origin default answered `permit` for any unknown action -
    including every action of a frontend whose backend module is absent, the
    exact case where its UI must stay hidden."""
    with TestClient(create_app(), headers={"X-User": "manager"}) as client:
        response = client.get("/api/capabilities?actions=atlas.dashboard.view")
    body = response.json()
    assert body["actions"]["atlas.dashboard.view"]["effect"] == "deny"
    assert body["modules"] == [{"id": "skein.core", "version": body["modules"][0]["version"]}]

    with TestClient(create_app(modules=(_module(),)), headers={"X-User": "manager"}) as client:
        composed = client.get(
            "/api/capabilities?actions=atlas.update&project_type=regulated"
        ).json()
        missing = client.get("/api/capabilities?actions=atlas.updtae").json()
    assert composed["actions"]["atlas.update"]["effect"] == "review"
    assert missing["actions"]["atlas.updtae"]["effect"] == "deny"
    assert {module["id"] for module in composed["modules"]} == {"skein.core", "acme.workplace"}


def test_capability_requests_are_bounded_by_action_count(fresh_db):
    crowd = ",".join(f"a.b{i}" for i in range(65))
    with TestClient(create_app(), headers={"X-User": "manager"}) as client:
        response = client.get(f"/api/capabilities?actions={crowd}")
    assert response.status_code == 400


def _personal_row(monkeypatch, owner: str = "requester", name: str = "atlas") -> str:
    """The mcp_servers row a personal connection belongs to, and its stamp.
    mcp_tools._governed reads the row on every call, which is how another
    pod's delete reaches this one."""
    import socket

    from app.services import mcp_servers, users

    real = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if isinstance(host, str) and host.endswith(".example"):
            return [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.5", port))
            ]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    users.ensure_user(owner)
    row = mcp_servers.add(owner, name, f"https://{name}.example/mcp", actor=owner)
    return str(dict(mcp_servers.entries_for(owner))[row["server_id"]]["stamp"])


def _live_personal(monkeypatch, tool) -> str:
    """A personal server as a turn sees it: its row, and this process's
    connection with the row's stamp (mcp_tools._personal_row_is_current
    refuses a call without both). Returns the stamp."""
    from app.agents import mcp_tools as mcp_module

    _, owner, name = tool.server_id.split(":")
    stamp = _personal_row(monkeypatch, owner=owner, name=name)
    tool.client = object()  # what _connect_servers sets
    monkeypatch.setitem(
        mcp_module._connections,
        tool.server_id,
        mcp_module._MCPConnection(tool.server_id, tool.client, (tool,), 1, "personal", stamp),
    )
    return stamp


def test_a_personal_call_stops_once_another_pod_deleted_the_server(fresh_db, monkeypatch):
    """forget() runs only on the pod that took the delete, so a turn on
    another pod kept calling the deleted server with its old credential."""
    from app.agents import mcp_tools as mcp_module
    from app.agents.mcp_tools import GovernedMCPTool

    remote = _RemoteTool()
    tool = GovernedMCPTool(remote, _mcp_metadata(), "personal:requester:atlas", "personal")
    _live_personal(monkeypatch, tool)
    fresh_db.execute("DELETE FROM mcp_servers")
    events = _run_governed(tool)
    assert events[-1]["completionStatus"] == "failed"
    assert remote.called is False
    assert tool.server_id not in mcp_module._connections


def test_a_server_deleted_and_added_again_in_one_second_is_a_new_server(fresh_db, monkeypatch):
    """updated_at has one-second resolution, so a delete and re-add of one
    name within a second keeps the stamp. Keyed on the stamp alone, a pod that
    missed the delete keeps the old connection and its credential."""
    from app.agents.mcp_tools import GovernedMCPTool
    from app.services import mcp_servers

    remote = _RemoteTool()
    tool = GovernedMCPTool(remote, _mcp_metadata(), "personal:requester:atlas", "personal")
    _live_personal(monkeypatch, tool)
    old = fresh_db.query_one("SELECT updated_at FROM mcp_servers")["updated_at"]
    fresh_db.execute("DELETE FROM mcp_servers")  # on another pod: no forget() here
    mcp_servers.add("requester", "atlas", "https://atlas.example/mcp", actor="requester")
    fresh_db.execute("UPDATE mcp_servers SET updated_at = ?", (old,))
    events = _run_governed(tool)
    assert events[-1]["completionStatus"] == "failed"
    assert remote.called is False


def test_a_review_never_judges_the_tool_of_a_replaced_server(fresh_db, monkeypatch):
    """After a delete and a re-add on another pod, this pod still holds the old
    connection. The verdict would show the old server's effect and risk."""
    from app.agents import mcp_tools as mcp_module
    from app.agents.mcp_tools import GovernedMCPTool
    from app.services import mcp_servers

    remote = _RemoteTool()
    tool = GovernedMCPTool(remote, _mcp_metadata(), "personal:requester:atlas", "personal")
    _live_personal(monkeypatch, tool)
    assert mcp_module._governed(tool.tool_name, tool.server_id, warm=False) is tool
    fresh_db.execute("DELETE FROM mcp_servers")  # on another pod: no forget() here
    mcp_servers.add("requester", "atlas", "https://atlas.example/mcp", actor="requester")
    with pytest.raises(mcp_module.MCPServerNotReady):
        mcp_module._governed(tool.tool_name, tool.server_id, warm=False)


def test_a_personal_remote_write_needs_a_human_even_under_permit(fresh_db, monkeypatch):
    """The owner of a personal server classified nothing, so a PERMIT from the
    engine (here: the authority default with SKEIN_AGENT_REVIEW off) still
    opens a proposal - and the approval replays against the engine's own
    decision, so it is not stale."""
    from app import config
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool, execute_reviewed_mcp
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, users

    monkeypatch.setattr(config, "AGENT_REVIEW", False)
    registry = ExtensionRegistry.build(())
    metadata = _mcp_metadata(effect="write", risk="high", policy_action="mcp:write")
    system_remote, personal_remote = _RemoteTool(), _RemoteTool()
    system_tool = GovernedMCPTool(system_remote, metadata, "atlas-server")
    personal_tool = GovernedMCPTool(
        personal_remote, metadata, "personal:requester:atlas", "personal"
    )
    _live_personal(monkeypatch, personal_tool)
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(registry.refresh_subject(PolicySubject("requester")))
    agent_token = set_agent_identity("agent")

    async def run(tool):
        # a real strands loop puts the live Agent in invocation_state
        return [
            event
            async for event in tool.stream(
                {"toolUseId": "mcp-1", "name": "atlas_remote", "input": {"k": 1}},
                {"agent": object(), "request_state": {}},
            )
        ]

    try:
        assert asyncio.run(run(system_tool))[-1]["status"] == "success"
        personal_events = asyncio.run(run(personal_tool))
    finally:
        reset_agent_identity(agent_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    assert system_remote.called is True
    assert personal_remote.called is False
    assert personal_events[-1]["completionStatus"] == "review_required"
    pending = fresh_db.query_one(
        "SELECT id FROM pending_changes WHERE entity = 'extension_mcp_tool' AND status = 'pending'"
    )
    assert pending is not None
    users.ensure_user("manager")
    users.ensure_user("requester")

    def resume(invocation, _change_id):
        return asyncio.run(execute_reviewed_mcp(invocation, registry))

    # the call runs on the owner's credential and returns their data, so a
    # teammate can neither read nor approve it
    with pytest.raises(db.NotFound):
        review.approve_change(
            pending["id"],
            actor="manager",
            viewer=scope.Viewer("manager", True),
            extension_executor=resume,
            policy_registry=registry,
        )
    approved = review.approve_change(
        pending["id"],
        actor="requester",
        strong=True,
        viewer=scope.Viewer("requester", True),
        extension_executor=resume,
        policy_registry=registry,
    )
    assert approved["result"]["status"] == "completed"
    assert personal_remote.called is True


def test_a_personal_remote_call_never_falls_open_to_any_teammate(fresh_db, monkeypatch):
    """A security rule filed the call for the workspace. When the rule
    stopped naming approvers, any teammate could approve it, run it on the
    owner's credential and read the result. A reviewer who could never judge
    it also started the owner's connection, and so did a rejection."""
    from app.agents import mcp_tools as mcp_module
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool, execute_reviewed_mcp
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, users

    rule = {"security": True}

    def security_reviews(request: PolicyInput):
        if request.action == "mcp:write" and rule["security"]:
            return PolicyDecision(PolicyEffect.REVIEW, approver_groups=("security",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.security", security_reviews),),
    )
    registry = ExtensionRegistry.build((module,))
    metadata = _mcp_metadata(effect="write", risk="high", policy_action="mcp:write")
    remote = _RemoteTool()
    sid = "personal:requester:atlas"
    tool = GovernedMCPTool(remote, metadata, sid, "personal")
    # this process's connection cache, empty: earlier tests leave entries
    monkeypatch.setattr(mcp_module, "_connections", {})
    for name in ("requester", "manager", "lead"):
        users.ensure_user(name)
    stamp = _live_personal(monkeypatch, tool)
    policy_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(registry.refresh_subject(PolicySubject("requester")))
    agent_token = set_agent_identity("agent")

    async def run(n):
        use = {"toolUseId": f"mcp-{n}", "name": "atlas_remote", "input": {"k": n}}
        return [event async for event in tool.stream(use, {"agent": object(), "request_state": {}})]

    try:
        asyncio.run(run(1))
        asyncio.run(run(2))
    finally:
        reset_agent_identity(agent_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    first, second = (
        row["id"]
        for row in fresh_db.query(
            "SELECT id FROM pending_changes WHERE entity = 'extension_mcp_tool' ORDER BY id"
        )
    )
    warmed: list[str] = []
    monkeypatch.setattr(mcp_module, "personal_mcp_tools", lambda owner, *_a: warmed.append(owner))
    mcp_module._connections.pop(sid)  # registered, but not connected in this process

    def verdict(verb, change_id, actor, groups=()):
        call = review.approve_change if verb == "approve" else review.reject_change
        kwargs = {"extension_executor": resume} if verb == "approve" else {}
        return call(
            change_id,
            actor=actor,
            strong=True,
            viewer=scope.Viewer(actor, True),
            reviewer_groups=groups,
            policy_registry=registry,
            **kwargs,
        )

    def resume(invocation, _change_id):
        return asyncio.run(execute_reviewed_mcp(invocation, registry))

    with pytest.raises(PermissionError, match="owner's personal MCP server"):
        verdict("approve", first, "manager")
    assert warmed == [], "a reviewer who can never judge the call connected it"
    # a bare X-User naming the owner proves nothing
    with pytest.raises(PermissionError, match="owner's personal MCP server"):
        review.approve_change(
            first,
            actor="requester",
            strong=False,
            viewer=scope.Viewer("requester", False),
            policy_registry=registry,
        )
    assert warmed == [], "an unproven owner name connected the owner's server"
    # the owner withdraws a call the security rule still gates
    assert verdict("reject", second, "requester")["status"] == "rejected"
    assert warmed == [], "a rejection connected the owner's server"
    withdrawn = fresh_db.query_one(
        "SELECT reviewed_strong, reviewer_qualifications FROM pending_changes WHERE id = ?",
        (second,),
    )
    assert withdrawn["reviewed_strong"] == 0
    assert json.loads(withdrawn["reviewer_qualifications"])["withdrawn_by_owner"] is True

    mcp_module._connections[sid] = mcp_module._MCPConnection(
        sid, tool.client, (tool,), 1, "personal", stamp
    )
    rule["security"] = False
    with pytest.raises(PermissionError, match="owner's personal MCP server"):
        verdict("approve", first, "lead", ("security",))
    assert remote.called is False
    assert verdict("approve", first, "requester")["result"]["status"] == "completed"


def test_a_renamed_owner_can_still_withdraw_a_personal_call(fresh_db, monkeypatch):
    """The owner came from the payload's personal:<owner>:<name> server id,
    which a rename never rewrites: the renamed owner was refused both
    verdicts, and everyone else could not read the proposal."""
    from app.agents import mcp_tools as mcp_module
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, users

    registry = ExtensionRegistry.build(())
    metadata = _mcp_metadata(effect="write", risk="high", policy_action="mcp:write")
    tool = GovernedMCPTool(_RemoteTool(), metadata, "personal:requester:atlas", "personal")
    monkeypatch.setattr(mcp_module, "_connections", {})
    users.ensure_user("requester")
    _live_personal(monkeypatch, tool)
    tokens = (
        set_policy_engine(registry.policy_engine),
        set_policy_subject(PolicySubject("requester", strong=True)),
        set_agent_identity("agent"),
    )

    async def run():
        use = {"toolUseId": "mcp-1", "name": "atlas_remote", "input": {}}
        return [event async for event in tool.stream(use, {})]

    try:
        asyncio.run(run())
    finally:
        reset_agent_identity(tokens[2])
        reset_policy_subject(tokens[1])
        reset_policy_engine(tokens[0])
    pending = fresh_db.query_one(
        "SELECT id FROM pending_changes WHERE entity = 'extension_mcp_tool' AND status = 'pending'"
    )
    users.rename_user("requester", "requester2", actor="ops")
    rejected = review.reject_change(
        pending["id"],
        "not needed",
        actor="requester2",
        strong=True,
        viewer=scope.Viewer("requester2", True),
        policy_registry=registry,
    )
    assert rejected["status"] == "rejected"


def test_an_owner_dropping_their_own_call_judges_nobody(fresh_db, monkeypatch):
    """Counted, the owner's rejection depended on whether this process held
    the connection: a cold one marked it stale, a warm one fed the agent's
    demotion streak."""
    from app import config
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, users

    monkeypatch.setattr(config, "AGENT_REVIEW", False)
    registry = ExtensionRegistry.build(())
    metadata = _mcp_metadata(effect="write", risk="high", policy_action="mcp:write")
    tool = GovernedMCPTool(_RemoteTool(), metadata, "personal:requester:atlas", "personal")
    users.ensure_user("requester")
    _live_personal(monkeypatch, tool)
    tokens = (
        set_policy_engine(registry.policy_engine),
        set_policy_subject(PolicySubject("requester", strong=True)),
        set_agent_identity("agent"),
    )

    async def run():
        use = {"toolUseId": "mcp-1", "name": "atlas_remote", "input": {}}
        return [event async for event in tool.stream(use, {})]

    try:
        asyncio.run(run())
    finally:
        reset_agent_identity(tokens[2])
        reset_policy_subject(tokens[1])
        reset_policy_engine(tokens[0])
    pending = fresh_db.query_one("SELECT id FROM pending_changes WHERE status = 'pending'")
    review.reject_change(
        pending["id"],
        "not now",
        actor="requester",
        strong=True,
        viewer=scope.Viewer("requester", True),
        policy_registry=registry,
    )
    row = fresh_db.query_one(
        "SELECT reviewed_strong FROM pending_changes WHERE id = ?", (pending["id"],)
    )
    assert row["reviewed_strong"] == 0


def test_one_requester_refresh_shares_one_directory_budget(fresh_db):
    """Each resolver had its own 3 seconds, so two slow ones held the rows an
    approval reviews past the 5-second lock timeout other writers wait for."""
    from app.extensions.registry import DirectoryOutage
    from app.services import users

    users.ensure_user("mira")

    def slow(answer):
        def resolver(_name):
            time.sleep(1.5)
            return answer

        return resolver

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        identities=(
            IdentityContribution(
                "acme.workplace.directory",
                lambda *_args: {},
                resolver=slow({"groups": ()}),
                resolves_groups=True,
            ),
            IdentityContribution(
                "acme.workplace.profile", lambda *_args: {}, resolver=slow({"active": True})
            ),
        ),
    )
    subject = PolicySubject("mira", strong=True, source="oidc", refresh_required=True)
    started = time.monotonic()
    with pytest.raises(DirectoryOutage):
        ExtensionRegistry.build((module,)).refresh_subject(subject)
    assert time.monotonic() - started < 2.6


def test_a_personal_read_runs_under_policy_only_after_one_approval(fresh_db, monkeypatch):
    """Annotations are the server's claim, so a personal read is reviewed
    once per (server, tool, version). After that approval, a call with a
    different input runs without a proposal."""
    from app import config
    from app.agents import mcp_tools as mcp_module
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool, execute_reviewed_mcp
    from app.extensions.policy import reset_policy_subject, set_policy_subject
    from app.services import review, users

    monkeypatch.setattr(config, "AGENT_REVIEW", False)
    registry = ExtensionRegistry.build(())
    metadata = _mcp_metadata(effect="read", risk="low", policy_action="mcp:read")
    remote = _RemoteTool()
    sid = "personal:requester:atlas"
    tool = GovernedMCPTool(remote, metadata, sid, "personal")
    mcp_module._connections[sid] = mcp_module._MCPConnection(
        sid, object(), (tool,), 1, "personal", _personal_row(monkeypatch)
    )

    async def run(payload):
        return [
            event
            async for event in tool.stream(
                {"toolUseId": "mcp-1", "name": "atlas_remote", "input": payload}, {}
            )
        ]

    def call(payload):
        policy_token = set_policy_engine(registry.policy_engine)
        subject_token = set_policy_subject(registry.refresh_subject(PolicySubject("requester")))
        agent_token = set_agent_identity("agent")
        try:
            return asyncio.run(run(payload))
        finally:
            reset_agent_identity(agent_token)
            reset_policy_subject(subject_token)
            reset_policy_engine(policy_token)

    assert call({"q": "first"})[-1]["completionStatus"] == "review_required"
    assert remote.called is False
    pending = fresh_db.query_one(
        "SELECT id FROM pending_changes WHERE entity = 'extension_mcp_tool' AND status = 'pending'"
    )
    assert pending is not None
    users.ensure_user("requester")

    def resume(invocation, _change_id):
        return asyncio.run(execute_reviewed_mcp(invocation, registry))

    approved = review.approve_change(
        pending["id"],
        actor="requester",
        strong=True,
        viewer=scope.Viewer("requester", True),
        extension_executor=resume,
        policy_registry=registry,
    )
    assert approved["result"]["status"] == "completed"
    assert remote.called is True

    remote.called = False
    assert call({"q": "second, never reviewed"})[-1]["status"] == "success"
    assert remote.called is True
    assert fresh_db.query_one("SELECT 1 FROM pending_changes WHERE status = 'pending'") is None

    # Past the horizon the prune clears the call's arguments and result, and
    # the approval must survive it: mcp_tools._first_use_approved matches the
    # server, tool and version the cleared invocation keeps.
    from app.services import retention

    fresh_db.execute(
        "UPDATE pending_changes SET reviewed_at = ? WHERE id = ?",
        (retention._cutoff(retention.DERIVED_COPY_DAYS + 1), pending["id"]),
    )
    assert retention.prune(actor="tester")["pending_changes"] == 1
    stored = fresh_db.query_row(
        "SELECT invocation, result FROM extension_review_invocations WHERE change_id = ?",
        (pending["id"],),
    )
    assert "first" not in stored["invocation"] and stored["result"] == "{}"
    remote.called = False
    assert call({"q": "third"})[-1]["status"] == "success"
    assert remote.called is True


def test_a_personal_call_that_policy_sends_to_approvers_stays_readable_to_them(
    fresh_db, monkeypatch
):
    """Private to the owner, a call whose policy names approver groups could
    be approved by nobody: the owner is not in the group, and the group could
    not read it."""
    from app import config
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool
    from app.extensions.policy import reset_policy_subject, set_policy_subject

    monkeypatch.setattr(config, "AGENT_REVIEW", False)
    engine = PolicyEngine(
        (
            lambda request: PolicyDecision(
                PolicyEffect.REVIEW, ("leads",), approver_groups=("leads",)
            ),
        )
    )
    metadata = _mcp_metadata(effect="write", risk="high", policy_action="mcp:write")
    tool = GovernedMCPTool(_RemoteTool(), metadata, "personal:requester:atlas", "personal")
    _live_personal(monkeypatch, tool)
    policy_token = set_policy_engine(engine)
    subject_token = set_policy_subject(PolicySubject("requester"))
    agent_token = set_agent_identity("agent")

    async def run():
        return [
            event
            async for event in tool.stream(
                {"toolUseId": "mcp-1", "name": "atlas_remote", "input": {}}, {}
            )
        ]

    try:
        asyncio.run(run())
    finally:
        reset_agent_identity(agent_token)
        reset_policy_subject(subject_token)
        reset_policy_engine(policy_token)
    row = fresh_db.query_one("SELECT review_visibility FROM pending_changes")
    assert row["review_visibility"] == "workspace"


def test_a_strong_requesters_governed_calls_are_theirs_to_judge_first(fresh_db):
    """Governed tool calls from a person's chat went to the team queue, where
    every teammate read the call's input, taken from that chat."""
    from app.agents.core_tools import GovernedCoreTool
    from app.agents.identity import reset_agent_identity, set_agent_identity
    from app.agents.mcp_tools import GovernedMCPTool
    from app.extensions.policy import reset_policy_subject, set_policy_subject

    module = replace(
        _module(),
        policies=(
            PolicyContribution(
                "acme.workplace.policy", lambda request: PolicyDecision(PolicyEffect.REVIEW)
            ),
        ),
    )
    registry = ExtensionRegistry.build((module,))

    def filed(name, strong):
        subject = PolicySubject(name, strong=strong)
        asyncio.run(
            execute_tool(
                registry.tool("acme.workplace.atlas-update"),
                {"external_id": "A-7"},
                ToolCallContext(subject, "acme.workplace.delivery"),
                registry.policy_engine,
            )
        )
        core = GovernedCoreTool(_RemoteTool(), effect="write", risk="high")
        remote = GovernedMCPTool(
            _RemoteTool(),
            _mcp_metadata(effect="write", risk="high", policy_action="mcp:write"),
            "atlas-server",
        )
        tokens = (
            set_policy_engine(registry.policy_engine),
            set_policy_subject(subject),
            set_agent_identity("agent"),
        )

        async def run():
            use = {"toolUseId": "core", "input": {}}
            [event async for event in core._stream(use, {}, subject, "agent", "")]
            use = {"toolUseId": "mcp", "name": "atlas_remote", "input": {}}
            [event async for event in remote.stream(use, {})]

        try:
            asyncio.run(run())
        finally:
            reset_agent_identity(tokens[2])
            reset_policy_subject(tokens[1])
            reset_policy_engine(tokens[0])
        rows = fresh_db.query(
            "SELECT entity, review_visibility, review_owner FROM pending_changes"
            " WHERE requested_by = ? ORDER BY id",
            (subject.name,),
        )
        return {row["entity"]: (row["review_visibility"], row["review_owner"]) for row in rows}

    kinds = ("extension_tool", "extension_core_tool", "extension_mcp_tool")
    assert filed("mira", True) == dict.fromkeys(kinds, ("private", "mira"))
    # a weak identity reads no private row, so the team reviews its calls
    assert filed("guest", False) == dict.fromkeys(kinds, ("workspace", "guest"))
