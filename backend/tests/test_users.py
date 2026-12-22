"""The roster: rename, merge, deactivate, growth interests, the anonymous
exclusion, and the attribution map that must match the schema."""

from pathlib import Path

import pytest

from app import db


def test_merge_backfills_profile_fields_target_never_set(fresh_db):
    from app.services import users

    users.ensure_user("mira")  # target: no theme, no growth interests
    users.ensure_user("Mira K")
    users.set_theme("Mira K", '{"pack":"atelier"}')
    users.set_growth_interests("Mira K", "rust, distributed systems")

    out = users.rename_user("Mira K", "mira")
    assert out["merged"] is True
    assert users.get_theme("mira") == '{"pack":"atelier"}'
    row = users.list_users()
    me = next(u for u in row if u["name"] == "mira")
    assert me["growth_interests"] == "rust, distributed systems"


def test_user_deactivate_needs_strong_identity(client):
    client.post("/api/users/growth-interests", json={"interests": ""}, headers={"X-User": "typo"})
    r = client.post("/api/users/typo/active", json={"active": False})
    assert r.status_code == 403


def test_user_deactivate_removes_from_roster(client, fresh_db):
    from app.services import users

    users.ensure_user("typo")
    users.set_active("typo", False, actor="tester")
    assert "typo" not in [u["name"] for u in users.list_users()]
    # history stays; the row still exists
    assert "typo" in [u["name"] for u in users.list_users(active_only=False)]


def test_deactivating_an_unknown_name_is_absent(client, fresh_db, monkeypatch):
    """A name with no roster row answered 400 "no user with that name" while
    the rename route answered 404 "no user has that name" for the same
    condition: one condition, one wording, and a lookup miss is a 404."""
    from conftest import _strong

    from app import config
    from app.services import users

    users.ensure_user("ava")
    monkeypatch.setattr(config, "ADMINS", ["tester"])
    headers = _strong(client, "tester")
    for name in ("nobody", "Ava"):
        r = client.post(f"/api/users/{name}/active", json={"active": False}, headers=headers)
        assert r.status_code == 404, r.text
        assert r.json()["detail"] == "no user has that name"
    with pytest.raises(db.NotFound):
        users.set_active("nobody", False, actor="tester")


def test_deactivate_revokes_keys(client, fresh_db):
    from app.services import api_keys, users

    users.ensure_user("leaver")
    minted = api_keys.create_key("leaver", label="test")
    assert api_keys.verify_key(minted["key"]) == "leaver"
    out = users.set_active("leaver", False, actor="tester")
    assert out["keys_revoked"] == 1
    assert api_keys.verify_key(minted["key"]) is None


def test_no_key_is_minted_for_a_deactivated_account(client, fresh_db):
    """A mint whose route check passed before the deactivation committed
    reaches the service after it. A key inserted then outlives the
    revocation, and reactivation brings it back."""
    import pytest

    from app.services import api_keys, users

    users.ensure_user("leaver")
    users.set_active("leaver", False, actor="tester")
    with pytest.raises(ValueError, match="not active"):
        api_keys.create_key("leaver", label="late")
    users.set_active("leaver", True, actor="tester")
    assert not fresh_db.query("SELECT 1 FROM api_keys WHERE owner = 'leaver' AND active = 1")


def test_users_all_param_lists_inactive_for_an_administrator_only(client, fresh_db, monkeypatch):
    """The list of who was deactivated is a list of who left. The Settings
    roster needs it to reverse a deactivation, and nobody else does."""
    from conftest import _strong

    from app import config
    from app.services import users

    users.ensure_user("gone")
    users.set_active("gone", False, actor="tester")
    admin = _strong(client)

    def listed(**headers) -> list[str]:
        return [u["name"] for u in client.get("/api/users?all=1", headers=headers).json()]

    assert "gone" not in [u["name"] for u in client.get("/api/users", headers=admin).json()]
    assert "gone" in listed(**admin)
    # a self-asserted name, and a strong caller who is not an administrator
    assert "gone" not in listed()
    monkeypatch.setattr(config, "ADMINS", ["boss"])
    assert "gone" not in listed(**admin)


