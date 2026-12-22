"""Per-teammate API keys: lifecycle, attribution, the admin kill switch, and self-service key requests."""

from datetime import UTC

import pytest


def _bootstrap(owner="tester", label="test"):
    # first key comes from the out-of-band bootstrap (python -m app.bootstrap_key)
    from app.services.api_keys import create_key

    return create_key(owner, label)


def test_api_key_lifecycle_and_attribution(client):
    # minting via the API needs an existing key (X-User alone must not mint)
    assert client.post("/api/keys", json={"label": "spoof"}).status_code == 403
    boot = _bootstrap()
    created = client.post(
        "/api/keys",
        json={"label": "cli"},
        headers={"Authorization": f"Bearer {boot['key']}"},
    ).json()
    key = created["key"]
    assert key.startswith("sk-skein-")

    # key authenticates and attributes as its owner, ignoring X-User
    out = client.post(
        "/api/capture",
        json={"text": "todo: via key"},
        headers={"Authorization": f"Bearer {key}", "X-User": "someone-else"},
    ).json()
    # read with the key: a keyed capture starts at "only you"
    tasks = client.get("/api/tasks", headers={"Authorization": f"Bearer {key}"}).json()
    assert tasks[0]["created_by"] == "tester"

    # listing needs strong identity too: a bare X-User names anyone, so a weak
    # caller must not read whose keys exist, their labels, or their last use
    assert client.get("/api/keys").status_code == 403
    keys = client.get("/api/keys", headers={"Authorization": f"Bearer {boot['key']}"}).json()
    assert keys[0]["last_used_at"] is not None
    assert "key" not in keys[0]  # full key never re-exposed

    # the same fact via whoami is gated the same way, or the count leaks
    assert client.get("/api/whoami").json()["keys_minted"] == 0
    strong_who = client.get(
        "/api/whoami", headers={"Authorization": f"Bearer {boot['key']}"}
    ).json()
    assert strong_who["strong"] and strong_who["keys_minted"] >= 1

    # revoking also requires strong identity
    assert client.delete(f"/api/keys/{created['id']}").status_code == 403
    client.delete(f"/api/keys/{created['id']}", headers={"Authorization": f"Bearer {boot['key']}"})
    # a presented-but-revoked key is a hard 401 - never a silent fallback
    r = client.post(
        "/api/capture",
        json={"text": "x"},
        headers={"Authorization": f"Bearer {key}", "X-User": "tester"},
    )
    assert r.status_code == 401
    assert out  # earlier keyed write succeeded


def test_admin_key_visibility_and_kill_switch(client, monkeypatch):
    from app import config

    boot = _bootstrap()
    other = _bootstrap("other-person", "one")
    strong = {"Authorization": f"Bearer {boot['key']}"}

    # key metadata is admin surface now - weak identity is a 403
    assert client.get("/api/admin/keys").status_code == 403
    # every person's key labels and last use: under the trusted-header
    # fallback every key holder is an administrator, so this read takes one
    # named in SKEIN_ADMINS
    assert client.get("/api/admin/keys", headers=strong).status_code == 403
    monkeypatch.setattr(config, "ADMINS", frozenset({"tester"}))
    all_keys = client.get("/api/admin/keys", headers=strong).json()
    owners = {k["owner"] for k in all_keys}
    assert "other-person" in owners
    monkeypatch.setattr(config, "ADMINS", frozenset())

    # the kill switch requires strong identity - a spoofed header can't nuke keys
    assert client.post("/api/admin/keys/revoke-all").status_code == 403
    out = client.post(
        "/api/admin/keys/revoke-all", headers={"Authorization": f"Bearer {boot['key']}"}
    ).json()
    assert out["revoked"] >= 2
    # after the kill switch no strong identity remains - verify via the service
    from app.services.api_keys import list_all_keys

    assert all(not k["active"] for k in list_all_keys())
    assert other  # both bootstrapped keys revoked


def test_api_key_satisfies_shared_token_gate(client, monkeypatch):
    from app import config

    key = _bootstrap()["key"]
    monkeypatch.setattr(config, "API_TOKEN", "sekrit")
    assert client.get("/api/tasks").status_code == 401
    ok = client.get("/api/tasks", headers={"Authorization": f"Bearer {key}"})
    assert ok.status_code == 200


def test_key_request_rejects_anonymous(client):
    r = client.post("/api/keys/request", headers={"X-User": ""})
    assert r.status_code == 400
    assert "No name is picked" in r.json()["detail"]


def test_key_request_refiles_after_notification_read(client):
    # no SKEIN_ADMINS in the test config: the team gets it, and the reply says so
    assert client.post("/api/keys/request").json() == {
        "requested": True,
        "already_pending": False,
        "to_team": True,
    }
    assert client.post("/api/keys/request").json()["already_pending"] is True
    notes = client.get("/api/notifications").json()
    assert any("requests a personal API key" in n["message"] for n in notes)
    client.post("/api/notifications/read", json={"notification_id": 0})  # dismiss all
    assert client.post("/api/keys/request").json()["already_pending"] is False


