"""Database recovery dumps, mirror status, and artifact-volume boundaries."""

import shutil
import threading
import time
from pathlib import Path

import pytest


def test_missing_backup_digest_is_a_partial_job_outcome(fresh_db, monkeypatch):
    from app.services import activity, admin, jobs

    monkeypatch.setattr(activity, "record_backup_digest", lambda *_args: [])
    result = admin.backup()
    assert result["digest_recorded"] is False
    assert result["status"] == "partial"
    assert Path(result["database_path"]).exists()
    jobs.run_job(jobs.JobSpec("backup-test", lambda: result))
    assert jobs.job_health([jobs.JobSpec("backup-test", lambda: None)])[0]["last_status"] == "error"


def _pg_restore() -> str:
    found = shutil.which("pg_restore")
    assert found, "pg_restore must be installed to drill a restore"
    return found


def _dump_list(path, admin) -> str:
    import subprocess

    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        [_pg_restore(), "--list", str(path)],
        env=admin._pg_env(),
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def test_backup_conninfo_preserves_tls_and_routing_without_credentials(fresh_db, monkeypatch):
    from psycopg.conninfo import conninfo_to_dict

    from app import config
    from app.services import admin

    monkeypatch.setattr(
        config,
        "DATABASE_URL",
        "host=db.example port=5433 dbname=skein user=app password=secret"
        " sslmode=verify-full sslrootcert=/ca.pem sslpassword=certsecret"
        " connect_timeout=7 target_session_attrs=read-write",
    )
    info = conninfo_to_dict(admin._pg_conninfo())
    assert info == {
        "host": "db.example",
        "port": "5433",
        "dbname": "skein",
        "user": "app",
        "sslmode": "verify-full",
        "sslrootcert": "/ca.pem",
        "connect_timeout": "7",
        "target_session_attrs": "read-write",
    }
    env = admin._pg_env()
    assert env["PGPASSWORD"] == "secret"
    assert env["PGSSLPASSWORD"] == "certsecret"
    assert "secret" not in admin._pg_conninfo()


def test_missing_configured_mirror_is_not_manufactured(fresh_db, tmp_path, monkeypatch):
    from app.services import admin

    mirror = tmp_path / "not-mounted"
    monkeypatch.setenv("SKEIN_BACKUP_MIRROR", str(mirror))
    result = admin.backup()
    assert result["status"] == "partial"
    assert result["mirror_status"] == "unavailable"
    assert result["mirrored_platform_path"] is None
    assert result["artifacts_included"] is False
    assert Path(result["database_path"]).exists()
    assert not mirror.exists()


def test_mirror_cannot_alias_the_local_backup_directory(fresh_db, monkeypatch):
    from app.services import admin

    local = admin._backups_dir()
    monkeypatch.setenv("SKEIN_BACKUP_MIRROR", str(local))
    result = admin.backup()
    assert result["status"] == "partial"
    assert result["mirror_status"] == "unavailable"
    assert result["mirrored_platform_path"] is None


def test_existing_mirror_works_with_a_custom_data_dir(fresh_db, tmp_path, monkeypatch):
    from app import config
    from app.services import admin

    data = tmp_path / "custom-data"
    data.mkdir()
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setenv("SKEIN_BACKUP_MIRROR", str(mirror))
    monkeypatch.setattr(admin, "_separate_mirror_filesystem", lambda _target: True)

    result = admin.backup()
    assert result["status"] == "ok"
    assert result["mirror_status"] == "written"
    assert result["mirror_scope"] == "public_schema"
    assert Path(result["mirrored_platform_path"]).parent == mirror
    assert Path(result["mirrored_platform_path"]).exists()
    assert Path(result["mirrored_platform_path"]).stat().st_mode & 0o077 == 0
    assert Path(result["database_path"]).exists()
    assert Path(result["database_path"]).stat().st_mode & 0o077 == 0
    assert len(list(admin._backups_dir().glob("platform-*.dump"))) == 1


