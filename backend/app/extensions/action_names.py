"""The policy action names that one composed application uses.

A rule runs only when an action has exactly one of its names, so a wrong letter
turns the rule off and nothing shows it. The names come from the routes, the
tools and the code. A second list of them would go stale and warn about a name
that works."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from difflib import get_close_matches
from types import CodeType, FunctionType, ModuleType

from .fastapi import PolicyAPIRoute, route_action
from .registry import ExtensionRegistry, _policy_actions

log = logging.getLogger("skein.extensions")

_IN_CODE = re.compile(r"(skein\.(agent|chat|integration|mcp|tool)|work)\.[a-z_.]+")


def _strings(module: ModuleType) -> Iterator[str]:
    """Each string in the functions and classes of one module."""
    pending: list[object] = list(vars(module).values())
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, FunctionType):
            pending.append(item.__code__)
        elif isinstance(item, CodeType):
            pending.extend(item.co_consts)
        elif isinstance(item, type) and item.__module__ == module.__name__:
            pending.extend(vars(item).values())


def _agent_writes() -> set[str]:
    from ..services.review import _registry

    return {f"{entity}.{action}" for entity, actions in _registry().items() for action in actions}


def known_actions(registry: ExtensionRegistry) -> set[str]:
    """Each action that this application can ask the policy engine about."""
    from .. import mcp_server
    from ..agents import commands, team_agent
    from ..agents.core_tools import GovernedCoreTool, govern_core_tools
    from ..agents.extra_tools import ALLOWED
    from ..agents.mcp_tools import declared_actions
    from ..public import work
    from ..services import forge, playbooks
    from ..tools import ALL_TOOLS

    names = _agent_writes() | registry.declared_actions()
    names.update(declared_actions(), playbooks.approval_actions())
    for contribution in registry.routes:
        for route in contribution.router.routes:
            # A core route of another class has its own gate and asks nothing.
            if isinstance(route, PolicyAPIRoute) or not contribution.name.startswith("skein.core."):
                path = str(getattr(route, "path", ""))
                names.update(route_action(method, path) for method in getattr(route, "methods", ()))
    names.update(
        f"skein.tool.{tool.tool_name}"
        for tool in govern_core_tools(ALL_TOOLS)
        if isinstance(tool, GovernedCoreTool)
    )
    names.update(f"skein.tool.{name}" for name in ("plan_project", *ALLOWED))
    for module in (commands, forge, mcp_server, team_agent, work):
        names.update(item for item in _strings(module) if _IN_CODE.fullmatch(item))
    return names


def _is_core_name(action: str, entities: set[str]) -> bool:
    """Whether only core can use this name. Any other unknown name can belong
    to a frontend, a personal MCP server or a package that is not installed."""
    head, *rest = action.split(".")
    if head == "skein":
        return True
    if head == "work" and rest:
        return rest[0].removesuffix("s") in entities
    return (
        len(rest) == 1
        and head.removesuffix("s") in entities
        and bool(get_close_matches(rest[0], ("create", "update"), cutoff=0.8))
    )


def warn_about_rules(registry: ExtensionRegistry) -> None:
    """Log each rule action that no known name matches, and each rule with no
    scope. This is a report, so a fault in it must not stop the start."""
    if not registry.policies:
        return
    try:
        known = known_actions(registry)
        entities = {name.split(".")[0] for name in _agent_writes()}
        for contribution in registry.policies:
            actions = _policy_actions(contribution)
            if not actions:
                log.warning(
                    "policy rule %r declares no skein_policy_actions, so it inspects every"
                    " action. Skein then refuses each readout that it cannot judge row by"
                    " row, such as the week page, also when the rule returns None. Declare"
                    " the actions that the rule judges.",
                    contribution.name,
                )
            for action in actions:
                if action in known or not _is_core_name(action, entities):
                    continue
                near = get_close_matches(action, known, n=1, cutoff=0.85)
                log.warning(
                    "policy rule %r names the action %r, and this Skein does not use that"
                    " name. The rule never runs for it.%s Correct the name in"
                    " skein_policy_actions, or keep it if a later Skein has this action.",
                    contribution.name,
                    action,
                    f" The nearest name is {near[0]!r}." if near else "",
                )
    except Exception:
        log.exception("could not check the action names of the policy rules")
