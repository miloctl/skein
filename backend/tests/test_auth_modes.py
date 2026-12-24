"""SKEIN_AUTH_MODE: which identity doors exist, and who administers.

Every other test file runs in trusted-header mode (conftest opts in; the
shipped default is api-key) and pins that behavior; this file pins the
default, the api-key and oidc modes, the fail-closed handling of a broken
auth config, and the StrongUser/AdminUser split.
"""

import json
import os
import re
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from threading import Event, Thread, current_thread
from time import sleep

import pytest

BACKEND = Path(__file__).resolve().parents[1]


def _boot_config(**env):
    """config.py values as a FRESH process reads them. conftest imports config
    once at session start, so monkeypatching an attribute never exercises the
    parse - and the parse is what refuses a typo'd mode."""
    code = (
        "import json; from app import config; print(json.dumps({"
        "'mode': config.AUTH_MODE, 'error': config.AUTH_ERROR,"
        "'admins': sorted(config.ADMINS)}))"
    )
    out = subprocess.run(  # noqa: S603 - fixed argv, this interpreter, literal source
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=BACKEND,
        env={**os.environ, "SKEIN_SCHEDULER": "0", **env},
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _key(owner="tester"):
    from app.services.api_keys import create_key

    return {"Authorization": f"Bearer {create_key(owner, 'test')['key']}"}


def _oidc(monkeypatch, tokens):
    from app import config, oidc

    issuer = "https://idp.test"
    monkeypatch.setattr(config, "AUTH_MODE", "oidc")
    monkeypatch.setattr(config, "OIDC_ISSUER", issuer)

    def fake_validate(token):
        if token in tokens:
            claims = dict(tokens[token])
            claims.setdefault("iss", issuer)
            claims.setdefault("sub", f"subject:{token}")
            return claims
        raise oidc.OIDCError("the sign-in token was refused (Fake). Sign in again.")

    monkeypatch.setattr(oidc, "validate", fake_validate)


def test_unset_mode_defaults_to_api_key():
    # empty, not absent: conftest exports trusted-header for the suite, and
    # an absent variable would also let a dev box's backend/.env leak in.
    # Empty takes the same `or` fallback as unset (config.py::AUTH_MODE).
    assert _boot_config(SKEIN_AUTH_MODE="")["mode"] == "api-key"


def test_config_refuses_an_unknown_mode_at_boot():
    # the parse itself, not a monkeypatched AUTH_ERROR: this is the code that
    # stands between a typo and a silently open deployment
    bad = _boot_config(SKEIN_AUTH_MODE="oidk")
    assert bad["error"]
    assert "SKEIN_AUTH_MODE" in bad["error"]
    assert "oidk" not in bad["error"]  # the 503 body never echoes the value
    for mode in ("trusted-header", "api-key"):
        assert _boot_config(SKEIN_AUTH_MODE=mode)["error"] == ""


def test_config_requires_issuer_and_audience_for_oidc():
    assert "SKEIN_OIDC_ISSUER" in _boot_config(SKEIN_AUTH_MODE="oidc")["error"]
    only_issuer = _boot_config(SKEIN_AUTH_MODE="oidc", SKEIN_OIDC_ISSUER="https://idp.test")
    assert "SKEIN_OIDC_AUDIENCE" in only_issuer["error"]
    full = _boot_config(
        SKEIN_AUTH_MODE="oidc",
        SKEIN_OIDC_ISSUER="https://idp.test",
        SKEIN_OIDC_AUDIENCE="skein",
    )
    assert full["error"] == ""


def test_config_normalizes_mode_and_admin_names():
    assert _boot_config(SKEIN_AUTH_MODE="  API-KEY  ")["mode"] == "api-key"
    assert _boot_config(SKEIN_ADMINS=" ada , grace ,, ")["admins"] == ["ada", "grace"]


def test_broken_auth_config_fails_closed(client, monkeypatch):
    from app import config

    headers = _key()
    error = "SKEIN_AUTH_MODE is not a known mode. Set it to one of: trusted-header, api-key, oidc."
    monkeypatch.setattr(config, "AUTH_MODE", "operator-secret-value")
    monkeypatch.setattr(config, "AUTH_ERROR", error)
    # everything is refused - even a valid key. A typo'd mode gets fixed,
    # never guessed around.
    assert client.get("/api/tasks").status_code == 503
    assert client.get("/api/tasks", headers=headers).status_code == 503
    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["ok"] is True
    assert h.json()["auth_mode"] == "invalid"
    assert "SKEIN_AUTH_MODE" in h.json()["auth_error"]
    assert "operator-secret-value" not in h.text
    ready = client.get("/ready")
    assert ready.status_code == 503
    assert ready.json() == {
        "ok": False,
        "auth_mode": "invalid",
        "auth_error": error,
    }
    assert "operator-secret-value" not in ready.text
    auth_config = client.get("/api/auth/config")
    assert auth_config.status_code == 200
    assert auth_config.json() == {"mode": "invalid", "error": error}
    assert "operator-secret-value" not in auth_config.text


def test_health_reports_auth_mode(client):
    h = client.get("/health").json()
    assert h["auth_mode"] == "trusted-header"
    assert h["auth_error"] == ""
    ready = client.get("/ready")
    assert ready.status_code == 200
    assert ready.json() == {"ok": True, "auth_mode": "trusted-header", "auth_error": ""}


def test_readiness_ignores_non_authentication_degradation(client, monkeypatch):
    from app import config

    monkeypatch.setattr(config, "MODEL_PROVIDER_ERROR", "provider is unavailable")
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "auth_mode": "trusted-header",
        "auth_error": "",
    }