def test_recovery_archives_keep_browser_session_schema_but_never_authority(
    fresh_db, tmp_path, monkeypatch
):
    from cryptography.fernet import Fernet

    from app import config
    from app.services import admin, api_keys, browser_sessions, users

    monkeypatch.setattr(config, "CREDENTIAL_KEY", Fernet.generate_key().decode())
    users.ensure_human_identity("browser-owner")
    issued = browser_sessions.create_key_session(
        api_keys.create_key("browser-owner")["key"], mode="trusted-header"
    )
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    monkeypatch.setenv("SKEIN_BACKUP_MIRROR", str(mirror))
    monkeypatch.setattr(admin, "_separate_mirror_filesystem", lambda _target: True)
    result = admin.backup()
    browser_sessions.revoke(issued.cookie)

    for path in (result["database_path"], result["mirrored_platform_path"]):
        listing = _dump_list(path, admin)
        assert " TABLE public browser_sessions " in listing
        assert " TABLE DATA public browser_sessions " not in listing
        assert " TABLE DATA public api_keys " in listing


def test_backup_hardens_and_bounds_legacy_files(fresh_db):
    from app.services import admin

    backups = admin._backups_dir()
    for day in range(1, 16):
        for path in (
            backups / f"platform-2000-01-{day:02}.db",
            backups / f"private-2000-01-{day:02}.dump",
        ):
            path.write_bytes(b"legacy")
            path.chmod(0o644)
    old_temp = backups / "private-2000-01-01.dump.tmp"
    current_temp = backups / "extension-old-2000-01-01.dump.dead.tmp"
    old_temp.write_bytes(b"partial")
    current_temp.write_bytes(b"partial")

    result = admin.backup(keep=14)
    assert backups.stat().st_mode & 0o077 == 0
    legacy_db = list(backups.glob("platform-*.db"))
    private = list(backups.glob("private-*.dump"))
    # Thirteen old suffixes plus the new combined database/platform suffix.
    assert len(legacy_db) == len(private) == 13
    assert result["kept"] == 14
    units = {
        match.group(2)
        for path in backups.iterdir()
        if (match := admin._BACKUP_FILE.fullmatch(path.name))
    }
    assert len(units) == 14
    assert all(path.stat().st_mode & 0o077 == 0 for path in legacy_db + private)
    assert not old_temp.exists()
    assert not current_temp.exists()


def test_local_retention_always_keeps_the_current_dump(fresh_db):
    from app.services import admin

    future = admin._backups_dir() / "database-9999-12-31.dump"
    future.write_bytes(b"future")
    result = admin.backup(keep=1)
    assert Path(result["database_path"]).exists()
    assert not future.exists()


def test_mirror_retention_keeps_manual_recovery_points(fresh_db, tmp_path, monkeypatch):
    from app.services import admin

    mirror = tmp_path / "mirror"
    mirror.mkdir()
    manual = mirror / "platform-pre-upgrade.dump"
    manual.write_bytes(b"manual")
    stale = mirror / "platform-9999-01-01.dump.dead.tmp"
    stale.write_bytes(b"stale")
    for day in range(1, 32):
        (mirror / f"platform-9999-01-{day:02}.dump").write_bytes(b"future")
    monkeypatch.setenv("SKEIN_BACKUP_MIRROR", str(mirror))
    monkeypatch.setattr(admin, "_separate_mirror_filesystem", lambda _target: True)

    result = admin.backup()
    assert result["mirror_status"] == "written"
    assert Path(result["mirrored_platform_path"]).exists()
    assert manual.exists()
    assert not stale.exists()
    dated = [
        path
        for path in mirror.glob("platform-*.dump")
        if admin._DATED_BACKUP.fullmatch(path.name.removeprefix("platform-"))
    ]
    # the local count: a deleted record lives on in every older dump, so a
    # longer mirror count is a longer life for every deletion
    assert len(dated) == admin.BACKUP_KEEP == 14


def test_mirror_hardens_and_bounds_legacy_database_files(fresh_db, tmp_path, monkeypatch):
    from app.services import admin

    mirror = tmp_path / "mirror"
    mirror.mkdir()
    for day in range(1, 32):
        path = mirror / f"platform-2000-01-{day:02}.db"
        path.write_bytes(b"legacy")
        path.chmod(0o644)
    stale = mirror / "private-2000-01-01.dump.tmp"
    stale.write_bytes(b"partial")
    monkeypatch.setenv("SKEIN_BACKUP_MIRROR", str(mirror))
    monkeypatch.setattr(admin, "_separate_mirror_filesystem", lambda _target: True)

    result = admin.backup()
    legacy = list(mirror.glob("platform-*.db"))
    assert len(legacy) == admin.BACKUP_KEEP - 1
    assert Path(result["mirrored_platform_path"]).exists()
    units = {
        match.group(2)
        for path in mirror.iterdir()
        if (match := admin._BACKUP_FILE.fullmatch(path.name))
    }
    assert len(units) == admin.BACKUP_KEEP
    assert all(path.stat().st_mode & 0o077 == 0 for path in legacy)
    assert not stale.exists()


