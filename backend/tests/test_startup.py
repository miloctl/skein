"""What the server does before its first request and after its last one
(app/main.py::lifespan)."""

import logging
from dataclasses import replace
from inspect import signature

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config, db, main
from app.extensions import AppSettings


def _boot(**settings):
    return TestClient(main.create_app(replace(AppSettings.from_config(), **settings)))


def test_bad_content_stops_the_boot(fresh_db, monkeypatch):
    """Otherwise the first person who opens the page finds it."""
    from app.services import fieldguide, playbooks

    def broken():
        raise ValueError("bad knot")

    with monkeypatch.context() as m:
        m.setattr(fieldguide, "registry", broken)
        with pytest.raises(ValueError, match="bad knot"), _boot():
            pass
    monkeypatch.setattr(playbooks, "validate_startup", lambda _names: ["strict.yaml: bad"])
    with pytest.raises(RuntimeError, match="invalid playbook content: strict"), _boot():
        pass


def test_an_old_person_named_agent_does_not_stop_the_boot(fresh_db, caplog):
    """The rename route repairs the row, and it needs a running server."""
    fresh_db.execute("DELETE FROM users WHERE name = 'agent'")
    fresh_db.execute(
        "INSERT INTO users (name, kind, created_at) VALUES ('Agent', 'human', ?)", (db.now(),)
    )
    with _boot() as client:
        assert client.get("/health").status_code == 200
    assert "the built-in 'agent' identity is unavailable" in caplog.text
    assert "roster row 'Agent' holds a name reserved for the system" in caplog.text


def test_the_boot_log_names_what_a_response_must_not(fresh_db, monkeypatch, caplog):
    """/health is open, so it gives the fault without the rejected value."""
    monkeypatch.setattr(config, "TZ_REJECTED", "Mars/Olympus")
    monkeypatch.setattr(config, "TZ_ERROR", "SKEIN_TZ names a time zone with no data.")
    broken = {"auth_mode": "typed-secret", "auth_error": "SKEIN_AUTH_MODE is not a known mode."}
    with _boot(**broken) as client:
        assert "typed-secret" not in client.get("/health").text
        assert "typed-secret" not in client.get("/api/tasks").text
    assert "Mars/Olympus" in caplog.text and "typed-secret" in caplog.text


def test_the_running_version_is_in_the_log_and_behind_the_perimeter(fresh_db, monkeypatch, caplog):
    """A new tag with the old digest keeps the old image, and only the version
    shows it. A migration that stops the boot must not hide it either."""
    from app.extensions.contracts import SKEIN_CORE_VERSION

    line = f"Skein {SKEIN_CORE_VERSION} starts"
    caplog.set_level(logging.INFO)
    with _boot() as client:
        body = client.get("/api/health", headers={"X-User": "mira"}).json()
        assert body["version"] == SKEIN_CORE_VERSION
    assert caplog.messages.count(line) == 1

    caplog.clear()

    def broken():
        raise RuntimeError("bad migration")

    monkeypatch.setattr(db, "init_db", broken)
    with pytest.raises(RuntimeError, match="bad migration"), _boot():
        pass
    assert line in caplog.messages


def test_the_boot_warns_about_a_setting_that_does_not_do_what_it_says(fresh_db, caplog):
    caplog.set_level(logging.WARNING)
    with _boot(auth_mode="api-key", auth_error="", api_token="shared", mcp_user="newcomer"):
        pass
    assert "SKEIN_API_TOKEN has no effect with SKEIN_AUTH_MODE=api-key" in caplog.text
    assert "reserved 'newcomer' as an AGENT identity" in caplog.text


def test_catch_up_jobs_wait_for_telemetry_and_run_before_recovery(fresh_db, monkeypatch):
    """The tracer reads its redaction setting at the first agent, so a job
    that builds one earlier exports whole conversations. Queue recovery needs
    the rest of the composition."""
    from app.agents import session_store
    from app.services import leases
    from app.services.jobs import JobSpec

    order = []
    every = {"trigger": "interval", "hours": 24}
    job = JobSpec("probe", lambda: order.append(("job", leases._recovery)), every, catch_up=True)
    monkeypatch.setattr(main, "_job_specs", lambda *_: (job,))
    monkeypatch.setattr(main, "setup_telemetry", lambda: order.append("telemetry"))
    monkeypatch.setattr(session_store, "import_file_sessions", lambda: order.append("import"))
    with _boot(scheduler_enabled=True):
        assert order == ["import", "telemetry", ("job", False)]
        assert leases._recovery is True


