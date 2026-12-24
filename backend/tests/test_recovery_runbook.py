"""Execute the operator's pre-boot fence against disposable recovery state."""

import importlib.util
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import authored_repo_root
from cryptography.fernet import Fernet
from psycopg.conninfo import conninfo_to_dict

from app import db

ROOT = authored_repo_root(Path(__file__))
README = ROOT / "deploy/k8s/README.md"
OPERATOR = ROOT / "deploy/k8s/OPERATOR.md"


def _tool(name):
    path = shutil.which(name)
    assert path, f"{name} is required for the recovery drill"
    return path


def _fence_script():
    restore = README.read_text().split("**Restore.**", 1)[1]
    step = restore.split("\n7. ", 1)[1].split("\n8. ", 1)[0]
    return textwrap.dedent(re.search(r"```[^\n]*\n(.*?)```", step, re.S)[1]).strip()


def _apply_fence():
    from app import config

    script = _fence_script()
    if "<<'SQL'" in script:
        header, body = script.split("<<'SQL'\n", 1)
        argv = shlex.split(header)
        statement = body.rsplit("\nSQL", 1)[0]
    else:
        argv, statement = shlex.split(script), None
    # The local psql shim drops PGDATABASE. An explicit fixture conninfo keeps
    # these exact runbook flags and SQL away from the shim's default database.
    assert conninfo_to_dict(config.DATABASE_URL)["dbname"].startswith(
        ("skein_test_", "skein_scratch_", "skein_role_")
    )
    result = subprocess.run(  # noqa: S603 - the runbook's psql flags, no shell
        [_tool("psql"), "--dbname", config.DATABASE_URL, *argv[1:]],
        input=statement,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _oidc_session(monkeypatch):
    from app import config, oidc
    from app.services import browser_sessions

    monkeypatch.setattr(config, "CREDENTIAL_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(config, "OIDC_ISSUER", "https://idp.example.test")
    monkeypatch.setattr(config, "OIDC_CLIENT_ID", "skein-browser")
    monkeypatch.setattr(config, "OIDC_AUDIENCE", "skein-api")
    claims = {
        "iss": config.OIDC_ISSUER,
        "sub": "restore-owner",
        "aud": config.OIDC_AUDIENCE,
        "azp": config.OIDC_CLIENT_ID,
        "exp": datetime.now(UTC).timestamp() + 600,
        "preferred_username": "restore-owner",
        "groups": [],
    }
    monkeypatch.setattr(oidc, "validate", lambda _token: dict(claims))
    monkeypatch.setattr(oidc, "exchange", lambda _form: pytest.fail("unexpected OIDC refresh"))
    return browser_sessions.create_oidc_session(
        {"access_token": "test-access", "refresh_token": "test-refresh"}, claims, mode="oidc"
    )


def _queued_work(db, monkeypatch):
    from app.services import (
        agent_wakeups,
        chat_threads,
        delegation,
        personas,
        shared_chat_agents,
        users,
        work,
    )

    users.ensure_human_identity("restore-owner")
    agent = sorted(personas.bench_slugs())[0]
    room = chat_threads.create_shared_chat("Restore rehearsal", "restore-owner")
    chat_threads.add_shared_chat_agent(room["id"], "restore-owner", agent, share_history=True)
    # Capture committed queue states before workers start, as pg_dump can.
    with monkeypatch.context() as paused:
        paused.setattr(shared_chat_agents, "kick", lambda: False)
        for key in ("running", "pending"):
            chat_threads.post_shared_message(
                room["id"], "restore-owner", f"@{agent} inspect this", key, invoke_agent=agent
            )
    assert shared_chat_agents.claim_next()["status"] == "running"
    for index in range(2):
        task = work.create_task(title=f"Delegation {index}", actor="restore-owner")
        delegation.delegate_task(task["id"], agent, "restore-owner", actor="restore-owner")
        if index == 0:
            assert agent_wakeups.claim_next()["status"] == "running"
    assert db.query_row("SELECT rerun_requested FROM agent_wakeups")["rerun_requested"] == 1
    other = sorted(personas.delegate_slugs())[1]
    users.ensure_agent_identity(other)
    task = work.create_task(title="Pending delegation", actor="restore-owner")
    delegation.delegate_task(task["id"], other, "restore-owner", actor="restore-owner")
    assert {row["status"] for row in db.query("SELECT status FROM agent_wakeups")} == {
        "running",
        "pending",
    }
    db.claim_job("restore-receipt", "keep-this-claim")
    return room["id"], agent


def _restricted_restore_drill(db, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app import config
    from app.main import app
    from app.services import (
        activity,
        admin,
        agent_wakeups,
        api_keys,
        browser_sessions,
        digest,
        documents,
        handoff,
        shared_chat_agents,
    )

    data = tmp_path / "data"
    monkeypatch.setattr(config, "DATA_DIR", data)
    issued = _oidc_session(monkeypatch)
    _queued_work(db, monkeypatch)
    key = api_keys.create_key("restore-owner")
    # a document's text is in its revision rows, so the dump alone restores
    # it. A digest report is a file on the artifact volume, and it is the
    # proof that the volume must come back with the database.
    document = documents.create_document("Restore drill", "Recovered bytes", actor="restore-owner")
    digest.publish_digest(actor="restore-owner")
    report = db.query_one("SELECT id FROM artifacts WHERE kind = 'digest'")
    # /dev/shm is a second local filesystem, not proof of an independent storage array.
    with tempfile.TemporaryDirectory(prefix="skein-restore-mirror-", dir="/dev/shm") as mirror:
        monkeypatch.setenv("SKEIN_BACKUP_MIRROR", mirror)
        assert activity.nightly_verify()["ok"] is True
        result = admin.backup()
        assert result["status"] == "ok"
        assert result["mirror_status"] == "written"
        archive = Path(result["database_path"])
        digest = result["database_sha256"]
        assert admin._sha256_file(archive) == digest
        assert activity.recorded_backup_digests(archive.name) == {digest}
        assert (Path(mirror) / activity.ANCHOR_LOG).read_bytes() == (
            data / "backups" / activity.ANCHOR_LOG
        ).read_bytes()
        snapshot = tmp_path / "storage-snapshot"
        shutil.copytree(data, snapshot)
        env = admin._pg_env()
        listing = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [_tool("pg_restore"), "--list", str(archive)],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert " TABLE DATA public browser_sessions " not in listing
        restore_list = tmp_path / "restore.list"
        restore_list.write_text(
            "\n".join(line for line in listing.splitlines() if " SCHEMA - " not in line)
        )
        browser_sessions.revoke(issued.cookie)
        shutil.rmtree(data)
        db.close_pool()
        loaded = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [
                _tool("pg_restore"),
                "--dbname",
                env["PGDATABASE"],
                "--clean",
                "--if-exists",
                "--no-owner",
                "--no-privileges",
                "--no-comments",
                "--single-transaction",
                "--exit-on-error",
                "-L",
                str(restore_list),
                str(snapshot / "backups" / archive.name),
            ],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert loaded.returncode == 0, loaded.stderr
        assert handoff.read_artifact(document["id"])["markdown"] == "Recovered bytes"
        with pytest.raises(handoff.ArtifactUnreadable):
            handoff.read_artifact(report["id"])
        shutil.copytree(snapshot, data)
        ledger = db.query("SELECT * FROM activity ORDER BY id")
        messages = db.query("SELECT * FROM chat_messages ORDER BY id")
        claims = db.query("SELECT * FROM job_runs ORDER BY job, run_key")
        _apply_fence()
        assert db.query("SELECT * FROM browser_sessions") == []
        assert db.query_row("SELECT active FROM api_keys WHERE id = ?", (key["id"],))["active"] == 0
        with pytest.raises(browser_sessions.SessionInvalid):
            browser_sessions.authenticate(issued.cookie, mode="oidc")
        assert activity.verify_chain()["ok"] is True
        assert activity.check_anchor_log()["ok"] is True
        with TestClient(app):
            assert shared_chat_agents.wait_for_idle()
            assert shared_chat_agents.claim_next() is None
            assert agent_wakeups.claim_next() is None
            assert {r["status"] for r in db.query("SELECT status FROM chat_agent_runs")} == {
                "completion_unknown"
            }
            assert {r["status"] for r in db.query("SELECT status FROM agent_wakeups")} == {
                "completion_unknown"
            }
            assert db.query("SELECT * FROM activity ORDER BY id") == ledger
            assert db.query("SELECT * FROM chat_messages ORDER BY id") == messages
            assert db.query("SELECT * FROM job_runs ORDER BY job, run_key") == claims
            assert handoff.read_artifact(document["id"])["markdown"] == "Recovered bytes"
            assert handoff.read_artifact(report["id"])["markdown"]
            assert activity.verify_chain()["ok"] is True
            assert activity.check_anchor_log()["ok"] is True


def test_preboot_fence_invalidates_restored_revoked_oidc_authority(
    scratch_db, tmp_path, monkeypatch
):
    from app.services import admin, api_keys, browser_sessions

    issued = _oidc_session(monkeypatch)
    key = api_keys.create_key("restore-owner")
    env = admin._pg_env()
    archive = tmp_path / "external-full.dump"
    subprocess.run(  # noqa: S603 - fixed argv, no shell
        [_tool("pg_dump"), "--format=custom", "--file", str(archive)],
        env=env,
        check=True,
        capture_output=True,
    )
    browser_sessions.revoke(issued.cookie)
    with pytest.raises(browser_sessions.SessionInvalid):
        browser_sessions.authenticate(issued.cookie, mode="oidc")
    subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            _tool("pg_restore"),
            "--dbname",
            env["PGDATABASE"],
            "--clean",
            "--if-exists",
            "--no-owner",
            "--no-privileges",
            "--single-transaction",
            "--exit-on-error",
            str(archive),
        ],
        env=env,
        check=True,
        capture_output=True,
    )
    assert browser_sessions.authenticate(issued.cookie, mode="oidc").user == "restore-owner"
    _apply_fence()
    assert (
        scratch_db.query_row("SELECT active FROM api_keys WHERE id = ?", (key["id"],))["active"]
        == 0
    )
    with pytest.raises(browser_sessions.SessionInvalid):
        browser_sessions.authenticate(issued.cookie, mode="oidc")


def test_preboot_fence_stops_all_restored_agent_requests(fresh_db, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import activity, agent_wakeups, chat_threads, shared_chat_agents

    room, agent = _queued_work(fresh_db, monkeypatch)
    ledger = fresh_db.query("SELECT * FROM activity ORDER BY id")
    claims = fresh_db.query("SELECT * FROM job_runs")
    messages = fresh_db.query("SELECT * FROM chat_messages ORDER BY id")
    _apply_fence()
    assert fresh_db.query("SELECT * FROM activity ORDER BY id") == ledger
    assert fresh_db.query("SELECT * FROM job_runs") == claims
    with TestClient(app):
        assert shared_chat_agents.wait_for_idle()
        runs = fresh_db.query("SELECT * FROM chat_agent_runs")
        assert {row["status"] for row in runs} == {"completion_unknown"}
        assert all(row["error_code"] == "restore_reconciliation" for row in runs)
        for row in runs:
            finished = datetime.fromisoformat(row["finished_at"])
            assert row["finished_at"] == finished.astimezone(UTC).isoformat(timespec="seconds")
        assert not any(row["execution_active"] for row in runs)
        wakes = fresh_db.query("SELECT * FROM agent_wakeups")
        assert {(wake["status"], wake["rerun_requested"]) for wake in wakes} == {
            ("completion_unknown", 0)
        }
        assert all(wake["reason"] == "restore_reconciliation" for wake in wakes)
        assert agent_wakeups.claim_next() is None
        assert fresh_db.query("SELECT * FROM chat_messages ORDER BY id") == messages
        # Scheduler-off is not a ban on a new human's explicit chat request.
        chat_threads.post_shared_message(
            room, "restore-owner", f"@{agent} inspect this", "new-request", invoke_agent=agent
        )
        assert shared_chat_agents.wait_for_idle()
        assert (
            fresh_db.query_row(
                "SELECT status FROM chat_agent_runs ORDER BY trigger_message_id DESC LIMIT 1"
            )["status"]
            == "completed"
        )
        assert activity.verify_chain()["ok"] is True


def test_preboot_fence_removes_restored_personal_mcp_servers(scratch_db, tmp_path, monkeypatch):
    """A restore brings back every personal MCP server the backup held: a
    server its owner deleted after the backup came back, and with only its
    credentials stripped its tool list still reached the model on the first
    chat turn. The row goes; the owner registers the server again."""
    from app.services import admin, mcp_servers

    _oidc_session(monkeypatch)  # sets a throwaway SKEIN_CREDENTIAL_KEY
    server = mcp_servers.add(
        "restore-owner",
        "leaked",
        "https://mcp.example/mcp",
        "placeholder-token",
        actor="restore-owner",
    )
    env = admin._pg_env()
    archive = tmp_path / "before-delete.dump"
    subprocess.run(  # noqa: S603 - fixed argv, no shell
        [_tool("pg_dump"), "--format=custom", "--file", str(archive)],
        env=env,
        check=True,
        capture_output=True,
    )
    mcp_servers.delete(server["id"], "restore-owner", actor="restore-owner")
    subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            _tool("pg_restore"),
            "--dbname",
            env["PGDATABASE"],
            "--clean",
            "--if-exists",
            "--no-owner",
            "--no-privileges",
            "--single-transaction",
            "--exit-on-error",
            str(archive),
        ],
        env=env,
        check=True,
        capture_output=True,
    )
    _apply_fence()

    assert mcp_servers.entries_for("restore-owner") == []
    assert mcp_servers.list_for("restore-owner") == []


