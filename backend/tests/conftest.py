import asyncio
import atexit
import contextlib
import hashlib
import inspect
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
import traceback

os.environ["SKEIN_DATA_DIR"] = tempfile.mkdtemp(prefix="skein-test-")
os.environ["SKEIN_SCHEDULER"] = "0"
# The suite exercises the X-User doors, so it opts into trusted-header the
# same way scripts/skein.sh does. The SHIPPED default is api-key (fail
# closed) - test_auth_modes.py pins it by booting a fresh process with the
# variable set empty, which this line would otherwise mask.
os.environ["SKEIN_AUTH_MODE"] = "trusted-header"
os.environ["SKEIN_MODEL_PROVIDER"] = "mock"
# The SHIPPED default is gate ON (fail closed, like the auth mode above) -
# test_gate_coverage.py pins that by booting a fresh process. The suite pins
# it off because most direct-write tests exercise the opt-out branch;
# gate-on paths monkeypatch config.AGENT_REVIEW to True.
os.environ["SKEIN_AGENT_REVIEW"] = "0"
os.environ["SKEIN_EMBEDDINGS"] = "0"
# "" and not pop: config's load_dotenv() re-fills an ABSENT var from
# backend/.env, so popping is exactly what would let a dev box's overlay
# leak into the suite. Empty survives load_dotenv and means "no overlay".
os.environ["SKEIN_PLAYBOOKS_DIR"] = ""
os.environ["SKEIN_PERSONAS_DIR"] = ""
# Same reason: a deployment that curates a menu in backend/.env otherwise
# gives every menu-sensitive assertion (agents/status, /health warnings,
# personas.unlisted_model_warnings) a registry the test never wrote.
os.environ["SKEIN_MODELS"] = ""
# The <NAME>_FILE hatch (config._structured) leaks the same way, one step
# worse: a dev box that points SKEIN_MODELS_FILE at a mounted menu turns the
# line above from an empty menu into a FAULT, because setting both forms of
# one setting is refused on purpose. Every structured setting gets BOTH names
# blanked so a future local price, param or MCP document cannot steer the suite.
os.environ["SKEIN_MODELS_FILE"] = ""
os.environ["SKEIN_MODEL_PRICES"] = ""
os.environ["SKEIN_MODEL_PRICES_FILE"] = ""
os.environ["SKEIN_MODEL_PARAMS"] = ""
os.environ["SKEIN_MODEL_PARAMS_FILE"] = ""
os.environ["SKEIN_MCP_SERVERS"] = ""
os.environ["SKEIN_MCP_SERVERS_FILE"] = ""
# Same reason again, and this one bites only in the evening: with the
# deployment's zone in force, db.today() and db.now()[:10] are the same string
# west of UTC only until 20:00 local. A suite that reads the developer's zone
# passes all day and fails after dinner, and CI (UTC, no .env) never sees it.
os.environ["SKEIN_TZ"] = ""
# An explicit mirror is trusted when its directory exists. Blank the developer
# or deployment value so tests write only to their per-test data directory.
os.environ["SKEIN_BACKUP_MIRROR"] = ""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from psycopg import sql as pgsql
from psycopg.conninfo import make_conninfo
from strands.models.model import Model

# one directory per process (each xdist worker and the controller), and
# nothing else removes them: without this, every run leaves them in /tmp
atexit.register(shutil.rmtree, os.environ["SKEIN_DATA_DIR"], ignore_errors=True)

_POSTGRES_MISSING = (
    "SKEIN_DATABASE_URL is not set. Start PostgreSQL with the documented"
    " --stop-timeout 1200 command, then set the test database URL."
)
_POSTGRES_UNAVAILABLE = (
    "PostgreSQL is not ready. Start PostgreSQL or check the configured credentials."
)
_POSTGRES_CAPABILITY = (
    "The PostgreSQL test role cannot create databases. Use a disposable SUPERUSER or CREATEDB role."
)
_TEST_DATABASE = re.compile(
    r"^(?:"
    r"skein_(?:test|scratch)_(\d{14})_[0-9a-f]{12}_[a-z0-9]{1,8}_[0-9a-f]{8}"
    r"|skein_(?:role|app)_(\d{14})_[0-9a-f]{8}"
    r")$"
)
_ORPHAN_AGE = timedelta(hours=24)