def test_a_failed_dump_logs_the_reason_and_no_credential(fresh_db, tmp_path, monkeypatch, caplog):
    """The exception says only "returned non-zero exit status 1". The reason is
    in the stderr of pg_dump, and the operator reads it in the pod log."""
    from psycopg.conninfo import make_conninfo

    from app import config
    from app.services import admin, jobs

    def dump():
        # only here: the job writes its outcome with the real settings
        with monkeypatch.context() as patch:
            patch.setattr(
                config,
                "DATABASE_URL",
                make_conninfo(
                    config.DATABASE_URL,
                    dbname="skein_no_such_db",
                    password="canary-password",
                    sslpassword="canary-sslpassword",
                ),
            )
            admin._backup_one(["--schema=public"], tmp_path / "database-probe.dump")

    with caplog.at_level("DEBUG"):
        jobs.run_job(jobs.JobSpec("backup-test", dump))
    assert "returned non-zero exit status" in caplog.text
    assert "pg_dump failed: " in caplog.text
    assert "FATAL: " in caplog.text
    assert "canary" not in caplog.text
    outcome = fresh_db.query_row("SELECT * FROM job_outcomes WHERE job = 'backup-test'")
    assert outcome["status"] == "error"
    assert "FATAL" not in str(outcome)


def test_a_failed_mirror_copy_logs_the_reason(fresh_db, tmp_path, caplog):
    from app.services import admin

    missing = tmp_path / "platform-2026-12-24-030000-0a1b2c3d.dump"
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    assert admin._mirror(missing, mirror) is None
    assert "cp failed: " in caplog.text
    assert "No such file or directory" in caplog.text


def test_a_client_error_is_bounded_and_stays_on_one_log_line():
    """pg_dump can print a query of any length after the reason, and a line
    break in its output must not start a line that looks like a log entry."""
    from app.services import admin

    lines = [f"line {n} " + "x" * 1000 for n in range(100)]
    text = admin._stderr_tail("\n".join(lines).encode() + b"\xff\n")
    assert "\n" not in text
    assert "line 99" in text and "line 1 " not in text
    assert len(text) < 7000
    assert admin._stderr_tail(None) == "no error output"


def test_mirror_copy_failure_is_partial_and_cleans_the_temp_file(fresh_db, tmp_path, monkeypatch):
    from app.services import admin

    mirror = tmp_path / "mirror"
    mirror.mkdir()
    monkeypatch.setenv("SKEIN_BACKUP_MIRROR", str(mirror))
    monkeypatch.setattr(admin, "_separate_mirror_filesystem", lambda _target: True)
    original = admin.subprocess.run

    def fail_copy(args, **kwargs):
        if Path(args[0]).name == "cp":
            raise admin.subprocess.CalledProcessError(1, args)
        return original(args, **kwargs)

    monkeypatch.setattr(admin.subprocess, "run", fail_copy)
    result = admin.backup()
    assert result["status"] == "partial"
    assert result["mirror_status"] == "unavailable"
    assert list(mirror.glob("*.tmp")) == []


def test_unconfigured_mirror_is_an_explicit_success_state(fresh_db):
    from app.services import admin

    result = admin.backup()
    assert result["status"] == "ok"
    assert result["mirror_status"] == "not_configured"
    assert result["mirrored_platform_path"] is None


def test_backup_fsyncs_and_removes_stale_temp_files(fresh_db, monkeypatch):
    from app.services import admin

    backups = admin._backups_dir()
    stale = backups / "database-2000-01-01.dump.dead.tmp"
    stale.write_bytes(b"stale")
    calls = []
    monkeypatch.setattr(admin.os, "fsync", lambda fd: calls.append(fd))

    admin.backup()
    assert not stale.exists()
    assert len(calls) >= 4


def test_backup_timeout_is_retryable_and_cleans_temp_files(fresh_db, monkeypatch):
    import subprocess

    from psycopg.errors import LockNotAvailable

    from app.services import admin

    def timeout(*_args, **kwargs):
        assert kwargs["timeout"] == admin._BACKUP_RUN_TIMEOUT_SECONDS
        raise subprocess.TimeoutExpired("pg_dump", kwargs["timeout"])

    monkeypatch.setattr(admin.subprocess, "run", timeout)
    with pytest.raises(LockNotAvailable, match="timed out"):
        admin.backup()
    assert list(admin._backups_dir().glob("*.tmp")) == []


