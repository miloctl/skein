"""The ambient-connection transaction context manager: rollback, nesting, and the compound services that depend on it being atomic."""

import threading
from decimal import Decimal

import pytest


@pytest.mark.parametrize("phase", ["acquire", "unlock"])
def test_session_lock_discards_an_uncertain_connection(fresh_db, monkeypatch, phase):
    import psycopg

    from app import config, db

    execute = psycopg.Connection.execute
    uncertain = []

    def interrupted(conn, sql, *args, **kwargs):
        marker = "pg_try_advisory_lock(" if phase == "acquire" else "pg_advisory_unlock("
        if isinstance(sql, str) and marker in sql:
            uncertain.append(conn)
            if phase == "acquire":
                execute(conn, sql, *args, **kwargs).fetchone()
            execute(conn, "SET statement_timeout = '1ms'")
            try:
                return execute(conn, "SELECT pg_sleep(0.1)")
            finally:
                execute(conn, "SET statement_timeout = 0")
        return execute(conn, sql, *args, **kwargs)

    monkeypatch.setattr(psycopg.Connection, "execute", interrupted)
    try:
        with (
            pytest.raises(psycopg.errors.QueryCanceled),
            db.session_lock(db.LOCK_JOB, "interrupted-lock", wait_seconds=0),
        ):
            pass
        with psycopg.connect(config.DATABASE_URL, autocommit=True) as other:
            key = f"{db.LOCK_JOB}:interrupted-lock"
            held = execute(
                other, f"SELECT pg_try_advisory_lock({db._DB_KEY}, hashtext(%s))", (key,)
            ).fetchone()[0]
            assert held, "a pooled connection still holds the interrupted session lock"
            execute(other, f"SELECT pg_advisory_unlock({db._DB_KEY}, hashtext(%s))", (key,))
        assert uncertain[0].closed
    finally:
        for conn in uncertain:
            conn.close()


def test_a_lock_timeout_surfaces_as_load_not_as_a_rollback_failure(fresh_db):
    """A statement that gives up waiting for a row lock must raise the LOCK
    error, classified as load.

    The error the caller sees names the contention, and a failure in the
    cleanup path must not REPLACE it. db.BUSY_ERRORS classes it as load so
    main.py answers 503 rather than 500."""
    import psycopg

    from app import db

    db.execute(
        "INSERT INTO job_runs (job, run_key, created_at) VALUES (?, ?, ?)",
        ("lockme", "k", db.now()),
    )
    holding, release = threading.Event(), threading.Event()

    def hold_the_row():
        with db.transaction():
            db.query("SELECT job FROM job_runs WHERE job = ? FOR UPDATE", ("lockme",))
            holding.set()
            release.wait(10)

    holder = threading.Thread(target=hold_the_row)
    holder.start()
    try:
        assert holding.wait(5), "the holder thread never took the row lock"
        with pytest.raises(psycopg.errors.LockNotAvailable) as exc, db.transaction():
            db.execute("SET LOCAL lock_timeout = '50ms'")
            db.query("SELECT job FROM job_runs WHERE job = ? FOR UPDATE", ("lockme",))
        assert "lock" in str(exc.value).lower()
        assert isinstance(exc.value, db.BUSY_ERRORS)
    finally:
        release.set()
        holder.join(10)


def test_every_database_busy_class_is_json_503(client, monkeypatch):
    from psycopg import errors
    from psycopg_pool import PoolTimeout

    from app import db
    from app.services import capture

    # named here, or a class that leaves db.BUSY_ERRORS leaves this test too
    for error_type in (
        db.ResourceBusy,
        errors.TransactionRollback,
        errors.SerializationFailure,
        errors.DeadlockDetected,
        errors.LockNotAvailable,
        PoolTimeout,
    ):

        def busy(*_args, _error=error_type, **_kwargs):
            raise _error("busy")

        monkeypatch.setattr(capture, "capture", busy)
        response = client.post("/api/capture", json={"text": "note: probe"})
        assert response.status_code == 503
        assert response.headers["retry-after"] == "5"
        assert response.headers["content-type"].startswith("application/json")
        assert response.json() == {
            "detail": "The database is busy. Wait 5 seconds, then send the request again."
        }


