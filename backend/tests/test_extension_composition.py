"""The public application-composition contract used by workplace packages."""

import json
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from threading import Event, Thread, current_thread
from time import sleep

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from app.extensions import (
    AppSettings,
    ExtensionRegistry,
    ExtensionValidationError,
    IdentityContribution,
    JobContribution,
    PolicyContribution,
    PolicyDecision,
    PolicyEffect,
    PolicyInput,
    PolicyResource,
    PolicySubject,
    RouteContribution,
    RouteOperationContribution,
    ServiceIdentityContribution,
    SkeinModule,
    SpecialistContribution,
)
from app.extensions.registry import validate_machine_identity_ownership
from app.main import app as default_app
from app.main import create_app


def _router(module_id: str = "acme.workplace") -> APIRouter:
    router = APIRouter(prefix=f"/api/extensions/{module_id}")

    @router.get("/ping")
    def ping():
        return {"module": module_id}

    return router


def _routes(name: str, router: APIRouter) -> RouteContribution:
    operations = tuple(
        RouteOperationContribution(
            method,
            route.path,
            f"{name}.{method.lower()}",
            PolicyResource("extension-route"),
            "read" if method == "GET" else "write",
            "low" if method == "GET" else "medium",
        )
        for route in router.routes
        for method in route.methods
    )
    return RouteContribution(name, router, operations)


def _module(**changes) -> SkeinModule:
    values = {
        "module_id": "acme.workplace",
        "version": "1.2.0",
        "extension_api": "1.0",
        "minimum_core": "0.2.0",
        "maximum_core_exclusive": "0.7.0",
        "routes": (_routes("acme.workplace.routes", _router()),),
    }
    values.update(changes)
    return SkeinModule(**values)


def _paths(routes) -> set[str]:
    found = set()
    for route in routes:
        path = getattr(route, "path", "")
        if path:
            found.add(path)
        nested = getattr(route, "original_router", None)
        if nested is not None:
            found.update(_paths(nested.routes))
    return found


def test_default_entry_point_and_factory_have_the_same_paths():
    built = create_app()
    assert _paths(built.routes) == _paths(default_app.routes)
    assert built is not default_app
    assert built.state.skein_registry is not default_app.state.skein_registry


def test_a_private_router_is_composed_without_mutating_the_default_app(fresh_db):
    built = create_app(modules=(_module(),))
    with TestClient(built, headers={"X-User": "tester"}) as client:
        response = client.get("/api/extensions/acme.workplace/ping")
    assert response.json() == {"module": "acme.workplace"}
    assert "/api/extensions/acme.workplace/ping" not in _paths(default_app.routes)


def test_route_resource_id_parameter_must_exist_in_the_declared_path():
    router = APIRouter(prefix="/api/extensions/acme.workplace")

    @router.get("/items/{item_id}")
    def item(item_id: str):
        return {"id": item_id}

    contribution = RouteContribution(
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
                resource_id_param="wrong_id",
            ),
        ),
    )
    with pytest.raises(ExtensionValidationError, match="missing resource id parameter"):
        ExtensionRegistry.build((_module(routes=(contribution,)),))


@pytest.mark.parametrize(("enabled", "expected"), ((False, []), (True, ["job"])))
def test_scheduler_setting_controls_composed_catch_up_jobs(
    fresh_db, monkeypatch, enabled, expected
):
    events: list[str] = []

    module = _module(
        jobs=(
            JobContribution(
                "acme.workplace.sync",
                lambda _context: events.append("job") or {"synced": 1},
                service_identity="acme-sync",
                policy_action="acme.sync",
                effect="write",
                risk="medium",
                catch_up=True,
            ),
        ),
        service_identities=(
            ServiceIdentityContribution(
                "acme.workplace.sync-identity",
                "acme-sync",
            ),
        ),
    )
    from app import main

    real_run = main.run_job

    def run_only_probe(spec):
        return real_run(spec) if spec.name == "acme.workplace.sync" else None

    class Scheduler:
        def shutdown(self, wait=False):
            return None

    monkeypatch.setattr(main, "run_job", run_only_probe)
    monkeypatch.setattr(main, "_start_scheduler", lambda _specs, _timezone: Scheduler())
    settings = replace(AppSettings.from_config(), scheduler_enabled=enabled)
    with TestClient(create_app(settings, (module,)), headers={"X-User": "tester"}) as client:
        names = {item["job"] for item in client.get("/api/health").json()["jobs"]}
        assert events == expected
        assert "acme.workplace.sync" in names


def _scheduled(trigger: dict) -> SkeinModule:
    return _module(
        jobs=(
            JobContribution(
                "acme.workplace.sync",
                lambda _context: {"synced": 1},
                service_identity="acme-sync",
                policy_action="acme.sync",
                effect="write",
                risk="medium",
                trigger=trigger,
            ),
        ),
        service_identities=(
            ServiceIdentityContribution("acme.workplace.sync-identity", "acme-sync"),
        ),
    )


@pytest.mark.parametrize(
    "trigger",
    (
        {"trigger": "interval", "minuts": 15},
        {"trigger": "intervall", "minutes": 15},
        {"trigger": "cron", "hour": 25},
        {"minutes": 15},
    ),
)
def test_a_trigger_that_the_scheduler_refuses_stops_composition(trigger):
    """Every contract script sets SKEIN_SCHEDULER=0. Without this check the
    first reader of the trigger is the production start."""
    settings = replace(AppSettings.from_config(), scheduler_enabled=False)
    with pytest.raises(ExtensionValidationError, match=r"job 'acme\.workplace\.sync'"):
        create_app(settings, (_scheduled(trigger),))


def test_composition_reads_a_trigger_in_the_zone_of_the_deployment(monkeypatch):
    """With another zone, the check and the scheduler can disagree."""
    import apscheduler.schedulers.background as background

    zones = []
    real = background.BackgroundScheduler

    def recording(**options):
        zones.append(options["timezone"])
        return real(**options)

    monkeypatch.setattr(background, "BackgroundScheduler", recording)
    settings = replace(
        AppSettings.from_config(), scheduler_enabled=False, timezone="America/New_York"
    )
    create_app(settings, (_scheduled({"trigger": "cron", "hour": 7}),))
    assert zones == ["America/New_York"]


@pytest.mark.parametrize(
    ("trigger", "warned"), (({}, True), ({"trigger": "interval", "minutes": 15}, False))
)
def test_a_job_without_a_trigger_warns_and_composes(caplog, trigger, warned):
    create_app(modules=(_scheduled(trigger),))
    lines = [item.getMessage() for item in caplog.records if "no trigger" in item.getMessage()]
    assert ["'acme.workplace.sync'" in line for line in lines] == ([True] if warned else [])


def test_configured_mcp_identity_collision_disables_only_mcp(fresh_db, caplog):
    module = _module(
        routes=(),
        service_identities=(
            ServiceIdentityContribution(
                "acme.workplace.mcp-collision",
                "acme-mcp-agent",
            ),
        ),
    )
    settings = replace(
        AppSettings.from_config(),
        scheduler_enabled=False,
        mcp_user="acme-mcp-agent",
    )

    with TestClient(create_app(settings, (module,))) as client:
        assert client.get("/health").status_code == 200
    assert "The REST API is unaffected" in caplog.text
    assert fresh_db.query_one("SELECT kind FROM users WHERE name = 'acme-mcp-agent'") == {
        "kind": "agent"
    }


def test_service_identity_subject_must_be_canonical():
    module = _module(
        service_identities=(
            ServiceIdentityContribution(
                "acme.workplace.spaced-service",
                " acme-sync ",
            ),
        ),
    )

    with pytest.raises(ExtensionValidationError, match="valid subject"):
        ExtensionRegistry.build((module,))


def test_existing_human_disables_api_mcp_but_keeps_rest_available(fresh_db, caplog):
    from app.services import users

    users.ensure_user("mira")
    settings = replace(AppSettings.from_config(), mcp_user="mira")

    with TestClient(create_app(settings=settings)) as client:
        assert client.get("/health").status_code == 200
    assert "already owned by a human identity" in caplog.text
    assert "The REST API is unaffected" in caplog.text
    assert fresh_db.query_one("SELECT kind FROM users WHERE name = 'mira'") == {"kind": "human"}


def test_existing_human_stops_standalone_mcp_before_it_runs(fresh_db, monkeypatch):
    from app import mcp_server
    from app.services import users

    users.ensure_user("mira")
    ran: list[bool] = []
    monkeypatch.setattr(mcp_server, "ACTOR", "mira")
    monkeypatch.setattr(mcp_server.mcp, "run", lambda: ran.append(True))

    with pytest.raises(SystemExit) as raised:
        mcp_server.main()
    assert raised.value.code == 1
    assert not ran
    assert fresh_db.query_one("SELECT kind FROM users WHERE name = 'mira'") == {"kind": "human"}


def test_event_subscriptions_outside_the_catalog_are_refused():
    from app.extensions import EventContribution

    def _event_module(**changes):
        values = {
            "name": "acme.workplace.deliver",
            "handler": lambda _event, _context: None,
            "event_types": ("skein.task.updated",),
            "service_identity": "acme-sync",
            "policy_action": "acme.deliver",
            "effect": "write",
            "risk": "low",
        }
        values.update(changes)
        return _module(
            routes=(),
            events=(EventContribution(**values),),
            service_identities=(
                ServiceIdentityContribution("acme.workplace.sync-identity", "acme-sync"),
            ),
        )

    # "skein.task.update" is the typo this pin exists for: without composition
    # validation, the subscription matches nothing and every event is marked
    # delivered with the handler never invoked.
    with pytest.raises(ExtensionValidationError, match="unknown event types"):
        ExtensionRegistry.build((_event_module(event_types=("skein.task.update",)),))
    with pytest.raises(ExtensionValidationError, match="invalid schema version"):
        ExtensionRegistry.build((_event_module(schema_versions=(2,)),))


def test_tool_dispatch_without_an_installed_engine_fails_closed():
    """A core-only fallback engine here would silently drop every workplace
    rule on an entry point that forgets set_policy_engine."""
    from app.extensions.policy import _current_engine, current_policy_engine

    token = _current_engine.set(None)
    try:
        with pytest.raises(RuntimeError, match="No policy engine is installed"):
            current_policy_engine()
    finally:
        _current_engine.reset(token)


def test_a_failed_extension_migration_prevents_startup(fresh_db):
    from app.extensions import ExtensionMigration, MigrationContribution

    class BrokenStore:
        def migrate(self, _migrations):
            raise RuntimeError("extension migration failed")

    module = _module(
        migrations=(
            MigrationContribution(
                "acme.workplace.store",
                BrokenStore(),
                (ExtensionMigration(1, "create", ("CREATE TABLE acme (id INTEGER)",)),),
            ),
        )
    )
    with (
        pytest.raises(RuntimeError, match="extension migration failed"),
        TestClient(create_app(modules=(module,))),
    ):
        pass


def test_settings_and_registry_are_immutable():
    settings = AppSettings.from_config()
    registry = ExtensionRegistry.build((_module(),))
    with pytest.raises(FrozenInstanceError):
        settings.auth_mode = "oidc"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        registry.modules = ()  # type: ignore[misc]


