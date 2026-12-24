"""Browser sign-in (authorization code + PKCE) - /api/auth/config and
/api/auth/token. Both answer before the caller holds any credential, so what
they refuse matters as much as what they return."""

import concurrent.futures
import http.server
import io
import json
import logging
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request

import pytest
from cryptography.fernet import Fernet

from app import config, oidc

ORIGIN = "https://ui.test"
CODE_REQUEST = {
    "code": "c",
    "code_verifier": "v" * 43,
    "redirect_uri": ORIGIN + "/auth/callback",
}


@pytest.fixture
def client(client, monkeypatch):
    monkeypatch.setattr(config, "CORS_ORIGINS", [ORIGIN])
    monkeypatch.setattr(config, "CREDENTIAL_KEY", Fernet.generate_key().decode())
    client.headers["Origin"] = ORIGIN
    return client


def _start_server(handler):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


@pytest.fixture(autouse=True)
def _clean_oidc():
    oidc.reset()
    yield
    oidc.reset()


def _as_oidc(monkeypatch, **over):
    monkeypatch.setattr(config, "AUTH_MODE", "oidc")
    monkeypatch.setattr(config, "OIDC_ISSUER", over.get("issuer", "https://idp.test"))
    monkeypatch.setattr(config, "OIDC_AUDIENCE", "skein")
    monkeypatch.setattr(config, "OIDC_CLIENT_ID", over.get("client_id", "skein-web"))
    monkeypatch.setattr(config, "OIDC_AUTHORIZE_URL", over.get("authorize", ""))
    monkeypatch.setattr(config, "OIDC_TOKEN_URL", over.get("token", ""))


def _claims(name: str) -> dict:
    return {
        "iss": config.OIDC_ISSUER,
        "sub": f"subject:{name}",
        "aud": config.OIDC_AUDIENCE,
        "exp": time.time() + 300,
        "preferred_username": name,
    }


def _discovery(monkeypatch, doc=None, calls=None):
    body = json.dumps(
        doc
        if doc is not None
        else {
            "authorization_endpoint": "https://idp.test/auth",
            "token_endpoint": "https://idp.test/token",
            "jwks_uri": "https://idp.test/jwks",
        }
    ).encode()

    class _Resp:
        def __init__(self):
            self.payload = body

        def read(self, _size=-1):
            payload, self.payload = self.payload, b""
            return payload

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(url, timeout=None):
        if calls is not None:
            calls.append(url)
        return _Resp()

    monkeypatch.setattr(oidc, "_open", fake)


def test_config_names_the_mode_in_every_mode(client):
    # the frontend has no other way to learn that the name picker is not the
    # identity model - this answers even in trusted-header mode
    body = client.get("/api/auth/config").json()
    assert body["mode"] == "trusted-header"
    assert body["error"] == ""
    assert "client_id" not in body


def test_config_carries_public_client_parameters(client, monkeypatch):
    _as_oidc(monkeypatch)
    _discovery(monkeypatch)
    body = client.get("/api/auth/config").json()
    assert body["mode"] == "oidc"
    assert body["client_id"] == "skein-web"
    assert body["authorize_url"] == "https://idp.test/auth"
    assert body["scopes"]
    # a client SECRET is not a concept here: the web app is a public client
    assert not any("secret" in k.lower() for k in body)


def test_config_is_reachable_without_any_credential(client, monkeypatch):
    """It is on the perimeter's open-path list on purpose: the sign-in flow
    runs before the caller has a credential. Everything else still 401s."""
    _as_oidc(monkeypatch)
    _discovery(monkeypatch)
    assert client.get("/api/auth/config").status_code == 200
    assert client.get("/api/tasks").status_code == 401


def test_config_says_so_when_browser_sign_in_is_not_configured(client, monkeypatch):
    _as_oidc(monkeypatch, client_id="")
    body = client.get("/api/auth/config").json()
    assert "SKEIN_OIDC_CLIENT_ID" in body["error"]
    assert "authorize_url" not in body


def test_config_reports_a_down_identity_provider_rather_than_failing(client, monkeypatch):
    _as_oidc(monkeypatch)

    def boom(url, timeout=None):
        raise OSError("no route to host")

    monkeypatch.setattr(oidc, "_open", boom)
    body = client.get("/api/auth/config").json()
    assert body["mode"] == "oidc"
    assert "discovery failed" in body["error"]


def _self_signed_server(tmp_path):
    """A TLS server whose certificate no CA bundle on this machine contains."""
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "idp")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "idp.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    # a refused handshake is the point here, not a server fault to print
    server.handle_error = lambda *_args: None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.parametrize("fault", ["certificate", "name", "no answer"])
