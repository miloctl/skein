"""A policy rule runs only for an action that has exactly one of its names."""

import ast
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from app import config
from app.extensions import (
    PolicyContribution,
    PolicyResource,
    RouteContribution,
    RouteOperationContribution,
    SkeinModule,
    registry_for,
)
from app.extensions.action_names import known_actions
from app.main import app as stock_app
from app.main import create_app

APP = Path(__file__).resolve().parents[1] / "app"
GUIDE = APP.parents[1] / "docs/EXTENSIONS.md"


@dataclass(frozen=True)
class _Rule:
    skein_policy_actions: tuple[str, ...] = ()

    def __call__(self, _request):
        return None


def _composed(*actions: str, rule=None):
    router = APIRouter(prefix="/api/extensions/acme.workplace")

    @router.get("/items/{item_id}")
    def item(item_id: str):
        return {"id": item_id}

    return create_app(
        modules=(
            SkeinModule(
                module_id="acme.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                routes=(
                    RouteContribution(
                        "acme.workplace.routes",
                        router,
                        (
                            RouteOperationContribution(
                                "GET",
                                "/api/extensions/acme.workplace/items/{item_id}",
                                "work.task.inspect",
                                PolicyResource("acme-item"),
                                "read",
                                "low",
                            ),
                        ),
                    ),
                ),
                policies=(PolicyContribution("acme.workplace.policy", rule or _Rule(actions)),),
            ),
        )
    )


def _start(app, caplog) -> list[str]:
    with TestClient(app, headers={"X-User": "tester"}) as client:
        assert client.get("/health").status_code == 200
    return [
        item.getMessage()
        for item in caplog.records
        if item.levelname == "WARNING" and "policy rule" in item.getMessage()
    ]


@pytest.mark.parametrize(
    ("action", "nearest"),
    (
        ("skein.rest.post.task", "skein.rest.post.tasks"),
        ("skein.task.create", ""),
        ("skein.job.agent-runs", "skein.job.agent-run"),
        ("skein.mcp.task.read", "skein.mcp.tasks.read"),
        ("skein.tool.list_task", "skein.tool.list_tasks"),
        # this write goes through the shared gate, as task.create
        ("skein.tool.create_task", ""),
        # these two routes do not ask the policy under these names
        ("skein.rest.post.webhooks.ci", ""),
        ("skein.rest.post.playbooks.instantiate", ""),
        ("work.tasks.create", "work.task.create"),
        ("work.milestone.create", "milestone.create"),
        ("task.creat", "task.create"),
        ("tasks.create", "task.create"),
        ("note.update", ""),
    ),
)
def test_a_rule_action_that_core_does_not_use_gets_one_warning(fresh_db, caplog, action, nearest):
    lines = _start(_composed("skein.rest.post.tasks", action), caplog)
    assert len(lines) == 1
    assert "'acme.workplace.policy'" in lines[0] and f"'{action}'" in lines[0]
    assert re.findall(r"The nearest name is '(.+?)'", lines[0]) == [nearest] * bool(nearest)


def test_a_name_that_skein_cannot_judge_gets_no_warning(fresh_db, caplog, monkeypatch, tmp_path):
    """A false warning teaches the reader to skip the true one."""
    monkeypatch.setattr(
        config,
        "MCP_SERVERS",
        json.dumps([{"name": "ops", "tools": {"lookup": {"policy_action": "skein.ops.lookup"}}}]),
    )
    (tmp_path / "release.yaml").write_text(
        "name: Release\nworkflow:\n"
        "- {type: condition, field: a, equals: b, then:\n"
        "   [{type: approval, name: go, action: skein.release.approve, resource_type: x}]}\n"
    )
    monkeypatch.setattr(config, "PLAYBOOKS_OVERLAY", tmp_path)
    assert (
        _start(
            _composed(
                "skein.rest.post.tasks",
                "skein.rest.get.extensions.acme.workplace.items",
                "skein.job.agent-run",
                "skein.tool.list_tasks",
                "skein.tool.report_progress",
                "skein.tool.plan_project",
                "skein.tool.calculator",
                "skein.tool.consult_specialist",
                "work.task.create",
                "task.create",
                "playbook.create",
                # declared by the module, an MCP entry and a playbook
                "work.task.inspect",
                "skein.ops.lookup",
                "skein.release.approve",
                # a frontend action, a personal MCP tool, another package
                "acme.dashboard.view",
                "mcp:write",
                "event.manage",
                "work.tracker.view",
                "create_task",
            ),
            caplog,
        )
        == []
    )