def test_extension_compatibility_uses_the_installed_package_version():
    from importlib.metadata import version

    from app.extensions import SKEIN_CORE_VERSION

    assert version("skein-agents") == SKEIN_CORE_VERSION


def test_factory_settings_control_auth_health_and_docs(fresh_db):
    settings = replace(
        AppSettings.from_config(),
        auth_mode="api-key",
        auth_error="",
        api_token="",
        docs_enabled=False,
        scheduler_enabled=False,
    )
    with TestClient(create_app(settings), headers={"X-User": "self-asserted"}) as client:
        assert client.get("/api/tasks").status_code == 401
        assert client.get("/health").json()["auth_mode"] == "api-key"
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert client.get(path).status_code == 404, path


@pytest.mark.parametrize(
    ("module", "message"),
    [
        (_module(extension_api="2.0"), "extension API"),
        (_module(minimum_core="9.0.0"), "supports core versions"),
        (
            _module(routes=(_routes("acme.workplace.routes", _router("wrong.namespace")),)),
            "must be under",
        ),
        (
            _module(
                jobs=(
                    JobContribution(
                        "sync",
                        lambda _context: None,
                        service_identity="acme-sync",
                        policy_action="acme.sync",
                        effect="write",
                        risk="medium",
                    ),
                )
            ),
            "must start with",
        ),
    ],
)
def test_invalid_module_contracts_fail_before_startup(module, message):
    with pytest.raises(ExtensionValidationError, match=message):
        create_app(modules=(module,))


def test_private_route_without_domain_policy_metadata_is_rejected():
    router = _router()
    module = _module(
        routes=(RouteContribution("acme.workplace.routes", router),),
    )

    with pytest.raises(ExtensionValidationError, match="missing policy"):
        ExtensionRegistry.build((module,))


def test_duplicate_route_operation_policies_are_rejected():
    router = _router()
    contribution = _routes("acme.workplace.routes", router)
    module = _module(
        routes=(
            replace(
                contribution,
                operations=(contribution.operations[0], contribution.operations[0]),
            ),
        )
    )

    with pytest.raises(ExtensionValidationError, match="duplicate operation policies"):
        ExtensionRegistry.build((module,))


def test_duplicate_ids_contributions_and_cycles_are_rejected():
    with pytest.raises(ExtensionValidationError, match="duplicate module id"):
        ExtensionRegistry.build((_module(), _module()))

    duplicate = _module(
        routes=(
            _routes("acme.workplace.routes", _router()),
            _routes("acme.workplace.routes", _router()),
        )
    )
    with pytest.raises(ExtensionValidationError, match="duplicate route"):
        ExtensionRegistry.build((duplicate,))

    collision = _module(
        routes=(
            _routes("acme.workplace.first", _router()),
            _routes("acme.workplace.second", _router()),
        )
    )
    with pytest.raises(ExtensionValidationError, match="route collision"):
        ExtensionRegistry.build((collision,))


def test_specialist_and_service_machine_identities_cannot_share_a_subject():
    shared = "acme.workplace.operator"
    module = _module(
        routes=(),
        service_identities=(
            ServiceIdentityContribution("acme.workplace.operator-service", shared),
        ),
        specialists=(
            SpecialistContribution(
                name=shared,
                display_name="Operator",
                description="A specialist identity.",
                system_prompt="Operate within policy.",
            ),
        ),
    )

    with pytest.raises(ExtensionValidationError, match="both a specialist and a service"):
        ExtensionRegistry.build((module,))


@pytest.mark.parametrize(
    "subject",
    ["system", "Scheduler", "forge", "agent", "anonymous", "ci", "mcp", "team"],
)
def test_private_modules_cannot_claim_reserved_core_machine_subjects(subject):
    module = _module(
        routes=(),
        service_identities=(
            ServiceIdentityContribution("acme.workplace.reserved-service", subject),
        ),
    )

    with pytest.raises(ExtensionValidationError, match="reserved core subject"):
        ExtensionRegistry.build((module,))


@pytest.mark.parametrize(
    "subject",
    [
        "code-reviewer",
        "CODE-REVIEWER",
    ],
)
def test_composed_machine_identities_cannot_claim_stock_persona_names(fresh_db, subject):
    module = _module(
        routes=(),
        service_identities=(
            ServiceIdentityContribution("acme.workplace.persona-service", subject),
        ),
    )

    with (
        pytest.raises(RuntimeError, match="machine identity ownership conflict"),
        TestClient(create_app(modules=(module,))),
    ):
        pass


@pytest.mark.parametrize(
    "subject",
    ["code-reviewer", "CODE-REVIEWER", "system", "agent", "anonymous", "ci", "mcp"],
)
def test_api_mcp_collision_disables_only_mcp(fresh_db, caplog, subject):
    settings = replace(AppSettings.from_config(), mcp_user=subject)

    with TestClient(create_app(settings=settings)) as client:
        assert client.get("/health").status_code == 200
    assert "The REST API is unaffected" in caplog.text
    if subject == "code-reviewer":
        assert fresh_db.query_one(
            "SELECT kind, identity_owner FROM users WHERE name = ?", (subject,)
        ) == {"kind": "agent", "identity_owner": "content"}
    elif subject != "agent":
        assert fresh_db.query_one("SELECT 1 FROM users WHERE name = ?", (subject,)) is None


@pytest.mark.parametrize("subject", ["code-reviewer", "system", "agent", "anonymous", "ci", "mcp"])
def test_standalone_mcp_actor_cannot_claim_a_reserved_identity(fresh_db, monkeypatch, subject):
    from app import mcp_server

    monkeypatch.setattr(mcp_server, "ACTOR", subject)
    monkeypatch.setattr(mcp_server.mcp, "run", lambda: None)

    with pytest.raises(SystemExit) as raised:
        mcp_server.main()
    assert raised.value.code == 1
    assert fresh_db.query_one("SELECT 1 FROM users WHERE name = ?", (subject,)) is None


@pytest.mark.parametrize("human_name", ["race-owner", "RACE-OWNER"])
def test_machine_identity_reservation_refuses_a_concurrent_human_request(
    fresh_db, monkeypatch, human_name
):
    """A human request cannot cross an exact or folded machine reservation."""
    from fastapi import HTTPException

    from app import config
    from app.routes.deps import _resolve
    from app.services import users

    machine_checked = Event()
    human_attempted = Event()
    human_finished = Event()
    original_refuse_fold_collision = users.refuse_fold_collision
    results: dict[str, dict] = {}
    errors: dict[str, BaseException] = {}
    monkeypatch.setattr(config, "AUTH_MODE", "trusted-header")
    monkeypatch.setattr(config, "AUTH_ERROR", "")

    def pause_machine_after_collision_check(name: str, *, ignore: str = "") -> None:
        original_refuse_fold_collision(name, ignore=ignore)
        if current_thread().name == "machine-reservation":
            machine_checked.set()
            assert human_attempted.wait(timeout=2)
            # users.ensure_agent_identity holds name_lock(LOCK_IDENTITY, fold(name)),
            # so the competing human claim blocks on the same key until the
            # machine reservation commits.
            sleep(0.05)
            assert not human_finished.is_set()

    monkeypatch.setattr(users, "refuse_fold_collision", pause_machine_after_collision_check)

    def reserve_machine() -> None:
        try:
            results["machine"] = users.ensure_agent_identity("race-owner")
        except BaseException as exc:  # pragma: no cover - reported by the assertions below
            errors["machine"] = exc

    def claim_human() -> None:
        try:
            assert machine_checked.wait(timeout=2)
            human_attempted.set()
            _resolve(human_name, "", "POST")
        except HTTPException as exc:
            errors["human"] = exc
        except BaseException as exc:  # pragma: no cover - reported by the assertions below
            errors["unexpected"] = exc
        finally:
            human_finished.set()

    machine = Thread(target=reserve_machine, name="machine-reservation")
    human = Thread(target=claim_human, name="human-claim")
    machine.start()
    human.start()
    machine.join(timeout=3)
    human.join(timeout=3)

    assert not machine.is_alive() and not human.is_alive()
    assert set(errors) == {"human"}
    assert getattr(errors["human"], "status_code", None) == 403
    assert results["machine"]["kind"] == "agent"
    rows = [
        row
        for row in fresh_db.query("SELECT name, kind FROM users")
        if users.fold(row["name"]) == "race-owner"
    ]
    assert rows == [{"name": "race-owner", "kind": "agent"}]


def test_human_identity_reservation_blocks_a_concurrent_folded_machine_claim(fresh_db, monkeypatch):
    """The reverse winner order keeps one human row in the folded namespace."""
    from app.services import users

    human_checked = Event()
    machine_attempted = Event()
    machine_finished = Event()
    original_refuse_fold_collision = users.refuse_fold_collision
    results: dict[str, dict] = {}
    errors: dict[str, BaseException] = {}

    def pause_human_after_collision_check(name: str, *, ignore: str = "") -> None:
        original_refuse_fold_collision(name, ignore=ignore)
        if current_thread().name == "human-reservation":
            human_checked.set()
            assert machine_attempted.wait(timeout=2)
            sleep(0.05)
            assert not machine_finished.is_set()

    monkeypatch.setattr(users, "refuse_fold_collision", pause_human_after_collision_check)

    def reserve_human() -> None:
        try:
            results["human"] = users.ensure_human_identity("RACE-OWNER")
        except BaseException as exc:  # pragma: no cover - reported by the assertions below
            errors["human"] = exc

    def claim_machine() -> None:
        try:
            assert human_checked.wait(timeout=2)
            machine_attempted.set()
            users.ensure_agent_identity("race-owner")
        except ValueError as exc:
            errors["machine"] = exc
        except BaseException as exc:  # pragma: no cover - reported by the assertions below
            errors["unexpected"] = exc
        finally:
            machine_finished.set()

    human = Thread(target=reserve_human, name="human-reservation")
    machine = Thread(target=claim_machine, name="machine-claim")
    human.start()
    machine.start()
    human.join(timeout=3)
    machine.join(timeout=3)

    assert not human.is_alive() and not machine.is_alive()
    assert set(errors) == {"machine"}
    assert results["human"]["kind"] == "human"
    rows = [
        row
        for row in fresh_db.query("SELECT name, kind FROM users")
        if users.fold(row["name"]) == "race-owner"
    ]
    assert rows == [{"name": "RACE-OWNER", "kind": "human"}]