def test_rename_user_moves_attribution(client, fresh_db):
    from app.services import users, work

    users.ensure_user("Mira")
    work.create_task(title="typo-cased work", assignee="Mira", actor="Mira")
    out = users.rename_user("Mira", "mira", actor="tester")
    assert out["merged"] is False and out["rows_moved"] >= 2
    t = fresh_db.query_one(
        "SELECT assignee, created_by FROM tasks WHERE title = ?", ("typo-cased work",)
    )
    assert t["assignee"] == "mira" and t["created_by"] == "mira"
    names = [u["name"] for u in users.list_users(active_only=False)]
    assert "Mira" not in names and "mira" in names


def test_rename_user_merges_into_existing(client, fresh_db):
    from app.services import adoption, users, work

    users.ensure_user("Mira")
    # planted raw: ensure_user refuses to CREATE a same-kind case variant now,
    # and this test is about repairing a roster that carries one from before
    # that guard - rename-merge is the repair path, so it must keep working
    fresh_db.execute(
        "INSERT INTO users (name, kind, active, created_at) VALUES ('mira', 'human', 1, ?)",
        (fresh_db.now(),),
    )
    adoption.record_use("Mira", "api")
    adoption.record_use("mira", "api")
    work.create_task(title="merge me", assignee="Mira", actor="Mira")
    out = users.rename_user("Mira", "mira", actor="tester")
    assert out["merged"] is True
    row = fresh_db.query_one("SELECT SUM(actions) AS n FROM tool_usage WHERE \"user\" = 'mira'")
    assert row["n"] == 2
    assert not fresh_db.query("SELECT * FROM tool_usage WHERE \"user\" = 'Mira'")
    assert len([u for u in users.list_users(active_only=False) if u["name"].lower() == "mira"]) == 1


def test_rename_route_rejects_a_stale_merge_confirmation(client, fresh_db, monkeypatch):
    from app import config
    from app.services import api_keys, users

    monkeypatch.setattr(config, "ADMINS", frozenset({"operator"}))
    for name in ("operator", "Ava", "Bo"):
        users.ensure_user(name)
    key = api_keys.create_key("operator", label="test")["key"]

    response = client.post(
        "/api/users/Ava/rename",
        json={"new_name": "Bo", "merge": False},
        headers={"Authorization": f"Bearer {key}"},
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "The roster changed after this confirmation. Reload Settings, then confirm the action again."
    }
    names = {row["name"] for row in users.list_users(active_only=False)}
    assert {"Ava", "Bo"} <= names


def test_rename_route_keeps_the_existing_omitted_merge_contract(client, fresh_db, monkeypatch):
    from app import config
    from app.services import api_keys, users

    monkeypatch.setattr(config, "ADMINS", frozenset({"operator"}))
    for name in ("operator", "Ava", "Bo"):
        users.ensure_user(name)
    key = api_keys.create_key("operator", label="test")["key"]

    response = client.post(
        "/api/users/Ava/rename",
        json={"new_name": "Bo"},
        headers={"Authorization": f"Bearer {key}"},
    )

    assert response.status_code == 200
    assert response.json()["merged"] is True