def authored_repo_root(start: Path) -> Path:
    # Copied tests live below mutants/, but scripts and docs stay in the authored tree.
    # Use this only for file reads; runtime imports must stay in the copied backend.
    for root in start.resolve().parents:
        if (root / "backend/pyproject.toml").is_file() and (root / "docs/FEATURES.md").is_file():
            return root
    raise FileNotFoundError("The authored repository was not found.")


def _test_database_name(
    kind: str,
    created_at: datetime,
    testrun_uid: str,
    worker_id: str,
    *,
    suffix: str | None = None,
) -> str:
    run = hashlib.sha256(str(testrun_uid).encode()).hexdigest()[:12]
    worker = re.sub(r"[^a-z0-9]", "", worker_id.lower())[:8] or "worker"
    instance = suffix or secrets.token_hex(4)
    return f"skein_{kind}_{created_at.astimezone(UTC):%Y%m%d%H%M%S}_{run}_{worker}_{instance}"


def _test_database_created_at(name: str) -> datetime | None:
    match = _TEST_DATABASE.fullmatch(name)
    if not match:
        return None
    try:
        return datetime.strptime(match[1] or match[2], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def _database_conninfo(base: str, database: str) -> str:
    return make_conninfo(base, dbname=database)


def _drop_test_database(base: str, name: str) -> None:
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(pgsql.SQL("DROP DATABASE IF EXISTS {}").format(pgsql.Identifier(name)))


def _create_test_database(base: str, name: str) -> None:
    try:
        with psycopg.connect(base, autocommit=True) as admin:
            admin.execute(pgsql.SQL("CREATE DATABASE {}").format(pgsql.Identifier(name)))
    except psycopg.errors.DuplicateDatabase:
        # A collision is not ownership. Never delete a database another run
        # created, even though random names make this branch vanishingly rare.
        raise
    except psycopg.Error:
        # CREATE DATABASE commits before CommandComplete. If that response is
        # lost, remove this run's unique name before propagating the fault.
        with contextlib.suppress(psycopg.Error):
            _drop_test_database(base, name)
        raise


def _old_test_databases(connection, *, now: datetime | None = None) -> list[str]:
    """Name old inactive databases; deletion always needs an explicit list.

    A zero-connection read is not an ownership lease: a concurrent worker has
    a gap between CREATE DATABASE and its first pool connection. The age and
    exact-name checks make these useful cleanup candidates, but the preflight
    stops and names them rather than deleting a database selected at runtime.
    """
    cutoff = (now or datetime.now(UTC)) - _ORPHAN_AGE
    rows = connection.execute(
        "SELECT d.datname FROM pg_database d"
        " JOIN pg_roles owner ON owner.oid = d.datdba"
        " WHERE owner.rolname = current_user AND d.datname != current_database()"
        " AND NOT EXISTS ("
        "   SELECT 1 FROM pg_stat_activity active WHERE active.datname = d.datname"
        " ) ORDER BY d.datname"
    ).fetchall()
    return [
        str(name)
        for (name,) in rows
        if (created_at := _test_database_created_at(str(name))) is not None and created_at < cutoff
    ]


def _old_test_roles(connection, *, now: datetime | None = None) -> list[str]:
    cutoff = (now or datetime.now(UTC)) - _ORPHAN_AGE
    rows = connection.execute(
        "SELECT role.rolname FROM pg_roles role"
        " WHERE role.rolname LIKE 'skein_app_%'"
        " AND NOT EXISTS ("
        "   SELECT 1 FROM pg_stat_activity active WHERE active.usename = role.rolname"
        " ) ORDER BY role.rolname"
    ).fetchall()
    return [
        str(name)
        for (name,) in rows
        if (created_at := _test_database_created_at(str(name))) is not None and created_at < cutoff
    ]


def _postgres_preflight(url: str) -> str | None:
    if not url:
        return _POSTGRES_MISSING
    try:
        with psycopg.connect(
            url,
            autocommit=True,
            connect_timeout=3,
        ) as control:
            control.execute("SET statement_timeout = '3s'")
            control.execute("SET lock_timeout = '3s'")
            control.execute("SELECT 1").fetchone()
            flags = control.execute(
                "SELECT rolsuper, rolcreatedb FROM pg_roles WHERE rolname = current_user"
            ).fetchone()
            if not flags or not any(flags):
                return _POSTGRES_CAPABILITY
            resources = [*_old_test_databases(control), *_old_test_roles(control)]
            if resources:
                return (
                    "Old inactive pytest resources were found. Delete these exact names,"
                    " then run the tests again: " + ", ".join(resources)
                )
    except psycopg.Error:
        return _POSTGRES_UNAVAILABLE
    return None


@pytest.fixture(autouse=True)
def _reset_ratelimit():
    from app import ratelimit

    ratelimit.reset_memory()
    yield
    ratelimit.reset_memory()


@pytest.fixture(autouse=True)
def _core_policy_engine():
    """Unit tests dispatch stock tools without an application entry point.

    Production entry points install the composed engine, and
    current_policy_engine() fails closed without one. Install the
    core-rules-only engine here so a direct tool call keeps the exact
    pre-composition behavior. A test that composes workplace rules
    installs its own engine on top with its own token."""
    from app.extensions.policy import (
        PolicyEngine,
        reset_policy_engine,
        set_policy_engine,
    )

    token = set_policy_engine(PolicyEngine())
    yield
    reset_policy_engine(token)


@pytest.fixture(autouse=True)
def _reset_telemetry_buffers(monkeypatch):
    """Process-local perf state must not cross test databases: a detect()
    timestamp from one test would let hint() skip detection against the next
    test's fresh db, and a buffered tool_usage count would land in the wrong
    database (or never land - tests assert counts right after record_use, so
    the 30s buffer is zeroed to flush per call). Receipts too: a box left
    set by one test's chat turn collects a later test's gate writes in the
    same worker, and whichever test drains next fails on the leftovers. The
    consult budget is the same shape: a SPENT box left by one turn refuses
    every later consult in that worker, before the sub-agent is even built."""
    from app.agents import identity, receipts
    from app.services import adoption, fieldguide

    adoption.reset()
    fieldguide.reset()
    receipts.reset()
    identity.reset_consults()
    monkeypatch.setattr(adoption, "FLUSH_SECONDS", 0.0)
    yield
    adoption.reset()
    fieldguide.reset()
    receipts.reset()
    identity.reset_consults()


# Filled by _worker_db; read by fresh_db.
_BASELINE_TABLES: set[str] = set()


@pytest.fixture(scope="session")
def _worker_db(worker_id, testrun_uid):
    """One migrated database per xdist worker, reused by every test in it.

    A database PER TEST would be correct and far too slow: CREATE DATABASE ...
    TEMPLATE costs ~100 ms, and 2000 of them is minutes. Per worker,
    migrations run once and fresh_db truncates between tests instead - which
    keeps real COMMIT semantics, unlike wrapping each test in a transaction
    that never commits (db.on_commit callbacks would then never fire).
    """
    from app import config, db

    base = config.DATABASE_URL
    if error := _postgres_preflight(base):
        # mutmut counts exit 1 as a kill even when no tests ran. Exit 35 stays suspicious.
        pytest.exit(error, returncode=35)
    previous_error = config.DATABASE_ERROR
    previous_env = os.environ.get("SKEIN_DATABASE_URL")
    name = _test_database_name("test", datetime.now(UTC), testrun_uid, worker_id)
    # A random name must never exist already. Pre-dropping turns a rare
    # collision into deletion of another concurrent test run.
    _create_test_database(base, name)
    try:
        url = _database_conninfo(base, name)
        config.DATABASE_URL, config.DATABASE_ERROR = url, ""
        # The ENV too, not just the module attribute: several tests reload
        # app.config to exercise a boot-time fault, and a reload re-reads
        # SKEIN_DATABASE_URL - pointing the worker back at the developer's own
        # database, where init_db then re-applies the baseline over a live schema.
        os.environ["SKEIN_DATABASE_URL"] = url
        db.close_pool()
        db.init_db()
        # The exact shape init_db produces. fresh_db drops anything a test adds on
        # top, so a test that creates a table (scope's `probe`) cannot collide with
        # the next test in the same worker.
        _BASELINE_TABLES.clear()
        _BASELINE_TABLES.update(
            r["t"]
            for r in db.query(
                "SELECT table_name AS t FROM information_schema.tables"
                " WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
            )
        )
        yield url
    finally:
        # Setup failures happen before pytest registers generator teardown, so
        # cleanup must enclose migrations and baseline discovery as well as yield.
        db.close_pool()
        try:
            # Keep config pointed at the disposable database through DROP. A
            # late daemon then makes DROP fail instead of writing into the base.
            _drop_test_database(base, name)
        finally:
            # DROP can expose a late daemon that reopened the disposable pool.
            # Close that pool before restoring the base connection settings.
            db.close_pool()
            config.DATABASE_URL, config.DATABASE_ERROR = base, previous_error
            if previous_env is None:
                os.environ.pop("SKEIN_DATABASE_URL", None)
            else:
                os.environ["SKEIN_DATABASE_URL"] = previous_env


# A TRUNCATE rewrites the files of each table, and that was most of the suite's
# set-up time. A test fills only a few tables. The replica role skips the
# foreign keys and the ledger's guards. The sequences restart because tests
# assert on ids ("task #1").
_EMPTY_USED_TABLES = """
DO $reset$ DECLARE r record; used boolean; BEGIN
  SET LOCAL session_replication_role = replica;
  FOR r IN SELECT format('%I.%I', schemaname, tablename) AS name FROM pg_tables
           WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
             AND tablename <> 'schema_version' LOOP
    EXECUTE 'SELECT EXISTS (SELECT 1 FROM ' || r.name || ')' INTO used;
    IF used THEN EXECUTE 'DELETE FROM ' || r.name; END IF;
  END LOOP;
  FOR r IN SELECT format('%I.%I', schemaname, sequencename) AS name, start_value
           FROM pg_sequences WHERE last_value IS NOT NULL LOOP
    PERFORM setval(r.name, r.start_value, false);
  END LOOP;
END $reset$"""


def _empty_every_table(db):
    with db.pool().connection() as conn:
        if conn.execute("SELECT current_setting('is_superuser') AS su").fetchone()["su"] == "on":
            conn.execute(_EMPTY_USED_TABLES)
            return
        # A role with only CREATEDB cannot set the replica role. One statement,
        # so foreign keys never order it.
        names = conn.execute(
            "SELECT string_agg(format('%I.%I', schemaname, tablename), ', ') AS t FROM pg_tables"
            " WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"
            "   AND tablename <> 'schema_version'"
        ).fetchone()["t"]
        conn.execute(f"TRUNCATE {names} RESTART IDENTITY CASCADE")


# Part of a call chain -> why it can wait for the database on the event loop.
_LOOP_EXCEPTIONS = {
    "main.py:lifespan": "the boot and the shutdown serve no request",
    "chat.py:_close_turn": "a stopped stream cannot await, and the answer is lost",
    "chat.py:_release_turn": "the same stopped stream, and the lock would stay held",
    "chat.py:_run_member > usage.py": "a stopped member cannot await, and the spend is lost",
    "team_agent.py:_record_spend_sync": "the same for a consult whose generator is closed",
    ":execute_reviewed_": "routes/api.py gives an approval a loop of its own",
    "readiness.py:database_ready": "it waits 10 ms at most, and busy workers must not fail it",
}


@pytest.fixture(scope="session", autouse=True)
def _loop_queries():
    """The database calls that application code makes on an event loop, as call
    chains. A call by a coroutine of a test is not such a call.
    It sees db.pool() only: not a query on a transaction that is already open,
    and no other blocking call."""
    from app import db

    real, seen = db.pool, SimpleNamespace(faults=[], excused=[])

    def pool():
        with contextlib.suppress(RuntimeError):
            asyncio.get_running_loop()
            stack = [f for f, _ in traceback.walk_stack(sys._getframe(1))]
            on_loop = inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR
            caller = next((f for f in stack if f.f_code.co_flags & on_loop), None)
            of_a_test = caller is not None and "/tests/" in caller.f_code.co_filename
            # asyncio.run() by application code is a loop of its own on a worker
            # thread, and no chat stream is on it.
            files = [f.f_code.co_filename for f in stack]
            run = next((i for i, f in enumerate(files) if f.endswith("asyncio/runners.py")), None)
            own_loop = run is not None and any("/app/" in f for f in files[run:])
            chain = " > ".join(
                f"{Path(f.f_code.co_filename).name}:{f.f_code.co_name}"
                for f in reversed(stack)
                if "/app/" in f.f_code.co_filename
            )
            if not (of_a_test or own_loop):
                excused = any(part in chain for part in _LOOP_EXCEPTIONS)
                (seen.excused if excused else seen.faults).append(chain)
        return real()

    db.pool = pool
    yield seen
    db.pool = real


@pytest.fixture(autouse=True)
def _no_database_call_on_the_event_loop(_loop_queries):
    """One loop carries every open chat stream, so a wait for a connection there
    stops them all. Collected and not raised: the chat turns an exception into
    an answer."""
    _loop_queries.faults.clear()
    yield
    faults = _loop_queries.faults
    assert faults == [], "use run_in_threadpool, or name the exception in conftest.py"


@pytest.fixture()
def fresh_db(tmp_path, monkeypatch, _worker_db):
    from app import config, db
    from app.services import leases

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    # A client that exits stops the process's leases, and no later test in the
    # worker can then claim work without a start of its own.
    leases._stop = threading.Event()
    # SESSIONS_DIR is derived from DATA_DIR at import - left unpatched, session
    # files persist across tests within a worker while the DB resets, and a
    # test that restores a reused thread id reads a previous test's session
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "sessions")
    _empty_every_table(db)
    # 008_activity_chain_guards.sql records the existing unchained count once. The reset removes
    # that migration-owned mark, so restore the empty post-migration state. A
    # verifier must never recreate it from rows that arrived later.
    db.execute(
        "INSERT INTO app_settings (key, value, updated_at) VALUES (?, '0', ?)",
        ("activity_chain_legacy", db.now()),
    )
    extra = [
        r["t"]
        for r in db.query(
            "SELECT quote_ident(table_name) AS t, table_name AS raw"
            " FROM information_schema.tables"
            " WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
        if r["t"].strip('"') not in _BASELINE_TABLES
    ]
    for name in extra:
        db.execute(f"DROP TABLE IF EXISTS {name} CASCADE")
    # Extension and private schemas are DROPPED, not truncated: their tables
    # are created by the test itself (store.migrate, private_notes._ready), so
    # truncating rows leaves the table behind and the next test's CREATE hits
    # "already exists". Dropping returns the database to the shape init_db
    # left it in.
    owned = db.query(
        "SELECT quote_ident(schema_name) AS s FROM information_schema.schemata"
        " WHERE schema_name LIKE 'ext\\_%' OR schema_name = ?",
        (config.PRIVATE_SCHEMA,),
    )
    for row in owned:
        db.execute(f"DROP SCHEMA IF EXISTS {row['s']} CASCADE")
    from app.services import private_notes

    private_notes._schema_ready = False
    yield db


@pytest.fixture()
def scratch_db(worker_id, testrun_uid, _worker_db):
    """A throwaway database of this test's own, for tests that MUTATE schema.

    fresh_db shares one database per worker and only truncates rows, so a test
    that deletes a schema_version row or applies a staged migration corrupts
    every test that follows it in that worker.
    """
    from app import config, db

    name = _test_database_name("scratch", datetime.now(UTC), testrun_uid, worker_id)
    _create_test_database(_worker_db, name)
    previous = config.DATABASE_URL
    previous_env = os.environ.get("SKEIN_DATABASE_URL")
    try:
        config.DATABASE_URL = _database_conninfo(_worker_db, name)
        os.environ["SKEIN_DATABASE_URL"] = config.DATABASE_URL  # reloads, as in _worker_db
        db.close_pool()
        # INSIDE the try: a failure here would otherwise leave config and the
        # environment pointed at a scratch database that is never dropped, and
        # every later test in this worker would run against it.
        db.init_db()
        from app.services import private_notes

        private_notes._schema_ready = False
        yield db
    finally:
        from app.services import private_notes

        private_notes._schema_ready = False
        db.close_pool()
        try:
            _drop_test_database(_worker_db, name)
        finally:
            db.close_pool()
            config.DATABASE_URL = previous
            if previous_env is None:
                os.environ.pop("SKEIN_DATABASE_URL", None)
            else:
                os.environ["SKEIN_DATABASE_URL"] = previous_env


@pytest.fixture()
def client(fresh_db):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import shared_chat_agents

    with TestClient(app, headers={"X-User": "tester"}) as c:
        yield c
        # Wait before TestClient exits its lifespan and closes db.pool. Timed-out
        # inner turns keep their drain wrappers active until the execution lease
        # is released, so this covers both coordinator and model threads.
        assert shared_chat_agents.wait_for_idle(), "shared-chat agent worker did not stop"


@contextlib.contextmanager
def _turn(name: str, *, strong: bool = True, shared_chat: bool = False):
    """A requester's turn as a door sets it (routes/chat.py, mcp_server.py,
    services/shared_chat_agents.py): the name, the READ Viewer, and the
    policy subject that carries the credential's strength. The gate reads
    strength from the subject alone (agents/identity.py::strong_requester),
    so a test that sets a strong Viewer without it simulates a weak caller.
    A shared chat also forces review. Its audience policy wrapper
    (shared_chat_agents._AudiencePolicy) is not reproduced: a test that
    depends on it runs the real worker."""
    from app.agents import identity
    from app.extensions.policy import PolicySubject, reset_policy_subject, set_policy_subject
    from app.services import scope

    viewer = scope.NOBODY if shared_chat else scope.Viewer(name, strong)
    tokens = (
        identity.set_requester_identity(name),
        identity.set_requester_viewer(viewer),
        set_policy_subject(PolicySubject(name, strong=strong)),
    )
    previous = identity.workspace_only_tools()
    identity.set_workspace_only_tools(shared_chat)
    # a shared chat's writes are always proposals (shared_chat_agents.py),
    # whatever SKEIN_AGENT_REVIEW says
    previous_review = identity.force_review()
    identity.set_force_review(previous_review or shared_chat)
    try:
        yield
    finally:
        identity.set_force_review(previous_review)
        identity.set_workspace_only_tools(previous)
        reset_policy_subject(tokens[2])
        identity.reset_requester_viewer(tokens[1])
        identity.reset_requester_identity(tokens[0])


@pytest.fixture
def pinned_window(monkeypatch):
    """Hold the shared rate caps (ratelimit.SHARED) in one counting window.

    They count in fixed one-minute windows keyed on the clock
    (ratelimit._window). A test that counts up to a cap and crosses a minute
    boundary on the way starts over at 1 in the new window, and the request
    it expected to be refused passes. A loaded full-suite run makes the
    crossing likely: test_forge.py's meter test failed that way."""
    from app import ratelimit

    pinned = ratelimit._window()
    monkeypatch.setattr(ratelimit, "_window", lambda: pinned)
    return pinned


@pytest.fixture
def pinned_clock(monkeypatch):
    """Hold db.now() and db.today() at one instant.

    Every surface a person reads as "today" (spent_today, the stale-work
    cutoff, the standup chain, the daily backup claim, the rolling windows)
    reads db.today() when it runs. A test that computes the same day up
    front disagrees with it across a midnight, and a row it filed as today
    reads as yesterday. The test derives its dates from the value returned
    here, and the service reads the same one."""
    from app import config, db

    at = datetime.fromisoformat(db.now())
    monkeypatch.setattr(db, "now", lambda: at.isoformat(timespec="seconds"))
    monkeypatch.setattr(db, "today", lambda: at.astimezone(config.TZ).date())
    return at


@pytest.fixture
def set_app_state():
    """Replace one value on `app.state` for a test, then put the old one back.

    monkeypatch.setattr cannot do this. Starlette keeps the values in an inner
    dict, and pytest 9.2 restores an instance attribute from the instance
    `__dict__`, where it finds nothing and deletes the attribute. `main.app`
    is one object for the whole worker, so every later test that starts it
    fails on a missing `skein_registry` or `skein_settings`."""
    saved: list = []

    def set_state(app, name, value):
        saved.append((app, name, getattr(app.state, name)))
        setattr(app.state, name, value)

    yield set_state
    for app, name, old in reversed(saved):
        setattr(app.state, name, old)


@pytest.fixture
def pin_now(monkeypatch):
    """Freeze `datetime.now` inside one module that reads the clock directly
    rather than through db.now(): services/jobs.py keys a firing on it, and
    services/erasure.py::_due_before starts the UTC day. pinned_clock does not
    reach them. Returns the instant, so the test derives its own stamps from
    it."""

    def pin(module, at=None):
        at = at or datetime.now(UTC)

        class Pinned(datetime):
            @classmethod
            def now(cls, tz=None):
                return at.astimezone(tz) if tz else at.replace(tzinfo=None)

        monkeypatch.setattr(module, "datetime", Pinned)
        return at

    return pin


def _strong(client=None, name="tester"):
    from app.services.api_keys import create_key

    return {"Authorization": f"Bearer {create_key(name, 'r')['key']}"}


def _unread_for(fresh_db, user, like):
    return fresh_db.query_one(
        'SELECT * FROM notifications WHERE "user" = ? AND message LIKE ? AND read_at IS NULL',
        (user, like),
    )


def _delegated_task(fresh_db, title="probe"):
    from app.services import delegation, users, work

    users.ensure_user("mira")
    users.ensure_user("scout", kind="agent")
    t = work.create_task(title=title, actor="mira")
    delegation.delegate_task(t["id"], "scout", "mira", actor="mira")
    return t["id"]


def _ago(days: float) -> str:
    from datetime import datetime, timedelta

    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")


class _SpendingModel(Model):
    """A strands model that answers `text` and reports the usage a real
    provider sends in its metadata event."""

    def __init__(self, model_id="fake", text="the answer", tokens=(900, 40)):
        self.config = {"model_id": model_id}
        self.text, self.tokens = text, tokens

    def get_config(self):
        return self.config

    def update_config(self, **kwargs):
        self.config.update(kwargs)

    def structured_output(self, *_args, **_kwargs):
        raise NotImplementedError

    async def stream(self, *_args, **_kwargs):
        yield {"messageStart": {"role": "assistant"}}
        yield {"contentBlockDelta": {"delta": {"text": self.text}}}
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "end_turn"}}
        yield {
            "metadata": {
                "usage": {
                    "inputTokens": self.tokens[0],
                    "outputTokens": self.tokens[1],
                    "totalTokens": sum(self.tokens),
                },
                "metrics": {"latencyMs": 1},
            }
        }


def wait_for_lock_waiter():
    """Return when a session in this database waits for an advisory lock. "No
    result after half a second" is also true of a thread that did not start."""
    from app import db

    deadline = time.monotonic() + 10
    while not db.query(
        "SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND database ="
        " (SELECT oid FROM pg_database WHERE datname = current_database())"
    ):
        assert time.monotonic() < deadline, "nothing waits for the lock"
        time.sleep(0.02)