def test_full_health_warns_about_trusted_header_and_only_there(client, monkeypatch):
    from app import config
    from app.extensions import AppSettings
    from app.main import health

    warnings = client.get("/api/health").json()["auth_warnings"]
    assert any("trusted-header" in w for w in warnings)
    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    assert health(settings=AppSettings.from_config())["auth_warnings"] == []


def test_full_health_needs_a_credential_in_api_key_mode(client, monkeypatch):
    """The probe endpoint stays open; the topology endpoint closes.

    /api/health carries provider, model, job schedule and chain state - on a
    public route those must cost a credential in the modes that exist because
    the header is self-asserted. /health stays answerable for the container
    checks that can send nothing."""
    from app import config

    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 200
    assert client.get("/api/health").status_code == 401
    assert client.get("/api/health", headers=_key()).status_code == 200


def test_api_key_mode_never_trusts_the_header(client, monkeypatch):
    from app import config

    headers = _key()
    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    # the client fixture sends X-User: tester on every request - not enough
    assert client.get("/api/tasks").status_code == 401
    r = client.post("/api/capture", json={"text": "todo: x"}, headers={"X-User": "mallory"})
    assert r.status_code == 401
    assert client.get("/api/tasks", headers=headers).status_code == 200
    # a presented-but-bogus key keeps its specific refusal
    r = client.get("/api/tasks", headers={"Authorization": "Bearer sk-skein-bogus"})
    assert r.status_code == 401
    assert "invalid or revoked" in r.json()["detail"]


def test_api_key_mode_refuses_the_header_at_the_route_layer_too(monkeypatch, fresh_db):
    # the middleware is the perimeter; the dependency must hold on its own
    from fastapi import HTTPException

    from app import config
    from app.routes.deps import _resolve

    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    with pytest.raises(HTTPException) as e:
        _resolve("tester", "", "GET")
    assert e.value.status_code == 401


def test_deps_refuse_a_broken_config_on_their_own(monkeypatch, fresh_db):
    # twin of the api-key test below: the middleware is the perimeter, but
    # every route dependency must hold even if a path joins open_paths
    from fastapi import HTTPException

    from app import config
    from app.routes.deps import _resolve

    monkeypatch.setattr(config, "AUTH_ERROR", "SKEIN_AUTH_MODE is not a known mode.")
    with pytest.raises(HTTPException) as e:
        _resolve("tester", "", "GET")
    assert e.value.status_code == 503


def test_a_key_wins_in_oidc_mode_both_ways(client, monkeypatch, fresh_db):
    # rule 1: a personal key authenticates in EVERY mode, or every CLI, MCP
    # and hook automation breaks the day a team turns on oidc
    headers = _key("automation")
    _oidc(monkeypatch, {"good": {"preferred_username": "casey"}})
    assert client.get("/api/tasks", headers=headers).status_code == 200
    # a bogus key is refused AS A KEY - never handed to the token validator
    r = client.get("/api/tasks", headers={"Authorization": "Bearer sk-skein-nope"})
    assert r.status_code == 401
    assert "invalid or revoked" in r.json()["detail"]
    # and it is strong identity, so self-scoped surfaces open
    assert client.post("/api/keys", json={"label": "x"}, headers=headers).status_code == 200


def test_an_agent_key_is_refused_at_the_perimeter(client, monkeypatch):
    """The catalog reads that resolve no caller have the middleware as their
    only gate in the locked modes, so the agent wall has to live there too.
    Asserted on /api/playbooks: every content read gained a CurrentUser
    (tests/test_route_identity.py), and against one of those the dependency
    would refuse the key too - the perimeter could be deleted and this test
    would stay green."""
    from app import config
    from app.services.api_keys import create_key
    from app.services.users import ensure_user

    ensure_user("scout", kind="agent")
    hdr = {"Authorization": f"Bearer {create_key('scout', 'k')['key']}"}
    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    r = client.get("/api/playbooks", headers=hdr)  # resolves no caller of its own
    assert r.status_code == 403
    assert "agent identity" in r.json()["detail"]


def test_a_credential_is_verified_once_per_request(client, monkeypatch):
    """The middleware proves the key once and the dependency reuses it. A
    second verify_key is a second key lookup per request, and can be a second
    last_used_at write."""
    from app import config
    from app.routes import deps

    headers = _key("counted")
    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    calls = []
    real = deps.verify_key
    monkeypatch.setattr(deps, "verify_key", lambda k: (calls.append(k), real(k))[1])
    # /api/keys carries CurrentUser, so both layers run for this request
    assert client.get("/api/keys", headers=headers).status_code == 200
    assert calls == []  # deps reused what the middleware already proved


def test_an_oidc_sign_in_naming_an_agent_is_refused_at_the_perimeter(client, monkeypatch, fresh_db):
    """The twin of the API-key wall above, for the other locked mode. A token
    whose username claim names an agent row reaches the same catalog reads,
    so the wall has to stand in both branches of the middleware. Same reason
    as above for asserting on a route that resolves no caller."""
    from app.services.users import ensure_user

    ensure_user("scout", kind="agent")
    _oidc(monkeypatch, {"tok": {"preferred_username": "scout"}})
    r = client.get("/api/playbooks", headers={"Authorization": "Bearer tok"})
    assert r.status_code == 403
    assert "agent identity" in r.json()["detail"]