def test_rename_rechecks_folded_ownership_inside_its_write_transaction(fresh_db, monkeypatch):
    """A create after rename preflight cannot split the folded namespace."""
    from app.services import users

    users.ensure_human_identity("source-user")
    rename_checked = Event()
    machine_created = Event()
    original_refuse_fold_collision = users.refuse_fold_collision
    rename_checks = 0
    errors: dict[str, BaseException] = {}

    def pause_after_rename_preflight(name: str, *, ignore: str = "") -> None:
        nonlocal rename_checks
        original_refuse_fold_collision(name, ignore=ignore)
        if current_thread().name == "rename-user" and name == "TARGET-USER":
            rename_checks += 1
            if rename_checks == 1:
                rename_checked.set()
                assert machine_created.wait(timeout=2)

    monkeypatch.setattr(users, "refuse_fold_collision", pause_after_rename_preflight)

    def rename_human() -> None:
        try:
            users.rename_user("source-user", "TARGET-USER", actor="source-user")
        except ValueError as exc:
            errors["rename"] = exc
        except BaseException as exc:  # pragma: no cover - reported by the assertions below
            errors["unexpected"] = exc

    def create_machine() -> None:
        try:
            assert rename_checked.wait(timeout=2)
            users.ensure_agent_identity("target-user")
        except BaseException as exc:  # pragma: no cover - reported by the assertions below
            errors["machine"] = exc
        finally:
            machine_created.set()

    rename = Thread(target=rename_human, name="rename-user")
    machine = Thread(target=create_machine, name="machine-create")
    rename.start()
    machine.start()
    rename.join(timeout=3)
    machine.join(timeout=3)

    assert not rename.is_alive() and not machine.is_alive()
    assert set(errors) == {"rename"}
    assert fresh_db.query_row("SELECT kind FROM users WHERE name = ?", ("source-user",)) == {
        "kind": "human"
    }
    rows = [
        row
        for row in fresh_db.query("SELECT name, kind FROM users")
        if users.fold(row["name"]) == "target-user"
    ]
    assert rows == [{"name": "target-user", "kind": "agent"}]


def test_legacy_folded_identity_duplicates_fail_closed_and_have_a_repair_path(
    fresh_db, monkeypatch, capsys
):
    """An upgraded ambiguous roster is diagnosed, quarantined, and repairable."""
    import sys

    from fastapi.testclient import TestClient

    from app import db, identity_audit, mcp_server
    from app.services import private_notes, users
    from app.services.api_keys import create_key

    for name, kind in (("RACE-OWNER", "human"), ("race-owner", "agent")):
        db.execute(
            "INSERT INTO users (name, kind, created_at) VALUES (?, ?, ?)",
            (name, kind, db.now()),
        )
    private_notes.add_note("RACE-OWNER", "manager", "private recovery marker")

    assert users.identity_ownership_error().startswith("1 conflicting identity group")
    with pytest.raises(ValueError, match="conflicting roster ownership"):
        users.ensure_human_identity("RACE-OWNER")
    with pytest.raises(ValueError, match="conflicting roster ownership"):
        users.ensure_agent_identity("race-owner")

    with TestClient(create_app()) as client:
        health = client.get("/api/health").json()
        assert health["identity_ownership_error"].startswith("1 conflicting identity group")
        assert client.get("/api/tasks", headers={"X-User": "RACE-OWNER"}).status_code == 403
        key = create_key("RACE-OWNER", "legacy collision")["key"]
        assert (
            client.get("/api/tasks", headers={"Authorization": f"Bearer {key}"}).status_code == 403
        )

    monkeypatch.setattr(mcp_server, "ACTOR", "race-owner")
    monkeypatch.setattr(mcp_server.mcp, "run", lambda: pytest.fail("ambiguous MCP actor ran"))
    with pytest.raises(SystemExit) as stopped:
        mcp_server.main()
    assert stopped.value.code == 1

    monkeypatch.setattr(sys, "argv", ["identity_audit", "rename", "RACE-OWNER", "person-owner"])
    identity_audit.main()
    assert "Renamed RACE-OWNER to person-owner." in capsys.readouterr().out
    assert users.folded_identity_collisions() == []
    assert users.ensure_human_identity("person-owner")["kind"] == "human"
    assert users.ensure_agent_identity("race-owner")["kind"] == "agent"
    assert [note["body"] for note in private_notes.list_notes("person-owner", "manager")] == [
        "private recovery marker"
    ]
    assert any(
        row["action"] == "system_identity_repair:RACE-OWNER->person-owner"
        for row in private_notes.list_audit("person-owner")
    )
    activity = fresh_db.query_one(
        "SELECT actor, action FROM activity WHERE action = 'repair_identity_ownership'"
    )
    assert activity == {"actor": "system", "action": "repair_identity_ownership"}

    users.ensure_user("ordinary-person")
    private_notes.add_note("ordinary-person", "manager", "must not move")
    monkeypatch.setattr(
        sys,
        "argv",
        ["identity_audit", "rename", "ordinary-person", "ordinary-person-2"],
    )
    with pytest.raises(SystemExit) as refused:
        identity_audit.main()
    assert refused.value.code == 1
    assert "not in a current identity ownership conflict" in capsys.readouterr().err
    assert users.ensure_human_identity("ordinary-person")["kind"] == "human"
    assert [note["body"] for note in private_notes.list_notes("ordinary-person", "manager")] == [
        "must not move"
    ]
    assert private_notes.list_notes("ordinary-person-2", "manager") == []


def test_legacy_same_kind_folded_duplicates_are_also_quarantined(fresh_db):
    from app import db
    from app.services import users

    for name in ("Casey", "CASEY"):
        db.execute(
            "INSERT INTO users (name, kind, created_at) VALUES (?, 'human', ?)",
            (name, db.now()),
        )

    assert len(users.folded_identity_collisions()) == 1
    with pytest.raises(ValueError, match="conflicting roster ownership"):
        users.ensure_human_identity("Casey")
    with pytest.raises(ValueError, match="conflicting roster ownership"):
        users.ensure_human_identity("CASEY")

    users.repair_identity_ownership("CASEY", "casey-alternate")
    assert users.folded_identity_collisions() == []
    assert users.ensure_human_identity("Casey")["kind"] == "human"
    assert users.ensure_human_identity("casey-alternate")["kind"] == "human"


def test_legacy_human_content_identity_is_quarantined_and_repairable(fresh_db):
    from app import db
    from app.services import users

    slug = "backend-architect"
    db.execute(
        "INSERT INTO users (name, kind, created_at) VALUES (?, 'human', ?)",
        (slug, db.now()),
    )

    assert users.identity_ownership_error().startswith("1 conflicting identity group")
    with pytest.raises(ValueError, match="conflicting roster ownership"):
        users.ensure_human_identity(slug)
    with pytest.raises(ValueError):
        users.ensure_agent_identity(slug)

    users.repair_identity_ownership(slug, "former-backend-architect")
    assert users.identity_ownership_error() == ""
    assert users.ensure_human_identity("former-backend-architect")["kind"] == "human"
    assert users.ensure_agent_identity(slug)["kind"] == "agent"


def test_legacy_core_actor_row_uses_the_same_identity_repair(fresh_db):
    from app import db
    from app.services import users

    db.execute(
        "INSERT INTO users (name, kind, created_at) VALUES ('SYSTEM', 'human', ?)",
        (db.now(),),
    )
    assert users.identity_ownership_error().startswith("1 conflicting identity group")
    with pytest.raises(ValueError, match="reserved for the system"):
        users.ensure_human_identity("SYSTEM")

    users.repair_identity_ownership("SYSTEM", "former-system")
    assert users.identity_ownership_error() == ""
    assert users.ensure_human_identity("former-system")["kind"] == "human"


@pytest.mark.parametrize("name", ["agent", "ci", "mcp"])
def test_all_runtime_machine_names_are_quarantined_and_repairable(fresh_db, name):
    from app import db
    from app.services import users

    db.execute(
        "INSERT INTO users (name, kind, created_at) VALUES (?, 'human', ?)",
        (name, db.now()),
    )
    assert users.identity_ownership_error().startswith("1 conflicting identity group")
    with pytest.raises(ValueError, match="reserved for the system"):
        users.ensure_human_identity(name)

    users.repair_identity_ownership(name, f"former-{name}")
    assert users.ensure_human_identity(f"former-{name}")["kind"] == "human"
    if name == "agent":
        assert users._reserve_core_agent_identity(name)["kind"] == "agent"
        assert users.ensure_agent_identity(name)["kind"] == "agent"
    else:
        with pytest.raises(ValueError, match="reserved for the system"):
            users.ensure_agent_identity(name)


def test_anonymous_remains_an_explicit_synthetic_compatibility_subject(fresh_db):
    from app.services import users

    assert users.ensure_user("anonymous")["kind"] == "human"
    with pytest.raises(ValueError, match="reserved for the system"):
        users.ensure_user("anonymous", kind="agent")
    with pytest.raises(ValueError, match="reserved for the system"):
        users.ensure_human_identity("anonymous")
    with pytest.raises(ValueError, match=r"reserved for the system|owned by a human"):
        users.ensure_agent_identity("anonymous")
    assert users.identity_ownership_error() == ""


def test_identity_repair_can_be_repeated_after_core_step_failure(fresh_db, monkeypatch):
    from app import db
    from app.services import private_notes, users

    for name, kind in (("LEGACY", "human"), ("legacy", "agent")):
        db.execute(
            "INSERT INTO users (name, kind, created_at) VALUES (?, ?, ?)",
            (name, kind, db.now()),
        )
    private_notes.add_note("LEGACY", "manager", "recover me")

    with pytest.raises(ValueError, match="reserved for the system"):
        users.repair_identity_ownership("LEGACY", "system")
    assert [note["body"] for note in private_notes.list_notes("LEGACY", "manager")] == [
        "recover me"
    ]
    assert private_notes.list_notes("system", "manager") == []

    private_notes.add_note("unused-target", "manager", "unrelated private owner")
    with pytest.raises(ValueError, match="private identity ownership already exists"):
        users.repair_identity_ownership("LEGACY", "unused-target")
    assert [note["body"] for note in private_notes.list_notes("LEGACY", "manager")] == [
        "recover me"
    ]
    assert [note["body"] for note in private_notes.list_notes("unused-target", "manager")] == [
        "unrelated private owner"
    ]

    real_rename = users.rename_user
    monkeypatch.setattr(
        users,
        "rename_user",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("core step failed")),
    )

    with pytest.raises(RuntimeError, match="core step failed"):
        users.repair_identity_ownership("LEGACY", "person-legacy")
    # ATOMIC: the private move and the core rename share one transaction, so
    # a failed core step leaves NEITHER applied and the halves never disagree.
    #
    # Read through SQL, not list_notes: every list_notes call WRITES an audit
    # row for the author it is called with, and an audit row under the target
    # name is exactly what recover_identity_ownership reads as "this identity
    # is already taken" on the retry below.
    assert db.query_one("SELECT kind FROM users WHERE name = 'LEGACY'") == {"kind": "human"}
    assert db.query("SELECT body FROM private.notes WHERE author = ?", ("person-legacy",)) == []
    assert [
        row["body"]
        for row in db.query("SELECT body FROM private.notes WHERE author = ?", ("LEGACY",))
    ] == ["recover me"]

    monkeypatch.setattr(users, "rename_user", real_rename)
    result = users.repair_identity_ownership("LEGACY", "person-legacy")
    assert result["repair_origin"] == "identity-audit"
    assert db.query_one("SELECT kind FROM users WHERE name = 'person-legacy'") == {"kind": "human"}
    assert [note["body"] for note in private_notes.list_notes("person-legacy", "manager")] == [
        "recover me"
    ]
    assert (
        sum(
            row["action"] == "system_identity_repair:LEGACY->person-legacy"
            for row in private_notes.list_audit("person-legacy")
        )
        == 1
    )