def test_verify_key_throttles_the_last_used_stamp(client, fresh_db):
    from datetime import datetime, timedelta

    from app.services.api_keys import create_key, verify_key

    key = create_key("tester", "probe")["key"]

    recent = (datetime.now(UTC) - timedelta(seconds=30)).isoformat(timespec="seconds")
    fresh_db.execute("UPDATE api_keys SET last_used_at = ?", (recent,))
    assert verify_key(key) == "tester"
    assert fresh_db.query_row("SELECT last_used_at FROM api_keys")["last_used_at"] == recent

    stale = (datetime.now(UTC) - timedelta(seconds=120)).isoformat(timespec="seconds")
    fresh_db.execute("UPDATE api_keys SET last_used_at = ?", (stale,))
    assert verify_key(key) == "tester"
    assert fresh_db.query_row("SELECT last_used_at FROM api_keys")["last_used_at"] != stale

    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat(timespec="seconds")
    fresh_db.execute("UPDATE api_keys SET last_used_at = ?", (future,))
    assert verify_key(key) == "tester"  # a clock-step stamp rewrites instead of freezing
    assert fresh_db.query_row("SELECT last_used_at FROM api_keys")["last_used_at"] != future


def test_an_inactive_account_cannot_get_a_key(fresh_db):
    """Deactivation revokes every key. One minted after it is live again as
    soon as somebody reactivates the account."""
    from app.services import api_keys, users

    users.ensure_user("ava")
    users.set_active("ava", False)
    with pytest.raises(ValueError, match="not active"):
        api_keys.create_key("ava")
    assert api_keys.active_key_count("ava") == 0


@pytest.mark.parametrize("page", ["own", "all"])
def test_a_full_key_list_drops_revoked_keys_before_a_live_one(fresh_db, monkeypatch, page):
    """The list is where a person or an admin revokes a key. An old live key
    pushed off it by newer revoked ones cannot be found or revoked there."""
    from app.services import api_keys, users

    users.ensure_user("ava")
    live = api_keys.create_key("ava")["id"]
    api_keys.revoke_key(api_keys.create_key("ava")["id"], "ava")
    monkeypatch.setattr(api_keys, "LIST_LIMIT", 1)
    listed = api_keys.list_keys("ava") if page == "own" else api_keys.list_all_keys()
    assert [row["id"] for row in listed] == [live]


def test_revoking_one_key_cancels_the_merge_its_owner_asked_for(fresh_db):
    """A stolen key can file a merge request. Its owner revokes the key, and a
    request left open still moves their account when the target confirms it."""
    from app.services import api_keys, merges, users

    for name in ("ava", "mal"):
        users.ensure_user(name)
    key = api_keys.create_key("ava")
    filed = merges.request("mal", actor="ava")
    api_keys.revoke_key(key["id"], "ava")
    with pytest.raises(fresh_db.NotFound):
        merges.confirm(filed["id"], actor="mal")


def test_a_key_minted_at_the_server_says_so_in_its_owners_feed(fresh_db, monkeypatch):
    """The operator's mint was logged as the owner's own action, so the owner
    could not tell a key issued for them from one they made."""
    import sys

    from app import bootstrap_key
    from app.services import users

    users.ensure_user("ava")
    monkeypatch.setattr(sys, "argv", ["bootstrap_key", "ava", "laptop"])
    monkeypatch.setattr(bootstrap_key.db, "init_db", lambda: None)
    bootstrap_key.main()
    row = fresh_db.query_one("SELECT actor, detail FROM activity WHERE action = 'create_api_key'")
    assert row["actor"] == "ava" and "minted at the server" in row["detail"]


def test_a_key_request_reaches_the_named_administrators_only(client, fresh_db, monkeypatch):
    """The request went to the whole team, and who asked for a key is only
    the business of whoever mints one."""
    from app import config

    monkeypatch.setattr(config, "ADMINS", frozenset({"ops", "lee"}))
    client.post("/api/keys/request", headers={"X-User": "dana"})
    notes = fresh_db.query('SELECT "user", message FROM notifications')
    assert sorted(n["user"] for n in notes) == ["lee", "ops"]
    assert client.post("/api/keys/request", headers={"X-User": "dana"}).json()["already_pending"]


def test_a_sign_in_name_can_request_a_key_and_a_shell_word_cannot(fresh_db):
    """An OIDC user name is often an email address, and "@" refused every
    such person. Shell metacharacters stay refused: the notice is written to
    be pasted into a root shell."""
    from app.services import api_keys

    api_keys.request_key("ava.lee@example.com", strong=True)
    notes = fresh_db.query("SELECT message FROM notifications")
    assert any("bootstrap_key ava.lee@example.com" in n["message"] for n in notes)
    # a validated sign-in is not a self-asserted name
    assert not any("self-asserted" in n["message"] for n in notes)
    # PowerShell expands a leading "@" ("@true" becomes True), and a leading
    # "-" reads as an option
    for word in ("ava;reboot", "@true", "-h"):
        with pytest.raises(ValueError, match="server command that mints a key"):
            api_keys.request_key(word)


def test_a_key_request_is_matched_by_the_exact_name(fresh_db):
    """LIKE read "_" as a wildcard: after "axb" asked, a request from "a_b"
    counted as already pending and reached nobody."""
    from app.services import api_keys

    assert api_keys.request_key("axb")["already_pending"] is False
    assert api_keys.request_key("a_b")["already_pending"] is False
    assert api_keys.request_key("a_b")["already_pending"] is True
