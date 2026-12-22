"""The versioned context pack: it versions only on change, and scopes to an engagement."""

import json
import threading

import pytest

from app import config


def test_context_pack_versions_only_on_change(client):
    client.post("/api/decisions", json={"title": "Ship weekly", "decision": "always"})
    pack = client.get("/api/context-pack").json()
    assert pack["version"] == 1
    assert "Ship weekly" in pack["content"]

    again = client.post("/api/context-pack/publish").json()
    assert again["changed"] is False and again["version"] == 1

    client.post(
        "/api/notes", json={"topic": "convention: PR size", "content": "keep diffs under 400 lines"}
    )
    bumped = client.post("/api/context-pack/publish").json()
    assert bumped["changed"] is True and bumped["version"] == 2
    pack = client.get("/api/context-pack").json()
    assert "PR size" in pack["content"]


def test_context_pack_file_failure_rolls_back_the_version(fresh_db, monkeypatch):
    from app.services import context_pack

    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(context_pack.artifact_files, "publish", fail)
    with pytest.raises(OSError, match="disk full"):
        context_pack.publish_pack(actor="mira")
    assert fresh_db.query_one("SELECT id FROM context_packs") is None


def test_context_pack_repairs_a_missing_archive(fresh_db):
    from app.services import context_pack

    first = context_pack.publish_pack(actor="mira")
    path = context_pack._pack_path(0, first["version"])[1]
    path.unlink()
    repeated = context_pack.publish_pack(actor="mira")
    assert repeated["changed"] is False
    assert path.is_file()
    assert "# Team context pack" in path.read_text(encoding="utf-8")


def test_a_publish_that_loses_the_version_race_answers_with_the_winner(fresh_db, monkeypatch):
    """Two publishers read the same last version, and the index refuses the
    second insert. Without a savepoint the refused statement aborts the whole
    transaction, and the read of the winner's row fails after it."""
    from app.services import context_pack

    winner = context_pack.publish_pack(actor="mira")
    fresh_db.execute(
        "INSERT INTO lessons (lesson, created_at) VALUES ('new', ?)", (fresh_db.now(),)
    )
    real, calls = context_pack.latest_pack, []

    def stale_first(crew_id=0):
        calls.append(crew_id)
        return None if len(calls) == 1 else real(crew_id)

    monkeypatch.setattr(context_pack, "latest_pack", stale_first)
    lost = context_pack.publish_pack(actor="bo")
    assert (lost["version"], lost["changed"]) == (winner["version"], False)


def test_members_of_a_deactivated_crew_keep_reading_its_pack(fresh_db):
    """Deactivating a crew stops new rows. The members keep the record they
    already have, and crews.assert_writable here takes it from them."""
    from app.services import context_pack, crews, scope, users

    users.ensure_user("ava")
    crew = crews.create_crew("Platform", actor="ava")["id"]
    published = context_pack.publish_pack(
        actor="ava", crew_id=crew, viewer=scope.Viewer("ava", True)
    )
    crews.update_crew(crew, active=False, actor="ava")
    # the crews are read when the Viewer is built, so build it again
    read = context_pack.get_pack(actor="ava", crew_id=crew, viewer=scope.Viewer("ava", True))
    assert read["version"] == published["version"]