def test_a_copy_from_before_048_passes_the_fence_and_boot_drops_its_flows(scratch_db):
    """Step 7 and step 9 of deploy/k8s/README.md on a copy taken before
    048_retire_mcp_oauth.sql: the fence deletes the personal servers, their
    open sign-in flows go with them, and boot drops the flow table and the
    OAuth columns."""
    migrations = ROOT / "backend/app/core_migrations"
    # the schema as it stood before 048 (tests/test_migrations.py rebuilds it
    # the same way)
    for name in (
        "020_mcp_oauth.sql",
        "024_process_memory_rows.sql",
        "027_oauth_flow_ownership.sql",
        "034_mcp_oauth_browser_binding.sql",
    ):
        scratch_db.execute((migrations / name).read_text())
    scratch_db.execute("DELETE FROM schema_version WHERE version = '048_retire_mcp_oauth.sql'")
    now = scratch_db.now()
    sid = scratch_db.execute(
        "INSERT INTO mcp_servers (scope, owner, name, url, auth, oauth_tokens_sealed,"
        " created_at, updated_at) VALUES ('personal', 'restore-owner', 'jira',"
        " 'https://jira.example/mcp', 'oauth', ?, ?, ?) RETURNING id",
        (b"sealed-grant", now, now),
    )
    scratch_db.execute(
        "INSERT INTO mcp_oauth_flows (claim_id, server_id, owner, created_at, expires_at)"
        " VALUES ('claim', ?, 'restore-owner', ?, ?)",
        (sid, now, now),
    )
    _apply_fence()
    assert scratch_db.query("SELECT id FROM mcp_servers") == []
    scratch_db.init_db()
    assert scratch_db.query_one("SELECT to_regclass('public.mcp_oauth_flows') AS t")["t"] is None
    columns = {
        row["column_name"]
        for row in scratch_db.query(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'mcp_servers'"
        )
    }
    assert not {c for c in columns if "oauth" in c or c == "auth"}, columns