def test_schema_existence_read_holds_the_schema_name_lock(fresh_db):
    schema = "schema_lock_probe"
    holding = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    errors = []

    def holder():
        with fresh_db.transaction():
            fresh_db.name_lock(fresh_db.LOCK_SCHEMA, schema)
            holding.set()
            release.wait(3)

    def creator():
        try:
            fresh_db.ensure_owned_schema(schema)
        except Exception as exc:
            errors.append(exc)
        finally:
            finished.set()

    first = threading.Thread(target=holder)
    second = threading.Thread(target=creator)
    first.start()
    assert holding.wait(3)
    second.start()
    assert not finished.wait(0.1), "schema creation did not wait for its name lock"
    release.set()
    first.join(3)
    second.join(3)
    try:
        assert errors == []
        assert fresh_db.query_one(
            "SELECT schema_name FROM information_schema.schemata WHERE schema_name = ?",
            (schema,),
        ) == {"schema_name": schema}
    finally:
        fresh_db.execute("DROP SCHEMA IF EXISTS schema_lock_probe CASCADE")


def test_wrong_schema_owner_is_server_state(fresh_db):
    schema = "wrong_owner_probe"
    fresh_db.execute("CREATE SCHEMA wrong_owner_probe")
    try:
        fresh_db.execute("ALTER SCHEMA wrong_owner_probe OWNER TO pg_database_owner")
        with pytest.raises(RuntimeError, match="not owned"):
            fresh_db.ensure_owned_schema(schema)
    finally:
        fresh_db.execute("DROP SCHEMA IF EXISTS wrong_owner_probe CASCADE")


def test_transaction_rolls_back_all_writes(fresh_db):
    from app import db

    with pytest.raises(RuntimeError), db.transaction():
        db.execute(
            "INSERT INTO notes (topic, content, author, origin, created_by, created_at)"
            " VALUES ('t', 'c', 'a', 'human', 'a', ?)",
            (db.now(),),
        )
        raise RuntimeError("boom")
    assert db.query("SELECT * FROM notes") == []


def test_transaction_commits_and_nests(fresh_db):
    from app import db

    with db.transaction():
        db.execute(
            "INSERT INTO notes (topic, content, author, origin, created_by, created_at)"
            " VALUES ('t', 'c', 'a', 'human', 'a', ?)",
            (db.now(),),
        )
        with db.transaction():  # joins the outer transaction
            assert db.query_row("SELECT COUNT(*) AS n FROM notes")["n"] == 1
    assert db.query_row("SELECT COUNT(*) AS n FROM notes")["n"] == 1


def test_read_transaction_holds_one_snapshot(fresh_db):
    """Every read in the block sees the same instant.

    REPEATABLE READ, not the engine default: under READ COMMITTED each
    statement takes a fresh snapshot, so a commit landing mid-block makes two
    counts that must agree disagree. Pinned by behaviour rather than by the
    SQL emitted, because the isolation level is the contract and the statement
    that sets it is not."""
    from app import db

    def insert_and_commit():
        db.execute(
            "INSERT INTO job_runs (job, run_key, created_at) VALUES (?, ?, ?)",
            ("snapshot", "k", db.now()),
        )

    with db.read_transaction():
        before = db.query_row("SELECT COUNT(*) AS n FROM job_runs")["n"]
        writer = threading.Thread(target=insert_and_commit)
        writer.start()
        writer.join(5)
        after = db.query_row("SELECT COUNT(*) AS n FROM job_runs")["n"]
    assert before == after, "a committed write leaked into an open read snapshot"
    # and the row really was committed - the snapshot hid it, nothing dropped it
    assert db.query_row("SELECT COUNT(*) AS n FROM job_runs")["n"] == before + 1


def test_playbook_instantiate_is_atomic(fresh_db, monkeypatch):
    from app.services import engagements, playbooks, schedule, users

    users.ensure_user("ava")

    def explode(**kwargs):
        raise RuntimeError("ritual scheduling failed")

    monkeypatch.setattr(schedule, "schedule_event", explode)
    with pytest.raises(RuntimeError):
        playbooks.instantiate("prototype", "Doomed Launch", lead="ava", actor="tester")
    assert engagements.list_engagements() == []
    assert fresh_db.query("SELECT * FROM milestones") == []
    assert fresh_db.query("SELECT * FROM search_index") == []


def test_on_commit_defers_until_commit_and_drops_on_rollback(fresh_db):
    from app import db

    ran: list[str] = []
    # no ambient transaction: the caller is told to run the work inline
    assert db.on_commit(lambda: ran.append("inline")) is False

    with db.transaction():
        assert db.on_commit(lambda: ran.append("committed")) is True
        assert ran == []  # deferred: nothing runs before COMMIT
    assert ran == ["committed"]

    with pytest.raises(RuntimeError), db.transaction():
        db.on_commit(lambda: ran.append("rolled back"))
        raise RuntimeError("boom")
    assert ran == ["committed"]