def test_an_oidc_sign_in_cannot_claim_the_synthetic_anonymous_subject(
    client, monkeypatch, fresh_db
):
    from fastapi import HTTPException

    from app.routes.deps import _resolve

    _oidc(monkeypatch, {"tok": {"preferred_username": "anonymous"}})
    catalog = client.get("/api/playbooks", headers={"Authorization": "Bearer tok"})
    assert catalog.status_code == 403
    assert "reserved for the system" in catalog.json()["detail"]
    private = client.post(
        "/api/private/notes",
        json={"person": "mira", "body": "must not land"},
        headers={"Authorization": "Bearer tok"},
    )
    assert private.status_code == 403
    with pytest.raises(HTTPException) as raised:
        _resolve("", "Bearer tok", "POST")
    assert raised.value.status_code == 403
    assert fresh_db.query_one("SELECT 1 FROM users WHERE name = 'anonymous'") is None


def test_a_legacy_anonymous_api_key_cannot_become_strong_identity(client, monkeypatch, fresh_db):
    from app import config
    from app.services import users
    from app.services.api_keys import create_key

    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    users.ensure_user("anonymous")
    token = create_key("anonymous", "legacy")["key"]
    response = client.get(
        "/api/private/notes",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403
    assert "reserved for the system" in response.json()["detail"]


def test_absent_weak_header_keeps_the_synthetic_compatibility_subject(fresh_db):
    from app.routes.deps import _resolve

    assert _resolve("", "", "POST") == ("anonymous", False, [])
    assert fresh_db.query_one("SELECT name, kind FROM users WHERE name = 'anonymous'") == {
        "name": "anonymous",
        "kind": "human",
    }


@pytest.mark.parametrize(
    ("claim", "status"),
    [
        ("ALICE", 403),  # case
        # The fullwidth name folds onto alice. The zero-width joiner is not
        # printable, so the token is refused before roster resolution.
        ("ａlice", 403),  # noqa: RUF001 - NFKC fullwidth
        ("al‍ice", 401),
    ],
)
def test_an_oidc_claim_folding_onto_a_roster_name_is_refused_on_reads(
    client, monkeypatch, fresh_db, claim, status
):
    """The read door skips ensure_user, so it must take the fold wall itself.
    Resolving the claim onto the roster row would hand one IdP principal every
    row another person owns - private notes included - and _is_admin reads the
    resolved name, so it escalates to the admin surfaces too."""
    from app.services.users import ensure_user

    ensure_user("alice")
    _oidc(monkeypatch, {"tok": {"preferred_username": claim}})
    r = client.get("/api/private/notes", headers={"Authorization": "Bearer tok"})
    assert r.status_code == status
    if status == 403:
        assert "one name must mean one identity" in r.json()["detail"]
    else:
        assert "control characters" in r.json()["detail"]
    # the write door already refused this claim; the two must agree, or one
    # credential is "not this person" for writes and "is this person" for reads
    w = client.post(
        "/api/lessons",
        json={"text": "x"},
        headers={"Authorization": "Bearer tok"},
    )
    assert w.status_code == status


def test_an_oidc_claim_folding_onto_an_admin_name_does_not_reach_admin_surfaces(
    client, monkeypatch, fresh_db
):
    """_is_admin matches case-insensitively by design, so the fold wall on the
    read door is the only thing between a lookalike claim and a full export."""
    from app import config
    from app.services.users import ensure_user

    ensure_user("casey")
    monkeypatch.setattr(config, "ADMINS", ["casey"])
    _oidc(monkeypatch, {"tok": {"preferred_username": "ｃasey"}})  # noqa: RUF001 - fullwidth c
    for path in ("/api/admin/export", "/api/admin/export/download"):
        response = client.get(path, headers={"Authorization": "Bearer tok"})
        assert response.status_code == 403


def test_an_oidc_first_sign_in_reserves_human_ownership(client, monkeypatch, fresh_db):
    """A validated read owns its name before a machine can reserve it."""
    _oidc(monkeypatch, {"tok": {"preferred_username": "newcomer"}})
    assert client.get("/api/tasks", headers={"Authorization": "Bearer tok"}).status_code == 200
    assert fresh_db.query_one("SELECT kind FROM users WHERE name = 'newcomer'") == {"kind": "human"}


def test_oidc_bound_identity_is_refused_when_content_claims_its_name(
    client, monkeypatch, fresh_db, tmp_path
):
    from fastapi import HTTPException

    from app import config
    from app.routes.deps import _resolve
    from app.services import oidc_identities, users

    users.ensure_human_identity("future-specialist")
    oidc_identities.bind_existing(
        "https://idp.test", "stable-subject", "future-specialist", actor="test"
    )
    overlay = tmp_path / "personas"
    overlay.mkdir()
    (overlay / "future-specialist.md").write_text("configured machine identity\n")
    monkeypatch.setattr(config, "PERSONAS_OVERLAY", overlay)
    _oidc(
        monkeypatch,
        {
            "tok": {"sub": "stable-subject", "preferred_username": "future-specialist"},
            "renamed": {"sub": "stable-subject", "preferred_username": "New Display"},
        },
    )

    for token in ("tok", "renamed"):
        response = client.get("/api/personas", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 403
        assert response.json()["detail"] == users.IDENTITY_COLLISION
        assert "New Display" not in response.text
        with pytest.raises(HTTPException) as error:
            _resolve("", f"Bearer {token}", "GET")
        assert error.value.status_code == 403
        assert error.value.detail == users.IDENTITY_COLLISION


def test_established_oidc_read_is_not_blocked_by_a_concurrent_writer(client, monkeypatch, fresh_db):
    """The steady-state OIDC path is a reader, and a reader waits for nobody.

    Under MVCC this is a claim about row locks: another transaction holding the
    caller's roster row must not delay a read that only needs to see it."""
    from app import db
    from app.services import oidc_identities
    from app.services.users import ensure_human_identity

    ensure_human_identity("established")
    _oidc(monkeypatch, {"tok": {"preferred_username": "established"}})
    oidc_identities.bind_existing("https://idp.test", "subject:tok", "established", actor="test")
    holding = Event()
    release = Event()
    finished = Event()
    result = {}

    def hold_writer() -> None:
        with db.transaction():
            db.query("SELECT name FROM users WHERE name = ? FOR UPDATE", ("established",))
            holding.set()
            release.wait(timeout=30)

    def read_while_locked() -> None:
        result["response"] = client.get("/api/tasks", headers={"Authorization": "Bearer tok"})
        finished.set()

    holder = Thread(target=hold_writer)
    reader = Thread(target=read_while_locked)
    reader_started = False
    holder.start()
    try:
        assert holding.wait(timeout=5)
        reader.start()
        reader_started = True
        # The writer keeps the row lock for 30 seconds. A read that needs that
        # lock cannot finish inside this 10-second scheduler budget.
        assert finished.wait(timeout=10), "the read waited for a concurrent writer"
        assert result["response"].status_code == 200
    finally:
        release.set()
        holder.join(timeout=5)
        if reader_started:
            reader.join(timeout=5)


def test_first_oidc_read_returns_retryable_503_when_identity_storage_is_busy(
    client, monkeypatch, fresh_db
):
    """A first ownership claim reports load instead of an opaque 500.

    The claim INSERTs a roster row. A concurrent uncommitted INSERT of the
    same name holds the unique index entry, so the second one waits - and with
    lock_timeout set it raises LockNotAvailable, which db.BUSY_ERRORS classes
    as load. Without that classification the caller gets a 500 telling it not
    to retry, which is the opposite of the truth."""
    from app import db

    _oidc(monkeypatch, {"tok": {"preferred_username": "first-reader"}})
    dbname = db.query_row("SELECT current_database() AS d")["d"]
    # on the DATABASE, so every connection the pool opens next inherits it -
    # the request runs on a connection this test never touches
    db.execute(f"ALTER DATABASE \"{dbname}\" SET lock_timeout = '100ms'")
    db.close_pool()
    holding = Event()
    release = Event()

    # Rolling back takes an exception - db.transaction() has no explicit
    # rollback - and one that escapes a thread makes pytest warn about an
    # unhandled thread exception, which is how a real failure in this holder
    # would report too. A type of its own is caught here without also
    # swallowing an error db.execute raised.
    class Rollback(Exception):
        pass

    def hold_writer() -> None:
        with suppress(Rollback), db.transaction():
            db.execute(
                "INSERT INTO users (name, kind, created_at) VALUES (?, 'human', ?)",
                ("first-reader", db.now()),
            )
            holding.set()
            release.wait(timeout=5)
            raise Rollback

    holder = Thread(target=hold_writer, daemon=True)
    holder.start()
    try:
        assert holding.wait(timeout=2)
        response = client.get("/api/tasks", headers={"Authorization": "Bearer tok"})
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "5"
        assert response.json() == {
            "detail": "The database is busy. Wait 5 seconds, then send the request again."
        }
    finally:
        release.set()
        holder.join(timeout=3)
        db.execute(f'ALTER DATABASE "{dbname}" RESET lock_timeout')
        db.close_pool()


@pytest.mark.parametrize("oidc_name", ["race-owner", "RACE-OWNER"])
def test_oidc_read_is_refused_when_machine_reservation_wins(fresh_db, monkeypatch, oidc_name):
    """A strong read cannot outlive an exact or folded machine reservation."""
    from fastapi import HTTPException

    from app.routes.deps import _resolve
    from app.services import users

    _oidc(monkeypatch, {"tok": {"preferred_username": oidc_name}})
    machine_checked = Event()
    oidc_attempted = Event()
    oidc_finished = Event()
    original_refuse_fold_collision = users.refuse_fold_collision
    results: dict[str, dict] = {}
    errors: dict[str, BaseException] = {}

    def pause_machine_after_collision_check(name: str, **kwargs) -> None:
        original_refuse_fold_collision(name, **kwargs)
        if current_thread().name == "machine-reservation":
            machine_checked.set()
            assert oidc_attempted.wait(timeout=2)
            sleep(0.05)
            assert not oidc_finished.is_set()

    monkeypatch.setattr(users, "refuse_fold_collision", pause_machine_after_collision_check)

    def reserve_machine() -> None:
        try:
            results["machine"] = users.ensure_agent_identity("race-owner")
        except BaseException as exc:  # pragma: no cover - reported by the assertions below
            errors["machine"] = exc

    def authenticate_oidc() -> None:
        try:
            assert machine_checked.wait(timeout=2)
            oidc_attempted.set()
            _resolve("", "Bearer tok", "GET")
        except HTTPException as exc:
            errors["oidc"] = exc
        except BaseException as exc:  # pragma: no cover - reported by the assertions below
            errors["unexpected"] = exc
        finally:
            oidc_finished.set()

    machine = Thread(target=reserve_machine, name="machine-reservation")
    oidc = Thread(target=authenticate_oidc, name="oidc-read")
    machine.start()
    oidc.start()
    machine.join(timeout=3)
    oidc.join(timeout=3)

    assert not machine.is_alive() and not oidc.is_alive()
    assert set(errors) == {"oidc"}
    assert getattr(errors["oidc"], "status_code", None) == 403
    assert results["machine"]["kind"] == "agent"
    rows = [
        row
        for row in fresh_db.query("SELECT name, kind FROM users")
        if users.fold(row["name"]) == "race-owner"
    ]
    assert rows == [{"name": "race-owner", "kind": "agent"}]


def test_oidc_read_reservation_blocks_a_concurrent_folded_machine_claim(fresh_db, monkeypatch):
    """The OIDC winner keeps one human row and the machine claim fails."""
    from app.routes.deps import _resolve
    from app.services import users

    _oidc(monkeypatch, {"tok": {"preferred_username": "RACE-OWNER"}})
    oidc_checked = Event()
    machine_attempted = Event()
    machine_finished = Event()
    original_refuse_fold_collision = users.refuse_fold_collision
    results: dict[str, tuple[str, bool, list[str]]] = {}
    errors: dict[str, BaseException] = {}
    oidc_checks = 0

    def pause_oidc_after_collision_check(name: str, **kwargs) -> None:
        nonlocal oidc_checks
        original_refuse_fold_collision(name, **kwargs)
        if current_thread().name == "oidc-read":
            oidc_checks += 1
        if current_thread().name == "oidc-read" and oidc_checks == 1:
            oidc_checked.set()
            assert machine_attempted.wait(timeout=2)
            sleep(0.05)
            assert not machine_finished.is_set()

    monkeypatch.setattr(users, "refuse_fold_collision", pause_oidc_after_collision_check)

    def authenticate_oidc() -> None:
        try:
            results["oidc"] = _resolve("", "Bearer tok", "GET")
        except BaseException as exc:  # pragma: no cover - reported by the assertions below
            errors["oidc"] = exc

    def claim_machine() -> None:
        try:
            assert oidc_checked.wait(timeout=2)
            machine_attempted.set()
            users.ensure_agent_identity("race-owner")
        except ValueError as exc:
            errors["machine"] = exc
        except BaseException as exc:  # pragma: no cover - reported by the assertions below
            errors["unexpected"] = exc
        finally:
            machine_finished.set()

    oidc = Thread(target=authenticate_oidc, name="oidc-read")
    machine = Thread(target=claim_machine, name="machine-claim")
    oidc.start()
    machine.start()
    oidc.join(timeout=3)
    machine.join(timeout=3)

    assert not oidc.is_alive() and not machine.is_alive()
    assert set(errors) == {"machine"}
    assert results["oidc"] == ("RACE-OWNER", True, [])
    rows = [
        row
        for row in fresh_db.query("SELECT name, kind FROM users")
        if users.fold(row["name"]) == "race-owner"
    ]
    assert rows == [{"name": "RACE-OWNER", "kind": "human"}]


def test_deactivation_closes_every_door_not_only_the_key(client, monkeypatch, fresh_db):
    """set_active calls itself the offboarding switch for strong identity. It
    revoked API keys and nothing else, so an offboarded teammate kept strong
    read AND write through the OIDC door, and full access through the header
    door, until someone separately disabled the IdP account."""
    from app.services import oidc_identities
    from app.services.users import ensure_user, set_active

    ensure_user("bob")
    _oidc(monkeypatch, {"tok": {"preferred_username": "bob"}})
    oidc_identities.bind_existing("https://idp.test", "subject:tok", "bob", actor="test")
    assert client.get("/api/tasks", headers={"Authorization": "Bearer tok"}).status_code == 200

    set_active("bob", False, actor="admin")

    refused = client.get("/api/tasks", headers={"Authorization": "Bearer tok"})
    assert refused.status_code == 403
    assert "not active" in refused.json()["detail"]
    assert "bob" not in refused.json()["detail"]  # never echoes the identity back
    # writes too, not only reads
    assert (
        client.post(
            "/api/lessons", json={"text": "x"}, headers={"Authorization": "Bearer tok"}
        ).status_code
        == 403
    )
    # and reactivation reopens it, or the switch would be one-way
    set_active("bob", True, actor="admin")
    assert client.get("/api/tasks", headers={"Authorization": "Bearer tok"}).status_code == 200


def test_deactivation_closes_the_header_door(client, fresh_db):
    """trusted-header is the dev default, and a bare X-User is a full identity
    there - deactivation has to mean something on this door too.

    Asserted on a route that RESOLVES a user. In this mode the perimeter
    short-circuits, and a caller refused under one name reaches every read
    by picking another - a documented property of a mode whose whole premise
    is a trusted network, not a gap this check introduces.
    """
    from app.services.users import ensure_user, set_active

    ensure_user("carol")
    assert client.get("/api/whoami", headers={"X-User": "carol"}).status_code == 200
    set_active("carol", False, actor="admin")
    assert client.get("/api/whoami", headers={"X-User": "carol"}).status_code == 403
    # a case variant must not walk past the check the exact name fails
    assert client.get("/api/whoami", headers={"X-User": "CAROL"}).status_code == 403
    # somebody with no roster row at all is not "inactive" - first sign-in works
    assert client.get("/api/whoami", headers={"X-User": "newcomer"}).status_code == 200


def test_an_oidc_token_is_validated_once_per_request(client, monkeypatch, fresh_db):
    """The twin of the key test above. A signature check is the expensive half
    of oidc mode, and the dependency must reuse what the middleware proved."""
    from app import oidc

    _oidc(monkeypatch, {"tok": {"preferred_username": "casey"}})
    calls = []
    real = oidc.validate
    monkeypatch.setattr(oidc, "validate", lambda t: (calls.append(t), real(t))[1])
    # /api/keys carries a user dependency, so both layers run for this request
    assert client.get("/api/keys", headers={"Authorization": "Bearer tok"}).status_code == 200
    assert len(calls) == 1


def test_an_unreachable_identity_provider_is_a_503_not_a_sign_in_again(
    client, monkeypatch, fresh_db
):
    """During an IdP outage, 401 sends every signed-in person to a sign-in that
    is also down. 503 says the truth: the token was never judged."""
    from app import config, oidc

    monkeypatch.setattr(config, "AUTH_MODE", "oidc")

    def down(token):
        raise oidc.OIDCUnavailable("the identity provider cannot be reached.")

    monkeypatch.setattr(oidc, "validate", down)
    r = client.get("/api/tasks", headers={"Authorization": "Bearer tok"})
    assert r.status_code == 503
    assert r.headers["Retry-After"] == "60"
    assert "cannot be reached" in r.json()["detail"]


def test_an_unusable_identity_provider_response_is_a_502(client, monkeypatch):
    from app import config, oidc

    monkeypatch.setattr(config, "AUTH_MODE", "oidc")
    monkeypatch.setattr(
        oidc,
        "validate",
        lambda _token: (_ for _ in ()).throw(
            oidc.OIDCProviderError("The identity provider response is unusable.")
        ),
    )
    response = client.get("/api/tasks", headers={"Authorization": "Bearer tok"})
    assert response.status_code == 502
    assert response.json()["detail"] == "The identity provider response is unusable."


def test_removed_slack_route_has_no_perimeter_exception(client, monkeypatch):
    from app import config

    assert "/api/slack/command" not in client.app.openapi()["paths"]
    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    assert client.post("/api/slack/command").status_code == 401
    response = client.post("/api/slack/command", headers=_key("tester"))
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}


def test_calendar_feed_fails_closed_outside_trusted_header_mode(client, monkeypatch):
    from app import config

    assert client.get("/api/calendar.ics").status_code == 200
    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    assert client.get("/api/calendar.ics").status_code == 403
    monkeypatch.setattr(config, "ICS_TOKEN", "feed-secret")
    assert client.get("/api/calendar.ics?token=feed-secret").status_code == 200
    assert client.get("/api/calendar.ics?token=wrong").status_code == 401


def test_a_shared_token_shaped_like_a_key_still_works(client, monkeypatch):
    # an operator whose SKEIN_API_TOKEN happens to start with the key prefix
    # must not be locked out of their own deployment
    from app import config

    monkeypatch.setattr(config, "API_TOKEN", "sk-skein-operator-chose-this")
    assert client.get("/api/tasks").status_code == 401
    ok = client.get("/api/tasks", headers={"Authorization": f"Bearer {config.API_TOKEN}"})
    assert ok.status_code == 200


def test_a_non_ascii_authorization_header_is_not_the_shared_token(monkeypatch):
    """compare_digest raises TypeError for a non-ASCII str, which turns one
    0xFF byte into a 500. Called here because the test client cannot send it."""
    from app import config
    from app.routes.deps import is_shared_token

    monkeypatch.setattr(config, "API_TOKEN", "sekrit")
    assert is_shared_token("Bearer sekrit")
    assert not is_shared_token(b"Bearer \xff".decode("latin-1"))


def test_oidc_mode_sign_in_is_strong_identity(client, monkeypatch, fresh_db):
    _oidc(monkeypatch, {"good": {"preferred_username": "casey", "groups": ["eng"]}})
    hdr = {"Authorization": "Bearer good"}
    assert client.get("/api/tasks").status_code == 401
    assert client.get("/api/tasks", headers={"Authorization": "Bearer bad"}).status_code == 401
    assert (
        client.post("/api/capture", json={"text": "todo: from sso"}, headers=hdr).status_code == 200
    )
    tasks = client.get("/api/tasks", headers=hdr).json()
    assert tasks[0]["created_by"] == "casey"
    # a validated sign-in is STRONG: private records and feedback need no browser key
    note = client.post(
        "/api/private/notes",
        json={"person": "casey", "body": "private from sso", "kind": "note"},
        headers=hdr,
    )
    assert note.status_code == 200
    feedback = client.post("/api/capture", json={"text": "fb: casey - clear feedback"}, headers=hdr)
    assert feedback.status_code == 200 and feedback.json()["kind"] == "feedback"
    # minting a first key for the CLI also needs no prior key
    assert client.post("/api/keys", json={"label": "cli"}, headers=hdr).status_code == 200


def test_oidc_reads_and_writes_reserve_human_roster_rows(client, monkeypatch, fresh_db):
    def roster(name):
        return fresh_db.query_one("SELECT * FROM users WHERE name = ?", (name,))

    _oidc(
        monkeypatch,
        {"w": {"preferred_username": "writer"}, "r": {"preferred_username": "reader"}},
    )
    client.get("/api/notifications", headers={"Authorization": "Bearer r"})
    assert roster("reader")["kind"] == "human"
    client.post("/api/capture", json={"text": "todo: x"}, headers={"Authorization": "Bearer w"})
    row = roster("writer")
    assert row is not None and row["kind"] == "human"


def test_oidc_username_colliding_with_a_reserved_name_says_what_to_change(
    client, monkeypatch, fresh_db
):
    """ensure_user refuses bench-persona slugs. An OIDC caller cannot pick a
    different name the way the picker can, so a bare 400 would be a permanent
    lockout with no stated cause."""
    from app.services import personas

    slug = sorted(personas.bench_slugs())[0]
    _oidc(monkeypatch, {"tok": {"preferred_username": slug}})
    r = client.post(
        "/api/capture", json={"text": "todo: x"}, headers={"Authorization": "Bearer tok"}
    )
    assert r.status_code == 403
    assert "SKEIN_OIDC_USERNAME_CLAIM" in r.json()["detail"]


def test_oidc_admin_by_name_not_only_by_group(client, monkeypatch, fresh_db):
    from app import config

    _oidc(monkeypatch, {"tok": {"preferred_username": "Casey"}})
    monkeypatch.setattr(config, "ADMINS", frozenset({"casey"}))
    # names match the way the roster matches them - case must not lock an admin out
    assert client.get("/api/admin/keys", headers={"Authorization": "Bearer tok"}).status_code == 200


def test_oidc_sign_in_cannot_claim_an_agent_identity(client, monkeypatch, fresh_db):
    from app.services.users import ensure_user

    ensure_user("scout", kind="agent")
    _oidc(monkeypatch, {"tok": {"preferred_username": "scout"}})
    r = client.post(
        "/api/capture", json={"text": "todo: x"}, headers={"Authorization": "Bearer tok"}
    )
    assert r.status_code == 403
    assert "agent identity" in r.json()["detail"]


def test_admin_surfaces_stay_open_to_key_holders_by_default(client):
    # trusted-header + empty SKEIN_ADMINS = the historical scarcity model,
    # where holding a hand-minted key IS the admin bar
    key = _key()
    assert client.get("/api/settings/tuning", headers=key).status_code == 200
    # ...for settings, not for reading other people's data: every person's
    # keys take an administrator named in SKEIN_ADMINS
    assert client.get("/api/admin/keys", headers=key).status_code == 403


def test_admins_list_closes_admin_surfaces_to_other_key_holders(client, monkeypatch):
    from app import config

    other = _key("pat")
    monkeypatch.setattr(config, "ADMINS", frozenset({"root"}))
    r = client.get("/api/admin/keys", headers=other)
    assert r.status_code == 403
    assert "not an administrator" in r.json()["detail"]
    # self-scoped strong surfaces stay open: pat still mints their own keys
    assert client.post("/api/keys", json={"label": "cli"}, headers=other).status_code == 200
    assert client.get("/api/admin/keys", headers=_key("root")).status_code == 200


def test_api_key_mode_locks_admin_surfaces_until_admins_is_set(client, monkeypatch):
    from app import config

    hdr = _key("pat")
    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    who = client.get("/api/whoami", headers=hdr).json()
    assert who["admin"] is False
    assert who["can_administer"] is False
    assert client.get("/api/admin/keys", headers=hdr).status_code == 403
    monkeypatch.setattr(config, "ADMINS", frozenset({"pat"}))
    who = client.get("/api/whoami", headers=hdr).json()
    assert who["admin"] is True
    assert who["can_administer"] is True
    assert client.get("/api/admin/keys", headers=hdr).status_code == 200


def test_oidc_admin_group_grants_admin(client, monkeypatch, fresh_db):
    from app import config

    _oidc(
        monkeypatch,
        {
            "lead": {"preferred_username": "lead", "groups": ["skein-admins"]},
            "dev": {"preferred_username": "dev", "groups": ["eng"]},
        },
    )
    monkeypatch.setattr(config, "OIDC_ADMIN_GROUP", "skein-admins")
    assert client.get("/api/admin/keys", headers={"Authorization": "Bearer dev"}).status_code == 403
    assert (
        client.get("/api/admin/keys", headers={"Authorization": "Bearer lead"}).status_code == 200
    )


def test_an_admin_group_member_can_edit_a_crew_that_they_do_not_steward(
    client, monkeypatch, fresh_db
):
    from app import config
    from app.services import crews, users

    users.ensure_human_identity("ava")
    crew = crews.create_crew("platform", actor="ava")["id"]
    _oidc(
        monkeypatch,
        {
            "lead": {"preferred_username": "lead", "groups": ["skein-admins"]},
            "dev": {"preferred_username": "dev", "groups": ["eng"]},
        },
    )
    monkeypatch.setattr(config, "OIDC_ADMIN_GROUP", "skein-admins")
    for token, status in (("dev", 403), ("lead", 200)):
        headers = {"Authorization": f"Bearer {token}"}
        body = {"summary": f"by {token}"}
        assert client.patch(f"/api/crews/{crew}", json=body, headers=headers).status_code == status


def test_every_door_stashes_the_group_claims(client, monkeypatch, fresh_db):
    """A route that re-derives admin-ness in its own body reads these off
    request.state. Stashed by one dependency and not the others, whether an
    OIDC administrator is refused depends on which one the route picked."""
    from app import config
    from app.services import oidc_identities
    from app.services.users import ensure_user

    _oidc(monkeypatch, {"tok": {"preferred_username": "casey", "groups": ["skein-admins"]}})
    monkeypatch.setattr(config, "OIDC_ADMIN_GROUP", "skein-admins")
    ensure_user("casey")
    oidc_identities.bind_existing("https://idp.test", "subject:tok", "casey", actor="test")
    hdr = {"Authorization": "Bearer tok"}

    # CurrentUser (whoami), StrongUser (keys), AdminUser (admin keys) - all
    # three must agree that this caller is an administrator
    who = client.get("/api/whoami", headers=hdr).json()
    assert who["admin"] is True
    assert who["can_administer"] is True
    assert client.get("/api/keys", headers=hdr).status_code == 200
    assert client.get("/api/admin/keys", headers=hdr).status_code == 200


def test_a_trusted_header_name_must_be_one_mention_token(client, fresh_db):
    """Any header string made a roster row: "../etc", "a b" and "x;drop" all
    joined the team on their first write. A roster name is what @mention
    tokenizes, so that charset is the wall, and the value is never echoed."""
    for bad in ("../etc", "a b", "ava;drop", "-ava", ".hidden", "ava@corp"):
        r = client.post("/api/notes", json={"topic": "t", "content": "x"}, headers={"X-User": bad})
        assert r.status_code == 400, bad
        assert bad not in r.json()["detail"]
        assert client.get("/api/notes", headers={"X-User": bad}).status_code == 400
    assert (
        client.post(
            "/api/notes", json={"topic": "t", "content": "x"}, headers={"X-User": "ava.b-c_1"}
        ).status_code
        == 200
    )
    names = {u["name"] for u in fresh_db.query("SELECT name FROM users")}
    assert "../etc" not in names and "a b" not in names and "ava.b-c_1" in names


def test_a_busy_database_at_the_perimeter_is_a_retry(client, monkeypatch, fresh_db):
    """The perimeter runs outside FastAPI's exception handlers."""
    from psycopg_pool import PoolTimeout

    from app import config
    from app.services import api_keys

    def busy(_key):
        raise PoolTimeout("no connection")

    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    monkeypatch.setattr(api_keys, "verify_key", busy)
    sent = client.get("/api/tasks", headers={"Authorization": "Bearer sk-skein-x"})
    assert (sent.status_code, sent.headers["Retry-After"]) == (503, "5")
    assert sent.json()["detail"].startswith("The database is busy.")


def test_no_api_answer_is_kept_by_a_cache(client, monkeypatch):
    """A shared browser or a proxy must not show one person's rows to the
    next one. The refusals too."""
    from app import config

    assert client.get("/api/tasks").headers["cache-control"] == "no-store"
    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    refused = client.get("/api/tasks")
    assert (refused.status_code, refused.headers["cache-control"]) == (401, "no-store")


def test_only_the_open_paths_answer_without_a_credential(client, monkeypatch):
    """Each one checks its caller by itself, so its refusal is its own and not
    the one for a missing key."""
    from app import config
    from app.routes.deps import NEED_KEY

    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    for off in ("ICS_TOKEN", "FORGE_WEBHOOK_SECRET", "GITLAB_WEBHOOK_TOKEN"):
        monkeypatch.setattr(config, off, "")
    own = {
        ("GET", "/health"): 200,
        ("GET", "/api/calendar.ics"): 403,
        ("GET", "/api/auth/config"): 200,
        ("POST", "/api/webhooks/forge"): 503,
        ("POST", "/api/webhooks/gitlab"): 503,
    }
    for (method, path), status in own.items():
        sent = client.request(method, path)
        assert sent.status_code == status, path
        assert NEED_KEY not in sent.text, path
    for path in ("/api/tasks", "/api/playbooks", "/api/health"):
        closed = client.get(path)
        assert (closed.status_code, closed.json()["detail"]) == (401, NEED_KEY), path


def test_a_browser_can_read_the_refusal_of_another_origin(client, monkeypatch):
    """Without the CORS header on a 401, the browser hides the answer, and the
    page shows a network fault and no sign-in."""
    from app import config

    origin = {"Origin": "http://localhost:3000"}
    monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    refused = client.get("/api/tasks", headers=origin)
    assert refused.status_code == 401
    assert refused.headers["access-control-allow-origin"] == origin["Origin"]


def _roster_reads(monkeypatch):
    """The SQL of each query that reads the whole roster."""
    from app import db

    reads = []
    real = db.query

    def query(sql, params=()):
        if re.search(r"FROM users(?! WHERE (name|id) =)", sql):
            reads.append(sql)
        return real(sql, params)

    monkeypatch.setattr(db, "query", query)
    return reads


# StrongUser and ViewerDep on one route, so the walls run three times: in the
# perimeter and in two dependencies.
WALLED = "/api/shared-chats/invitations"


@pytest.mark.parametrize("door", ["api-key", "oidc", "name-picker"])
def test_the_identity_checks_of_one_read_share_one_roster_read(client, monkeypatch, door):
    from app import config
    from app.services.users import ensure_user

    path, headers = WALLED, {"Authorization": "Bearer tok"}
    if door == "api-key":
        ensure_user("ava")
        headers = _key("ava")
        monkeypatch.setattr(config, "AUTH_MODE", "api-key")
    elif door == "oidc":
        _oidc(monkeypatch, {"tok": {"preferred_username": "ava"}})
        assert client.get(path, headers=headers).status_code == 200  # the first one binds
    else:
        ensure_user("ava")
        path, headers = "/api/attention", {"X-User": "ava"}
    reads = _roster_reads(monkeypatch)
    assert client.get(path, headers=headers).status_code == 200
    assert len(reads) == 1, reads
    assert client.get(path, headers=headers).status_code == 200
    assert len(reads) == 2, "the next request must read the roster again"


def test_a_read_that_holds_its_body_open_gets_no_answer_after_a_deactivation(client, fresh_db):
    """main.py::BodyCap reads the body after the perimeter let the caller in. A
    person who opens a request and sends the last byte after the offboarding
    must meet the wall of routes/deps.py with today's roster."""
    from concurrent.futures import ThreadPoolExecutor

    from app.routes.deps import INACTIVE
    from app.services.users import ensure_user, set_active

    ensure_user("ava")
    key = _key("ava")

    def held():
        yield b"{"
        # the server reads this body on its event loop
        with ThreadPoolExecutor(1) as pool:
            pool.submit(set_active, "ava", False, actor="ops").result()
        yield b"}"

    refused = client.request("GET", WALLED, headers=key, content=held())
    assert (refused.status_code, refused.json()["detail"]) == (403, INACTIVE)


def test_a_write_reads_the_roster_again_in_the_route(client, fresh_db, monkeypatch):
    from app.routes import deps
    from app.services.users import ensure_user, set_active

    ensure_user("ava")
    key = _key("ava")
    real = deps.browser_identity

    # The first step of the route's own checks, so the perimeter is behind it.
    def offboard(*args):
        set_active("ava", False, actor="ops")
        return real(*args)

    monkeypatch.setattr(deps, "browser_identity", offboard)
    # DELETE sends no content-length, so only the method keeps the rows apart.
    refused = client.delete("/api/keys/999999", headers=key)
    assert (refused.status_code, refused.json()["detail"]) == (403, deps.INACTIVE)