def test_config_names_the_kind_of_discovery_failure_and_the_log_the_reason(
    client, monkeypatch, tmp_path, caplog, fault
):
    """The three causes need three different fixes. The page is open to a
    caller with no identity, so the reason itself stays in the log."""
    server = None
    if fault == "certificate":
        server = _self_signed_server(tmp_path)
        issuer = f"https://127.0.0.1:{server.server_port}"
        advice, reason = "SSL_CERT_FILE", "CERTIFICATE_VERIFY_FAILED"
    elif fault == "name":

        def unknown(*_args, **_kwargs):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

        monkeypatch.setattr(socket, "getaddrinfo", unknown)
        issuer = "https://idp.test"
        advice, reason = "does not resolve", "Name or service not known"
    else:
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            issuer = f"https://127.0.0.1:{closed.getsockname()[1]}"
        advice, reason = "NO_PROXY", "Connection refused"
    _as_oidc(monkeypatch, issuer=issuer)
    # the opener of the running server reads the proxy settings of this machine
    monkeypatch.setattr(oidc, "_OPENER", oidc._DIRECT_OPENER)
    try:
        body = client.get("/api/auth/config").json()
        # inside the cooldown: the same advice, and no second log line
        assert client.get("/api/auth/config").json() == body
    finally:
        if server:
            server.shutdown()
            server.server_close()
    assert body["error"].startswith("OIDC discovery failed: ")
    assert advice in body["error"]
    others = {"SSL_CERT_FILE", "does not resolve", "NO_PROXY"} - {advice}
    assert not [other for other in others if other in body["error"]]
    assert reason not in body["error"]
    lines = [r.getMessage() for r in caplog.records if "OIDC discovery failed" in r.getMessage()]
    assert len(lines) == 1
    assert reason in lines[0]


def test_a_bearer_request_logs_one_discovery_failure_one_time(monkeypatch, caplog):
    """The key lookup records the failure of the metadata read a second time."""
    import jwt

    _as_oidc(monkeypatch)

    def refused(_url, timeout=None):
        raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

    monkeypatch.setattr(oidc, "_open", refused)
    token = jwt.encode({"sub": "s"}, "x" * 32, algorithm="HS256", headers={"kid": "k"})
    with pytest.raises(oidc.OIDCUnavailable, match="gave no usable answer"):
        oidc.validate(token)
    assert caplog.text.count("OIDC discovery failed") == 1


def test_a_proxy_password_reaches_neither_the_log_nor_the_page(client, monkeypatch, caplog):
    """An unescaped password makes urllib read a part of it as the port, and
    the exception quotes that part."""
    _as_oidc(monkeypatch)
    proxy = {"https": "http://user:p@ss:canary/x@proxy.test:3128"}
    monkeypatch.setattr(
        oidc,
        "_OPENER",
        urllib.request.build_opener(urllib.request.ProxyHandler(proxy), oidc._SameOriginRedirect()),
    )
    with caplog.at_level(logging.DEBUG):
        body = client.get("/api/auth/config").json()
    assert "OIDC discovery failed" in body["error"]
    assert "OIDC discovery failed: InvalidURL" in caplog.text
    assert "canary" not in body["error"] and "canary" not in caplog.text


def test_discovery_closes_an_http_error(monkeypatch):
    _as_oidc(monkeypatch)
    failure = urllib.error.HTTPError(
        "https://idp.test/.well-known/openid-configuration",
        503,
        "unavailable",
        {},
        __import__("io").BytesIO(b"unavailable"),
    )
    monkeypatch.setattr(
        oidc,
        "_open",
        lambda _request, timeout=None: (_ for _ in ()).throw(failure),
    )

    with pytest.raises(oidc.OIDCUnavailable):
        oidc.metadata()
    assert failure.closed


def test_discovery_http_404_is_a_provider_error(monkeypatch):
    _as_oidc(monkeypatch)
    failure = urllib.error.HTTPError(
        "https://idp.test/.well-known/openid-configuration",
        404,
        "not found",
        {},
        io.BytesIO(b"not found"),
    )
    monkeypatch.setattr(
        oidc,
        "_open",
        lambda _request, timeout=None: (_ for _ in ()).throw(failure),
    )
    with pytest.raises(oidc.OIDCProviderError):
        oidc.metadata()
    assert failure.closed