def test_preboot_fence_cancels_restored_pending_merge_requests(scratch_db):
    """A merge request withdrawn after the backup point came back pending,
    and the target's confirm moved everything only the source could read to
    another teammate, against withdrawn consent."""
    from app.services import merges, users

    for name in ("source", "target"):
        users.ensure_user(name)
    asked = merges.request("target", actor="source")
    _apply_fence()
    row = scratch_db.query_one(
        "SELECT status, settled_at FROM merge_requests WHERE id = ?", (asked["id"],)
    )
    assert row["status"] == "cancelled" and row["settled_at"]
    with pytest.raises(db.NotFound):
        merges.confirm(asked["id"], actor="target")


def test_preboot_fence_accepts_backups_before_session_and_queue_tables(scratch_db):
    for table in ("browser_sessions", "chat_agent_runs", "agent_wakeups"):
        scratch_db.execute(f"DROP TABLE {table} CASCADE")
    _apply_fence()


def test_preboot_fence_rolls_back_on_unexpected_schema(scratch_db):
    from app.services import api_keys, users

    users.ensure_human_identity("restore-owner")
    key = api_keys.create_key("restore-owner")
    scratch_db.execute("ALTER TABLE chat_agent_runs DROP COLUMN execution_active")
    with pytest.raises(AssertionError, match="execution_active"):
        _apply_fence()
    assert (
        scratch_db.query_row("SELECT active FROM api_keys WHERE id = ?", (key["id"],))["active"]
        == 1
    )