def test_identity_repair_validates_every_target_before_private_data_moves(fresh_db):
    from app import db
    from app.services import private_notes, users

    for name, kind in (("LEGACY", "human"), ("legacy", "agent")):
        db.execute(
            "INSERT INTO users (name, kind, created_at) VALUES (?, ?, ?)",
            (name, kind, db.now()),
        )
    private_notes.add_note("LEGACY", "manager", "stay with old owner")
    users.ensure_human_identity("existing-user")

    targets = (
        "",
        "LEGACY",
        "anonymous",
        "system",
        "backend-architect",
        "existing-user",
        "EXISTING-USER",
    )
    for target in targets:
        with pytest.raises(ValueError):
            users.repair_identity_ownership("LEGACY", target)
        assert [note["body"] for note in private_notes.list_notes("LEGACY", "manager")] == [
            "stay with old owner"
        ]
        if target and target != "LEGACY":
            assert not private_notes.author_has_notes(target)
        if target and target != "LEGACY":
            assert private_notes.list_audit(target) == []
        assert db.query_one("SELECT kind FROM users WHERE name = 'LEGACY'") == {"kind": "human"}


def test_identity_repair_holds_target_ownership_until_core_rename_finishes(fresh_db, monkeypatch):
    from app import db
    from app.services import private_notes, users

    for name, kind in (("LEGACY", "human"), ("legacy", "agent")):
        db.execute(
            "INSERT INTO users (name, kind, created_at) VALUES (?, ?, ?)",
            (name, kind, db.now()),
        )
    recovering = Event()
    release = Event()
    machine_started = Event()
    results: dict[str, object] = {}
    real_recover = private_notes.recover_identity_ownership

    def pause_recovery(old: str, new: str):
        recovering.set()
        assert release.wait(timeout=3)
        return real_recover(old, new)

    monkeypatch.setattr(private_notes, "recover_identity_ownership", pause_recovery)

    def repair() -> None:
        results["repair"] = users.repair_identity_ownership("LEGACY", "person-legacy")

    def reserve_machine() -> None:
        assert recovering.wait(timeout=3)
        machine_started.set()
        try:
            users.ensure_agent_identity("person-legacy")
        except ValueError as exc:
            results["machine_error"] = str(exc)

    repair_thread = Thread(target=repair)
    machine_thread = Thread(target=reserve_machine)
    repair_thread.start()
    machine_thread.start()
    try:
        assert machine_started.wait(timeout=3)
        sleep(0.05)
        assert "machine_error" not in results
    finally:
        release.set()
        repair_thread.join(timeout=3)
        machine_thread.join(timeout=3)

    assert not repair_thread.is_alive() and not machine_thread.is_alive()
    assert "already owned by a human identity" in str(results["machine_error"])
    assert db.query_one("SELECT kind FROM users WHERE name = 'person-legacy'") == {"kind": "human"}


def test_legacy_folded_duplicate_blocks_contributed_machine_startup(fresh_db):
    from app import db

    for name, kind in (("ATLAS-SYNC", "human"), ("atlas-sync", "agent")):
        db.execute(
            "INSERT INTO users (name, kind, created_at) VALUES (?, ?, ?)",
            (name, kind, db.now()),
        )
    module = _module(
        routes=(),
        service_identities=(
            ServiceIdentityContribution("acme.workplace.legacy-service", "atlas-sync"),
        ),
    )

    with (
        pytest.raises(RuntimeError, match=r"service identity.*already owned"),
        TestClient(create_app(modules=(module,))),
    ):
        pass

    for name, kind in (
        ("ACME.WORKPLACE.SPECIALIST", "human"),
        ("acme.workplace.specialist", "agent"),
    ):
        db.execute(
            "INSERT INTO users (name, kind, created_at) VALUES (?, ?, ?)",
            (name, kind, db.now()),
        )
    specialist = _module(
        routes=(),
        specialists=(
            SpecialistContribution(
                name="acme.workplace.specialist",
                display_name="Atlas sync",
                description="Collision regression specialist.",
                system_prompt="Do not start with ambiguous ownership.",
            ),
        ),
    )
    with (
        pytest.raises(RuntimeError, match=r"specialist identity.*already owned"),
        TestClient(create_app(modules=(specialist,))),
    ):
        pass


def test_composed_machine_identities_cannot_claim_overlay_persona_or_flock_names(
    fresh_db, tmp_path, monkeypatch
):
    from app import config, mcp_server
    from app.services import personas

    persona_dir = tmp_path / "personas"
    persona_dir.mkdir()
    (persona_dir / "atlas-overlay.md").write_text("not parsed for identity ownership\n")
    monkeypatch.setattr(config, "PERSONAS_OVERLAY", persona_dir)

    flock_dir = tmp_path / "flocks"
    flock_dir.mkdir()
    members = sorted(personas.bench_slugs() - {"atlas-overlay"})[:2]
    (flock_dir / "atlas-flock.yaml").write_text(
        "schema_version: 1\n"
        "name: Atlas flock\n"
        "description: Test overlay identity ownership.\n"
        f"members:\n  - {members[0]}\n  - {members[1]}\n"
        "synthesis: false\n"
    )
    monkeypatch.setattr(config, "FLOCKS_OVERLAY", flock_dir)
    monkeypatch.setattr(mcp_server.mcp, "run", lambda: None)

    for subject in ("atlas-overlay", "atlas-flock"):
        module = _module(
            routes=(),
            service_identities=(
                ServiceIdentityContribution("acme.workplace.overlay-service", subject),
            ),
        )
        with (
            pytest.raises(RuntimeError, match="machine identity ownership conflict"),
            TestClient(create_app(modules=(module,))),
        ):
            pass

        settings = replace(AppSettings.from_config(), mcp_user=subject)
        with TestClient(create_app(settings=settings)) as client:
            assert client.get("/health").status_code == 200

        monkeypatch.setattr(mcp_server, "ACTOR", subject)
        with pytest.raises(SystemExit) as raised:
            mcp_server.main()
        assert raised.value.code == 1
        assert fresh_db.query_one(
            "SELECT kind, identity_owner FROM users WHERE name = ?", (subject,)
        ) == {"kind": "agent", "identity_owner": "content"}


@pytest.mark.parametrize(
    ("kind", "subject"),
    [
        *(("persona", subject) for subject in ("agent", "anonymous", "ci", "mcp", "system")),
        *(("flock", subject) for subject in ("agent", "anonymous", "ci", "mcp", "system")),
    ],
)
def test_deployment_content_cannot_claim_core_machine_subjects(
    fresh_db, tmp_path, monkeypatch, kind, subject
):
    from app import config
    from app.extensions import ExtensionRegistry
    from app.extensions.core import core_module
    from app.services import personas

    if kind == "persona":
        persona_dir = tmp_path / "personas"
        persona_dir.mkdir()
        (persona_dir / f"{subject}.md").write_text("Reserved identity overlay.\n")
        monkeypatch.setattr(config, "PERSONAS_OVERLAY", persona_dir)
    else:
        flock_dir = tmp_path / "flocks"
        flock_dir.mkdir()
        members = sorted(personas.bench_slugs())[:2]
        (flock_dir / f"{subject}.yaml").write_text(
            "schema_version: 1\n"
            f"name: {subject}\n"
            "description: Reserved identity overlay.\n"
            f"members:\n  - {members[0]}\n  - {members[1]}\n"
            "synthesis: false\n"
        )
        monkeypatch.setattr(config, "FLOCKS_OVERLAY", flock_dir)

    registry = ExtensionRegistry.build((core_module(),))
    with pytest.raises(RuntimeError, match=rf"{kind}.*conflicts with core actor"):
        validate_machine_identity_ownership(registry)


def test_live_content_cannot_claim_composed_service_or_mcp_subjects(
    fresh_db, tmp_path, monkeypatch
):
    from app import config
    from app.services import delegation, flocks, personas, users, work

    persona_dir = tmp_path / "personas"
    flock_dir = tmp_path / "flocks"
    persona_dir.mkdir()
    flock_dir.mkdir()
    monkeypatch.setattr(config, "PERSONAS_OVERLAY", persona_dir)
    monkeypatch.setattr(config, "FLOCKS_OVERLAY", flock_dir)
    (persona_dir / "editable-reviewer.md").write_text(
        "---\nname: Original reviewer\ndescription: Startup owner\n---\nReview work.\n"
    )

    module = _module(
        routes=(),
        service_identities=(
            ServiceIdentityContribution("acme.workplace.sync-service", "Atlas-Sync"),
        ),
    )
    settings = replace(AppSettings.from_config(), mcp_user="MCP-Agent")
    built = create_app(settings=settings, modules=(module,))

    with TestClient(built) as client:
        (persona_dir / "editable-reviewer.md").write_text(
            "---\nname: Updated reviewer\ndescription: Same identity\n---\nReview work.\n"
        )
        assert personas.get_persona("editable-reviewer")["name"] == "Updated reviewer"
        # These files did not exist when startup validated composition. A
        # mounted overlay can add them while the process is live.
        (persona_dir / "atlas-sync.md").write_text(
            "---\nname: Wrong service\ndescription: Must stay hidden\n"
            "---\nDo not merge this prompt with the service identity.\n"
        )
        members = sorted(personas.bench_slugs())[:2]
        (flock_dir / "mcp-agent.yaml").write_text(
            "schema_version: 1\n"
            "name: Wrong MCP actor\n"
            "description: Must stay hidden\n"
            f"members:\n  - {members[0]}\n  - {members[1]}\n"
            "synthesis: true\n"
        )
        users.ensure_human_identity("existing-person")
        users.ensure_agent_identity("field-agent")
        for slug in ("existing-person", "field-agent"):
            (persona_dir / f"{slug}.md").write_text(
                f"---\nname: {slug}\ndescription: Must stay hidden\n"
                "---\nDo not merge this prompt with an existing roster identity.\n"
            )

        # Identity-bearing rosters are fixed at startup. This closes the race
        # in which a new file and a new human or agent claim the same name.
        # Edit an existing file live; restart to add a new slug.
        (persona_dir / "new-reviewer.md").write_text(
            "---\nname: New reviewer\ndescription: Restart required\n---\nReview new work.\n"
        )
        for slug in ("future-human", "future-agent"):
            (persona_dir / f"{slug}.md").write_text(
                f"---\nname: {slug}\ndescription: Pending restart\n"
                "---\nReserve this identity before restart.\n"
            )

        with pytest.raises(ValueError, match="no persona"):
            personas.get_persona("atlas-sync")
        with pytest.raises(ValueError, match="no flock"):
            flocks.get_flock("mcp-agent")
        for slug in ("existing-person", "field-agent"):
            with pytest.raises(ValueError, match="no persona"):
                personas.get_persona(slug)
        with pytest.raises(ValueError, match="no persona"):
            personas.get_persona("new-reviewer")
        with pytest.raises(ValueError, match="reserved for a bench persona"):
            users.ensure_human_identity("future-human")
        with pytest.raises(ValueError, match="needs an application restart"):
            users.ensure_agent_identity("FUTURE-AGENT")
        with pytest.raises(ValueError, match="needs an application restart"):
            users.ensure_user("future-agent", kind="agent")
        rest = client.post(
            "/api/capture",
            json={"text": "todo: must not land"},
            headers={"X-User": "FUTURE-HUMAN"},
        )
        assert rest.status_code == 403
        users.ensure_human_identity("sponsor")
        task = work.create_task("Pending content identity", actor="sponsor")
        with pytest.raises(ValueError, match="needs an application restart"):
            delegation.delegate_task(
                task["id"], "Future-Agent", "sponsor", actor="sponsor", mint_authorized=True
            )
        with pytest.raises(ValueError, match="needs an application restart"):
            delegation.set_authority("FUTURE-AGENT", "task", "forbidden", actor="sponsor")
        users.ensure_human_identity("rename-source")
        with pytest.raises(ValueError, match="reserved for a bench persona"):
            users.rename_user("rename-source", "FUTURE-HUMAN", actor="rename-source")
        assert fresh_db.query_one("SELECT 1 FROM users WHERE name = 'future-human'") is None
        assert fresh_db.query_one("SELECT 1 FROM users WHERE name = 'future-agent'") is None
        assert fresh_db.query_one("SELECT 1 FROM users WHERE name = 'FUTURE-AGENT'") is None
        assert "atlas-sync" not in personas.bench_slugs()
        assert "mcp-agent" not in {item["slug"] for item in flocks.list_flocks()}
        assert any("composed machine identity" in error for error in personas.validate_all())
        assert any("composed machine identity" in error for error in flocks.validate_all())
        assert any("application restart" in error for error in personas.validate_all())

    # The scope belongs to this app lifespan. Embedders and tests can compose
    # another app after shutdown without inheriting stale machine claims.
    assert personas.get_persona("new-reviewer")["name"] == "New reviewer"
    assert personas.get_persona("future-human")["name"] == "future-human"
    assert personas.get_persona("future-agent")["name"] == "future-agent"


