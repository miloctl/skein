"""Validation and immutable indexing for explicit Skein modules."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from inspect import iscoroutinefunction
from typing import Any

from ..identity_names import CORE_MACHINE_SUBJECTS
from .contracts import (
    EXTENSION_API_VERSION,
    SKEIN_CORE_VERSION,
    ContextContribution,
    EventContribution,
    IdentityContribution,
    JobContribution,
    MigrationContribution,
    PolicyContribution,
    RouteContribution,
    RouteOperationContribution,
    ServiceIdentityContribution,
    SkeinModule,
    SpecialistContribution,
    ToolContribution,
    WorkflowActionContribution,
)
from .policy import PolicyEngine, PolicySubject

_IDENTIFIER = re.compile(r"^[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*$")
_MODEL_TOOL_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_PATH_PARAMETER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::[^}]+)?\}")
_RESERVED_CORE_SUBJECTS = CORE_MACHINE_SUBJECTS


class ExtensionValidationError(ValueError):
    """A module cannot be composed safely."""


def _string_tuple(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple, set)):
        raise ExtensionValidationError(f"identity {label} must be a list or tuple")
    return tuple(str(item) for item in value)


def _policy_actions(contribution: PolicyContribution) -> tuple[str, ...]:
    """Read action scope carried by an API-1.0-compatible policy callable."""
    rule_value = getattr(contribution.rule, "skein_policy_actions", ())
    if not isinstance(rule_value, (list, tuple, set)):
        raise ExtensionValidationError(
            f"policy {contribution.name!r} callable skein_policy_actions must be a list or tuple"
        )
    return tuple(str(action) for action in rule_value)


def _version(value: str, label: str) -> tuple[int, int, int]:
    parts = value.split(".")
    if len(parts) != 3 or any(not part.isdigit() for part in parts):
        raise ExtensionValidationError(f"{label} must be a three-part numeric version")
    return int(parts[0]), int(parts[1]), int(parts[2])


class DirectoryUnavailable(PermissionError):
    """No directory resolver confirmed the requester's groups. Unlike an
    inactive requester, the proposal's approver requirement still stands:
    review._reject_change_locked keeps it instead of clearing it."""


class DirectoryOutage(DirectoryUnavailable):
    """A resolver raised or ran past its deadline, so the directory could not
    answer. The identical request can succeed on a retry, and main.py answers
    503 with Retry-After. A resolver returns None for a person it has no
    record of, and that stays a refusal (docs/EXTENSIONS.md)."""


# A verdict refreshes the requester inside its transaction, holding the rows
# it reviews, and an extension approval refreshes twice (the revalidation and
# the executor). Other writers wait db.TRANSACTION_LOCK_TIMEOUT (5s) for those
# rows, so every resolver of one refresh shares this budget, and two
# refreshes fit under the timeout.
_REFRESH_SECONDS = 2.0


def _resolve(
    resolver: Callable[[str], Mapping[str, Any] | None], name: str, deadline: float
) -> Mapping[str, Any] | None:
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="skein-directory")
    future = executor.submit(resolver, name)
    try:
        return future.result(timeout=max(0.0, deadline - time.monotonic()))
    except Exception as exc:
        # every failure, a timeout included: a ValueError from a resolver
        # would otherwise reach the reject path as a stale contract and clear
        # the approver requirement
        future.cancel()
        raise DirectoryOutage(
            "The directory service did not answer, so Skein cannot check the"
            " requester's groups. Wait 30 seconds, then try again."
        ) from exc
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


@dataclass(frozen=True)
class ExtensionRegistry:
    """The validated contributions for one application instance."""

    modules: tuple[SkeinModule, ...]
    routes: tuple[RouteContribution, ...]
    jobs: tuple[JobContribution, ...]
    policies: tuple[PolicyContribution, ...]
    identities: tuple[IdentityContribution, ...]
    service_identities: tuple[ServiceIdentityContribution, ...]
    contexts: tuple[ContextContribution, ...]
    tools: tuple[ToolContribution, ...]
    specialists: tuple[SpecialistContribution, ...]
    events: tuple[EventContribution, ...]
    migrations: tuple[MigrationContribution, ...]
    workflow_actions: tuple[WorkflowActionContribution, ...]

    @property
    def policy_engine(self) -> PolicyEngine:
        from .policy import ScopedPolicyRule

        ordered = sorted(self.policies, key=lambda contribution: contribution.priority)
        return PolicyEngine(
            tuple(
                ScopedPolicyRule(contribution.rule, _policy_actions(contribution))
                for contribution in ordered
            )
        )

    def identity_attributes(
        self, name: str, groups: tuple[str, ...], strong: bool
    ) -> dict[str, object]:
        attributes: dict[str, object] = {}
        roles: list[str] = []
        capabilities: list[str] = []
        for contribution in self.identities:
            contributed = dict(contribution.mapper(name, groups, strong))
            roles.extend(_string_tuple(contributed.pop("roles", ()), "roles"))
            capabilities.extend(_string_tuple(contributed.pop("capabilities", ()), "capabilities"))
            overlap = set(attributes) & set(contributed)
            if overlap:
                raise ExtensionValidationError(
                    f"identity attribute collision: {', '.join(sorted(overlap))}"
                )
            attributes.update(contributed)
        attributes["roles"] = tuple(dict.fromkeys(roles))
        attributes["capabilities"] = tuple(dict.fromkeys(capabilities))
        return attributes

    def service_subject(self, name: str) -> PolicySubject:
        """Resolve one registered service identity without human mapping."""
        try:
            identity = next(item for item in self.service_identities if item.subject == name)
        except StopIteration as exc:
            raise ExtensionValidationError(f"unknown service identity {name!r}") from exc
        return PolicySubject(
            name,
            kind="service",
            roles=identity.roles,
            capabilities=identity.capabilities,
            attributes=identity.attributes,
            strong=True,
            source="service",
        )

    def refresh_subject(self, subject: PolicySubject) -> PolicySubject:
        """Refresh a saved requester through configured directory resolvers."""
        from ..services.users import is_active

        if subject.kind == "service":
            return self.service_subject(subject.name)
        if not is_active(subject.name):
            raise PermissionError("The requester identity is no longer active.")
        groups = tuple(subject.groups)
        active = True
        groups_resolved = False
        deadline = time.monotonic() + _REFRESH_SECONDS
        group_resolver = next(
            (
                contribution
                for contribution in self.identities
                if contribution.resolver is not None and contribution.resolves_groups
            ),
            None,
        )
        for contribution in self.identities:
            if contribution.resolver is None:
                continue
            value = _resolve(contribution.resolver, subject.name, deadline)
            if value is None:
                continue
            active = active and bool(value.get("active", True))
            if contribution is group_resolver and "groups" in value:
                groups_resolved = True
                groups = tuple(str(item) for item in value.get("groups") or ())
            elif contribution is not group_resolver and "groups" in value:
                raise PermissionError(
                    f"Identity profile resolver {contribution.name!r} returned groups."
                )
        if (subject.refresh_required or subject.groups) and not groups_resolved:
            # These four receive the requester (mapper groups, PolicyInput,
            # ToolHandlerContext, WorkflowActionContext), and any of them can
            # turn a stale group into a grant, or an emptied one into a lifted
            # deny. So each requires the directory. With none composed (the
            # stock core app), no code reads the groups, and refusing leaves
            # every OIDC requester's proposal unapprovable.
            if self.identities or self.policies or self.tools or self.workflow_actions:
                raise DirectoryUnavailable(
                    "The requester directory identity could not be refreshed."
                )
            groups = ()
        if not active:
            raise PermissionError("The requester identity is no longer active.")
        # A weak trusted-header name proved no enterprise groups (fastapi.py
        # subject_for, docs/EXTENSIONS.md). Adopting the directory's groups
        # here hands the named person's groups to whoever typed the name, and
        # services/review.py _revalidate_policy then empties the approver
        # requirement it recomputes from them, so any second weak name can
        # approve on every review kind. The resolver call above still applies
        # its active flag: refresh can remove access, never add it.
        if not subject.strong:
            groups = ()
        # A stored weak identity must never become strong during review resume.
        # The mapper receives the assurance that was proved on the original
        # request. Directory refresh can remove access, but it cannot add a
        # stronger proof than the requester supplied.
        attributes = self.identity_attributes(subject.name, groups, subject.strong)
        roles = _string_tuple(attributes.pop("roles", ()), "roles")
        capabilities = _string_tuple(attributes.pop("capabilities", ()), "capabilities")
        return PolicySubject(
            subject.name,
            kind=subject.kind,
            roles=roles,
            groups=groups,
            capabilities=capabilities,
            attributes=attributes,
            strong=subject.strong,
            source=subject.source,
            refresh_required=subject.refresh_required,
        )

    def declared_actions(self) -> set[str]:
        """Every policy action that a composed contribution asks about."""
        actions: set[str] = set()
        for route in self.routes:
            actions.update(operation.policy_action for operation in route.operations)
        for declared in (
            self.jobs,
            self.contexts,
            self.tools,
            self.events,
            self.workflow_actions,
        ):
            actions.update(contribution.policy_action for contribution in declared)
        actions.discard("")
        return actions

    def action_catalog(self) -> frozenset[str]:
        """Every policy action a composed contribution declares or inspects.

        The capability endpoint refuses actions outside this catalog: a
        misspelled frontend action, or one whose backend module is absent
        from the composition, otherwise fell through to the human-origin
        default and came back `permit`.
        """
        actions = self.declared_actions()
        for policy in self.policies:
            actions.update(_policy_actions(policy))
        return frozenset(actions)

    def module_summaries(self) -> tuple[dict[str, str], ...]:
        """Composed module identity for capability diagnostics."""
        return tuple({"id": module.module_id, "version": module.version} for module in self.modules)

    def tool(self, name: str) -> ToolContribution:
        try:
            return next(contribution for contribution in self.tools if contribution.name == name)
        except StopIteration as exc:
            raise ExtensionValidationError(f"unknown contributed tool {name!r}") from exc

    def specialist(self, name: str) -> SpecialistContribution:
        try:
            return next(
                contribution for contribution in self.specialists if contribution.name == name
            )
        except StopIteration as exc:
            raise ExtensionValidationError(f"unknown contributed specialist {name!r}") from exc

    @classmethod
    def build(cls, modules: tuple[SkeinModule, ...]) -> ExtensionRegistry:
        ordered = _order_modules(modules)
        routes: list[RouteContribution] = []
        jobs: list[JobContribution] = []
        policies: list[PolicyContribution] = []
        identities: list[IdentityContribution] = []
        service_identities: list[ServiceIdentityContribution] = []
        contexts: list[ContextContribution] = []
        tools: list[ToolContribution] = []
        specialists: list[SpecialistContribution] = []
        events: list[EventContribution] = []
        migrations: list[MigrationContribution] = []
        workflow_actions: list[WorkflowActionContribution] = []
        names: dict[str, str] = {}
        route_signatures: dict[tuple[str, str], str] = {}

        for module in ordered:
            _validate_module(module)
            for kind, contributions in (
                ("route", module.routes),
                ("job", module.jobs),
                ("policy", module.policies),
                ("identity", module.identities),
                ("service-identity", module.service_identities),
                ("context", module.contexts),
                ("tool", module.tools),
                ("specialist", module.specialists),
                ("event", module.events),
                ("migration", module.migrations),
                ("workflow-action", module.workflow_actions),
            ):
                for contribution in contributions:
                    key = f"{kind}:{contribution.name}"
                    if key in names:
                        raise ExtensionValidationError(
                            f"duplicate {kind} contribution {contribution.name!r}"
                        )
                    names[key] = module.module_id
            _validate_namespace(module)
            for route_contribution in module.routes:
                for route in route_contribution.router.routes:
                    path = getattr(route, "path", "")
                    for method in getattr(route, "methods", ()):
                        signature = method, path
                        if signature in route_signatures:
                            owner = route_signatures[signature]
                            raise ExtensionValidationError(
                                f"route collision for {method} {path}: {owner!r} and "
                                f"{module.module_id!r}"
                            )
                        route_signatures[signature] = module.module_id
            routes.extend(module.routes)
            jobs.extend(module.jobs)
            policies.extend(module.policies)
            identities.extend(module.identities)
            service_identities.extend(module.service_identities)
            contexts.extend(module.contexts)
            tools.extend(module.tools)
            specialists.extend(module.specialists)
            events.extend(module.events)
            migrations.extend(module.migrations)
            workflow_actions.extend(module.workflow_actions)

        from .data import ExtensionStore

        schema_owners: dict[str, str] = {}
        for contribution in migrations:
            if not isinstance(contribution.store, ExtensionStore):
                continue
            schema = contribution.store.schema
            if schema in schema_owners:
                raise ExtensionValidationError(
                    f"extension stores {schema_owners[schema]!r} and"
                    f" {contribution.name!r} map to the same schema {schema!r}"
                )
            schema_owners[schema] = contribution.name

        tool_names = {contribution.name for contribution in tools}
        model_tool_names = [contribution.model_name for contribution in tools]
        if len(model_tool_names) != len(set(model_tool_names)):
            raise ExtensionValidationError("duplicate model-facing tool name")
        context_names = {contribution.name for contribution in contexts}
        service_subjects = [contribution.subject for contribution in service_identities]
        if len(service_subjects) != len(set(service_subjects)):
            raise ExtensionValidationError("duplicate service identity subject")
        specialist_subjects = {contribution.name for contribution in specialists}
        machine_collisions = sorted(specialist_subjects.intersection(service_subjects))
        if machine_collisions:
            raise ExtensionValidationError(
                "machine identity is both a specialist and a service: "
                + ", ".join(machine_collisions)
            )
        group_resolvers = [
            contribution.name
            for contribution in identities
            if contribution.resolver is not None and contribution.resolves_groups is True
        ]
        if len(group_resolvers) > 1:
            raise ExtensionValidationError(
                "only one identity contribution can resolve groups: " + ", ".join(group_resolvers)
            )
        missing_service_identities = sorted(
            {
                contribution.service_identity
                for contribution in jobs
                if contribution.service_identity not in service_subjects
            }
            | {
                contribution.service_identity
                for contribution in events
                if contribution.service_identity not in service_subjects
            }
        )
        if missing_service_identities:
            raise ExtensionValidationError(
                "unregistered service identities: " + ", ".join(missing_service_identities)
            )
        for specialist in specialists:
            missing = sorted(
                (set(specialist.tools) - tool_names)
                | (set(specialist.context_sources) - context_names)
            )
            if missing:
                raise ExtensionValidationError(
                    f"specialist {specialist.name!r} has unknown contributions: "
                    f"{', '.join(missing)}"
                )

        return cls(
            ordered,
            tuple(routes),
            tuple(jobs),
            tuple(policies),
            tuple(identities),
            tuple(service_identities),
            tuple(contexts),
            tuple(tools),
            tuple(specialists),
            tuple(events),
            tuple(migrations),
            tuple(workflow_actions),
        )


def validate_machine_identity_ownership(
    registry: ExtensionRegistry,
    additional: tuple[tuple[str, str], ...] = (),
) -> None:
    """Keep one owner for each composed machine identity.

    Persona and flock overlays are deployment content. Validate them after
    composition and before a process reserves any machine user.
    """
    from ..services import flocks, personas
    from ..services.users import fold

    content_owners = {
        **{fold(slug): f"persona {slug!r}" for slug in personas.configured_slugs()},
        **{fold(slug): f"flock {slug!r}" for slug in flocks.configured_slugs()},
    }
    claims = [
        *(("service", identity.subject) for identity in registry.service_identities),
        *(("specialist", specialist.name) for specialist in registry.specialists),
        *additional,
    ]
    machine_owners: dict[str, str] = {}
    core_owners = {fold(name): f"core actor {name!r}" for name in _RESERVED_CORE_SUBJECTS}
    collisions: list[str] = []
    for folded, configured_content_owner in content_owners.items():
        if core_owner := core_owners.get(folded):
            collisions.append(f"{configured_content_owner} conflicts with {core_owner}")
    for kind, name in claims:
        owner = f"{kind} {name!r}"
        folded = fold(name)
        content_owner = content_owners.get(folded)
        if content_owner:
            collisions.append(f"{owner} conflicts with {content_owner}")
        if (kind, name) in additional and (core_owner := core_owners.get(folded)):
            collisions.append(f"{owner} conflicts with {core_owner}")
        machine_owner = machine_owners.get(folded)
        if machine_owner:
            collisions.append(f"{owner} conflicts with {machine_owner}")
        else:
            machine_owners[folded] = owner
    if collisions:
        raise RuntimeError("machine identity ownership conflict: " + "; ".join(sorted(collisions)))


def _order_modules(modules: tuple[SkeinModule, ...]) -> tuple[SkeinModule, ...]:
    """Compose core first, then keep the allowlist order from the caller.

    Core must register before any private module so a collision names the
    private module as the offender and core routes mount first.
    """
    seen: set[str] = set()
    for module in modules:
        if module.module_id in seen:
            raise ExtensionValidationError(f"duplicate module id {module.module_id!r}")
        seen.add(module.module_id)
    return tuple(sorted(modules, key=lambda module: (module.module_id != "skein.core",)))


def _validate_module(module: SkeinModule) -> None:
    if not _IDENTIFIER.fullmatch(module.module_id):
        raise ExtensionValidationError(f"invalid module id {module.module_id!r}")
    _version(module.version, f"module {module.module_id} version")
    if module.extension_api != EXTENSION_API_VERSION:
        raise ExtensionValidationError(
            f"module {module.module_id!r} needs extension API {module.extension_api}; "
            f"this core provides {EXTENSION_API_VERSION}"
        )
    core = _version(SKEIN_CORE_VERSION, "core version")
    minimum = _version(module.minimum_core, "minimum_core")
    maximum = _version(module.maximum_core_exclusive, "maximum_core_exclusive")
    if not minimum <= core < maximum:
        raise ExtensionValidationError(
            f"module {module.module_id!r} supports core versions from "
            f"{module.minimum_core} up to but not including {module.maximum_core_exclusive}"
        )
    for route_contribution in module.routes:
        if not _IDENTIFIER.fullmatch(route_contribution.name):
            raise ExtensionValidationError(
                f"module {module.module_id!r} has invalid contribution name "
                f"{route_contribution.name!r}"
            )
        for operation in route_contribution.operations:
            _validate_route_operation(route_contribution, operation)
    for job_contribution in module.jobs:
        if not _IDENTIFIER.fullmatch(job_contribution.name):
            raise ExtensionValidationError(
                f"module {module.module_id!r} has invalid contribution name "
                f"{job_contribution.name!r}"
            )
        if not job_contribution.service_identity or not job_contribution.policy_action:
            raise ExtensionValidationError(
                f"job {job_contribution.name!r} needs a service identity and policy action"
            )
        if job_contribution.effect not in ("none", "read", "write", "unknown"):
            raise ExtensionValidationError(f"job {job_contribution.name!r} has invalid effect")
        if job_contribution.risk not in ("low", "medium", "high", "critical"):
            raise ExtensionValidationError(f"job {job_contribution.name!r} has invalid risk")
        if job_contribution.timeout_seconds <= 0:
            raise ExtensionValidationError(
                f"job {job_contribution.name!r} needs a positive timeout"
            )
        if iscoroutinefunction(job_contribution.handler):
            raise ExtensionValidationError(
                f"job {job_contribution.name!r} must use a synchronous handler"
            )
    for policy_contribution in module.policies:
        _validate_contribution_name(module, policy_contribution.name)
        actions = _policy_actions(policy_contribution)
        if any(not action.strip() or len(action) > 160 for action in actions):
            raise ExtensionValidationError(
                f"policy {policy_contribution.name!r} has an invalid action"
            )
        if len(set(actions)) != len(actions):
            raise ExtensionValidationError(
                f"policy {policy_contribution.name!r} has duplicate actions"
            )
    for identity_contribution in module.identities:
        _validate_contribution_name(module, identity_contribution.name)
    for service_identity in module.service_identities:
        _validate_contribution_name(module, service_identity.name)
        if (
            not service_identity.subject
            or service_identity.subject != service_identity.subject.strip()
            or len(service_identity.subject) > 64
        ):
            raise ExtensionValidationError(
                f"service identity {service_identity.name!r} needs a valid subject"
            )
    for context_contribution in module.contexts:
        _validate_contribution_name(module, context_contribution.name)
        if not context_contribution.policy_action:
            raise ExtensionValidationError(
                f"context {context_contribution.name!r} needs a policy action"
            )
        if context_contribution.risk not in ("low", "medium", "high", "critical"):
            raise ExtensionValidationError(
                f"context {context_contribution.name!r} has invalid risk"
            )
        if context_contribution.timeout_seconds <= 0:
            raise ExtensionValidationError(
                f"context {context_contribution.name!r} needs a positive timeout"
            )
        if context_contribution.max_output_chars <= 0:
            raise ExtensionValidationError(
                f"context {context_contribution.name!r} needs a positive output limit"
            )
        if iscoroutinefunction(context_contribution.provider):
            raise ExtensionValidationError(
                f"context {context_contribution.name!r} must use a synchronous provider"
            )
    for tool_contribution in module.tools:
        _validate_contribution_name(module, tool_contribution.name)
        _version(tool_contribution.version, f"tool {tool_contribution.name} version")
        if not _MODEL_TOOL_NAME.fullmatch(tool_contribution.model_name):
            raise ExtensionValidationError(
                f"tool {tool_contribution.name!r} has invalid model_name"
            )
        if not tool_contribution.policy_action:
            raise ExtensionValidationError(f"tool {tool_contribution.name!r} needs a policy action")
        if tool_contribution.effect not in ("none", "read", "write", "unknown"):
            raise ExtensionValidationError(f"tool {tool_contribution.name!r} has invalid effect")
        if tool_contribution.risk not in ("low", "medium", "high", "critical"):
            raise ExtensionValidationError(f"tool {tool_contribution.name!r} has invalid risk")
        if tool_contribution.timeout_seconds <= 0:
            raise ExtensionValidationError(
                f"tool {tool_contribution.name!r} needs a positive timeout"
            )
    for specialist_contribution in module.specialists:
        _validate_contribution_name(module, specialist_contribution.name)
        if len(specialist_contribution.name) > 64:
            raise ExtensionValidationError(
                f"specialist {specialist_contribution.name!r} exceeds the identity limit"
            )
    for event_contribution in module.events:
        _validate_contribution_name(module, event_contribution.name)
        if not event_contribution.service_identity or not event_contribution.policy_action:
            raise ExtensionValidationError(
                f"event {event_contribution.name!r} needs a service identity and policy action"
            )
        if event_contribution.effect not in ("none", "read", "write", "unknown"):
            raise ExtensionValidationError(f"event {event_contribution.name!r} has invalid effect")
        if event_contribution.risk not in ("low", "medium", "high", "critical"):
            raise ExtensionValidationError(f"event {event_contribution.name!r} has invalid risk")
        if event_contribution.timeout_seconds <= 0:
            raise ExtensionValidationError(
                f"event {event_contribution.name!r} needs a positive timeout"
            )
        if not event_contribution.event_types:
            raise ExtensionValidationError(
                f"event {event_contribution.name!r} must select an event type"
            )
        # A subscription to a name outside the catalog would mark every event
        # delivered while the handler never runs. Refuse it at composition.
        from ..public.events import EVENT_SCHEMA_VERSIONS, EVENT_TYPES

        unknown_types = sorted(set(event_contribution.event_types) - set(EVENT_TYPES))
        if unknown_types:
            raise ExtensionValidationError(
                f"event {event_contribution.name!r} selects unknown event types: "
                + ", ".join(unknown_types)
            )
        if any(
            version not in EVENT_SCHEMA_VERSIONS for version in event_contribution.schema_versions
        ):
            raise ExtensionValidationError(
                f"event {event_contribution.name!r} has an invalid schema version"
            )
        # Visibility selectors get the same closed-catalog rule as event
        # types: a typo ('workspaec') matched nothing, and the zero-match
        # event was finalized as delivered while the handler never ran.
        from ..services.scope import TIERS

        if not event_contribution.visibilities:
            raise ExtensionValidationError(
                f"event {event_contribution.name!r} must select a visibility"
            )
        unknown_visibilities = sorted(set(event_contribution.visibilities) - set(TIERS))
        if unknown_visibilities:
            raise ExtensionValidationError(
                f"event {event_contribution.name!r} selects unknown visibilities: "
                + ", ".join(unknown_visibilities)
            )
        if not 1 <= event_contribution.max_attempts <= 100:
            raise ExtensionValidationError(
                f"event {event_contribution.name!r} has invalid max_attempts"
            )
        if iscoroutinefunction(event_contribution.handler):
            raise ExtensionValidationError(
                f"event {event_contribution.name!r} must use a synchronous handler"
            )
    for migration_contribution in module.migrations:
        _validate_contribution_name(module, migration_contribution.name)
        versions = [migration.version for migration in migration_contribution.migrations]
        if versions != sorted(set(versions)) or any(version < 1 for version in versions):
            raise ExtensionValidationError(
                f"migration {migration_contribution.name!r} needs unique ascending versions"
            )
        if any(
            not migration.name or not migration.statements
            for migration in migration_contribution.migrations
        ):
            raise ExtensionValidationError(
                f"migration {migration_contribution.name!r} has an empty migration"
            )
    for action_contribution in module.workflow_actions:
        _validate_contribution_name(module, action_contribution.name)
        _version(action_contribution.version, f"workflow action {action_contribution.name} version")
        if not action_contribution.policy_action:
            raise ExtensionValidationError(
                f"workflow action {action_contribution.name!r} needs a policy action"
            )
        if action_contribution.effect not in ("none", "read", "write", "unknown"):
            raise ExtensionValidationError(
                f"workflow action {action_contribution.name!r} has invalid effect"
            )
        if action_contribution.risk not in ("low", "medium", "high", "critical"):
            raise ExtensionValidationError(
                f"workflow action {action_contribution.name!r} has invalid risk"
            )
        if action_contribution.timeout_seconds <= 0:
            raise ExtensionValidationError(
                f"workflow action {action_contribution.name!r} needs a positive timeout"
            )
        if iscoroutinefunction(action_contribution.handler):
            raise ExtensionValidationError(
                f"workflow action {action_contribution.name!r} must use a synchronous handler"
            )


def _validate_contribution_name(module: SkeinModule, name: str) -> None:
    if not _IDENTIFIER.fullmatch(name):
        raise ExtensionValidationError(
            f"module {module.module_id!r} has invalid contribution name {name!r}"
        )


def _validate_route_operation(
    contribution: RouteContribution,
    operation: RouteOperationContribution,
) -> None:
    if operation.method not in ("DELETE", "GET", "PATCH", "POST", "PUT"):
        raise ExtensionValidationError(
            f"route {contribution.name!r} has an invalid operation method"
        )
    if not operation.path.startswith("/") or not operation.policy_action.strip():
        raise ExtensionValidationError(
            f"route {contribution.name!r} has an invalid operation policy"
        )
    if operation.effect not in ("none", "read", "write", "unknown"):
        raise ExtensionValidationError(
            f"route {contribution.name!r} has an invalid operation effect"
        )
    if operation.risk not in ("low", "medium", "high", "critical"):
        raise ExtensionValidationError(f"route {contribution.name!r} has an invalid operation risk")
    path_parameters = set(_PATH_PARAMETER.findall(operation.path))
    if operation.resource_id_param and operation.resource_id_param not in path_parameters:
        raise ExtensionValidationError(
            f"route {contribution.name!r} operation {operation.method} {operation.path}"
            f" names missing resource id parameter {operation.resource_id_param!r}"
        )


def _validate_namespace(module: SkeinModule) -> None:
    if module.module_id == "skein.core":
        return
    # The capability endpoint exempts `skein.`-prefixed actions from its
    # composed-catalog refusal, because core REST actions are not
    # contributions. That exemption is safe only while no private module can
    # DECLARE an operation under the prefix - otherwise a frontend that names
    # one (`skein.atlas.view`) renders with no backend at all, through the
    # engine's human default. Policy RULES are deliberately absent from
    # this check: inspecting `skein.rest.*` is how a workplace narrows core
    # operations, and inspection claims nothing.
    claimed_core_actions = sorted(
        {
            action
            for action in (
                *(
                    operation.policy_action
                    for route in module.routes
                    for operation in route.operations
                ),
                *(job.policy_action for job in module.jobs),
                *(context.policy_action for context in module.contexts),
                *(tool.policy_action for tool in module.tools),
                *(event.policy_action for event in module.events),
                *(action.policy_action for action in module.workflow_actions),
            )
            if action.startswith("skein.")
        }
    )
    if claimed_core_actions:
        raise ExtensionValidationError(
            "private module declares core policy actions: " + ", ".join(claimed_core_actions)
        )
    # These actors identify core-owned activity and policy principals. A
    # private module must not reuse them for a service or specialist.
    claimed_reserved = sorted(
        {
            contribution.subject
            for contribution in module.service_identities
            if contribution.subject.casefold() in _RESERVED_CORE_SUBJECTS
        }
        | {
            contribution.name
            for contribution in module.specialists
            if contribution.name.casefold() in _RESERVED_CORE_SUBJECTS
        }
    )
    if claimed_reserved:
        raise ExtensionValidationError(
            "private module claims a reserved core subject: " + ", ".join(claimed_reserved)
        )
    prefix = f"/api/extensions/{module.module_id}/"
    bare_prefix = prefix.removesuffix("/")
    for route_contribution in module.routes:
        _validate_owned(module, route_contribution.name)
        for route in route_contribution.router.routes:
            path = getattr(route, "path", "")
            if path != bare_prefix and not path.startswith(prefix):
                raise ExtensionValidationError(
                    f"route {path!r} from {module.module_id!r} must be under {bare_prefix}"
                )
        actual = {
            (method, str(getattr(route, "path", "")))
            for route in route_contribution.router.routes
            for method in getattr(route, "methods", ())
            if method not in ("HEAD", "OPTIONS")
        }
        declared = {
            (operation.method, operation.path) for operation in route_contribution.operations
        }
        if len(declared) != len(route_contribution.operations):
            raise ExtensionValidationError(
                f"route {route_contribution.name!r} has duplicate operation policies"
            )
        if actual != declared:
            missing = sorted(f"{method} {path}" for method, path in actual - declared)
            unknown = sorted(f"{method} {path}" for method, path in declared - actual)
            detail = []
            if missing:
                detail.append("missing policy for " + ", ".join(missing))
            if unknown:
                detail.append("unknown operation " + ", ".join(unknown))
            raise ExtensionValidationError(
                f"route {route_contribution.name!r} operation contract is invalid: "
                + "; ".join(detail)
            )
    for job_contribution in module.jobs:
        if not job_contribution.name.startswith(f"{module.module_id}."):
            raise ExtensionValidationError(
                f"contribution {job_contribution.name!r} must start with {module.module_id!r}"
            )
    for policy_contribution in module.policies:
        _validate_owned(module, policy_contribution.name)
    for identity_contribution in module.identities:
        _validate_owned(module, identity_contribution.name)
    for service_identity in module.service_identities:
        _validate_owned(module, service_identity.name)
    for context_contribution in module.contexts:
        _validate_owned(module, context_contribution.name)
    for tool_contribution in module.tools:
        _validate_owned(module, tool_contribution.name)
    for specialist_contribution in module.specialists:
        _validate_owned(module, specialist_contribution.name)
    for event_contribution in module.events:
        _validate_owned(module, event_contribution.name)
    for migration_contribution in module.migrations:
        _validate_owned(module, migration_contribution.name)
    for action_contribution in module.workflow_actions:
        _validate_owned(module, action_contribution.name)


def _validate_owned(module: SkeinModule, name: str) -> None:
    if not name.startswith(f"{module.module_id}."):
        raise ExtensionValidationError(
            f"contribution {name!r} must start with {module.module_id!r}"
        )


def validate_core_tool_names(registry: ExtensionRegistry, names: set[str]) -> None:
    """Refuse model-facing names already owned by a built-in tool."""
    overlap = sorted(names & {item.model_name for item in registry.tools})
    if overlap:
        raise ExtensionValidationError(
            f"contributed model tool collides with core: {', '.join(overlap)}"
        )