def test_backup_lock_wait_is_bounded(fresh_db, monkeypatch):
    from psycopg.errors import LockNotAvailable

    from app.services import admin

    monkeypatch.setattr(admin, "_BACKUP_LOCK_WAIT_SECONDS", 0.01)
    admin._BACKUP_LOCK.acquire()
    try:
        with pytest.raises(LockNotAvailable, match="still running"):
            admin.backup()
    finally:
        admin._BACKUP_LOCK.release()


def test_backup_filesystem_lock_blocks_another_process(fresh_db, monkeypatch):
    import subprocess
    import sys

    from psycopg.errors import LockNotAvailable

    from app.services import admin

    lock_path = admin._backups_dir() / ".backup.lock"
    holder = subprocess.Popen(  # noqa: S603 - fixed interpreter and literal program
        [
            sys.executable,
            "-c",
            "import fcntl,sys; f=open(sys.argv[1],'a+');"
            "fcntl.flock(f.fileno(),fcntl.LOCK_EX);print('ready',flush=True);sys.stdin.read()",
            str(lock_path),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout and holder.stdout.readline().strip() == "ready"
        monkeypatch.setattr(admin, "_BACKUP_LOCK_WAIT_SECONDS", 0.05)
        monkeypatch.setattr(
            admin,
            "_backup",
            lambda **_kwargs: pytest.fail("pg_dump path ran while flock was held"),
        )
        with pytest.raises(LockNotAvailable, match="still running"):
            admin.backup()
    finally:
        if holder.stdin:
            holder.stdin.close()
        holder.wait(timeout=3)


def test_backup_workflow_is_serialized(fresh_db, monkeypatch):
    from app.services import admin

    active = 0
    maximum = 0
    guard = threading.Lock()
    barrier = threading.Barrier(4)

    def fake_backup(*, keep, actor):
        nonlocal active, maximum
        with guard:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.05)
        with guard:
            active -= 1
        return {"keep": keep, "actor": actor}

    monkeypatch.setattr(admin, "_backup", fake_backup)
    workers = [threading.Thread(target=lambda: (barrier.wait(), admin.backup())) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=3)
    assert maximum == 1


def test_a_backup_before_the_first_private_note_carries_the_schema(fresh_db, monkeypatch):
    """The schema is made on first use. A dump that selects it before it
    exists misses a first note that lands while the dump starts."""
    from app import config
    from app.services import admin, private_notes

    fresh_db.execute(f"DROP SCHEMA IF EXISTS {config.PRIVATE_SCHEMA} CASCADE")
    monkeypatch.setattr(private_notes, "_schema_ready", False)
    listing = _dump_list(admin.backup()["database_path"], admin)
    assert f"TABLE {config.PRIVATE_SCHEMA} notes" in listing


def test_database_dump_contains_private_and_opted_in_extension_schemas(fresh_db):
    from app import config
    from app.services import admin, private_notes

    private_notes.add_note("manager", "dana", "irreplaceable 1:1 note")
    fresh_db.execute("CREATE SCHEMA ext_kept")
    fresh_db.execute("CREATE TABLE ext_kept.records (value text)")
    fresh_db.execute("INSERT INTO ext_kept.records VALUES ('kept')")
    fresh_db.execute("CREATE SCHEMA ext_skipped")
    fresh_db.execute("CREATE TABLE ext_skipped.records (value text)")
    admin.set_extension_stores(
        {"kept": "ext_kept", "skipped": "ext_skipped"},
        {"kept"},
    )
    try:
        result = admin.backup()
        listing = _dump_list(result["database_path"], admin)
        assert f" {config.PRIVATE_SCHEMA} " in listing
        assert " ext_kept " in listing
        assert " ext_skipped " not in listing
        assert result["private_path"] is None
        assert result["extension_paths"] == []
    finally:
        admin.set_extension_stores({}, set())


def test_restore_drill_recovers_one_database_unit_and_requires_artifact_volume(
    scratch_db, tmp_path, monkeypatch
):
    """Drill atomic archive load, schema data, and artifact files.

    The test server uses its bootstrap superuser. The rendered deployment
    contract separately pins schema pre-creation and forbids database-wide
    CREATE for the application role.
    """
    import subprocess

    from app import config, db
    from app.services import activity, admin, digest, documents, handoff, private_notes, work

    live_data = tmp_path / "live-data"
    recovery = tmp_path / "recovery-copy"
    recovery.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", live_data)
    restore = _pg_restore()
    task = work.create_task(title="survives the restore", actor="tester")
    private_notes.add_note("manager", "dana", "the private note that must survive")
    db.execute("CREATE SCHEMA ext_probe")
    db.execute("CREATE TABLE ext_probe.records (value text)")
    db.execute("INSERT INTO ext_probe.records VALUES ('extension survives')")
    db.execute("CREATE SCHEMA ext_skipped")
    db.execute("CREATE TABLE ext_skipped.records (value text)")
    admin.set_extension_stores(
        {"probe": "ext_probe", "skipped": "ext_skipped"},
        {"probe"},
    )
    # a document's text is in its revision rows, so it is in the dump itself
    document = documents.create_document("probe", "a document survives in the dump", actor="tester")
    digest.publish_digest(actor="tester")
    report = db.query_one("SELECT id, content_sha256 FROM artifacts WHERE kind = 'digest'")
    content_sha256 = report["content_sha256"]
    assert content_sha256
    artifact_root = live_data / "artifacts"
    artifact_copy = recovery / "artifacts"
    shutil.copytree(artifact_root, artifact_copy)
    for index in range(2):
        db.log_activity("tester", "probe", f"chained row {index}")
    assert activity.verify_chain()["ok"] is True

    try:
        result = admin.backup()
        database_copy = recovery / "database.dump"
        shutil.copy2(result["database_path"], database_copy)
        # The pre-restore check an operator performs: the dump rested on a
        # writable volume, and only the ledger self-verifies after load.
        recorded = activity.recorded_backup_digests(Path(result["database_path"]).name)
        assert recorded == {result["database_sha256"]}
        assert admin._sha256_file(database_copy) in recorded
        shutil.rmtree(live_data)
        db.execute("DROP SCHEMA public CASCADE")
        db.execute(f"DROP SCHEMA {config.PRIVATE_SCHEMA} CASCADE")
        db.execute("DROP SCHEMA ext_probe CASCADE")
        db.execute("DROP SCHEMA ext_skipped CASCADE")
        db.execute("CREATE SCHEMA public")
        db.execute(f"CREATE SCHEMA {config.PRIVATE_SCHEMA}")
        db.execute("CREATE SCHEMA ext_probe")
        private_notes._schema_ready = False

        env = admin._pg_env()
        load = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [
                restore,
                "--dbname",
                env["PGDATABASE"],
                "--clean",
                "--if-exists",
                "--no-owner",
                "--no-privileges",
                "--no-comments",
                "--single-transaction",
                "--exit-on-error",
                str(database_copy),
            ],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert load.returncode == 0, load.stderr
        db.close_pool()

        restored = db.query_one("SELECT title FROM tasks WHERE id = ?", (task["id"],))
        assert restored == {"title": "survives the restore"}
        notes = private_notes.list_notes("manager", "dana")
        assert [note["body"] for note in notes] == ["the private note that must survive"]
        assert db.query_row("SELECT value FROM ext_probe.records")["value"] == "extension survives"
        assert (
            db.query_one(
                "SELECT schema_name FROM information_schema.schemata WHERE schema_name = 'ext_skipped'"
            )
            is None
        )
        assert handoff.read_artifact(document["id"])["markdown"] == (
            "a document survives in the dump"
        )
        with pytest.raises(handoff.ArtifactUnreadable):
            handoff.read_artifact(report["id"])
        shutil.copytree(artifact_copy, artifact_root)
        restored_row = db.query_one(
            "SELECT path, content_sha256 FROM artifacts WHERE id = ?", (report["id"],)
        )
        assert restored_row["content_sha256"] == content_sha256
        markdown = handoff.read_artifact(report["id"])["markdown"]
        assert markdown == Path(restored_row["path"]).read_text(encoding="utf-8")
        Path(restored_row["path"]).write_text("changed after restore", encoding="utf-8")
        with pytest.raises(handoff.ArtifactUnreadable, match="does not match"):
            handoff.read_artifact(report["id"])
        assert activity.verify_chain()["ok"] is True
    finally:
        admin.set_extension_stores({}, set())


def test_backup_digest_rides_the_anchor_log(fresh_db):
    """The dump rests on a writable volume, and only the ledger self-verifies
    at restore. The anchor logs carry the file digest so alteration at rest is
    detectable - without disturbing the chain lines they already hold."""
    from app import db
    from app.services import activity, admin

    db.log_activity("tester", "probe", "one chained row")
    # the 03:30 job body: verify, then anchor the verified tip - verify_chain
    # alone never advances the anchor, so record_anchor would write nothing
    assert activity.nightly_verify()["ok"] is True

    result = admin.backup()
    dump = Path(result["database_path"])
    recorded = activity.recorded_backup_digests(dump.name)
    assert recorded == {result["database_sha256"]}
    assert result["digest_recorded"] is True
    assert admin._sha256_file(dump) == result["database_sha256"]

    # the chain replay skips digest lines, and the anchor tail dedup still
    # finds its seq line behind the newer backup line
    assert activity.check_anchor_log()["ok"] is True
    again = activity.record_anchor()
    assert again["files"] == [] and again["current"], "the backup line broke anchor dedup"

    with dump.open("r+b") as fh:
        first = fh.read(1)
        fh.seek(0)
        fh.write(bytes([first[0] ^ 0xFF]))
    assert admin._sha256_file(dump) not in recorded, "an altered dump must not verify"


def test_backup_digest_survives_a_failed_mirror_append_and_flags_disagreement(
    fresh_db, tmp_path, monkeypatch
):
    from app import db
    from app.services import activity

    local = tmp_path / "backups" / "activity-anchors.log"
    local.parent.mkdir()
    dead = tmp_path / "missing-mount" / "activity-anchors.log"  # parent never exists
    monkeypatch.setattr(activity, "_anchor_log_paths", lambda: [local, dead])

    digest_a = "a" * 64
    written = activity.record_backup_digest("database-probe.dump", digest_a)
    assert written == [str(local)], "the mirror fault must not lose the local record"
    assert activity.recorded_backup_digests("database-probe.dump") == {digest_a}

    # a second digest for the same name means a log disagrees with its
    # mirror: the set reports both, and the drill's exact-match fails closed
    digest_b = "b" * 64
    local.write_text(
        local.read_text() + f"{db.now()} backup=database-probe.dump sha256={digest_b}\n"
    )
    assert activity.recorded_backup_digests("database-probe.dump") == {digest_a, digest_b}

    # a name that can hold whitespace could inject a forged anchor line
    with pytest.raises(ValueError, match="malformed"):
        activity.record_backup_digest("evil\nname.dump", digest_a)
    with pytest.raises(ValueError, match="malformed"):
        activity.record_backup_digest("database-probe.dump", "not-a-digest")


def test_mirror_only_recovery_is_explicitly_partial(scratch_db, tmp_path, monkeypatch):
    import subprocess

    from app import config, db
    from app.services import admin, documents, private_notes, work

    live_data = tmp_path / "live-data"
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", live_data)
    monkeypatch.setenv("SKEIN_BACKUP_MIRROR", str(mirror))
    monkeypatch.setattr(admin, "_separate_mirror_filesystem", lambda _target: True)
    task = work.create_task("public task", actor="tester")
    private_notes.add_note("manager", "dana", "lost private note")
    db.execute("CREATE SCHEMA ext_probe")
    db.execute("CREATE TABLE ext_probe.records (value text)")
    db.execute("INSERT INTO ext_probe.records VALUES ('lost extension row')")
    admin.set_extension_stores({"probe": "ext_probe"}, {"probe"})
    documents.create_document("probe", "lost artifact body", actor="tester")

    try:
        result = admin.backup()
        mirror_copy = tmp_path / "platform.dump"
        shutil.copy2(result["mirrored_platform_path"], mirror_copy)
        shutil.rmtree(live_data)
        db.execute("DROP SCHEMA public CASCADE")
        db.execute(f"DROP SCHEMA {config.PRIVATE_SCHEMA} CASCADE")
        db.execute("DROP SCHEMA ext_probe CASCADE")
        db.execute("CREATE SCHEMA public")
        private_notes._schema_ready = False

        env = admin._pg_env()
        load = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [
                _pg_restore(),
                "--dbname",
                env["PGDATABASE"],
                "--clean",
                "--if-exists",
                "--no-owner",
                "--single-transaction",
                "--exit-on-error",
                str(mirror_copy),
            ],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert load.returncode == 0, load.stderr
        db.close_pool()

        assert db.query_row("SELECT title FROM tasks WHERE id = ?", (task["id"],))["title"] == (
            "public task"
        )
        assert (
            db.query_one(
                "SELECT schema_name FROM information_schema.schemata WHERE schema_name = ?",
                (config.PRIVATE_SCHEMA,),
            )
            is None
        )
        assert (
            db.query_one(
                "SELECT schema_name FROM information_schema.schemata WHERE schema_name = 'ext_probe'"
            )
            is None
        )
        assert db.query_row("SELECT COUNT(*) AS count FROM artifacts")["count"] == 1
        db.execute("TRUNCATE artifacts RESTART IDENTITY CASCADE")
        assert db.query_row("SELECT COUNT(*) AS count FROM artifacts")["count"] == 0
        assert private_notes.list_notes("manager", "dana") == []
        db.execute("CREATE SCHEMA ext_probe")
        db.execute("CREATE TABLE ext_probe.records (value text)")
        assert db.query_row("SELECT COUNT(*) AS count FROM ext_probe.records")["count"] == 0
    finally:
        admin.set_extension_stores({}, set())


def test_manual_backup_route_has_a_deployment_wide_cap(client, monkeypatch, pinned_window):
    from app.services import admin
    from app.services.api_keys import create_key

    monkeypatch.setattr(
        admin,
        "backup",
        lambda **_kwargs: {
            "status": "ok",
            "database_path": "/tmp/probe.dump",
            "mirror_status": "not_configured",
            "artifacts_included": False,
        },
    )
    headers = {"Authorization": f"Bearer {create_key('tester', 'backup')['key']}"}
    assert client.post("/api/admin/backup", headers=headers).status_code == 200
    assert client.post("/api/admin/backup", headers=headers).status_code == 200
    limited = client.post("/api/admin/backup", headers=headers)
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) > 0