def test_on_commit_isolates_a_raising_callback(fresh_db):
    from app import db

    def boom():
        raise RuntimeError("callback failure")

    ran: list[str] = []
    # the write committed, so the caller must see no exception and the
    # callbacks queued after the raising one must still run
    with db.transaction():
        db.on_commit(boom)
        db.on_commit(lambda: ran.append("after"))
    assert ran == ["after"]


def test_savepoint_rollback_discards_only_its_deferred_callbacks(fresh_db):
    from app import db

    ran: list[str] = []
    with db.transaction():
        db.on_commit(lambda: ran.append("before"))
        with pytest.raises(RuntimeError), db.savepoint():
            db.on_commit(lambda: ran.append("rolled-back apply"))
            raise RuntimeError("apply failed")
        db.on_commit(lambda: ran.append("after"))

    assert ran == ["before", "after"]


def test_on_rollback_runs_after_rollback_in_reverse_order(fresh_db):
    from app import db

    ran: list[str] = []
    assert db.on_rollback(lambda: ran.append("inline")) is False
    with db.transaction():
        db.on_rollback(lambda: ran.append("discarded"))
    assert ran == []

    with pytest.raises(RuntimeError), db.transaction():
        db.execute(
            "INSERT INTO job_runs (job, run_key, created_at) VALUES ('rollback', 'probe', ?)",
            (db.now(),),
        )
        db.on_rollback(lambda: ran.append("first"))
        db.on_rollback(lambda: ran.append("second"))
        raise RuntimeError("boom")
    assert ran == ["second", "first"]
    assert db.query_one("SELECT job FROM job_runs WHERE job = 'rollback'") is None


def test_on_rollback_isolates_a_raising_callback(fresh_db):
    from app import db

    def boom():
        raise RuntimeError("cleanup failure")

    ran: list[str] = []
    with pytest.raises(RuntimeError), db.transaction():
        db.on_rollback(lambda: ran.append("before"))
        db.on_rollback(boom)
        db.on_rollback(lambda: ran.append("after"))
        raise RuntimeError("write failed")
    assert ran == ["after", "before"]


def test_savepoint_rollback_runs_only_its_cleanup(fresh_db):
    from app import db

    ran: list[str] = []
    with pytest.raises(RuntimeError), db.transaction():
        db.on_rollback(lambda: ran.append("outer"))
        with pytest.raises(ValueError), db.savepoint():
            db.on_rollback(lambda: ran.append("inner-one"))
            db.on_rollback(lambda: ran.append("inner-two"))
            raise ValueError("savepoint failed")
        assert ran == ["inner-two", "inner-one"]
        db.on_rollback(lambda: ran.append("after"))
        raise RuntimeError("outer failed")
    assert ran == ["inner-two", "inner-one", "after", "outer"]


def test_commit_failure_runs_rollback_cleanup(fresh_db, monkeypatch):
    from app import db

    ran: list[str] = []
    monkeypatch.setattr(
        db, "_flush_activity", lambda *_args: (_ for _ in ()).throw(RuntimeError("flush"))
    )
    with pytest.raises(RuntimeError, match="flush"), db.transaction():
        db.log_activity("tester", "probe")
        db.on_rollback(lambda: ran.append("cleaned"))
    assert ran == ["cleaned"]


def test_index_record_defers_embeds_to_commit(fresh_db, monkeypatch):
    from app import db
    from app.services import search

    embedded: list[tuple] = []
    monkeypatch.setattr(search, "_maybe_embed", lambda e, i, t: embedded.append((e, i)))

    with db.transaction():
        search.index_record("note", 1, "t", "b")
        assert embedded == []  # deferred: the embed must not hold the transaction open
    assert embedded == [("note", 1)]

    with pytest.raises(RuntimeError), db.transaction():
        search.index_record("note", 2, "t", "b")
        raise RuntimeError("boom")
    assert embedded == [("note", 1)]  # a rollback drops the embed with the row

    search.index_record("note", 3, "t", "b")  # no transaction: embeds inline
    assert embedded == [("note", 1), ("note", 3)]