def test_attribution_map_matches_schema(client, fresh_db):
    """Every declared column exists. This is the FORWARD direction only - the
    test below is the one that catches a new column nobody added."""
    from app.services.users import _ATTRIBUTION

    tables = {
        r["name"]
        for r in fresh_db.query(
            "SELECT table_name AS name FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
    }
    for table, cols in _ATTRIBUTION.items():
        assert table in tables, table
        have = {
            c["name"]
            for c in fresh_db.query(
                "SELECT column_name AS name FROM information_schema.columns WHERE table_name = ?",
                (table,),
            )
        }
        for col in cols:
            assert col in have, f"{table}.{col}"


# column names that hold a person. A new table carrying one of these joins
# _ATTRIBUTION or this list, with a reason - the map is what rename_user walks,
# and a column left out of it silently strands that person's rows under the old
# name forever.
_PERSON_SHAPED = frozenset(
    {
        "actor", "added_by", "agent", "asked_by", "assigned_to", "assignee", "author",
        "created_by", "decided_by", "delegated_agent", "lead", "mentioned_by", "owner",
        "person", "proposed_by", "requested_by", "requester", "review_owner", "reviewed_by",
        "sponsor", "steward", "subject", "updated_by", "user",
    }
)  # fmt: skip
# `steward` was missing while this very feature introduced the word
# (crew_members.role = 'steward'). A hand-written list of person-shaped names
# only catches the names somebody thought of, so a column that holds a person
# under a new word is invisible to the rename sweep and a rename orphans it.
# If you add a role, a nominee, an approver or an escalation target, add it
# here in the same commit.

# deliberate absences, each with the consequence of leaving it out
_NOT_RENAMED = {
    ("activity", "actor"): (
        "every chained row's digest covers its actor, so a rewrite breaks"
        " verify_chain permanently at the renamed person's earliest row. The"
        " ledger records what was true when it was written."
    ),
    ("findings", "subject"): (
        "a finding is a weekly snapshot keyed UNIQUE (rule_id, subject, week)."
        " Moving the subject would collide with the renamed person's own row"
        " for the same week, and the message text names the old name anyway."
    ),
    ("finding_dispositions", "subject"): (
        "it points at findings.subject above, and must not drift from it."
    ),
    ("mention_log", "person"): (
        "a dedupe key, not attribution. Left behind, the worst case is one"
        " repeated notification the next time the same row is scanned."
    ),
    ("mention_log", "mentioned_by"): ("the other half of the dedupe key above."),
    ("oidc_identities", "subject"): (
        "an opaque identity-provider identifier, not a Skein roster name"
    ),
    ("browser_sessions", "subject"): (
        "an opaque identity-provider identifier, not a Skein roster name"
    ),
}


def test_no_person_column_is_left_out_of_the_rename_map(client, fresh_db):
    """The reverse direction. Without it, adding a table with a `person` or
    `owner` column passes every gate in the repository while rename_user
    quietly stops being able to move that person."""
    from app.services.users import _ATTRIBUTION

    unlisted = set()
    for row in fresh_db.query(
        "SELECT table_name AS name FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
    ):
        table = row["name"]
        for col in fresh_db.query(
            "SELECT column_name AS name FROM information_schema.columns WHERE table_name = ?",
            (table,),
        ):
            name = col["name"]
            if name not in _PERSON_SHAPED:
                continue
            if name in _ATTRIBUTION.get(table, ()) or (table, name) in _NOT_RENAMED:
                continue
            unlisted.add(f"{table}.{name}")
    assert not unlisted, (
        f"these name a person and rename_user does not move them: {sorted(unlisted)}."
        " Add each to users._ATTRIBUTION, or to _NOT_RENAMED here with the reason."
    )


def test_the_deliberate_absences_are_still_real_columns(client, fresh_db):
    """A reason kept for a column that no longer exists is a reason the next
    reader trusts about something else."""
    from app.services.users import _ATTRIBUTION

    for (table, col), reason in _NOT_RENAMED.items():
        have = {
            c["name"]
            for c in fresh_db.query(
                "SELECT column_name AS name FROM information_schema.columns WHERE table_name = ?",
                (table,),
            )
        }
        assert col in have, f"{table}.{col} is gone - delete its entry"
        assert col not in _ATTRIBUTION.get(table, ()), f"{table}.{col} is in both lists"
        assert reason.strip(), f"{table}.{col} needs a reason"


def test_ensure_user_concurrent_safe(fresh_db):
    from app.services import users

    a = users.ensure_user("sam")
    b = users.ensure_user("sam")
    assert a["id"] == b["id"]
    assert len(users.list_users()) == 1


def test_users_listing_excludes_anonymous(client):
    client.get("/api/briefing", headers={"X-User": ""})  # ensure_user("anonymous")
    names = [u["name"] for u in client.get("/api/users").json()]
    assert "anonymous" not in names
    names_all = [u["name"] for u in client.get("/api/users", params={"all": 1}).json()]
    assert "anonymous" not in names_all


def test_roster_exposes_shared_profile_but_not_other_peoples_theme(client, fresh_db):
    from app.services import users

    users.set_theme("tester", '{"pack":"atelier"}')
    users.set_theme("ava", '{"pack":"ledger"}')
    users.set_growth_interests("ava", "incident command", actor="ava")
    users.share_growth_interests("ava")
    for path in ("/api/users", "/api/users?all=1"):
        response = client.get(path)
        assert response.status_code == 200
        rows = {row["name"]: row for row in response.json()}
        assert rows["tester"]["theme"] == '{"pack":"atelier"}'
        assert "theme" not in rows["ava"]
        assert rows["ava"]["growth_interests"] == "incident command"
        assert set(rows["ava"]) == {
            "id",
            "name",
            "kind",
            "active",
            "created_at",
            "growth_interests",
        }
        assert "identity_owner" not in rows["tester"]
    assert client.get("/api/users/theme", headers={"X-User": "ava"}).json()["theme"] == (
        '{"pack":"ledger"}'
    )


def test_growth_interests_self_declared_and_in_what_if(client, fresh_db):
    client.post(
        "/api/users/growth-interests",
        json={"interests": "RAG evaluation, incident command"},
        headers={"X-User": "chen"},
    )
    from app.services import users

    users.share_growth_interests("chen")
    req = client.post("/api/intake", json={"title": "RAG revamp"}).json()
    out = client.post(
        f"/api/intake/{req['id']}/what-if", json={"people": ["chen", "dana"], "percent": 40}
    ).json()
    by_person = {p["person"]: p for p in out["projection"]}
    assert "RAG" in by_person["chen"]["growth_interests"]
    assert by_person["dana"]["growth_interests"] == ""


def test_an_overlay_persona_slug_is_reserved_from_humans(fresh_db, tmp_path, monkeypatch):
    """The bench-slug guard must see personas added through the overlay, live -
    a cached roster would let a human absorb an overlay persona's identity."""
    import pytest

    from app import config
    from app.services import users

    users.ensure_user("fixer")  # before the overlay exists, the name is free
    (tmp_path / "fixer2.md").write_text("---\nname: Fixer\ndescription: fixes\n---\nYou fix.")
    monkeypatch.setattr(config, "PERSONAS_OVERLAY", tmp_path)
    with pytest.raises(ValueError, match="reserved for a bench persona"):
        users.ensure_user("fixer2")


def test_concurrent_machine_claims_cannot_overwrite_each_other(fresh_db):
    """Two owners claiming one generic agent row: exactly one wins.

    The claim reads identity_owner, refuses if another concern already holds
    it, and then writes - a check-then-write with no index behind it.
    Measured without the identity lock: both claims read GENERIC_AGENT_OWNER,
    both reported success, and the loser's UPDATE overwrote ownership the
    winner had already committed, which is the state the refusal exists to
    prevent."""
    import threading

    from app.services import users

    winners: list[str] = []

    def claim(owner: str) -> None:
        try:
            users.claim_machine_identity("shared-agent", owner)
            winners.append(owner)
        except ValueError:
            pass  # the refusal is the correct outcome for the loser

    for round_ in range(6):
        name = "shared-agent"
        users.ensure_agent_identity(name)
        winners.clear()
        owners = [f"service:alpha{round_}", f"service:beta{round_}"]
        threads = [threading.Thread(target=claim, args=(owner,)) for owner in owners]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(winners) == 1, winners
        row = fresh_db.query_one("SELECT identity_owner FROM users WHERE name = ?", (name,))
        assert row is not None and row["identity_owner"] == winners[0]
        fresh_db.execute("DELETE FROM users WHERE name = ?", (name,))


def test_concurrent_replica_boots_reserve_content_identities_once(fresh_db):
    """Two replicas starting together must both survive startup.

    The identity locks and the ON CONFLICT insert each prevent the race, so
    this fails only when both are gone."""
    import threading

    from app.services import users

    slugs = {f"content-agent-{i}" for i in range(10)}
    errors: list[str] = []
    accepted: list[int] = []

    def boot() -> None:
        try:
            names, _conflicts = users.reserve_content_identities(set(slugs))
            accepted.append(len(names))
        except Exception as exc:  # the crash IS the assertion
            errors.append(type(exc).__name__)

    threads = [threading.Thread(target=boot) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert accepted == [len(slugs)] * 4
    row = fresh_db.query_one(
        "SELECT count(*) AS n FROM users WHERE identity_owner = ?", (users.CONTENT_OWNER,)
    )
    assert row is not None and row["n"] == len(slugs)


def test_growth_interests_stay_with_their_person_until_shared(client, fresh_db):
    """Growth interests reached every caller through the roster, staffing
    what-ifs and the export, while Settings said only "staffing what-ifs"."""
    import json

    from conftest import _strong

    from app.services import admin, intake, portfolio, users

    for name in ("ava", "bob", "cy", "dup"):
        users.ensure_user(name)
    ava, bob = _strong(client, "ava"), _strong(client, "bob")
    share = "/api/users/growth-interests/share"
    assert client.post(share, headers=ava).status_code == 400
    users.set_growth_interests("ava", "ZZRAGZZ", actor="ava")

    def seen(headers):
        rows = client.get("/api/users", headers=headers).json()
        return next(row["growth_interests"] for row in rows if row["name"] == "ava")

    request = intake.submit_request("Need hands", actor="bob")

    def projected():
        return portfolio.what_if(request["id"], ["ava"], 20)["projection"][0]["growth_interests"]

    exported = lambda: "ZZRAGZZ" in Path(admin.export(actor="ops")["path"]).read_text()  # noqa: E731
    assert (seen(ava), seen(bob), projected(), exported()) == ("ZZRAGZZ", "", "", False)
    assert client.get("/api/users/growth-interests", headers=ava).json() == {
        "interests": "ZZRAGZZ",
        "shared": False,
    }
    assert client.post(share, headers={"X-User": "ava"}).status_code in (401, 403)
    assert client.post(share, headers=ava).status_code == 200
    assert client.post(share, headers=ava).status_code == 400
    assert (seen(bob), projected(), exported()) == ("ZZRAGZZ", "ZZRAGZZ", True)

    # a merge brings the flag with the text it backfills
    users.set_growth_interests("dup", "ZZDUPZZ", actor="dup")
    users.share_growth_interests("dup")
    users.rename_user("dup", "cy", actor="ops", expected_merge=True)
    assert users.get_growth_interests("cy") == {"interests": "ZZDUPZZ", "shared": True}
    assert json.dumps(client.get("/api/users", headers=bob).json()).count("ZZDUPZZ") == 1


def test_roster_edits_take_the_named_administrator_test(client, fresh_db):
    """A merge moves what a person reads and a deactivation starts the erasure
    clock: neither is for the trusted-header fallback that makes every key
    holder an administrator."""
    from conftest import _strong

    from app.services import users

    users.ensure_user("bo")
    strong = _strong(client, "ops")
    renamed = client.post("/api/users/bo/rename", json={"new_name": "bob"}, headers=strong)
    assert renamed.status_code == 403
    assert "SKEIN_ADMINS" in renamed.json()["detail"]
    stopped = client.post("/api/users/bo/active", json={"active": False}, headers=strong)
    assert stopped.status_code == 403
    assert "bo" in [u["name"] for u in users.list_users()]


def test_an_administrator_cannot_merge_an_active_room_member(client, fresh_db):
    """The fold admitted the target to every room the source was in, past a
    steward's removal, with no room message: only the consented merge
    (services/merges.py) carries membership."""
    from app.services import chat_threads, users

    for name in ("mira", "dana", "carol"):
        users.ensure_user(name)
    room = chat_threads.create_shared_chat("Launch room", "mira")
    invitation = chat_threads.invite_to_shared_chat(room["id"], "mira", "dana", share_history=True)
    # a pending invitation is membership the steward has offered
    with pytest.raises(ValueError, match="or is in a private shared chat"):
        users.rename_user("dana", "carol", actor="ops", expected_merge=True)
    chat_threads.accept_shared_chat_invitation(invitation["id"], "dana")
    with pytest.raises(ValueError, match="or is in a private shared chat"):
        users.rename_user("dana", "carol", actor="ops", expected_merge=True)
    assert db.query_one("SELECT 1 FROM chat_members WHERE person = 'carol'") is None
    from app.services import crews

    users.ensure_user("eve")
    crew = crews.create_crew("Platform", actor="eve")
    with pytest.raises(ValueError, match="or is in a private shared chat"):
        users.rename_user("eve", "carol", actor="ops", expected_merge=True)
    assert db.query_one("SELECT 1 FROM crew_members WHERE person = 'carol'") is None
    assert crew["id"]


def test_deactivation_keeps_personal_mcp_rows_through_the_grace(fresh_db, monkeypatch):
    """A wrong deactivation must be undoable: the rows go with the account at
    erasure, and only the live connections go at once."""
    from cryptography.fernet import Fernet

    from app import config
    from app.services import mcp_servers, users

    monkeypatch.setattr(config, "CREDENTIAL_KEY", Fernet.generate_key().decode())
    users.ensure_user("ava")
    mcp_servers.add("ava", "notes", "https://notes.example/mcp", actor="ava")
    users.set_active("ava", False, actor="ops")
    assert [row["name"] for row in mcp_servers.list_for("ava")] == ["notes"]
    users.set_active("ava", True, actor="ops")
    assert [row["name"] for row in mcp_servers.list_for("ava")] == ["notes"]


def test_a_merge_folds_rows_both_halves_hold(fresh_db):
    """Two rows for one person usually hold the same things. Each table here
    is unique per person, so an unfolded pair fails the whole merge."""
    from app.services import chat_threads, delegation, notifications, users

    for name in ("mira", "mira-w"):
        users.ensure_user(name)
        chat_threads.create_folder(name, "Pricing")
    notifications.notify("team", "Office closed Friday", tier="digest", link="/")
    note = fresh_db.query_one("SELECT id FROM notifications WHERE \"user\" = 'team'")["id"]
    for name in ("mira", "mira-w"):
        notifications.mark_read(name, note)
    users.rename_user("mira-w", "mira", actor="system", expected_merge=True, consented=True)
    assert chat_threads.list_folders("mira") == ["Pricing"]
    reads = fresh_db.query('SELECT "user" FROM notification_reads')
    assert [r["user"] for r in reads] == ["mira"]

    for name, level in (("scout", "forbidden"), ("scout-b", "notify")):
        users.ensure_user(name, kind="agent")
        delegation.set_authority(name, "note", level, actor="mira")
    users.rename_user("scout-b", "scout", actor="mira", expected_merge=True)
    assert delegation.authority_level("scout", "note") == "forbidden"


def test_a_second_deactivation_keeps_the_first_erase_date(fresh_db):
    """The erase job counts from deactivated_at. A repeat that moved the
    date would keep a departed person's private data for longer."""
    from app.services import users

    users.ensure_user("bo")
    users.set_active("bo", False, actor="ops")
    first = "2026-01-01T00:00:00+00:00"
    fresh_db.execute("UPDATE users SET deactivated_at = ? WHERE name = 'bo'", (first,))
    users.set_active("bo", False, actor="ops")
    row = fresh_db.query_one("SELECT deactivated_at FROM users WHERE name = 'bo'")
    assert row["deactivated_at"] == first


def test_deactivation_drops_the_live_mcp_connections(fresh_db, monkeypatch):
    """A connection holds the person's unsealed token."""
    from app.agents import mcp_tools
    from app.services import users

    dropped: list[str] = []
    monkeypatch.setattr(mcp_tools, "forget_owner", dropped.append)
    users.ensure_user("bo")
    users.set_active("bo", False, actor="ops")
    assert dropped == ["bo"]