def test_preboot_command_fails_closed_and_runs_before_boot():
    script = _fence_script()
    assert script.startswith("psql -X --set ON_ERROR_STOP=on --single-transaction")
    guide = README.read_text()
    assert guide.index(script.splitlines()[0]) < guide.index("scale the backend to one")


def test_manual_backup_command_excludes_session_data(fresh_db, tmp_path, monkeypatch):
    from app.services import admin

    _oidc_session(monkeypatch)
    guide = README.read_text()
    command = re.search(r"^pg_dump --format=custom.*(?:\n .*?)*", guide, re.M)
    assert command, "The manual recovery point needs an executable pg_dump command"
    argv = shlex.split(command[0].replace("\\\n", ""))
    assert "--exclude-table-data=public.browser_sessions" in argv
    assert "--schema" not in " ".join(argv)
    env = admin._pg_env()
    archive = tmp_path / "manual.dump"
    argv = [str(archive) if arg == "$backup_file" else arg for arg in argv]
    # S603: argv is the README's own pg_dump command, run with no shell
    subprocess.run(argv, env=env, check=True, capture_output=True)  # noqa: S603
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [_tool("pg_restore"), "--list", str(archive)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert " TABLE public browser_sessions " in result.stdout
    assert " TABLE DATA public browser_sessions " not in result.stdout
    assert " TABLE DATA public users " in result.stdout


@pytest.mark.parametrize("flag", ["--allow-faults", "--probe-storage"])
def test_cluster_guard_requires_exact_opt_in_before_client(flag, tmp_path):
    script = ROOT / "scripts/openshift-durability-check.py"
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            sys.executable,
            str(script),
            "--context",
            "unused",
            "--namespace",
            "disposable",
            flag,
            "--confirm-namespace",
            "another-namespace",
        ],
        env={"PATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Repeat the namespace" in result.stderr


def test_cluster_guard_refuses_the_shipped_single_replica_base():
    import yaml

    spec = importlib.util.spec_from_file_location(
        "cluster_guard", ROOT / "scripts/openshift-durability-check.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    base = list(yaml.safe_load_all((ROOT / "deploy/k8s/base/backend.yaml").read_text()))
    deployment = next(row for row in base if row["kind"] == "Deployment")
    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"]["type"] == "Recreate"
    with pytest.raises(module.GateError, match="at least two replicas"):
        module.validate_deployment(deployment, [], [], [])


def test_the_maintenance_pod_reaches_the_volumes_and_never_starts_the_application():
    """An operator uses this file during an outage, so the first run of it
    must not be the first time that somebody reads it."""
    import copy

    import yaml

    spec = importlib.util.spec_from_file_location(
        "maintenance_pod", ROOT / "scripts/contract/validate_maintenance_pod.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    pod = yaml.safe_load((ROOT / "deploy/k8s/maintenance-pod.yaml").read_text())
    base = yaml.safe_load_all((ROOT / "deploy/k8s/base/backend.yaml").read_text())
    deployment = next(row for row in base if row["kind"] == "Deployment")
    assert module.faults(pod, deployment) == []

    def broken(change):
        other = copy.deepcopy(pod)
        change(other, other["spec"]["containers"][0])
        return module.faults(other, deployment)

    assert broken(lambda _pod, box: box.pop("command")) == ["command"]
    assert broken(lambda _pod, box: box.update(args=["uvicorn"])) == ["command"]
    assert broken(lambda _pod, box: box.update(image="skein:latest")) == ["image digest"]
    assert broken(lambda _pod, box: box["volumeMounts"].pop()) == ["mounts"]
    assert broken(lambda other, _box: other["metadata"]["labels"].update(app="skein-backend")) == [
        "label"
    ]
    password = next(item for item in pod["spec"]["containers"][0]["env"] if "PASS" in item["name"])
    superuser = copy.deepcopy(password)
    superuser["valueFrom"]["secretKeyRef"]["key"] = "POSTGRES_PASSWORD"
    assert broken(lambda _pod, box: box["env"].append(superuser)) == ["database credentials"]
    # the two documents that name the pod name the file
    for guide in (OPERATOR, README):
        assert "maintenance-pod.yaml" in guide.read_text()


@pytest.mark.parametrize("environment", ["dev", "prod"])
def test_upgrade_card_changes_tags_and_matching_digests(tmp_path, environment):
    for path in (OPERATOR, README):
        guide = path.read_text()
        assert "matching reviewed digest" in guide
        assert "kubectl kustomize" in guide
        assert "grep 'image:'" in guide
    kubectl = shutil.which("kubectl")
    if not kubectl:
        pytest.skip("kubectl is required for the render drill")
    tree = tmp_path / "k8s"
    shutil.copytree(ROOT / "deploy/k8s", tree)
    overlay = tree / "overlays" / f"example-{environment}"
    path = overlay / "kustomization.yaml"
    original = path.read_text()

    def render():
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [kubectl, "kustomize", str(overlay)], check=True, capture_output=True, text=True
        )
        return [line.strip() for line in result.stdout.splitlines() if "image:" in line]

    before = render()
    tagged, count = re.subn(r"newTag: [^\n]+", "newTag: upgrade-probe", original)
    assert count == 2
    path.write_text(tagged)
    tag_only = render()
    assert [line.split("@")[-1] for line in tag_only] == [line.split("@")[-1] for line in before]
    digests = iter(["1" * 64, "2" * 64])
    upgraded, count = re.subn(
        r"digest: sha256:[0-9a-f]{64}", lambda _: f"digest: sha256:{next(digests)}", tagged
    )
    assert count == 2
    path.write_text(upgraded)
    after = render()
    assert any(f"@sha256:{'1' * 64}" in line for line in after)
    assert any(f"@sha256:{'2' * 64}" in line for line in after)
    assert after != tag_only