def test_the_helpers_return_their_connections_to_the_pool(fresh_db):
    """A helper that leaks its connection exhausts the pool.

    The ceiling is the pool: once max_size connections are checked out and
    never returned, the next caller waits for PoolTimeout instead of
    running."""
    from app import db

    pool = db.pool()
    for i in range(pool.max_size + 5):
        db.query("SELECT 1 AS one")
        db.execute(
            "INSERT INTO job_runs (job, run_key, created_at) VALUES (?, ?, ?)",
            ("t", f"k{i}", db.now()),
        )
        db.execute_rowcount("UPDATE job_runs SET run_key = run_key WHERE job = ?", ("t",))
    stats = pool.get_stats()
    assert stats["pool_size"] <= pool.max_size
    # nothing is still checked out once the helpers have returned
    assert stats.get("pool_available", 0) >= 1


@pytest.mark.parametrize("operation", ["pool", "close_pool"])
def test_pool_creation_serializes_with_other_lifecycle_calls(fresh_db, monkeypatch, operation):
    from concurrent.futures import ThreadPoolExecutor

    from app import db

    db.close_pool()
    entered, release, attempted, finished = (threading.Event() for _ in range(4))
    original_init = db.ConnectionPool.__init__
    constructed = []

    def slow_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        constructed.append(self)
        if len(constructed) == 1:
            entered.set()
            assert release.wait(5)

    def concurrent_call():
        attempted.set()
        result = getattr(db, operation)()
        finished.set()
        return result

    monkeypatch.setattr(db.ConnectionPool, "__init__", slow_init)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(db.pool)
            try:
                assert entered.wait(5)
                other = workers.submit(concurrent_call)
                assert attempted.wait(5)
                assert not finished.wait(0.1), "lifecycle call bypassed an unpublished pool"
            finally:
                release.set()
            opened = first.result(timeout=5)
            result = other.result(timeout=5)
        assert constructed == [opened]
        if operation == "pool":
            assert result is opened is db.pool()
            assert not opened.closed
        else:
            assert opened.closed
            assert db._pool is None
    finally:
        db.close_pool()
        # Keep ownership of every real pool so the failing implementation cannot
        # leave its overwritten pool's destructor to a psycopg worker thread.
        for pool in constructed:
            pool.close()


def test_numeric_aggregates_load_as_float_not_decimal(fresh_db):
    """SUM, ROUND(::numeric) and EXTRACT(epoch) must not reach a caller as
    Decimal.

    Decimal is not JSON-serializable, and the services are written for a
    float. The break lands only on the json.dumps callers:
    FastAPI routes survive on jsonable_encoder, so the REST surface stays
    green while every agent tool returning the same numbers raises
    TypeError. Without the numeric loader in db.py the findings job dies on
    its own budget receipt and get_flow_metrics raises whenever a task is
    complete."""
    import json

    from app import db

    row = db.query_one(
        "SELECT SUM(n)::bigint AS total, ROUND(AVG(n)::numeric, 1) AS mean,"
        " EXTRACT(epoch FROM now()) AS epoch"
        " FROM (SELECT 1 AS n UNION ALL SELECT 2) t"
    )
    assert row is not None
    for key, value in row.items():
        assert not isinstance(value, Decimal), f"{key} loaded as Decimal"
    json.dumps(row)  # the sink every agent tool goes through


def test_nested_savepoints_unwind_their_own_level(fresh_db):
    """A savepoint inside a savepoint discards only its own writes.

    db.savepoint uses one fixed savepoint name, and the levels DO nest: the
    agent gate wraps direct() in one, and a service under it can open its
    own (engagements, intake). PostgreSQL shadows a re-declared name, so
    each level unwinds itself - if that ever stopped holding, the inner
    rollback would take the middle level's writes and queued ledger rows
    with it."""
    from app import db

    with db.transaction():
        db.execute(
            "INSERT INTO job_runs (job, run_key, created_at) VALUES (?, ?, ?)",
            ("outer", "a", db.now()),
        )
        with db.savepoint():
            db.execute(
                "INSERT INTO job_runs (job, run_key, created_at) VALUES (?, ?, ?)",
                ("mid", "b", db.now()),
            )
            db.log_activity("probe", "mid_kept", "survives the inner rollback")
            try:
                with db.savepoint():
                    db.execute(
                        "INSERT INTO job_runs (job, run_key, created_at) VALUES (?, ?, ?)",
                        ("inner", "c", db.now()),
                    )
                    db.log_activity("probe", "inner_discarded", "rolls back")
                    raise ValueError("the inner unit fails")
            except ValueError:
                pass
            db.execute(
                "INSERT INTO job_runs (job, run_key, created_at) VALUES (?, ?, ?)",
                ("after", "d", db.now()),
            )

    jobs = sorted(row["job"] for row in db.query("SELECT job FROM job_runs"))
    assert jobs == ["after", "mid", "outer"]
    actions = [
        row["action"]
        for row in db.query("SELECT action FROM activity WHERE actor = 'probe' ORDER BY seq")
    ]
    assert actions == ["mid_kept"]