def test_restart_does_not_activate_content_over_existing_human_or_generic_agent(
    fresh_db, tmp_path, monkeypatch
):
    from app import config
    from app.services import flocks, personas, users

    persona_dir = tmp_path / "personas"
    flock_dir = tmp_path / "flocks"
    persona_dir.mkdir()
    flock_dir.mkdir()
    monkeypatch.setattr(config, "PERSONAS_OVERLAY", persona_dir)
    monkeypatch.setattr(config, "FLOCKS_OVERLAY", flock_dir)

    first = create_app()
    with TestClient(first):
        users.ensure_human_identity("future-human")
        users.ensure_agent_identity("future-agent")
        (persona_dir / "future-human.md").write_text(
            "---\nname: Future human\ndescription: Ownership conflict\n---\nDo not load.\n"
        )
        members = sorted(personas.bench_slugs())[:2]
        (flock_dir / "future-agent.yaml").write_text(
            "schema_version: 1\nname: Future agent\ndescription: Ownership conflict\n"
            f"members:\n  - {members[0]}\n  - {members[1]}\nsynthesis: true\n"
        )
        assert "future-human" not in personas.bench_slugs()
        assert "future-agent" not in {item["slug"] for item in flocks.list_flocks()}

    restarted = create_app()
    with TestClient(restarted) as client:
        with pytest.raises(ValueError, match="no persona"):
            personas.get_persona("future-human")
        with pytest.raises(ValueError, match="no flock"):
            flocks.get_flock("future-agent")
        assert (
            client.get("/api/health")
            .json()["identity_ownership_error"]
            .startswith("2 conflicting identity groups")
        )
        assert fresh_db.query_row(
            "SELECT kind, identity_owner FROM users WHERE name = 'future-human'"
        ) == {"kind": "human", "identity_owner": "human"}
        assert fresh_db.query_row(
            "SELECT kind, identity_owner FROM users WHERE name = 'future-agent'"
        ) == {"kind": "agent", "identity_owner": "generic-agent"}


def test_content_reservation_serializes_with_a_folded_human_claim(fresh_db, monkeypatch):
    from app.services import users

    content_read = Event()
    human_attempted = Event()
    human_finished = Event()
    real_query = users.db.query
    results: dict[str, object] = {}
    errors: dict[str, BaseException] = {}

    def pause_after_content_read(sql: str, params=()):
        rows = real_query(sql, params)
        if (
            current_thread().name == "content-reservation"
            and sql == "SELECT name, kind, identity_owner FROM users"
        ):
            content_read.set()
            assert human_attempted.wait(timeout=2)
            sleep(0.05)
            assert not human_finished.is_set()
        return rows

    monkeypatch.setattr(users.db, "query", pause_after_content_read)

    def reserve_content() -> None:
        try:
            results["content"] = users.reserve_content_identities({"security-engineer"})
        except BaseException as exc:  # pragma: no cover - reported below
            errors["content"] = exc

    def reserve_human() -> None:
        try:
            assert content_read.wait(timeout=2)
            human_attempted.set()
            users.ensure_human_identity("Security-Engineer")
        except ValueError as exc:
            errors["human"] = exc
        except BaseException as exc:  # pragma: no cover - reported below
            errors["unexpected"] = exc
        finally:
            human_finished.set()

    content = Thread(target=reserve_content, name="content-reservation")
    human = Thread(target=reserve_human, name="human-reservation")
    content.start()
    human.start()
    content.join(timeout=3)
    human.join(timeout=3)

    assert not content.is_alive() and not human.is_alive()
    assert set(errors) == {"human"}
    assert results["content"] == ({"security-engineer"}, [])
    rows = fresh_db.query(
        "SELECT name, kind, identity_owner FROM users WHERE lower(name) = 'security-engineer'"
    )
    assert rows == [{"name": "security-engineer", "kind": "agent", "identity_owner": "content"}]


def test_startup_persists_content_ownership_across_live_delete_and_restore(
    fresh_db, tmp_path, monkeypatch
):
    from app import config
    from app.services import flocks, personas, users

    persona_dir = tmp_path / "personas"
    flock_dir = tmp_path / "flocks"
    persona_dir.mkdir()
    flock_dir.mkdir()
    monkeypatch.setattr(config, "PERSONAS_OVERLAY", persona_dir)
    monkeypatch.setattr(config, "FLOCKS_OVERLAY", flock_dir)
    persona_file = persona_dir / "race-persona.md"
    persona_file.write_text(
        "---\nname: Race persona\ndescription: Durable content owner\n---\nReview work.\n"
    )
    members = sorted(personas.bench_slugs())[:2]
    flock_file = flock_dir / "race-flock.yaml"
    flock_file.write_text(
        "schema_version: 1\nname: Race flock\ndescription: Durable content owner\n"
        f"members:\n  - {members[0]}\n  - {members[1]}\nsynthesis: true\n"
    )

    with TestClient(create_app()):
        assert personas.get_persona("race-persona")["name"] == "Race persona"
        assert flocks.get_flock("race-flock")["name"] == "Race flock"
        for slug in ("race-persona", "race-flock"):
            assert fresh_db.query_one(
                "SELECT kind, identity_owner FROM users WHERE name = ?", (slug,)
            ) == {"kind": "agent", "identity_owner": "content"}

        persona_file.unlink()
        flock_file.unlink()
        with pytest.raises(ValueError, match="owned by an agent"):
            users.ensure_human_identity("race-persona")
        with pytest.raises(ValueError, match=r"owned by an agent|differs only by case"):
            users.ensure_human_identity("RACE-PERSONA")
        with pytest.raises(ValueError, match="another machine identity"):
            users.ensure_agent_identity("race-flock")
        with pytest.raises(ValueError, match="differs only by case"):
            users.ensure_agent_identity("RACE-FLOCK")

        persona_file.write_text(
            "---\nname: Race persona\ndescription: Durable content owner\n---\nReview work.\n"
        )
        flock_file.write_text(
            "schema_version: 1\nname: Race flock\ndescription: Durable content owner\n"
            f"members:\n  - {members[0]}\n  - {members[1]}\nsynthesis: true\n"
        )
        assert personas.get_persona("race-persona")["name"] == "Race persona"
        assert flocks.get_flock("race-flock")["name"] == "Race flock"
        assert users.identity_ownership_error() == ""


def test_legacy_overlay_agent_requires_explicit_content_claim(fresh_db, tmp_path, monkeypatch):
    import sys

    from app import config, identity_audit
    from app.services import personas

    overlay = tmp_path / "personas"
    overlay.mkdir()
    (overlay / "legacy-reviewer.md").write_text(
        "---\nname: Legacy reviewer\ndescription: Existing overlay\n---\nReview work.\n"
    )
    monkeypatch.setattr(config, "PERSONAS_OVERLAY", overlay)
    fresh_db.execute(
        "INSERT INTO users (name, kind, identity_owner, created_at)"
        " VALUES ('legacy-reviewer', 'agent', 'generic-agent', ?)",
        (fresh_db.now(),),
    )

    with TestClient(create_app()) as client:
        with pytest.raises(ValueError, match="no persona"):
            personas.get_persona("legacy-reviewer")
        assert (
            client.get("/api/health")
            .json()["identity_ownership_error"]
            .startswith("1 conflicting identity group")
        )

    monkeypatch.setattr(sys, "argv", ["identity_audit", "claim-content", "legacy-reviewer"])
    identity_audit.main()

    with TestClient(create_app()):
        assert personas.get_persona("legacy-reviewer")["name"] == "Legacy reviewer"
        assert fresh_db.query_one(
            "SELECT identity_owner FROM users WHERE name = 'legacy-reviewer'"
        ) == {"identity_owner": "content"}
        assert fresh_db.query_one(
            "SELECT actor, action FROM activity WHERE action = 'claim_content_identity'"
        ) == {"actor": "system", "action": "claim_content_identity"}


def test_legacy_private_machine_requires_an_explicit_owner_claim(fresh_db):
    from app.services import users

    users.ensure_agent_identity("acme-sync")
    with pytest.raises(ValueError, match="another machine identity"):
        users.ensure_agent_identity("acme-sync", owner="service:acme.workplace.sync")

    claimed = users.claim_machine_identity("acme-sync", "service:acme.workplace.sync")
    assert claimed["identity_owner"] == "service:acme.workplace.sync"
    assert (
        users.ensure_agent_identity("acme-sync", owner="service:acme.workplace.sync")[
            "identity_owner"
        ]
        == "service:acme.workplace.sync"
    )
    with pytest.raises(ValueError, match="another machine concern"):
        users.claim_machine_identity("acme-sync", "service:acme.workplace.other")
    assert fresh_db.query_one(
        "SELECT actor, action FROM activity WHERE action = 'claim_machine_identity'"
    ) == {"actor": "system", "action": "claim_machine_identity"}