def test_the_boot_applies_the_stored_pool_sizes(fresh_db, monkeypatch):
    import asyncio

    from anyio.to_thread import current_default_thread_limiter

    from app.services import tuning

    async def sizes():
        tools = asyncio.get_running_loop()._default_executor
        return current_default_thread_limiter().total_tokens, tools._max_workers

    # the sizes that create_app was given, when nobody stored one
    with _boot(thread_pool=9, tool_threads=6) as client:
        assert client.portal.call(sizes) == (9, 6)
    tuning.set_tunable("thread_pool", 21, actor="ops")
    tuning.set_tunable("tool_threads", 5, actor="ops")
    with _boot(thread_pool=9) as client:
        assert client.portal.call(sizes) == (21, 5)
        # one connection for each thread that can hold one, and four more
        assert db.pool().max_size == 21 + 5 + 4

    def unreadable(_name):
        raise RuntimeError("the settings table is gone")

    monkeypatch.setattr(tuning, "override_of", unreadable)
    with _boot(thread_pool=9, tool_threads=6) as client:
        assert client.portal.call(sizes) == (9, 6)


@pytest.mark.parametrize(
    "step", ["recovery", "scheduler", "mcp", "wakes", "chats", "lease", "adoption"]
)
def test_a_shutdown_step_that_fails_does_not_skip_the_others(fresh_db, monkeypatch, step):
    from app.agents import mcp_tools
    from app.services import adoption, agent_wakeups, leases, shared_chat_agents

    done = []
    close = db.close_pool
    monkeypatch.setattr(adoption, "flush", lambda: done.append("flush"))
    monkeypatch.setattr(db, "close_pool", lambda: (done.append("close"), close()))

    def broken(*_args, **_kwargs):
        raise RuntimeError("this step failed")

    class Scheduler:
        shutdown = broken

    if step == "scheduler":
        monkeypatch.setattr(main, "_start_scheduler", lambda *_: Scheduler())
    with _boot(scheduler_enabled=step == "scheduler"):
        assert db._pool is not None
        stop = leases.stop
        target = {
            "recovery": (leases, "disable_recovery"),
            "mcp": (mcp_tools, "shutdown_mcp"),
            "wakes": (agent_wakeups, "shutdown"),
            "chats": (shared_chat_agents, "shutdown"),
            "lease": (leases, "stop"),
            "adoption": (adoption, "flush"),
        }.get(step)
        if target:
            monkeypatch.setattr(*target, broken)
    if step == "lease":
        stop()
    # after a failed drain a worker can still run, so the pool stays open
    expected = {"adoption": ["close"], "wakes": ["flush"], "chats": ["flush"]}
    assert done == expected.get(step, ["flush", "close"])


@pytest.mark.parametrize("worker", ["agent_wakeups", "shared_chat_agents"])
def test_the_pool_stays_open_for_a_worker_that_did_not_stop(fresh_db, monkeypatch, worker):
    """A late thread that finds the pool closed opens a new one, which nothing
    closes."""
    import importlib

    module = importlib.import_module(f"app.services.{worker}")
    with _boot():
        monkeypatch.setattr(module, "shutdown", lambda: False)
    assert db._pool is not None


def test_two_boots_add_one_access_log_filter(fresh_db):
    for _ in range(2):
        with _boot():
            pass
    filters = logging.getLogger("uvicorn.access").filters
    assert sum(isinstance(f, main.AccessLogWithoutQuery) for f in filters) == 1


def test_the_frameworks_own_telemetry_is_off():
    """From 0.142, FastAPI exports request URLs, search terms included, when
    an OTLP endpoint is set. app/telemetry.py sets one for the redacted
    traces."""
    app = main.create_app(AppSettings.from_config())
    # absent before 0.142
    assert hasattr(app, "_telemetry") == ("telemetry" in signature(FastAPI.__init__).parameters)
    settings = getattr(app, "_telemetry", {})
    on = [k for k in ("auto_configure", "tracing", "metrics", "logs") if settings.get(k)]
    assert on == []


def test_health_carries_the_standing_faults(client, monkeypatch):
    """No other page shows them, and nobody opens the boot log again."""
    monkeypatch.setattr(db, "privilege_warnings", lambda: ["a superuser"])
    monkeypatch.setattr(config, "menu_warnings", lambda: ["not in the menu"])
    faults = client.get("/api/health").json()
    assert faults["database_warnings"] == ["a superuser"]
    assert "not in the menu" in faults["model_warnings"]
    assert "trusted-header" in faults["auth_warnings"][0]
