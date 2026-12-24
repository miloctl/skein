"""FastAPI adapters for the public identity and policy contracts."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Annotated, Any
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.routing import APIRoute

from .. import db
from ..public.errors import PublicError
from ..routes.deps import CurrentUser
from .policy import (
    PolicyDecision,
    PolicyEffect,
    PolicyEngine,
    PolicyInput,
    PolicyResource,
    PolicySubject,
)
from .registry import ExtensionRegistry, ExtensionValidationError

if TYPE_CHECKING:
    from ..public.work import CommandContext, WorkItems
    from .contracts import RouteContribution


def registry_for(app: FastAPI) -> ExtensionRegistry:
    """Return the validated registry composed into one application.

    Extension tests read contributions and the policy engine here. The
    `app.state` attribute that backs it is internal and can be renamed.
    """
    registry: ExtensionRegistry = app.state.skein_registry
    return registry


def run_job(app: FastAPI, name: str) -> dict[str, Any]:
    """Run one contributed job now and return its result.

    The scheduler calls the same function, so the policy check, the service
    identity and the deadline apply, and each call has its own run_id. No
    scheduled run is claimed and no job outcome is recorded."""
    spec = app.state.skein_private_jobs.get(name)
    if spec is None:
        raise ExtensionValidationError(f"unknown contributed job {name!r}")
    return spec.fn()


_HANDLER_POLICY = frozenset(
    {
        ("GET", "/api/tasks/{task_id}"),
        ("GET", "/api/tasks/{task_id}/worklog"),
        ("POST", "/api/tasks"),
        ("POST", "/api/tasks/{task_id}/delegate"),
        ("PATCH", "/api/tasks/{task_id}"),
        ("POST", "/api/blockers"),
        ("PATCH", "/api/blockers/{blocker_id}"),
        ("POST", "/api/blockers/{blocker_id}/resolve"),
        # a thread is judged on its parent (routes/api.py::_decide_comment)
        ("GET", "/api/tasks/{task_id}/comments"),
        ("POST", "/api/tasks/{task_id}/comments"),
        ("GET", "/api/decisions/{decision_id}/comments"),
        ("POST", "/api/decisions/{decision_id}/comments"),
        ("GET", "/api/blockers/{blocker_id}/comments"),
        ("POST", "/api/blockers/{blocker_id}/comments"),
        ("PATCH", "/api/comments/{comment_id}"),
        ("DELETE", "/api/comments/{comment_id}"),
    }
)

# These local domain mutations resolve policy from a row or parent that the
# handler can change. Keep the decision and the write in one transaction, with
# the deciding row held for its duration (policy_context.hold_resource).
# Chat, workflow, and integration routes are intentionally absent: they
# have their own governed boundary and can perform external I/O.
_ATOMIC_POLICY = frozenset(
    {
        ("DELETE", "/api/events/{event_id}"),
        ("PATCH", "/api/events/{event_id}"),
        ("POST", "/api/events/{event_id}/links"),
        ("DELETE", "/api/events/{event_id}/links/{kind}/{item_id}"),
        ("DELETE", "/api/allocations/{allocation_id}"),
        ("DELETE", "/api/memories/{memory_id}"),
        ("POST", "/api/promises"),
        ("PATCH", "/api/promises/{promise_id}"),
        ("POST", "/api/promises/{promise_id}/status"),
        ("POST", "/api/milestones"),
        ("PATCH", "/api/milestones/{milestone_id}"),
        ("POST", "/api/events/{event_id}/outcome"),
        ("POST", "/api/events"),
        ("POST", "/api/intake"),
        ("PATCH", "/api/intake/{request_id}"),
        ("POST", "/api/intake/{request_id}/score"),
        ("POST", "/api/intake/{request_id}/disposition"),
        ("POST", "/api/engagements"),
        ("PATCH", "/api/engagements/{engagement_id}"),
        ("POST", "/api/engagements/{engagement_id}/allocate"),
        ("POST", "/api/lessons"),
        ("POST", "/api/engagements/{engagement_id}/handoff"),
        ("POST", "/api/engagements/{engagement_id}/memory"),
    }
)


def subject_for(request: Request, user: str) -> PolicySubject:
    groups = tuple(getattr(request.state, "auth_groups", ()))
    strong = bool(getattr(request.state, "strong_auth", False))
    source = str(getattr(request.state, "auth_source", "trusted-header"))
    registry = request.app.state.skein_registry
    attributes = registry.identity_attributes(user, groups, strong)
    roles = tuple(str(value) for value in attributes.pop("roles", ()))
    capabilities = tuple(str(value) for value in attributes.pop("capabilities", ()))
    return PolicySubject(
        name=user,
        roles=roles,
        groups=groups,
        capabilities=capabilities,
        attributes=attributes,
        strong=strong,
        source=source,
        refresh_required=source == "oidc",
    )


def policy_subject(request: Request, user: CurrentUser) -> PolicySubject:
    return subject_for(request, user)


PolicySubjectDep = Annotated[PolicySubject, Depends(policy_subject)]


@dataclass(frozen=True)
class ExtensionRouteServices:
    """Public composed services for one trusted extension route."""

    subject: PolicySubject
    policy: PolicyEngine
    work_items: WorkItems
    namespace: str = ""
    correlation_id: str = ""

    def command_context(
        self,
        *,
        project_type: str = "",
        attributes: dict[str, Any] | None = None,
    ) -> CommandContext:
        """Return the command context bound to this route contribution."""
        return self.work_items._issue_context(
            self,
            project_type=project_type,
            attributes=attributes,
        )


def extension_route_services(
    request: Request, subject: PolicySubjectDep
) -> Iterator[ExtensionRouteServices]:
    from ..public.work import WorkItems, _bind_execution_context, _close_execution

    policy = request.app.state.skein_registry.policy_engine
    action, _resource_type, _resource_id = _route_policy_action(request)
    namespace = str(getattr(request.state, "skein_extension_namespace", action))
    work_items = WorkItems(policy)
    correlation_id = uuid4().hex
    context = ExtensionRouteServices(subject, policy, work_items, namespace, correlation_id)
    bound = _bind_execution_context(
        work_items,
        context,
        subject=subject,
        namespace=namespace,
        receipt_namespace=f"route:{namespace}",
        correlation_id=correlation_id,
        read_name=subject.name if subject.kind == "human" else "",
        read_strong=subject.strong if subject.kind == "human" else False,
        effect=str(getattr(request.state, "skein_extension_effect", "none")),
        risk=str(getattr(request.state, "skein_extension_risk", "low")),
    )
    try:
        yield bound
    finally:
        # A route declares no deadline, so this teardown is the only thing that
        # ends its authority. Without it a thread the handler spawned keeps
        # writing core rows under the route's provenance after the response,
        # and after shutdown. Background work belongs in a JobContribution.
        _close_execution(work_items)


ExtensionRouteServicesDep = Annotated[
    ExtensionRouteServices,
    Depends(extension_route_services),
]


def contributed_route_policy(contribution: RouteContribution):
    """Create the domain-policy dependency for one trusted router."""

    def enforce(request: Request, subject: PolicySubjectDep) -> None:
        route = request.scope.get("route")
        path = str(getattr(route, "path", request.url.path))
        operation = next(
            item
            for item in contribution.operations
            if item.method == request.method and item.path == path
        )
        request.state.skein_extension_namespace = contribution.name
        # The domain write reads these back: a route that declares a high-risk
        # write must not reach work.task.create looking like a low-risk read.
        request.state.skein_extension_effect = operation.effect
        request.state.skein_extension_risk = operation.risk
        resource = operation.resource
        if operation.resource_id_param:
            resource = replace(
                resource,
                id=str(request.path_params.get(operation.resource_id_param) or ""),
            )
        decision = request.app.state.skein_registry.policy_engine.decide(
            PolicyInput(
                subject,
                operation.policy_action,
                resource,
                "human",
                tool=contribution.name,
                tool_effect=operation.effect,
                tool_risk=operation.risk,
            )
        )
        enforce_decision(decision)

    return enforce


def decide(
    request: Request,
    subject: PolicySubject,
    action: str,
    resource_type: str,
    *,
    resource_id: str = "",
    project_type: str = "",
    classification: str = "",
    origin: str = "human",
    attributes: dict[str, Any] | None = None,
) -> PolicyDecision:
    engine = request.app.state.skein_registry.policy_engine
    return engine.decide(
        _policy_input(
            subject,
            action,
            resource_type,
            resource_id=resource_id,
            project_type=project_type,
            classification=classification,
            origin=origin,
            attributes=attributes,
        )
    )


def _policy_input(
    subject: PolicySubject,
    action: str,
    resource_type: str,
    *,
    resource_id: str = "",
    project_type: str = "",
    classification: str = "",
    origin: str = "human",
    attributes: dict[str, Any] | None = None,
) -> PolicyInput:
    return PolicyInput(
        subject=subject,
        action=action,
        resource=PolicyResource(
            resource_type,
            resource_id,
            project_type,
            classification,
            attributes or {},
        ),
        origin=origin,
    )


def _literals(template: str) -> list[str]:
    return [
        segment
        for segment in template.strip("/").split("/")
        if segment and segment != "api" and not segment.startswith("{")
    ]


def route_action(method: str, template: str) -> str:
    """The stable policy action of one REST route."""
    if method == "POST" and template == "/api/playbooks/instantiate":
        # Use the same domain action as deterministic chat and agent tools.
        # The resource context supplies the definition's project class.
        return "playbook.create"
    return ".".join(("skein", "rest", method.lower(), *_literals(template)))


def _route_policy_action(request: Request) -> tuple[str, str, str]:
    """Return a stable action, resource type, and resource identifier."""
    route = request.scope.get("route")
    template = str(getattr(route, "path", request.url.path))
    resource_type = next(iter(_literals(template)), "api")
    action = route_action(request.method, template)
    resource_id = next(
        (str(value) for value in request.path_params.values() if value is not None),
        "",
    )
    return action, resource_type, resource_id


async def _policy_payload(request: Request) -> dict[str, Any]:
    if request.headers.get("content-type", "").split(";", 1)[0] == "application/json":
        try:
            candidate = await request.json()
            if isinstance(candidate, dict):
                return candidate
        except ValueError:
            # FastAPI owns malformed-body errors. Policy still applies to the
            # current resource without trusting an invalid body.
            pass
    return {}


def enforce_mutation_policy(
    request: Request,
    payload: Annotated[dict[str, Any], Depends(_policy_payload)],
    x_user: Annotated[str, Header()] = "",
    authorization: Annotated[str, Header()] = "",
) -> None:
    """Apply workplace policy before one authenticated REST operation."""

    # The calendar feed has its own query-token gate because calendar clients
    # cannot send API headers. It is not an authenticated REST operation, and
    # the path is also on main.py's open_paths.
    if request.url.path == "/api/calendar.ics":
        return

    # Use the existing identity swap point. Do not record adoption here:
    # the route's normal user dependency owns that one record and still
    # enforces its stronger identity requirement.
    from ..routes.deps import _resolve, authentication_source, roster_method

    user, strong, groups = _resolve(x_user, authorization, roster_method(request), request)
    if (
        request.method == "POST"
        and not strong
        and str(payload.get("visibility") or "").strip().lower() == "private"
    ):
        # a weak viewer reads no private row (services/scope.py::Viewer), its
        # own included, so this row would be unreadable by everyone the moment
        # it landed. routes/api.py::_personal_default steers an UNNAMED tier
        # to the roster for the same reason; this is the named one. Creates
        # only: every edit body refuses the field with a 422 (extra="forbid").
        # A model that starts to accept one needs this check too.
        from ..services import wording

        raise HTTPException(
            status_code=403, detail=wording.strong_identity_required("A private record")
        )
    registry = request.app.state.skein_registry
    attributes = registry.identity_attributes(user, tuple(groups), strong)
    roles = tuple(str(value) for value in attributes.pop("roles", ()))
    capabilities = tuple(str(value) for value in attributes.pop("capabilities", ()))
    source = authentication_source(request, authorization, strong)
    subject = PolicySubject(
        user,
        roles=roles,
        groups=tuple(groups),
        capabilities=capabilities,
        attributes=attributes,
        strong=strong,
        source=source,
        refresh_required=source == "oidc",
    )
    action, resource_type, resource_id = _route_policy_action(request)
    from ..services import scope
    from ..services.policy_context import for_route_scoped

    # Task routes perform an actor-visible, transaction-bound relationship
    # decision in their handler. The generic early gate must not inspect a
    # hidden target id first, because a project-specific DENY would become a
    # project-class oracle before the service returns the stable missing-id
    # refusal.
    route = request.scope.get("route")
    template = str(getattr(route, "path", request.url.path))
    if (request.method, template) in _HANDLER_POLICY:
        domain = {}
    else:
        viewer = (
            scope.Viewer(subject.name, subject.strong) if subject.kind == "human" else scope.NOBODY
        )
        if resource_id and "engagement_id" in payload:
            # An existing row is judged on its CURRENT project first. The
            # requested target below is what the handler may relink to, but a
            # handler that ignores the field (promise status, event outcome)
            # let the body's engagement_id pick the project the rule saw.
            current = for_route_scoped(resource_type, resource_id, {}, viewer)
            if current.get("current_relationship_conflict"):
                try:
                    missing_id = int(resource_id or 0)
                except ValueError:
                    missing_id = 0
                raise scope.missing(resource_type, missing_id)
            if current:
                enforce_decision(
                    request.app.state.skein_registry.policy_engine.decide(
                        _policy_input(
                            subject,
                            action,
                            resource_type,
                            resource_id=resource_id,
                            project_type=current.get("project_type", ""),
                            classification=current.get("classification", ""),
                            attributes=current,
                        )
                    )
                )
        domain = for_route_scoped(resource_type, resource_id, payload, viewer)
        if domain.get("current_relationship_conflict"):
            try:
                missing_id = int(resource_id or 0)
            except ValueError:
                missing_id = 0
            raise scope.missing(resource_type, missing_id)
        if domain.get("relationship_conflict"):
            # The target is absent or outside this viewer. The domain service
            # owns the stable validation response and will refuse the write.
            # Do not expose target policy attributes before that refusal.
            return
    if action == "playbook.create":
        request.state.skein_playbook_policy_context = dict(domain)
    policy_input = _policy_input(
        subject,
        action,
        resource_type,
        resource_id=resource_id,
        project_type=domain.get("project_type", ""),
        classification=domain.get("classification", ""),
        attributes=domain,
    )
    decision = request.app.state.skein_registry.policy_engine.decide(policy_input)
    if action == "playbook.create" and decision.effect == PolicyEffect.REVIEW:
        # The playbook route has a durable, exact-input review adapter. Other
        # direct REST mutations remain fail-closed because they cannot resume
        # a reviewed call safely.
        request.state.skein_playbook_policy_review = True
        request.state.skein_playbook_policy_input = policy_input
        request.state.skein_playbook_policy_decision = decision
        return
    enforce_decision(decision)


def enforce_decision(decision: PolicyDecision) -> None:
    """Convert one public policy result into the stable HTTP error contract."""
    from ..services import wording

    if decision.effect.value == "permit":
        return
    obligations = tuple(decision.obligations)
    obligations += tuple(f"approver-group:{value}" for value in decision.approver_groups)
    obligations += tuple(f"approver-capability:{value}" for value in decision.approver_capabilities)
    if decision.effect.value == "review":
        raise PublicError(
            "POLICY_REVIEW_UNSUPPORTED",
            wording.policy_review_unsupported(),
            status_code=403,
            obligations=tuple(dict.fromkeys(obligations)),
        )
    raise PublicError(
        "POLICY_DENIED",
        wording.workplace_policy_denied(),
        status_code=403,
        obligations=tuple(dict.fromkeys(obligations)),
    )


class PolicyAPIRoute(APIRoute):
    """Add the central policy dependency to authenticated routes."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        methods = {str(value).upper() for value in kwargs.get("methods", ())}
        if methods:
            dependencies = list(kwargs.get("dependencies") or ())
            dependencies.insert(0, Depends(enforce_mutation_policy))
            kwargs["dependencies"] = dependencies
        super().__init__(*args, **kwargs)

    def get_route_handler(self):
        original = super().get_route_handler()
        methods = {str(value).upper() for value in self.methods or ()}
        atomic = any((method, self.path) in _ATOMIC_POLICY for method in methods)
        if not atomic:
            return original

        async def atomic_handler(request: Request):
            async with db.async_transaction():
                return await original(request)

        return atomic_handler