def test_discovery_failure_is_single_flight(monkeypatch):
    _as_oidc(monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def slow():
        nonlocal calls
        calls += 1
        entered.set()
        release.wait(timeout=2)
        return {
            "authorization_endpoint": "https://idp.test/auth",
            "token_endpoint": "https://idp.test/token",
            "jwks_uri": "https://idp.test/jwks",
        }

    monkeypatch.setattr(oidc, "_fetch_metadata", slow)
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        leader = pool.submit(oidc.metadata)
        assert entered.wait(timeout=1)
        followers = [pool.submit(oidc.metadata) for _ in range(4)]
        for follower in followers:
            with pytest.raises(oidc.OIDCUnavailable):
                follower.result(timeout=1)
        release.set()
        assert leader.result(timeout=2)["token_endpoint"] == "https://idp.test/token"
    assert calls == 1


def test_discovery_publishes_before_followers_can_start_another_fetch(monkeypatch):
    _as_oidc(monkeypatch)
    calls = 0
    follower_results: list[dict] = []

    def fetched():
        nonlocal calls
        calls += 1
        return {
            "authorization_endpoint": "https://idp.test/auth",
            "token_endpoint": "https://idp.test/token",
            "jwks_uri": "https://idp.test/jwks",
        }

    monkeypatch.setattr(oidc, "_fetch_metadata", fetched)
    real_lock = oidc._lock

    class HandoffLock:
        def __init__(self):
            self.entries = 0

        def __enter__(self):
            real_lock.acquire()
            self.entries += 1
            return self

        def __exit__(self, *_args):
            entry = self.entries
            real_lock.release()
            if entry == 2:
                follower = threading.Thread(
                    target=lambda: follower_results.append(oidc.metadata()),
                    daemon=True,
                )
                follower.start()
                follower.join(timeout=1)
                assert not follower.is_alive()

    monkeypatch.setattr(oidc, "_lock", HandoffLock())
    assert oidc.metadata()["token_endpoint"] == "https://idp.test/token"
    assert calls == 1
    assert follower_results[0]["jwks_uri"] == "https://idp.test/jwks"


def test_malformed_discovery_keeps_its_error_during_cooldown(monkeypatch):
    _as_oidc(monkeypatch)
    calls = 0

    def malformed():
        nonlocal calls
        calls += 1
        raise oidc.OIDCProviderError("The discovery document is unusable.")

    monkeypatch.setattr(oidc, "_fetch_metadata", malformed)
    for _ in range(3):
        with pytest.raises(oidc.OIDCProviderError) as error:
            oidc.metadata()
        assert str(error.value) == "The discovery document is unusable."
    assert calls == 1


def test_discovery_is_fetched_once_for_both_the_jwks_and_the_endpoints(monkeypatch):
    """One discovery document supplies the browser endpoints and JWKS URL."""
    _as_oidc(monkeypatch)
    calls: list[str] = []
    _discovery(monkeypatch, calls=calls)
    assert oidc.token_url() == "https://idp.test/token"
    assert oidc._client() is not None
    assert len(calls) == 1  # one document serves both


def test_token_exchange_returns_only_identity_and_csrf_metadata(
    client, monkeypatch, fresh_db, caplog
):
    _as_oidc(monkeypatch)
    _discovery(monkeypatch)
    sent = {}

    provider_tokens = {
        "access_token": "provider-access-secret",
        "refresh_token": "provider-refresh-secret",
        "id_token": "provider-id-secret",
    }
    validated = []

    def fake_exchange(form):
        sent.update(form)
        return {**provider_tokens, "expires_in": 300}

    def validate(token):
        validated.append(token)
        return _claims("casey")

    monkeypatch.setattr(oidc, "exchange", fake_exchange)
    monkeypatch.setattr(oidc, "validate", validate)
    out = client.post("/api/auth/token", json=CODE_REQUEST)
    assert out.status_code == 200, out.text
    assert validated == [provider_tokens["access_token"]]
    metadata = out.json()
    assert set(metadata) == {"authenticated", "user", "strong", "auth_method", "csrf_token"}
    assert metadata == {
        "authenticated": True,
        "user": "casey",
        "strong": True,
        "auth_method": "oidc",
        "csrf_token": metadata["csrf_token"],
    }
    assert len(metadata["csrf_token"]) == 64
    cookie = out.headers["set-cookie"]
    assert cookie.startswith("__Host-skein-session=")
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie
    assert "Path=/" in cookie and "Domain=" not in cookie
    assert out.headers["cache-control"] == "no-store"
    for secret in provider_tokens.values():
        assert secret not in out.text
        assert secret not in cookie
        assert secret not in caplog.text
    # PKCE is carried across, and no client secret is ever sent.
    assert sent == {**CODE_REQUEST, "grant_type": "authorization_code", "client_id": "skein-web"}
    assert fresh_db.query_one("SELECT kind FROM users WHERE name = 'casey'") == {"kind": "human"}


@pytest.mark.parametrize("name", ["anonymous", "agent", "ci", "mcp", "system"])
def test_token_exchange_refuses_synthetic_and_core_identities(
    client, monkeypatch, fresh_db, name, caplog
):
    _as_oidc(monkeypatch)
    _discovery(monkeypatch)
    monkeypatch.setattr(oidc, "exchange", lambda form: {"access_token": "reserved"})
    monkeypatch.setattr(oidc, "validate", lambda token: _claims(name))

    response = client.post("/api/auth/token", json=CODE_REQUEST)

    assert response.status_code == 403
    assert response.json()["detail"] == oidc.SIGNIN_UNUSABLE
    assert name not in response.text
    assert name not in caplog.text
    row = fresh_db.query_one("SELECT kind FROM users WHERE name = ?", (name,))
    if name == "agent":
        assert row == {"kind": "agent"}  # application startup owns it
    else:
        assert row is None


def test_token_exchange_refuses_an_inactive_principal(client, monkeypatch, fresh_db):
    from app.routes.deps import INACTIVE
    from app.services import oidc_identities, users

    _as_oidc(monkeypatch)
    _discovery(monkeypatch)
    users.ensure_human_identity("departed")
    oidc_identities.bind_existing(config.OIDC_ISSUER, "subject:departed", "departed", actor="ops")
    users.set_active("departed", False, actor="ops")
    monkeypatch.setattr(oidc, "exchange", lambda form: {"access_token": "inactive"})
    monkeypatch.setattr(oidc, "validate", lambda token: _claims("departed"))

    response = client.post("/api/auth/token", json=CODE_REQUEST)

    assert response.status_code == 403
    assert response.json()["detail"] == INACTIVE


def test_token_exchange_cannot_claim_pending_content_identity(
    client, monkeypatch, fresh_db, tmp_path
):
    overlay = tmp_path / "personas"
    overlay.mkdir()
    monkeypatch.setattr(config, "PERSONAS_OVERLAY", overlay)
    (overlay / "future-oidc.md").write_text(
        "---\nname: Future OIDC\ndescription: Pending restart\n---\nWait for restart.\n"
    )
    _as_oidc(monkeypatch)
    _discovery(monkeypatch)
    monkeypatch.setattr(oidc, "exchange", lambda form: {"access_token": "pending"})
    monkeypatch.setattr(oidc, "validate", lambda token: _claims("FUTURE-OIDC"))

    response = client.post("/api/auth/token", json=CODE_REQUEST)

    assert response.status_code == 403
    assert response.json()["detail"] == oidc.SIGNIN_UNUSABLE
    assert "FUTURE-OIDC" not in response.text
    assert fresh_db.query_one("SELECT 1 FROM users WHERE name = 'FUTURE-OIDC'") is None


def test_token_refuses_a_token_it_cannot_validate(client, monkeypatch, fresh_db):
    """Answering 200 here would leave the browser holding a token that every
    later request rejects - a signed-in UI that 401s on everything."""
    _as_oidc(monkeypatch)
    _discovery(monkeypatch)
    monkeypatch.setattr(oidc, "exchange", lambda form: {"access_token": "bad"})
    monkeypatch.setattr(
        oidc, "validate", lambda t: (_ for _ in ()).throw(oidc.OIDCError("refused"))
    )
    r = client.post(
        "/api/auth/token",
        json=CODE_REQUEST,
    )
    assert r.status_code == 502
    assert r.json()["detail"] == (
        "The identity provider returned an unusable sign-in response."
        " Ask whoever runs the server to check the server log. Then start the sign-in again."
    )
    assert "refused" not in r.text


def test_token_validation_log_uses_only_the_fault_class(client, monkeypatch, fresh_db, caplog):
    _as_oidc(monkeypatch)
    _discovery(monkeypatch)
    monkeypatch.setattr(oidc, "exchange", lambda form: {"access_token": "bad"})
    canary = "FORGED-LOG-LINE\noperator signed in"

    def refused(_token):
        try:
            raise ValueError(canary)
        except ValueError as exc:
            raise oidc.OIDCError("safe") from exc

    monkeypatch.setattr(oidc, "validate", refused)
    response = client.post("/api/auth/token", json=CODE_REQUEST)
    assert response.status_code == 502
    assert canary not in caplog.text
    assert "operator signed in" not in caplog.text
    assert "ValueError" in caplog.text


def test_missing_access_token_writes_a_safe_server_diagnostic(
    client, monkeypatch, fresh_db, caplog
):
    _as_oidc(monkeypatch)
    _discovery(monkeypatch)
    monkeypatch.setattr(oidc, "exchange", lambda form: {"refresh_token": "provider-value"})

    response = client.post("/api/auth/token", json=CODE_REQUEST)

    assert response.status_code == 502
    assert response.json()["detail"] == oidc.SIGNIN_UNUSABLE
    assert "omitted access_token" in caplog.text
    assert "provider-value" not in caplog.text


@pytest.mark.parametrize("code_fields", [{}, CODE_REQUEST])
def test_token_refuses_browser_refresh_before_the_provider(client, monkeypatch, code_fields):
    _as_oidc(monkeypatch)
    monkeypatch.setattr(oidc, "exchange", lambda _: pytest.fail("browser refresh reached the IdP"))
    response = client.post(
        "/api/auth/token", json={**code_fields, "refresh_token": "browser-refresh-secret"}
    )
    assert response.status_code == 400
    assert "browser-refresh-secret" not in response.text
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize("missing", ["code", "code_verifier", "redirect_uri"])
def test_token_needs_a_complete_request(client, monkeypatch, missing):
    _as_oidc(monkeypatch)
    monkeypatch.setattr(
        oidc, "exchange", lambda _: pytest.fail("incomplete sign-in reached the IdP")
    )
    r = client.post(
        "/api/auth/token",
        json={field: value for field, value in CODE_REQUEST.items() if field != missing},
    )
    assert r.status_code == 400
    assert "set-cookie" not in r.headers


@pytest.mark.parametrize(
    "field,limit", [("code", 4096), ("code_verifier", 128), ("redirect_uri", 2048)]
)
def test_token_body_fields_are_bounded(client, monkeypatch, field, limit):
    _as_oidc(monkeypatch)
    monkeypatch.setattr(
        oidc, "exchange", lambda _: pytest.fail("oversized sign-in reached the IdP")
    )
    value = "submitted-secret-" + "x" * limit
    response = client.post("/api/auth/token", json={**CODE_REQUEST, field: value})
    assert response.status_code == 422
    assert value not in response.text
    assert "set-cookie" not in response.headers


def test_a_stale_code_is_the_callers_fault_not_a_server_fault(client, monkeypatch, fresh_db):
    """A code that expired while the tab sat open is caller input. A 5xx tells
    the browser to retry something that can never succeed, and pages whoever is
    on call for a person walking away from a sign-in."""
    _as_oidc(monkeypatch)
    _discovery(monkeypatch)

    def refused(form):
        raise oidc.OIDCRefused("the identity provider refused the sign-in (invalid_grant).")

    monkeypatch.setattr(oidc, "exchange", refused)
    r = client.post(
        "/api/auth/token",
        json={**CODE_REQUEST, "code": "stale"},
    )
    assert r.status_code == 400
    assert r.json()["detail"] == (
        "The identity provider refused the sign-in. Start the sign-in again."
    )
    assert "invalid_grant" not in r.text


def test_an_unreachable_provider_is_a_503_not_a_refusal(client, monkeypatch, fresh_db):
    _as_oidc(monkeypatch)
    _discovery(monkeypatch)

    def down(form):
        raise oidc.OIDCUnavailable("the identity provider cannot be reached.")

    monkeypatch.setattr(oidc, "exchange", down)
    r = client.post("/api/auth/token", json=CODE_REQUEST)
    assert r.status_code == 503
    assert r.json()["detail"] == (
        "Skein cannot reach the identity provider. Wait one minute, then start the sign-in again."
    )
    assert r.headers["Retry-After"] == "60"


@pytest.mark.parametrize("lifetime", ["soon-ish", None, True, {}, -1, float("inf")])
def test_provider_lifetime_neither_reaches_the_browser_nor_overrides_verified_expiry(
    client, monkeypatch, fresh_db, lifetime
):
    _as_oidc(monkeypatch)
    _discovery(monkeypatch)
    monkeypatch.setattr(
        oidc, "exchange", lambda form: {"access_token": "a", "expires_in": lifetime}
    )
    claims = _claims("casey")
    monkeypatch.setattr(oidc, "validate", lambda t: claims)
    r = client.post("/api/auth/token", json=CODE_REQUEST)
    assert r.status_code == 200, r.text
    assert "expires_in" not in r.json()
    assert "soon-ish" not in r.text
    assert fresh_db.query_one("SELECT access_expires_at FROM browser_sessions") == {
        "access_expires_at": claims["exp"]
    }


def test_token_is_off_outside_oidc_mode(client):
    r = client.post("/api/auth/token", json=CODE_REQUEST)
    assert r.status_code == 404


def test_token_is_rate_capped_for_anonymous_callers(client, monkeypatch, fresh_db, pinned_window):
    """The one surface a signed-out caller can use to make the server call the
    identity provider. Uncapped, it is an amplifier pointed at the IdP."""
    _as_oidc(monkeypatch)
    _discovery(monkeypatch)
    monkeypatch.setattr(oidc, "exchange", lambda form: {"access_token": "a"})
    monkeypatch.setattr(oidc, "validate", lambda t: _claims("casey"))
    codes = {client.post("/api/auth/token", json=CODE_REQUEST).status_code for _ in range(15)}
    assert 429 in codes  # the cap answers before the IdP is called again


def test_a_non_web_endpoint_from_the_discovery_document_is_refused(monkeypatch):
    """The discovery document is REMOTE data. An issuer answering with a
    file:// token_endpoint would turn a sign-in into a local file read."""
    _as_oidc(monkeypatch)
    _discovery(
        monkeypatch,
        {
            "authorization_endpoint": "file:///etc/passwd",
            "token_endpoint": "file:///etc/shadow",
            "jwks_uri": "https://idp.test/jwks",
        },
    )
    for call in (oidc.token_url, oidc.authorize_url):
        with pytest.raises(oidc.OIDCError) as e:
            call()
        assert "HTTPS" in str(e.value)


def test_a_non_web_endpoint_from_operator_config_is_refused(monkeypatch):
    _as_oidc(monkeypatch, token="file:///etc/shadow")
    with pytest.raises(oidc.OIDCError):
        oidc.token_url()


@pytest.mark.parametrize(
    "url",
    (
        "http://idp.example/token",
        "http://localhost:8610/token",
        "https://localhost/token",
        "https://user:secret@idp.example/token",
        "https://:@idp.example/token",
        "https://idp.example/token#fragment",
        "https://idp.example/token#",
        "https:///missing-host",
        "https://idp.example:0/token",
        "https://idp.example:invalid/token",
        "https://%6c%6f%63%61%6c%68%6f%73%74/token",
        "https://localhost%3a8443/token",
        "https://idp.example%3a0/token",
        "https://localhost。/token",
        "https://ｌｏｃａｌｈｏｓｔ/token",  # noqa: RUF001 - intentional IDNA-confusable host
        "https://foo.localhost/token",
    ),
)
def test_an_unsafe_identity_provider_endpoint_is_refused(url):
    with pytest.raises(oidc.OIDCError) as error:
        oidc._web_url(url, "the test endpoint")
    assert url not in str(error.value)


@pytest.mark.parametrize(
    "url",
    (
        "http://127.0.0.1:8610/token",
        "http://127.12.1.1/token",
        "http://[::1]:8610/token",
        "https://idp.example/token",
    ),
)
def test_https_and_literal_loopback_endpoints_are_accepted(url):
    assert (
        oidc._web_url(
            url,
            "the test endpoint",
            allow_loopback=url.startswith("http://"),
        )
        == url
    )


def test_external_issuer_cannot_select_a_loopback_http_endpoint(monkeypatch):
    _as_oidc(monkeypatch)
    _discovery(
        monkeypatch,
        {
            "authorization_endpoint": "http://127.0.0.1:8610/authorize",
            "token_endpoint": "http://127.0.0.1:8610/token",
            "jwks_uri": "http://127.0.0.1:8610/jwks",
        },
    )
    for call in (oidc.authorize_url, oidc.token_url, oidc._discover_jwks_url):
        with pytest.raises(oidc.OIDCError):
            call()


def test_server_side_redirects_stay_on_the_identity_provider_origin():
    assert (
        oidc._redirect_url(
            "https://idp.example/token",
            "https://idp.example/renewed-token",
        )
        == "https://idp.example/renewed-token"
    )
    assert (
        oidc._redirect_url(
            "https://bücher.example/token",
            "https://xn--bcher-kva.example/renewed-token",
        )
        == "https://xn--bcher-kva.example/renewed-token"
    )
    assert (
        oidc._redirect_url(
            "http://[::1]/token",
            "http://[0:0:0:0:0:0:0:1]:80/renewed-token",
        )
        == "http://[0:0:0:0:0:0:0:1]:80/renewed-token"
    )
    for target in (
        "https://other.example/token",
        "http://idp.example/token",
        "file:///etc/passwd",
    ):
        with pytest.raises(oidc.OIDCError) as error:
            oidc._redirect_url("https://idp.example/token", target)
        assert target not in str(error.value)

    response = io.BytesIO()
    request = urllib.request.Request("https://idp.example/token", data=b"grant=x")
    with pytest.raises(oidc.OIDCError):
        oidc._SameOriginRedirect().redirect_request(
            request,
            response,
            302,
            "Found",
            {},
            "https://other.example/token",
        )
    assert response.closed


def test_token_redirect_does_not_reach_another_origin(monkeypatch):
    target_calls: list[str] = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            target_calls.append(self.path)
            body = b'{"access_token":"redirected"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return None

    target, target_thread = _start_server(Target)

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(307)
            self.send_header(
                "Location",
                f"http://127.0.0.1:{target.server_address[1]}/stolen",
            )
            self.end_headers()

        def log_message(self, *_args):
            return None

    redirect, redirect_thread = _start_server(Redirect)
    try:
        _as_oidc(
            monkeypatch,
            issuer=f"http://127.0.0.1:{redirect.server_address[1]}",
            token=f"http://127.0.0.1:{redirect.server_address[1]}/token",
        )
        with pytest.raises(oidc.OIDCError):
            oidc.exchange({"grant_type": "refresh_token"})
        assert target_calls == []
    finally:
        redirect.shutdown()
        target.shutdown()
        redirect.server_close()
        target.server_close()
        redirect_thread.join(timeout=2)
        target_thread.join(timeout=2)


def test_token_redirect_can_stay_on_the_same_origin(monkeypatch):
    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/token":
                self.send_response(307)
                self.send_header("Location", "/final")
                self.end_headers()
                return
            body = b'{"access_token":"same-origin"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return None

    server, thread = _start_server(Redirect)
    try:
        _as_oidc(
            monkeypatch,
            issuer=f"http://127.0.0.1:{server.server_address[1]}",
            token=f"http://127.0.0.1:{server.server_address[1]}/token",
        )
        assert oidc.exchange({"grant_type": "refresh_token"}) == {"access_token": "same-origin"}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_loopback_token_exchange_bypasses_proxies(monkeypatch):
    proxy_calls: list[bytes] = []
    target_calls = 0

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            proxy_calls.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            body = b'{"access_token":"proxy"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return None

    proxy, proxy_thread = _start_server(Proxy)

    class Target(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            nonlocal target_calls
            target_calls += 1
            body = b'{"access_token":"target"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return None

    target, target_thread = _start_server(Target)
    regular = oidc.urllib.request.build_opener(
        oidc.urllib.request.ProxyHandler({"http": f"http://127.0.0.1:{proxy.server_address[1]}"}),
        oidc._SameOriginRedirect(),
    )
    monkeypatch.setattr(oidc, "_OPENER", regular)
    try:
        _as_oidc(
            monkeypatch,
            issuer=f"http://127.0.0.1:{target.server_address[1]}",
            token=f"http://127.0.0.1:{target.server_address[1]}/token",
        )
        assert oidc.exchange({"refresh_token": "secret"}) == {"access_token": "target"}
        assert target_calls == 1
        assert proxy_calls == []
    finally:
        target.shutdown()
        proxy.shutdown()
        target.server_close()
        proxy.server_close()
        target_thread.join(timeout=2)
        proxy_thread.join(timeout=2)


def test_token_post_does_not_follow_a_method_changing_redirect(monkeypatch):
    reached = False

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(302)
            self.send_header("Location", "/final")
            self.end_headers()

        def do_GET(self):
            nonlocal reached
            reached = True
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args):
            return None

    server, thread = _start_server(Redirect)
    try:
        _as_oidc(
            monkeypatch,
            issuer=f"http://127.0.0.1:{server.server_address[1]}",
            token=f"http://127.0.0.1:{server.server_address[1]}/token",
        )
        with pytest.raises(oidc.OIDCError) as error:
            oidc.exchange({"grant_type": "refresh_token"})
        assert not isinstance(error.value, oidc.OIDCRefused)
        assert not reached
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_idp_error_description_is_not_echoed_back(monkeypatch):
    """An IdP error_description can quote the submitted value. The code is
    useful to an operator; the description is the caller's own input coming
    back through us."""
    _as_oidc(monkeypatch, token="https://idp.test/token")

    failure = urllib.error.HTTPError(
        "https://idp.test/token",
        400,
        "Bad Request",
        {},
        __import__("io").BytesIO(
            json.dumps(
                {"error": "invalid_grant", "error_description": "SECRETVALUE was wrong"}
            ).encode()
        ),
    )

    def boom(request, timeout=None):
        raise failure

    monkeypatch.setattr(oidc, "_open", boom)
    with pytest.raises(oidc.OIDCError) as e:
        oidc.exchange({"grant_type": "refresh_token"})
    assert str(e.value) == "The identity provider refused the sign-in. Start the sign-in again."
    assert "invalid_grant" not in str(e.value)
    assert "SECRETVALUE" not in str(e.value)
    assert failure.closed


def test_malformed_successful_token_response_is_a_502(client, monkeypatch, fresh_db):
    _as_oidc(monkeypatch, token="https://idp.test/token")
    monkeypatch.setattr(
        oidc,
        "_open",
        lambda _request, timeout=None: io.BytesIO(b"not-json"),
    )
    response = client.post("/api/auth/token", json=CODE_REQUEST)
    assert response.status_code == 502
    assert response.json()["detail"] == oidc.SIGNIN_UNUSABLE


def test_token_endpoint_transient_http_errors_are_unavailable(monkeypatch):
    _as_oidc(monkeypatch, token="https://idp.test/token")

    for status in (429, 503):

        def boom(request, timeout=None, status=status):
            raise urllib.error.HTTPError(
                "https://idp.test/token",
                status,
                "temporary",
                {},
                __import__("io").BytesIO(b'{"error":"temporarily_unavailable"}'),
            )

        monkeypatch.setattr(oidc, "_open", boom)
        with pytest.raises(oidc.OIDCUnavailable):
            oidc.exchange({"grant_type": "refresh_token"})


def test_transient_oauth_code_is_unavailable_on_http_400(monkeypatch):
    _as_oidc(monkeypatch, token="https://idp.test/token")
    failure = urllib.error.HTTPError(
        "https://idp.test/token",
        400,
        "Bad Request",
        {},
        __import__("io").BytesIO(b'{"error":"temporarily_unavailable"}'),
    )
    monkeypatch.setattr(
        oidc,
        "_open",
        lambda _request, timeout=None: (_ for _ in ()).throw(failure),
    )
    with pytest.raises(oidc.OIDCUnavailable):
        oidc.exchange({"grant_type": "refresh_token"})


def test_provider_configuration_error_is_not_a_caller_refusal(monkeypatch):
    _as_oidc(monkeypatch, token="https://idp.test/token")
    failure = urllib.error.HTTPError(
        "https://idp.test/token",
        400,
        "Bad Request",
        {},
        __import__("io").BytesIO(b'{"error":"invalid_client"}'),
    )
    monkeypatch.setattr(
        oidc,
        "_open",
        lambda _request, timeout=None: (_ for _ in ()).throw(failure),
    )
    with pytest.raises(oidc.OIDCError) as error:
        oidc.exchange({"grant_type": "refresh_token"})
    assert not isinstance(error.value, (oidc.OIDCRefused, oidc.OIDCUnavailable))


def test_token_endpoint_log_allows_only_standard_oauth_error_codes(monkeypatch, caplog):
    _as_oidc(monkeypatch, token="https://idp.test/token")
    canary = "FORGED-LOG-LINE\noperator signed in"

    def boom(request, timeout=None):
        raise urllib.error.HTTPError(
            "https://idp.test/token",
            400,
            "Bad Request",
            {},
            __import__("io").BytesIO(json.dumps({"error": canary}).encode()),
        )

    monkeypatch.setattr(oidc, "_open", boom)
    with pytest.raises(oidc.OIDCError) as error:
        oidc.exchange({"grant_type": "authorization_code"})
    assert not isinstance(error.value, oidc.OIDCRefused)

    assert canary not in caplog.text
    assert "operator signed in" not in caplog.text
    assert "HTTP 400" in caplog.text


def test_a_first_sign_in_tells_the_named_administrators(fresh_db, monkeypatch):
    """OIDC created the person with only a ledger row; nobody who runs the
    roster heard about it."""
    from app import config
    from app.services import notifications, oidc_identities, users

    users.ensure_user("ava")
    # the configured spelling differs from the roster's, as routes/deps.py allows
    monkeypatch.setattr(config, "ADMINS", frozenset({"Ava", "Nina"}))
    nina = oidc_identities.resolve("https://idp.example", "sub-nina", "nina")["name"]
    assert nina == "nina"
    for_ava = [n["message"] for n in notifications.list_notifications("ava")]
    assert for_ava == ["nina signed in for the first time and joined the roster."]
    assert notifications.list_notifications("nina") == []  # never told about herself
    oidc_identities.resolve("https://idp.example", "sub-nina", "nina")  # a second sign-in
    assert len(notifications.list_notifications("ava")) == 1