def test_concurrent_archive_repairs_recheck_after_the_lock(fresh_db, monkeypatch):
    from app.services import context_pack

    first = context_pack.publish_pack(actor="mira")
    path = context_pack._pack_path(0, first["version"])[1]
    expected = path.read_bytes()
    path.unlink()
    barrier = threading.Barrier(2)
    acquired = 0
    guard = threading.Lock()
    local = threading.local()
    original_lock = context_pack.db.name_lock
    original_log = context_pack.db.log_activity

    def synchronize(namespace, name):
        nonlocal acquired
        barrier.wait(timeout=3)  # both observed the missing file before locking
        original_lock(namespace, name)
        with guard:
            acquired += 1
            local.second = acquired == 2

    def fail_if_second(*args, **kwargs):
        if getattr(local, "second", False):
            raise RuntimeError("second repair rolls back")
        return original_log(*args, **kwargs)

    monkeypatch.setattr(context_pack.db, "name_lock", synchronize)
    monkeypatch.setattr(context_pack.db, "log_activity", fail_if_second)
    errors = []

    def repair():
        try:
            context_pack.publish_pack(actor="mira")
        except Exception as exc:
            errors.append(exc)

    workers = [threading.Thread(target=repair) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(4)
    assert errors == []
    assert path.read_bytes() == expected


def test_engagement_pack_scoped(client, fresh_db):
    from app.services import blockers, engagements, work

    engagements.create_engagement(
        "Retrieval spike",
        kind="experiment",
        timebox_end="2026-08-15",
        kill_criteria="no lift in 2 weeks",
        outcome="median lookup under 8 min",
        actor="m",
    )
    engagements.create_engagement("Other project", actor="m")
    m = work.create_milestone(title="Eval baseline", project="Retrieval spike", actor="m")
    t = work.create_task(title="build harness", milestone_id=m["id"], actor="m")
    b = blockers.raise_blocker("gpu quota", actor="m")
    work.update_task(t["id"], waiting_on=f"blocker:{b['id']}", actor="m")
    work.create_milestone(title="Unrelated milestone", project="Other project", actor="m")

    pack = client.get("/api/context-pack?engagement=1").json()["content"]
    assert "Retrieval spike" in pack
    assert "median lookup under 8 min" in pack
    assert "kill criteria" in pack.lower() or "Kill criteria" in pack
    assert "build harness" in pack and "waiting on blocker" in pack
    assert "Unrelated milestone" not in pack  # scoped: other engagements stay out
    assert client.get("/api/context-pack?engagement=999").status_code == 404
    # the global pack still works and is versioned
    assert "version" in client.get("/api/context-pack").json()


def test_engagement_pack_reachable_by_agents(fresh_db):
    from app.services.engagements import create_engagement
    from app.tools.portfolio import get_context_pack

    create_engagement("Agent scoped", actor="m")
    import json as j

    out = j.loads(get_context_pack(engagement_id=1))
    assert "Agent scoped" in out["content"]


def test_a_filtered_projection_never_reuses_the_stored_version(fresh_db):
    """Versions bump only when content changes. The filtered read rebuilt a
    different body and returned it under the stored version and created_at,
    so one version identified two bodies and a version-keyed cache kept the
    wrong one."""
    from app.services import context_pack, engagements, scope

    engagements.create_engagement("Visible project", actor="mira")
    engagements.create_engagement("Filtered project", actor="mira")
    viewer = scope.Viewer("mira", True)
    context_pack.publish_pack(actor="mira", viewer=viewer)

    unfiltered = context_pack.get_pack(actor="mira", viewer=viewer, resource_filter=lambda *_: True)
    filtered = context_pack.get_pack(
        actor="mira",
        viewer=viewer,
        resource_filter=lambda entity, entity_id, _attributes: (
            not (entity == "engagement" and entity_id == 2)
        ),
    )
    assert unfiltered["version"] == 1
    assert filtered["version"] == 0
    assert filtered["hash"] != unfiltered["hash"]
    assert "Filtered project" not in filtered["content"]
    assert "policy-filtered" in filtered["content"]


def test_a_filtered_reader_never_receives_the_stored_snapshot(fresh_db):
    """A denied row that has since LEFT the live build (superseded, closed,
    pushed past a section LIMIT) is still inside the stored snapshot. The
    live-build comparison saw no difference and handed that snapshot to the
    reader whose policy denies the row."""
    from app.services import collab, context_pack, scope

    secret = collab.record_decision("Buy NorthCo", "for 40M", decided_by="mira", actor="mira")
    viewer = scope.Viewer("mira", True)
    context_pack.publish_pack(actor="mira", viewer=viewer)
    collab.supersede_decision(
        secret["id"], "Course change", "Do not buy NorthCo", decided_by="mira", actor="mira"
    )

    def deny_secret(entity, entity_id, _attributes):
        return not (entity == "decision" and entity_id == secret["id"])

    filtered = context_pack.get_pack(actor="mira", viewer=viewer, resource_filter=deny_secret)
    assert "Buy NorthCo" not in filtered["content"]
    assert filtered["version"] == 0


def test_the_first_context_pack_read_publishes_outside_the_read_snapshot(client, fresh_db):
    from app import db

    r = client.get("/api/context-pack")
    assert r.status_code == 200, r.text
    assert r.json()["version"] >= 1
    assert db.query_one("SELECT id FROM activity WHERE action = 'publish_context_pack'")


def test_publishing_answers_with_a_file_name_not_a_server_path(client):
    """The publish route answers any caller who may publish, and an absolute
    path told them where the data volume is mounted."""
    body = client.post("/api/context-pack/publish").json()
    assert body["file"] == f"context-pack-v{body['version']}.md"
    assert "path" not in body
    assert str(config.DATA_DIR) not in json.dumps(body)


def test_a_pack_for_a_repository_file_carries_the_workspace_tier_only(client, fresh_db):
    """`skein context --write` puts the pack in a file every reader of the
    repository sees. Filtered by the caller, it carried the caller's private
    tasks and their crews' rows into that file, and docs/VISIBILITY.md says a
    private row reaches no context pack. tier=workspace reads as nobody."""
    from conftest import _strong

    from app.services import engagements, users, work

    users.ensure_user("mira")
    eng = engagements.create_engagement("Atlas", actor="mira")
    work.create_task(title="shared cutover step", engagement_id=eng["id"], actor="mira")
    work.create_task(
        title="my private worry", engagement_id=eng["id"], actor="mira", visibility="private"
    )
    headers = _strong(client, "mira")
    path = f"/api/context-pack?engagement={eng['id']}"
    own = client.get(path, headers=headers).json()["content"]
    assert "my private worry" in own  # the caller's own view keeps it
    repo = client.get(path + "&tier=workspace", headers=headers).json()["content"]
    assert "shared cutover step" in repo
    assert "my private worry" not in repo
    assert client.get(path + "&tier=crew", headers=headers).status_code == 422


def test_a_crew_engagement_says_why_it_has_no_file_pack(client, fresh_db):
    """The caller can read a crew engagement, so "no engagement #N" was false.
    The refusal names the rule and the way to read the pack."""
    from conftest import _strong

    from app.services import crews, engagements, users

    users.ensure_user("mira")
    crew = crews.create_crew("Alpha", actor="mira")["id"]
    eng = engagements.create_engagement("Crew atlas", actor="mira", visibility="crew", crew_id=crew)
    headers = _strong(client, "mira")
    path = f"/api/context-pack?engagement={eng['id']}"
    assert client.get(path, headers=headers).status_code == 200
    refused = client.get(path + "&tier=workspace", headers=headers)
    assert refused.status_code == 400
    assert "without --write" in refused.json()["detail"]


def test_pack_fields_cannot_forge_a_heading(client, fresh_db):
    """An outcome and a kill criterion are one line each: in AGENTS.md a
    newline there writes a heading that a coding agent reads as guidance, and
    a blank one reads as unset."""
    from app.services import engagements

    made = engagements.create_engagement(
        "Retrieval spike",
        kind="experiment",
        timebox_end="2026-10-15",
        kill_criteria="no lift\n# Kill forged",
        outcome="x\n# Outcome forged",
        actor="m",
    )
    pack = client.get(f"/api/context-pack?engagement={made['id']}").json()["content"]
    headings = [line for line in pack.splitlines() if line.lstrip().startswith("#")]
    assert not any("forged" in line for line in headings), headings
    assert "x # Outcome forged" in pack
    blank = engagements.create_engagement(
        "Blank spike", kind="experiment", timebox_end="2026-10-15", kill_criteria="  \n ", actor="m"
    )
    blank_pack = client.get(f"/api/context-pack?engagement={blank['id']}").json()["content"]
    assert "- Kill criteria: unset" in blank_pack


def test_a_file_pack_drops_a_crew_section(client, fresh_db):
    """A crew section is not workspace content, and a repository file's
    readers are the whole team."""
    from conftest import _strong

    from app.services import crews, users

    users.ensure_user("ava")
    crew = crews.create_crew("Platform", actor="ava")["id"]
    ava = _strong(client, "ava")
    own = client.get(f"/api/context-pack?crew={crew}", headers=ava).json()["content"]
    assert "Platform" in own
    written = client.get(f"/api/context-pack?crew={crew}&tier=workspace", headers=ava).json()
    assert "Platform" not in written["content"]