def test_core_composes_first_and_private_modules_keep_their_allowlist_order():
    first = _module(module_id="acme.first", routes=())
    second = _module(module_id="acme.second", routes=())
    core = _module(module_id="skein.core", routes=())
    registry = ExtensionRegistry.build((second, first, core))
    assert [module.module_id for module in registry.modules] == [
        "skein.core",
        "acme.second",
        "acme.first",
    ]


def test_job_trigger_input_is_copied_and_read_only():
    trigger = {"trigger": "interval", "hours": 1}
    job = JobContribution(
        "acme.workplace.sync",
        lambda _context: None,
        service_identity="acme-sync",
        policy_action="acme.sync",
        effect="write",
        risk="medium",
        trigger=trigger,
    )
    trigger["hours"] = 99
    assert job.trigger["hours"] == 1
    with pytest.raises(TypeError):
        job.trigger["hours"] = 2  # type: ignore[index]


def test_extension_job_runs_once_per_firing_also_when_the_clocks_change(fresh_db, pin_now):
    """19:30 in New York is 00:30 UTC in winter and 23:30 UTC in summer, so
    the firings of 7 and 8 March 2026 are on one UTC day. run_id is the
    handler's idempotency key: with one value for two firings, the handler
    skips the second one."""
    from zoneinfo import ZoneInfo

    from app.main import _job_specs
    from app.services import jobs

    calls: list[str] = []
    module = _module(
        jobs=(
            JobContribution(
                "acme.workplace.sync",
                lambda context: calls.append(context.run_id) or {"synced": 1},
                service_identity="acme-sync",
                policy_action="acme.sync",
                effect="write",
                risk="medium",
                trigger={"trigger": "cron", "hour": 19, "minute": 30},
            ),
        ),
        service_identities=(
            ServiceIdentityContribution(
                "acme.workplace.sync-identity",
                "acme-sync",
            ),
        ),
    )
    registry = ExtensionRegistry.build((module,))
    settings = replace(AppSettings.from_config(), timezone="America/New_York")
    spec = next(
        item for item in _job_specs(registry, settings) if item.name == "acme.workplace.sync"
    )
    for day in (7, 8, 9):
        at = datetime(2026, 3, day, 19, 30, 5, tzinfo=ZoneInfo("America/New_York"))
        pin_now(jobs, at.astimezone(UTC))
        jobs.run_job(spec)
        jobs.run_job(spec)  # a second worker at the same firing
        assert len(calls) == day - 6
    assert len(set(calls)) == 3


def test_a_handler_gets_the_firing_that_was_claimed(fresh_db, monkeypatch):
    """The claim and the handler are apart by some milliseconds. Read from the
    clock again, two runs at the edge of an interval get one run_id, and the
    handler's idempotency key drops the second one."""
    from app.main import _job_specs
    from app.services import jobs

    calls: list[str] = []
    module = _module(
        jobs=(
            JobContribution(
                "acme.workplace.sync",
                lambda context: calls.append(context.run_id) or {"synced": 1},
                service_identity="acme-sync",
                policy_action="acme.sync",
                effect="write",
                risk="medium",
                trigger={"trigger": "interval", "minutes": 5},
            ),
        ),
        service_identities=(
            ServiceIdentityContribution("acme.workplace.sync-identity", "acme-sync"),
        ),
    )
    spec = next(
        item
        for item in _job_specs(ExtensionRegistry.build((module,)), AppSettings.from_config())
        if item.name == "acme.workplace.sync"
    )
    clock = iter(
        datetime(2026, 9, 7, 10, 4, 59, 950_000, tzinfo=UTC) + timedelta(milliseconds=100 * n)
        for n in range(50)
    )

    class Ticking(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(clock).astimezone(tz)

    monkeypatch.setattr(jobs, "datetime", Ticking)
    jobs.run_job(spec)
    jobs.run_job(spec)
    claimed = fresh_db.query(
        "SELECT run_key FROM job_runs WHERE job = 'fire:acme.workplace.sync' ORDER BY run_key"
    )
    assert calls == [f"acme.workplace.sync:{row['run_key']}" for row in claimed]
    assert len(set(calls)) == 2
    assert jobs.current_firing() not in {row["run_key"] for row in claimed}


def test_timed_out_write_job_reports_unknown_completion(fresh_db):
    finished = Event()

    def slow_write(_context):
        sleep(0.05)
        finished.set()
        return {"synced": 1}

    module = _module(
        jobs=(
            JobContribution(
                "acme.workplace.slow-sync",
                slow_write,
                service_identity="acme-sync",
                policy_action="acme.sync",
                effect="write",
                risk="medium",
                timeout_seconds=0.001,
            ),
        ),
        service_identities=(
            ServiceIdentityContribution(
                "acme.workplace.sync-identity",
                "acme-sync",
            ),
        ),
    )
    from app.main import _job_specs

    registry = ExtensionRegistry.build((module,))
    spec = next(
        item
        for item in _job_specs(registry, AppSettings.from_config())
        if item.name == "acme.workplace.slow-sync"
    )
    assert spec.fn() == {"status": "error", "error_code": "COMPLETION_UNKNOWN"}
    assert finished.wait(1)


def _job_app(handler, *, rule=None, timeout_seconds: float = 5):
    return create_app(
        modules=(
            _module(
                jobs=(
                    JobContribution(
                        "acme.workplace.sync",
                        handler,
                        service_identity="acme-sync",
                        policy_action="acme.sync",
                        effect="write",
                        risk="medium",
                        trigger={"trigger": "interval", "minutes": 15},
                        timeout_seconds=timeout_seconds,
                    ),
                ),
                policies=(PolicyContribution("acme.workplace.policy", rule),) if rule else (),
                service_identities=(
                    ServiceIdentityContribution("acme.workplace.sync-identity", "acme-sync"),
                ),
            ),
        )
    )


def test_run_job_runs_a_contributed_job_as_the_scheduler_does(fresh_db):
    """A JobExecutionContext that a package builds holds no authority, so
    without this function a package test needs app.main._job_specs."""
    from app.extensions import run_job
    from app.public import CreateTaskCommand

    runs: list[str] = []

    def sync(context):
        runs.append(context.run_id)
        task = context.work_items.create_task(
            CreateTaskCommand(title="From Acme"), context.command_context()
        )
        return {"task": task.id}

    app = _job_app(sync)
    with TestClient(app):
        first, second = run_job(app, "acme.workplace.sync"), run_job(app, "acme.workplace.sync")
    rows = fresh_db.query("SELECT id, created_by, origin FROM tasks ORDER BY id")
    assert [row["id"] for row in rows] == [first["task"], second["task"]]
    assert {(row["created_by"], row["origin"]) for row in rows} == {
        ("acme-sync", "extension:acme.workplace.sync")
    }
    assert len(set(runs)) == 2
    assert all(run.startswith("acme.workplace.sync:") for run in runs)


def test_run_job_keeps_the_policy_check_and_the_deadline(fresh_db):
    from app.extensions import run_job

    ran = []

    def deny(request):
        if request.action == "acme.sync":
            return PolicyDecision(PolicyEffect.DENY, ("Closed.",))
        return None

    denied = _job_app(lambda _context: ran.append(1) or {}, rule=deny)
    late = _job_app(lambda _context: sleep(0.05) or {}, timeout_seconds=0.001)
    assert run_job(denied, "acme.workplace.sync") == {
        "status": "error",
        "error_code": "POLICY_DENIED",
    }
    assert ran == []
    assert run_job(late, "acme.workplace.sync")["error_code"] == "COMPLETION_UNKNOWN"


@pytest.mark.parametrize(
    "name", ("agent-run", "skein.core.agent-run", "extension-events", "acme.workplace.snyc")
)
def test_run_job_refuses_a_name_that_no_package_contributed(name):
    """agent-run spends tokens, and erase-departed deletes data."""
    from app.extensions import run_job

    with pytest.raises(ExtensionValidationError, match="unknown contributed job"):
        run_job(_job_app(lambda _context: {}), name)


def test_async_background_handlers_are_rejected_during_composition():
    async def async_job(_context):
        return {"synced": 1}

    module = _module(
        jobs=(
            JobContribution(
                "acme.workplace.sync",
                async_job,
                service_identity="acme-sync",
                policy_action="acme.sync",
                effect="write",
                risk="medium",
            ),
        ),
        service_identities=(
            ServiceIdentityContribution(
                "acme.workplace.sync-identity",
                "acme-sync",
            ),
        ),
    )
    with pytest.raises(ExtensionValidationError, match="synchronous handler"):
        ExtensionRegistry.build((module,))


def test_inbound_mcp_uses_core_dependencies_identity_and_workplace_policy(fresh_db, monkeypatch):
    from app import mcp_server
    from app.extensions.policy import current_policy_engine, current_policy_subject

    observed = {}

    def deny_private_action(request):
        if request.action in (
            "acme.workplace.private-read",
            "skein.mcp.tasks.read",
            "skein.mcp.delegation.progress",
        ):
            return PolicyDecision(PolicyEffect.DENY, ("workplace MCP policy",))
        return None

    module = SkeinModule(
        module_id="acme.workplace",
        version="1.0.0",
        extension_api="1.0",
        minimum_core="0.2.0",
        maximum_core_exclusive="0.7.0",
        policies=(PolicyContribution("acme.workplace.mcp-policy", deny_private_action),),
        identities=(
            IdentityContribution(
                "acme.workplace.mcp-identity",
                lambda _name, _groups, _authenticated: {
                    "roles": ("integration",),
                    "capabilities": ("acme.mcp",),
                },
            ),
        ),
    )

    def run():
        subject = current_policy_subject()
        observed["subject"] = subject
        observed["decision"] = current_policy_engine().decide(
            PolicyInput(
                subject=subject,
                action="acme.workplace.private-read",
                resource=PolicyResource("integration"),
                origin="mcp",
                agent=subject.name,
            )
        )
        observed["read"] = json.loads(mcp_server.list_tasks())
        observed["write"] = json.loads(mcp_server.report_progress(999, "must not land"))

    monkeypatch.setattr(mcp_server, "ACTOR", "acme-mcp")
    monkeypatch.setattr(mcp_server.mcp, "run", run)
    mcp_server.main((module,))

    assert observed["subject"].roles == ("integration",)
    assert observed["subject"].capabilities == ("acme.mcp",)
    assert observed["decision"].effect == PolicyEffect.DENY
    assert observed["read"]["policy_effect"] == "deny"
    assert observed["write"]["policy_effect"] == "deny"
    assert observed["read"]["error"] == (
        "Workplace policy denied this action. Use an allowed action or ask an"
        " administrator to change the policy."
    )
    assert observed["write"]["error"] == observed["read"]["error"]
    assert fresh_db.query_one("SELECT 1 AS present FROM task_worklog") is None


@pytest.mark.parametrize(
    ("effect", "expected"),
    [
        (
            PolicyEffect.DENY,
            "Workplace policy denied this action. Use an allowed action or ask an"
            " administrator to change the policy.",
        ),
        (
            PolicyEffect.REVIEW,
            "Workplace policy requires review. This surface cannot resume the action."
            " Use a governed tool or workflow.",
        ),
    ],
)
def test_inbound_mcp_uses_shared_policy_refusal_wording(monkeypatch, effect, expected):
    from app import mcp_server

    class FixedPolicy:
        def decide(self, request):
            return PolicyDecision(effect)

    monkeypatch.setattr(mcp_server, "current_policy_engine", lambda: FixedPolicy())
    result = json.loads(mcp_server._policy_refusal("skein.mcp.test", "task"))

    assert result == {"error": expected, "policy_effect": effect.value}


def test_inbound_mcp_task_list_applies_project_policy_per_row(fresh_db, monkeypatch):
    from app import mcp_server
    from app.extensions.policy import (
        reset_policy_engine,
        reset_policy_subject,
        set_policy_engine,
        set_policy_subject,
    )
    from app.services import engagements, work

    standard = engagements.create_engagement("MCP standard", project_class="standard")["id"]
    regulated = engagements.create_engagement("MCP regulated", project_class="regulated")["id"]
    allowed = work.create_task("Allowed MCP task", engagement_id=standard)["id"]
    denied = work.create_task("Denied MCP task", engagement_id=regulated)["id"]

    def deny_regulated(request):
        if (
            request.action == "skein.mcp.tasks.read"
            and request.resource.project_type == "regulated"
        ):
            return PolicyDecision(PolicyEffect.DENY, ("Regulated MCP reads are closed.",))
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="acme.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(PolicyContribution("acme.workplace.mcp-tasks", deny_regulated),),
            ),
        )
    )
    monkeypatch.setattr(mcp_server, "ACTOR", "acme-mcp")
    engine_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("acme-mcp", kind="agent"))
    try:
        rows = json.loads(mcp_server.list_tasks())
    finally:
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)
    assert allowed in {row["id"] for row in rows}
    assert denied not in {row["id"] for row in rows}