@pytest.mark.parametrize(
    ("configured", "expected_ms"), [("0", 5000), ("100ms", 100), ("2min", 5000)]
)
def test_transaction_and_ledger_preserve_shorter_lock_limits(fresh_db, configured, expected_ms):
    from app import db

    # A single connection pins the server setting across checkout without
    # changing database-wide defaults for unrelated connections.
    db.close_pool()
    pool = db.pool()
    pool.resize(1, 1)
    setting = "SELECT setting::int AS ms FROM pg_settings WHERE name = 'lock_timeout'"
    try:
        with pool.connection() as conn:
            conn.execute("SELECT set_config('lock_timeout', %s, false)", (configured,))
            original = conn.execute(setting).fetchone()["ms"]
        with db.transaction():
            assert db.query_row(setting)["ms"] == expected_ms
            db.execute("SET LOCAL lock_timeout = '25ms'")
            db.hold_activity_chain()
            assert db.query_row(setting)["ms"] == 25
            db.hold_activity_fallbacks()
            assert db.query_row(setting)["ms"] == 25
        assert db.query_row(setting)["ms"] == original
    finally:
        db.close_pool()


def test_nul_inside_a_list_parameter_is_an_input_error(fresh_db):
    with pytest.raises(ValueError, match="NUL"):
        fresh_db.query("SELECT 1 WHERE 'a' = ANY(?)", (["a", "secret\x00suffix"],))
    assert fresh_db.query("SELECT 1 AS n WHERE 'a' = ANY(?)", (["a", "b"],)) == [{"n": 1}]


def test_a_ledger_row_is_refused_inside_a_read_snapshot(fresh_db):
    """Under REPEATABLE READ the chain tail read after the ledger lock sees the
    old snapshot. A row queued there reuses a sequence number whenever another
    append commits first: a 500 an identical retry does not repeat."""
    import pytest

    from app import db

    with pytest.raises(RuntimeError, match="read snapshot"), db.read_transaction():
        db.log_activity("tester", "probe", "inside a read snapshot")
    assert fresh_db.query("SELECT id FROM activity WHERE action = 'probe'") == []


def test_a_name_lock_holds_one_name_in_one_namespace(fresh_db):
    """Two subsystems that lock the same word must not wait for each other."""
    import psycopg

    taken: dict[str, bool] = {}

    def try_lock(label, namespace, name):
        try:
            with fresh_db.transaction():
                fresh_db.execute("SET LOCAL lock_timeout = '50ms'")
                fresh_db.name_lock(namespace, name)
            taken[label] = True
        except psycopg.errors.LockNotAvailable:
            taken[label] = False

    with fresh_db.transaction():
        fresh_db.name_lock(fresh_db.LOCK_IDENTITY, "mira")
        for args in (
            ("same", fresh_db.LOCK_IDENTITY, "mira"),
            ("other name", fresh_db.LOCK_IDENTITY, "bo"),
            ("other namespace", fresh_db.LOCK_SESSION, "mira"),
        ):
            other = threading.Thread(target=try_lock, args=args)
            other.start()
            other.join(10)
    assert taken == {"same": False, "other name": True, "other namespace": True}


def test_a_name_lock_refuses_a_bad_name_and_a_missing_transaction(fresh_db):
    with pytest.raises(RuntimeError, match="needs an active transaction"):
        fresh_db.name_lock(fresh_db.LOCK_IDENTITY, "mira")
    # a person, a thread and a key request are caller text
    with pytest.raises(ValueError, match="NUL"), fresh_db.transaction():
        fresh_db.name_lock(fresh_db.LOCK_IDENTITY, "mi\x00ra")


def test_an_extension_schema_ends_with_its_block(fresh_db):
    """The outer transaction goes on, and its next statement means public."""

    class Undo(Exception):
        pass

    with pytest.raises(Undo), fresh_db.transaction():
        fresh_db.ensure_owned_schema("scope_probe")
        with fresh_db.schema_scope("scope_probe"):
            inside = fresh_db.query_row("SELECT current_schema() AS name")["name"]
        after = fresh_db.query_row("SELECT current_schema() AS name")["name"]
        assert (inside, after) == ("scope_probe", "public")
        raise Undo