def test_same_day_manual_backups_are_immutable(fresh_db):
    from app.services import admin

    first = admin.backup(actor="ava")
    second = admin.backup(actor="ava")
    assert first["backup_id"] != second["backup_id"]
    assert Path(first["database_path"]).exists()
    assert Path(second["database_path"]).exists()


def test_backup_if_stale_recovers_without_deleting_an_existing_claim(fresh_db, pinned_clock):
    from app import db
    from app.services import admin

    admin.backup()
    assert admin.backup_if_stale() == {"status": "noop"}

    for path in admin._backups_dir().glob(f"database-{admin._today()}*.dump"):
        path.unlink()
    assert db.claim_job("backup", admin._today())
    claim = db.query_row("SELECT * FROM job_runs WHERE job = 'backup'")
    result = admin.backup_if_stale()
    assert result["status"] == "ok"
    assert db.query_row("SELECT * FROM job_runs WHERE job = 'backup'") == claim


def test_backup_if_stale_retries_after_a_failed_dump(fresh_db, monkeypatch):
    from app.services import admin

    original = admin._backup_one
    attempts = 0

    def fail_once(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("dump failed")
        return original(*args, **kwargs)

    monkeypatch.setattr(admin, "_backup_one", fail_once)
    with pytest.raises(RuntimeError, match="dump failed"):
        admin.backup_if_stale()
    assert admin.backup_if_stale()["status"] == "ok"
    assert attempts == 2
    assert admin.backup_if_stale() == {"status": "noop"}


@pytest.mark.parametrize("failure", ["digest", "mirror"])
def test_backup_if_stale_retries_partial_without_erasing_the_dump(
    fresh_db, tmp_path, monkeypatch, failure
):
    from app.services import activity, admin

    if failure == "mirror":
        mirror = tmp_path / "mirror"
        mirror.mkdir()
        monkeypatch.setenv("SKEIN_BACKUP_MIRROR", str(mirror))
        monkeypatch.setattr(admin, "_separate_mirror_filesystem", lambda _path: True)
    with monkeypatch.context() as failing:
        if failure == "digest":
            failing.setattr(activity, "record_backup_digest", lambda *_args: [])
        else:
            failing.setattr(admin, "_mirror", lambda *_args: None)
        first = admin.backup_if_stale()
    assert first["status"] == "partial"
    previous = Path(first["database_path"])
    before = previous.read_bytes()
    retry = admin.backup_if_stale()
    assert retry["status"] == "ok"
    # The dump was sound, so neither retry pays for a second pg_dump: the
    # digest case appends its missing line, the mirror case copies again.
    assert retry["database_path"] == str(previous)
    if failure == "digest":
        assert activity.recorded_backup_digests(previous.name) == {admin._sha256_file(previous)}
    assert previous.read_bytes() == before
    assert admin.backup_if_stale() == {"status": "noop"}


def test_backup_if_stale_does_not_redump_while_the_anchor_log_stays_unwritable(
    fresh_db, monkeypatch
):
    from app.services import activity, admin

    monkeypatch.setattr(activity, "record_backup_digest", lambda *_args: [])
    first = admin.backup_if_stale()
    assert first["status"] == "partial"
    dumps = sorted(Path(first["database_path"]).parent.glob("database-*.dump"))
    again = admin.backup_if_stale()
    assert again["status"] == "partial"
    assert again["digest_recorded"] is False
    assert again["database_path"] == first["database_path"]
    assert sorted(Path(first["database_path"]).parent.glob("database-*.dump")) == dumps


def test_concurrent_stale_backups_recheck_after_the_workflow_lock(fresh_db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from app.services import admin

    original = admin._backup_one
    entered, release, attempted = threading.Event(), threading.Event(), threading.Event()
    finished = threading.Event()
    dumps = []

    def paused_dump(*args, **kwargs):
        dumps.append(args[1])
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    def competing_backup():
        attempted.set()
        try:
            return admin.backup_if_stale()
        finally:
            finished.set()

    monkeypatch.setattr(admin, "_backup_one", paused_dump)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(admin.backup_if_stale)
        try:
            assert entered.wait(5)
            second = pool.submit(competing_backup)
            assert attempted.wait(5)
            finished.wait(0.2)
        finally:
            release.set()
        assert first.result(10)["status"] == "ok"
        assert second.result(10) == {"status": "noop"}
    assert len(dumps) == 1


def test_configured_mirror_failure_is_a_failed_job_outcome(fresh_db, tmp_path, monkeypatch):
    from app import db
    from app.services import jobs

    monkeypatch.setenv("SKEIN_BACKUP_MIRROR", str(tmp_path / "missing"))
    spec = next(item for item in jobs.JOBS if item.name == "daily-backup")
    jobs.run_job(spec)
    outcome = db.query_row(
        "SELECT status, detail FROM job_outcomes WHERE job = 'daily-backup'"
        " ORDER BY id DESC LIMIT 1"
    )
    assert outcome["status"] == "error"
    assert "status=partial" in outcome["detail"]


def test_manual_backup_ties_the_knot_and_scheduled_does_not(fresh_db):
    from app.services import admin, fieldguide

    fresh_db.execute(
        "INSERT INTO users (name, kind, active, created_at) VALUES (?, 'human', 1, ?)",
        ("ava", fresh_db.now()),
    )
    admin.backup()
    assert not fieldguide.PREDICATES["backup"]("ava")

    result = admin.backup(actor="ava")
    assert fieldguide.PREDICATES["backup"]("ava")
    row = fresh_db.query_one(
        "SELECT detail FROM activity WHERE actor = 'ava' AND action = 'backup'"
    )
    assert row and row["detail"] == Path(result["database_path"]).name


def test_backup_lock_reaches_another_connection(fresh_db, monkeypatch):
    from psycopg.errors import LockNotAvailable

    from app import db
    from app.services import admin

    monkeypatch.setattr(admin, "_BACKUP_LOCK_WAIT_SECONDS", 0.05)
    with db.pool().connection() as other:
        other.execute(
            f"SELECT pg_advisory_lock({db._DB_KEY}, hashtext(%s))", (f"{db.LOCK_JOB}:backup",)
        )
        try:
            with monkeypatch.context() as held:
                held.setattr(
                    admin,
                    "_backup",
                    lambda **_kwargs: pytest.fail("pg_dump path ran under a held lock"),
                )
                with pytest.raises(LockNotAvailable, match="backup lock"):
                    admin.backup()
        finally:
            other.execute(
                f"SELECT pg_advisory_unlock({db._DB_KEY}, hashtext(%s))",
                (f"{db.LOCK_JOB}:backup",),
            )
    assert admin.backup()["status"] in ("ok", "partial")


def test_an_unavailable_mirror_does_not_redump_on_every_retry(fresh_db, tmp_path, monkeypatch):
    """Each retry wrote a new recovery unit, and retention by count then
    deleted the oldest: 14 restarts in one day with the mirror unmounted left
    only that day's dumps."""
    from app.services import admin

    monkeypatch.setenv("SKEIN_BACKUP_MIRROR", str(tmp_path / "not-mounted"))
    for _ in range(4):
        assert admin.backup_if_stale()["status"] == "partial"
    assert len(list(admin._backups_dir().glob("database-*.dump"))) == 1