def test_inbound_mcp_composites_do_not_return_denied_project_content(fresh_db, monkeypatch):
    from app import mcp_server
    from app.extensions.policy import (
        reset_policy_engine,
        reset_policy_subject,
        set_policy_engine,
        set_policy_subject,
    )
    from app.services import crews, engagements, users, work

    standard = engagements.create_engagement("MCP composite standard", project_class="standard")[
        "id"
    ]
    regulated = engagements.create_engagement(
        "MCP composite regulated secret", project_class="regulated"
    )["id"]
    users.ensure_user("sponsor")
    # before the tasks: the roster rule on assignees (services/work.py)
    # assigns only to an identity the roster knows
    users.ensure_agent_identity("acme-mcp", owner="mcp")
    work.create_task("MCP regulated task secret", engagement_id=regulated, assignee="acme-mcp")
    work.create_task("MCP standard task", engagement_id=standard, assignee="acme-mcp")
    crew_id = crews.create_crew("MCP delegated policy", actor="sponsor")["id"]
    crew_project = engagements.create_engagement(
        "MCP delegated regulated",
        project_class="regulated",
        actor="sponsor",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    delegated = work.create_task(
        "MCP REGULATED DELEGATION CANARY",
        engagement_id=crew_project,
        actor="sponsor",
        visibility="crew",
        crew_id=crew_id,
    )["id"]
    fresh_db.execute(
        "UPDATE tasks SET delegated_agent = ?, sponsor = ? WHERE id = ?",
        ("acme-mcp", "sponsor", delegated),
    )

    protected = {
        "skein.mcp.briefing.read",
        "skein.mcp.search.read",
        "skein.mcp.context.read",
        "skein.mcp.portfolio.read",
        "skein.mcp.inbox.read",
    }

    def deny_regulated(request):
        if request.action in protected and request.resource.project_type == "regulated":
            return PolicyDecision(PolicyEffect.DENY, ("Regulated MCP reads are closed.",))
        return None

    registry = ExtensionRegistry.build(
        (
            SkeinModule(
                module_id="acme.workplace",
                version="1.0.0",
                extension_api="1.0",
                minimum_core="0.2.0",
                maximum_core_exclusive="0.7.0",
                policies=(PolicyContribution("acme.workplace.mcp-composites", deny_regulated),),
            ),
        )
    )
    monkeypatch.setattr(mcp_server, "ACTOR", "acme-mcp")
    engine_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("acme-mcp", kind="agent"))
    try:
        briefing_result = mcp_server.get_my_day()
        search_result = mcp_server.search_workspace("MCP regulated")
        scoped_pack = json.loads(mcp_server.get_context_pack(regulated))
        team_pack = mcp_server.context_pack_resource()
        health = json.loads(mcp_server.portfolio_health())
        inbox = json.loads(mcp_server.my_inbox())
    finally:
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)

    assert "regulated task secret" not in briefing_result
    assert "regulated task secret" not in search_result
    assert scoped_pack["policy_effect"] == "deny"
    assert "composite regulated secret" not in team_pack
    assert {row["id"] for row in health} == {standard}
    assert "MCP REGULATED DELEGATION CANARY" not in json.dumps(inbox)


def test_inbound_mcp_delegation_uses_authoritative_crew_task_context(fresh_db, monkeypatch):
    from app import mcp_server
    from app.extensions.policy import (
        reset_policy_engine,
        reset_policy_subject,
        set_policy_engine,
        set_policy_subject,
    )
    from app.services import crews, delegation, users, work

    users.ensure_user("sponsor")
    crew = crews.create_crew("Delivery", actor="sponsor")
    task = work.create_task(
        "Crew delivery",
        actor="sponsor",
        visibility="crew",
        crew_id=crew["id"],
    )
    delegation.delegate_task(
        task["id"], "crew-agent", "sponsor", actor="sponsor", mint_authorized=True
    )
    observed: list[PolicyResource] = []

    def deny_crew_claim(request: PolicyInput):
        if request.action == "skein.mcp.delegation.claim":
            observed.append(request.resource)
            if request.resource.classification == "crew":
                return PolicyDecision(PolicyEffect.DENY)
        return None

    module = _module(
        routes=(),
        policies=(PolicyContribution("acme.workplace.crew-policy", deny_crew_claim),),
    )
    registry = ExtensionRegistry.build((module,))
    monkeypatch.setattr(mcp_server, "ACTOR", "crew-agent")
    engine_token = set_policy_engine(registry.policy_engine)
    subject_token = set_policy_subject(PolicySubject("crew-agent", kind="agent"))
    try:
        result = json.loads(mcp_server.claim_delegated_task(task["id"]))
    finally:
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)

    assert result["policy_effect"] == "deny"
    assert observed[0].classification == "crew"
    assert fresh_db.query_one("SELECT status FROM tasks WHERE id = ?", (task["id"],)) == {
        "status": "todo"
    }


def test_inbound_mcp_policy_and_delegation_write_share_one_transaction(
    fresh_db,
    monkeypatch,
):
    from threading import Event, Thread
    from time import sleep

    from app import mcp_server
    from app.extensions.policy import (
        PolicyEngine,
        reset_policy_engine,
        reset_policy_subject,
        set_policy_engine,
        set_policy_subject,
    )
    from app.services import delegation, engagements, users, work

    users.ensure_user("sponsor")
    standard = engagements.create_engagement("MCP atomic standard", "standard")["id"]
    regulated = engagements.create_engagement("MCP atomic regulated", "regulated")["id"]
    task = work.create_task("MCP atomic task", engagement_id=standard)["id"]
    delegation.delegate_task(task, "atomic-bot", "sponsor", actor="sponsor", mint_authorized=True)
    policy_entered = Event()
    writer_attempted = Event()
    writer_done = Event()

    def policy_rule(request):
        if request.action != "skein.mcp.delegation.claim":
            return None
        assert request.resource.project_type == "standard"
        policy_entered.set()
        assert writer_attempted.wait(5)
        sleep(0.05)
        assert not writer_done.is_set()
        return None

    def relink() -> None:
        assert policy_entered.wait(5)
        writer_attempted.set()
        fresh_db.execute(
            "UPDATE tasks SET engagement_id = ? WHERE id = ?",
            (regulated, task),
        )
        writer_done.set()

    monkeypatch.setattr(mcp_server, "ACTOR", "atomic-bot")
    engine_token = set_policy_engine(PolicyEngine((policy_rule,)))
    subject_token = set_policy_subject(PolicySubject("atomic-bot", kind="agent"))
    writer = Thread(target=relink)
    writer.start()
    try:
        result = json.loads(mcp_server.claim_delegated_task(task))
    finally:
        reset_policy_subject(subject_token)
        reset_policy_engine(engine_token)
    writer.join(5)

    assert result["status"] == "in_progress"
    assert writer_done.is_set()
    assert fresh_db.query_one("SELECT status, engagement_id FROM tasks WHERE id = ?", (task,)) == {
        "status": "in_progress",
        "engagement_id": regulated,
    }


def test_a_timed_out_job_cannot_write_after_its_unknown_completion(fresh_db):
    """future.cancel() cannot stop a running thread. The old executor left
    the job's WorkItems live, so the handler wrote a core task AFTER the run
    was recorded COMPLETION_UNKNOWN. The owner-dispatch facade closes at the
    deadline and the late command must fail instead."""
    from app.public import CreateTaskCommand, PublicError

    outcome: dict[str, object] = {}
    finished = Event()

    def late_writer(context):
        sleep(0.15)
        try:
            context.work_items.create_task(
                CreateTaskCommand(title="late job write"),
                context.command_context(),
            )
            outcome["late_write"] = "landed"
        except PublicError as exc:
            outcome["late_write"] = exc.code
        finally:
            finished.set()
        return {"synced": 1}

    module = _module(
        jobs=(
            JobContribution(
                "acme.workplace.late-sync",
                late_writer,
                service_identity="acme-sync",
                policy_action="acme.sync",
                effect="write",
                risk="medium",
                timeout_seconds=0.02,
            ),
        ),
        service_identities=(
            ServiceIdentityContribution(
                "acme.workplace.sync-identity",
                "acme-sync",
            ),
        ),
    )
    from app.main import _job_specs

    registry = ExtensionRegistry.build((module,))
    spec = next(
        item
        for item in _job_specs(registry, AppSettings.from_config())
        if item.name == "acme.workplace.late-sync"
    )
    assert spec.fn() == {"status": "error", "error_code": "COMPLETION_UNKNOWN"}
    assert finished.wait(2)
    assert outcome["late_write"] == "EXECUTION_CONTEXT_CLOSED"
    assert fresh_db.query_one("SELECT id FROM tasks WHERE title = 'late job write'") is None


def test_event_visibility_selectors_come_from_the_closed_catalog():
    """A misspelled visibility matched no event, and the zero-match event was
    finalized as delivered while the handler never ran - the same silent
    trap the event-type catalog already refuses."""
    from app.extensions import EventContribution

    for visibilities in ((), ("workspaec",), ("workspace", "everyone")):
        module = _module(
            events=(
                EventContribution(
                    "acme.workplace.events",
                    lambda _event, _context: None,
                    ("skein.task.updated",),
                    service_identity="acme-sync",
                    policy_action="acme.deliver",
                    effect="read",
                    risk="low",
                    visibilities=visibilities,
                ),
            ),
            service_identities=(
                ServiceIdentityContribution(
                    "acme.workplace.sync-identity",
                    "acme-sync",
                ),
            ),
        )
        with pytest.raises(ExtensionValidationError, match="visibilit"):
            ExtensionRegistry.build((module,))