def test_each_action_in_the_code_is_known():
    """action_names.py names the modules that it reads. An action in another
    module gives a package a false warning."""
    shape = re.compile(r"(skein\.(agent|chat|integration|job|mcp|rest|tool)|work)\.[\w.-]*\w")
    used = {
        node.value
        for path in APP.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and shape.fullmatch(node.value)
    }
    assert {"work.task.create", "skein.mcp.tasks.read", "skein.chat.delta.read"} <= used
    assert sorted(used - known_actions(registry_for(stock_app))) == []


@pytest.mark.parametrize(
    ("rule", "warned"),
    (
        (lambda _request: None, True),
        (_Rule(), True),
        (type("Legacy", (), {"actions": ("a",), "__call__": lambda *_: None})(), True),
        (_Rule(("acme.dashboard.view",)), False),
    ),
)
def test_a_rule_with_no_scope_gets_one_warning(fresh_db, caplog, rule, warned):
    app = _composed(rule=rule)
    lines = _start(app, caplog)
    assert len(lines) == warned
    if warned:
        assert "'acme.workplace.policy'" in lines[0] and "row by row" in lines[0]
    # what the warning says is what the page does
    with TestClient(app, headers={"X-User": "tester"}) as client:
        assert client.get("/api/week").status_code == (403 if warned else 200)


def test_a_fault_in_the_name_check_does_not_stop_the_start(fresh_db, caplog, monkeypatch):
    from app.extensions import action_names

    def broken(_registry):
        raise RuntimeError("no names")

    monkeypatch.setattr(action_names, "known_actions", broken)
    assert _start(_composed("skein.rest.post.task"), caplog) == []


def _guide_table(heading: str) -> dict[str, set[str]]:
    section = GUIDE.read_text(encoding="utf-8").split(heading, 1)[1].split("\n\n|", 1)[1]
    rows = section.split("\n\n", 1)[0].splitlines()[2:]
    return {
        cells[0].strip(" `"): set(re.findall(r"`(\w+)`", cells[1]))
        for cells in (row.strip("|").split("|") for row in rows)
    }


def test_the_guide_lists_each_agent_write_and_its_tool():
    writes = defaultdict(set)
    remote = set()
    for path in (*sorted((APP / "tools").glob("*.py")), APP / "mcp_server.py"):
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(function, ast.FunctionDef):
                continue
            for call in ast.walk(function):
                if not isinstance(call, ast.Call) or getattr(call.func, "id", "") != "gated_write":
                    continue
                entity, action = call.args[:2]
                # quick capture picks one of these entities at run time
                if not isinstance(entity, ast.Constant) or not isinstance(action, ast.Constant):
                    continue
                name = f"{entity.value}.{action.value}"
                if path.name == "mcp_server.py":
                    remote.add(name)
                else:
                    writes[name].add(function.name)
    assert _guide_table("each agent write") == dict(writes)
    assert remote <= set(writes)


def test_the_guide_lists_each_public_command_action():
    from app.public import WorkItems

    tree = ast.parse((APP / "public/work.py").read_text(encoding="utf-8"))
    used = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.fullmatch(r"work\.\w+\.\w+", node.value)
    }
    table = _guide_table("each public command")
    assert set(table) == used
    for action, methods in table.items():
        _, entity, verb = action.split(".")
        assert methods == {f"{'get' if verb == 'read' else verb}_{entity}"}
        assert all(hasattr(WorkItems, method) for method in methods)