def test_two_dispatches_never_run_in_one_minute_or_at_one_time(fresh_db, monkeypatch):
    """Two workers that both select the same pending rows invoke one
    subscriber two times before either one writes its receipt."""
    from app.main import _job_specs
    from app.public import events
    from app.services import jobs

    ran = []
    minute = ["10"]

    def dispatch(*_args, **_kwargs):
        ran.append(minute[0])
        if len(ran) == 1:
            minute[0] = "11"  # a slow batch meets the next minute's firing
            jobs.run_job(spec)
            minute[0] = "10"
        return {"delivered": 0, "failed": 0, "dead": 0}

    monkeypatch.setattr(events, "dispatch_events", dispatch)
    monkeypatch.setattr(jobs, "fire_key", lambda _spec: minute[0])
    registry = ExtensionRegistry.build(())
    spec = next(
        item
        for item in _job_specs(registry, AppSettings.from_config())
        if item.name == "extension-events"
    )
    jobs.run_job(spec)
    jobs.run_job(spec)
    assert ran == ["10"]
    minute[0] = "11"
    jobs.run_job(spec)
    assert ran == ["10", "11"]


def test_the_standalone_mcp_process_composes_the_configured_workplace_modules(
    fresh_db, monkeypatch, tmp_path
):
    """The documented `python -m app.mcp_server` composed core only, so the
    API process enforced workplace policy while the MCP process silently ran
    without it. SKEIN_MCP_MODULES names the same composition source the
    private ASGI root uses."""
    import sys
    import types

    from app import mcp_server
    from app.extensions.policy import current_policy_engine, current_policy_subject

    def deny_mcp_tasks(request):
        if request.action == "skein.mcp.tasks.read":
            return PolicyDecision(PolicyEffect.DENY, ("workplace MCP policy",))
        return None

    composition = types.ModuleType("acme_composition")
    composition.modules = (
        SkeinModule(
            module_id="acme.workplace",
            version="1.0.0",
            extension_api="1.0",
            minimum_core="0.2.0",
            maximum_core_exclusive="0.7.0",
            policies=(PolicyContribution("acme.workplace.mcp-policy", deny_mcp_tasks),),
            identities=(
                IdentityContribution(
                    "acme.workplace.mcp-identity",
                    lambda _name, _groups, _authenticated: {
                        "roles": ("integration",),
                        "capabilities": ("acme.mcp",),
                    },
                ),
            ),
        ),
    )
    monkeypatch.setitem(sys.modules, "acme_composition", composition)
    monkeypatch.setenv("SKEIN_MCP_MODULES", "acme_composition")
    monkeypatch.setattr(mcp_server, "ACTOR", "acme-mcp")

    observed = {}

    def run():
        subject = current_policy_subject()
        observed["capabilities"] = subject.capabilities
        observed["read"] = json.loads(mcp_server.list_tasks())
        observed["engine_rules"] = current_policy_engine().has_workplace_rules_for(
            "skein.mcp.tasks.read"
        )

    monkeypatch.setattr(mcp_server.mcp, "run", run)
    mcp_server.main()

    assert observed["capabilities"] == ("acme.mcp",)
    assert observed["engine_rules"] is True
    assert observed["read"]["policy_effect"] == "deny"


def test_a_bad_mcp_composition_target_fails_fast(fresh_db, monkeypatch):
    from app import mcp_server

    monkeypatch.setenv("SKEIN_MCP_MODULES", "acme_missing_composition")
    monkeypatch.setattr(mcp_server.mcp, "run", lambda: pytest.fail("must not run"))
    with pytest.raises(SystemExit):
        mcp_server.main()


def test_a_lost_dispatch_window_records_no_job_outcome(fresh_db, pin_now):
    """The loser's every-minute skip wrote a fresh 'ok', so on a two-worker
    deployment last-success stayed current while the winner's dispatches
    failed."""
    from app.main import _job_specs
    from app.services import jobs
    from app.services.jobs import run_job

    pin_now(jobs, datetime(2026, 9, 7, 10, 4, 5, tzinfo=UTC))
    registry = ExtensionRegistry.build(())
    spec = next(
        item
        for item in _job_specs(registry, AppSettings.from_config())
        if item.name == "extension-events"
    )
    run_job(spec)
    first = fresh_db.query_one(
        "SELECT COUNT(*) AS count FROM job_outcomes WHERE job = 'extension-events'"
    )["count"]
    assert first == 1
    run_job(spec)  # same minute window: the claim is already taken
    assert (
        fresh_db.query_one(
            "SELECT COUNT(*) AS count FROM job_outcomes WHERE job = 'extension-events'"
        )["count"]
        == 1
    )


def test_old_pending_outbox_rows_are_pruned(fresh_db):
    """Zero-composition dispatch leaves rows pending on purpose, so on the
    core-only default deployment nothing else finalizes them - retention has
    to reclaim them or the outbox grows without bound."""
    from app import db
    from app.services import retention

    db.execute(
        "INSERT INTO extension_outbox"
        " (event_id, event_type, schema_version, payload, visibility, created_at, status)"
        " VALUES ('ancient', 'skein.task.updated', 1, '{}', 'workspace', '2020-01-01T00:00:00', 'pending')"
    )
    counts = retention.prune()
    assert (
        fresh_db.query_one("SELECT event_id FROM extension_outbox WHERE event_id = 'ancient'")
        is None
    )
    assert counts["extension_outbox"] >= 1


def test_failed_deliveries_record_an_error_outcome(fresh_db, monkeypatch):
    """A night of dead deliveries left /health green: dispatch counts alone
    read as success, so the job declares `partial` and run_job records it as
    an error."""
    from app import db
    from app.extensions import EventContribution
    from app.main import _job_specs
    from app.public.events import EventActor, ResourceReference, _emit_event
    from app.services.jobs import run_job

    def explode(_event, _context):
        raise RuntimeError("subscriber down")

    module = _module(
        events=(
            EventContribution(
                "acme.workplace.events",
                explode,
                ("skein.task.updated",),
                service_identity="acme-sync",
                policy_action="acme.deliver",
                effect="read",
                risk="low",
                max_attempts=1,
            ),
        ),
        service_identities=(
            ServiceIdentityContribution(
                "acme.workplace.sync-identity",
                "acme-sync",
            ),
        ),
    )
    with db.transaction():
        _emit_event(
            "skein.task.updated",
            actor=EventActor(name="probe", kind="service"),
            origin="probe",
            resource=ResourceReference(type="task", id="1"),
        )
    registry = ExtensionRegistry.build((module,))
    spec = next(
        item
        for item in _job_specs(registry, AppSettings.from_config())
        if item.name == "extension-events"
    )
    run_job(spec)
    outcome = fresh_db.query_one(
        "SELECT status FROM job_outcomes WHERE job = 'extension-events' ORDER BY id DESC LIMIT 1"
    )
    assert outcome["status"] == "error"


def test_the_events_job_stays_partial_while_a_delivery_is_open(fresh_db, pin_now):
    """The counts of one run are zero while a failed event waits, and again in
    the minute after it is dead. Read from them, /api/health turns green and
    nobody learns that the event is lost."""
    from app import db
    from app.extensions import EventContribution
    from app.main import _job_specs
    from app.public.events import EventActor, ResourceReference, _emit_event

    def explode(_event, _context):
        raise RuntimeError("subscriber down")

    def registry(**changes):
        return ExtensionRegistry.build(
            (
                _module(
                    events=(
                        EventContribution(
                            "acme.workplace.events",
                            explode,
                            ("skein.task.updated",),
                            service_identity="acme-sync",
                            policy_action="acme.deliver",
                            effect="read",
                            risk="low",
                            max_attempts=3,
                        ),
                    )
                    if not changes
                    else (),
                    service_identities=(
                        ServiceIdentityContribution("acme.workplace.sync-identity", "acme-sync"),
                    ),
                ),
            )
        )

    def events_job(composed):
        return next(
            item
            for item in _job_specs(composed, AppSettings.from_config())
            if item.name == "extension-events"
        )

    start = pin_now(db, datetime(2026, 9, 7, 10, 0, tzinfo=UTC))
    with db.transaction():
        _emit_event(
            "skein.task.updated",
            actor=EventActor(name="probe", kind="service"),
            origin="probe",
            resource=ResourceReference(type="task", id="1"),
        )
    job = events_job(registry())
    zero = {"delivered": 0, "failed": 0, "dead": 0}

    def at(**after):
        pin_now(db, start + timedelta(**after))
        return job.fn()

    assert at(minutes=0)["status"] == "partial"
    assert at(minutes=1)["status"] == "partial"
    assert at(minutes=2) == {**zero, "waiting": 1, "dead_last_day": 0, "status": "partial"}
    assert at(minutes=5)["dead"] == 1
    assert at(minutes=6) == {**zero, "waiting": 0, "dead_last_day": 1, "status": "partial"}
    assert at(hours=23)["status"] == "partial"
    # a package that was removed does not keep the job red
    assert events_job(registry(removed=True)).fn() == zero
    assert at(hours=25) == zero


def test_the_events_job_does_not_drain_before_readiness():
    """catch_up=True ran the whole backlog synchronously before the lifespan
    yielded - a slow subscriber delayed readiness by its full timeout per
    event. The one-minute interval covers boot."""
    from app.main import _job_specs

    registry = ExtensionRegistry.build(())
    spec = next(
        item
        for item in _job_specs(registry, AppSettings.from_config())
        if item.name == "extension-events"
    )
    assert spec.catch_up is False


def test_private_modules_cannot_declare_core_namespace_actions():
    """The capability endpoint exempts skein.* from its catalog refusal, so
    a private module DECLARING an operation there would ride the engine's
    default permit. Policy rules still inspect skein.* - that is how a
    workplace narrows core operations."""
    module = _module(
        jobs=(
            JobContribution(
                "acme.workplace.sync",
                lambda _context: None,
                service_identity="acme-sync",
                policy_action="skein.acme.sync",
                effect="write",
                risk="medium",
            ),
        ),
        service_identities=(
            ServiceIdentityContribution(
                "acme.workplace.sync-identity",
                "acme-sync",
            ),
        ),
    )
    with pytest.raises(ExtensionValidationError, match="core policy actions"):
        ExtensionRegistry.build((module,))


def test_composition_warns_when_no_installed_distribution_names_the_version(caplog, monkeypatch):
    """A tree with no installed wheel guesses its own version from a literal,
    and every module compatibility range is checked against that guess."""
    monkeypatch.setattr("app.main.CORE_VERSION_IS_INSTALLED", False)

    with caplog.at_level("WARNING"):
        create_app()

    assert "no installed skein-agents distribution" in caplog.text


def test_composition_is_quiet_when_the_distribution_names_the_version(caplog, monkeypatch):
    monkeypatch.setattr("app.main.CORE_VERSION_IS_INSTALLED", True)

    with caplog.at_level("WARNING"):
        create_app()

    assert "no installed skein-agents distribution" not in caplog.text
