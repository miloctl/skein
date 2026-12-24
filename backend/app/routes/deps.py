import hmac
import re
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request

from .. import config, db
from ..services import scope, wording
from ..services.adoption import record_use
from ..services.api_keys import PREFIX, verify_key
from ..services.users import (
    ensure_human_identity,
    identity_roster,
    is_agent,
    is_content_identity,
)

# main.py's perimeter refuses the same conditions before a route runs, and
# imports these strings. Automation clients read them too. A browser holds a
# session and not the key, so the text must not say to delete a saved key.
INVALID_KEY = (
    "The API key is invalid or revoked. Sign in again in Settings, or get"
    " a new key from whoever runs the server."
)
NEED_KEY = (
    "SKEIN_AUTH_MODE=api-key: sign in through Settings, or send a personal"
    " API key with Authorization: Bearer sk-skein-... from an automation client."
)
NEED_LOGIN = (
    "SKEIN_AUTH_MODE=oidc: sign in through the browser, or send a sign-in"
    " token or personal API key with Authorization: Bearer."
)
# No name in it: in trusted-header mode the caller typed the name, and an error
# never repeats a rejected value.
INACTIVE = "This roster entry is not active. Ask whoever runs the server to reactivate it."


# one @mention token (services/mentions.py)
_NAME_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*", re.ASCII)


def agent_on_rest(owner: str) -> str:
    return (
        f"'{owner}' is an agent identity - agents work through the gated"
        " tool surface (chat tools / MCP), not the REST API"
    )


def agent_on_signin(name: str) -> str:
    return f"'{name}' is an agent identity - agents authenticate with their API key, not a sign-in"


def content_on_signin() -> str:
    return (
        "This name is reserved for agent content. Set SKEIN_OIDC_USERNAME_CLAIM"
        " to a claim that gives each person one name."
    )


def _refuse_reserved(name: str) -> None:
    from ..services.users import refuse_authenticated_name

    try:
        refuse_authenticated_name(name)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _refuse_inactive(name: str, roster: list[dict]) -> None:
    """services/users.py::set_active calls itself the offboarding switch and
    revokes every API key the person owns. It revoked keys and nothing else,
    so the oidc and header doors stayed open and an offboarded teammate kept
    strong read AND write - including their own private notes - until someone
    separately disabled the IdP account. No roster row is not inactive: a
    first-ever sign-in has none, and a read must not refuse it.

    The detail names no name: this runs on caller-supplied identity in
    trusted-header mode, and an error never echoes the rejected value back.
    """
    from ..services.users import is_active

    if not is_active(name, roster):
        raise HTTPException(status_code=403, detail=INACTIVE)


def _refuse_ambiguous(name: str, roster: list[dict]) -> None:
    from ..services.users import identity_collision_refusal

    if refusal := identity_collision_refusal(name, roster):
        raise HTTPException(status_code=403, detail=refusal)


def _app_setting(request: Request | None, name: str, fallback):
    settings = getattr(getattr(request, "app", None), "state", None)
    if not getattr(settings, "skein_explicit_settings", False):
        return fallback
    snapshot = getattr(settings, "skein_settings", None)
    return getattr(snapshot, name, fallback)


def is_shared_token(authorization: str, request: Request | None = None) -> bool:
    """The deployment-wide SKEIN_API_TOKEN. It proves membership in the
    deployment, never identity, so a caller holding it stays weak.

    Compared as BYTES: starlette decodes headers as latin-1 and
    compare_digest raises TypeError on a non-ASCII str, so one 0xFF byte in
    an Authorization header turned a caller's mistake into a 500 - the same
    hazard verify_forge_signature below documents. main.py's perimeter calls
    this rather than restating the comparison, so the two doors cannot
    disagree about the same header.
    """
    auth_mode = _app_setting(request, "auth_mode", config.AUTH_MODE)
    api_token = _app_setting(request, "api_token", config.API_TOKEN)
    if auth_mode != "trusted-header" or not api_token:
        return False
    return hmac.compare_digest(
        authorization.encode("utf-8", "replace"), f"Bearer {api_token}".encode()
    )


def _cached(request: Request | None, attr: str):
    """What the perimeter middleware already proved about this request.

    The middleware verifies the credential before any route runs.
    Re-verifying here would charge every request twice:
    verify_key costs a hash and a lookup (plus a periodic last_used_at
    stamp), and an OIDC token costs a full signature check. None means "not
    proved yet" - a direct call, a sign-in route (main.py's open paths), or
    trusted-header mode with no credential."""
    return getattr(request.state, attr, None) if request is not None else None


def request_roster(request: Request | None) -> list[dict]:
    """The roster rows that the walls of one request read, in both layers.

    Kept only for a read that sends no body. A write can change a person. A body
    is read after the perimeter (main.py::BodyCap), so its sender can hold it open:
    with kept rows, a person who is deactivated meanwhile still gets the answer.
    """
    rows = _cached(request, "identity_roster")
    if rows is None:
        rows = identity_roster()
        if (
            request is not None
            and request.method in _READS
            and "content-length" not in request.headers
            and "transfer-encoding" not in request.headers
        ):
            request.state.identity_roster = rows
    return rows


def browser_identity(request: Request | None, authorization: str = ""):
    """Resolve cookie transport once, before a name-picker or bearer fallback."""
    if request is None:
        return None
    from ..services import browser_sessions
    from .auth import CSRF_HEADER, require_browser_origin

    cookie = request.cookies.get(browser_sessions.COOKIE_NAME, "")
    binding = request.headers.get(CSRF_HEADER, "")
    if browser_sessions.COOKIE_NAME not in request.cookies and CSRF_HEADER not in request.headers:
        return None
    if authorization:
        if not is_shared_token(authorization, request):
            return None
        # A real personal key can also be set as the shared token. It still
        # wins over a cookie, as it wins over X-User.
        if authorization.startswith(f"Bearer {PREFIX}") and verify_key(authorization[7:]):
            return None
    cached = _cached(request, "auth_browser_identity")
    if cached is not None:
        return cached
    require_browser_origin(request, required=request.method not in ("GET", "HEAD", "OPTIONS"))
    # Reads need the binding too: without it, an old tab fetches the private
    # rows of the person who signed in after it.
    if not cookie:
        raise browser_sessions.SessionInvalid()
    if not browser_sessions.validate_binding(cookie, binding):
        raise browser_sessions.SessionChanged()
    mode = _app_setting(request, "auth_mode", config.AUTH_MODE)
    identity = browser_sessions.authenticate(cookie, mode=mode)
    request.state.auth_browser_identity = identity
    request.state.auth_via_session = True
    request.state.strong_auth = True
    request.state.auth_groups = list(identity.groups)
    request.state.auth_source = identity.source
    return identity


def _resolve(
    x_user: str,
    authorization: str,
    method: str = "POST",
    request: Request | None = None,
) -> tuple[str, bool, list[str]]:
    """Identity resolution → (user, strong, groups). SKEIN_AUTH_MODE picks
    which doors exist; this function is the single swap point.

    1. A per-teammate API key (Authorization: Bearer sk-skein-…) wins in
       EVERY mode - attributed automation (CLI, MCP, hooks, scripts). A
       PRESENTED key that is invalid or revoked is a hard 401 - never a
       silent fallback, or revocation would be a no-op for callers that also
       send X-User.
    2. oidc mode: any other bearer token is an IdP-issued JWT, validated
       in-process (app/oidc.py). A validated sign-in is strong identity and
       carries the IdP's group claims. Like a key, it may never claim an
       agent identity: agent rows carry trust scores and gate levels, and
       writes as them would sidestep the review gate entirely.
    3. trusted-header mode only: the X-User header from the frontend name
       picker - weak, self-asserted (strong=False), same agent wall. Reads
       don't mint roster rows - a typo'd or scripted GET must not grow the
       roster. api-key and oidc modes never reach this door: those modes
       exist exactly because the header is self-asserted.

    A broken auth config (config.AUTH_ERROR) refuses everything with a 503 -
    fail closed, unlike the model-provider faults that degrade to mock,
    because "degrade" for auth means "open".
    """
    auth_error = _app_setting(request, "auth_error", config.AUTH_ERROR)
    auth_mode = _app_setting(request, "auth_mode", config.AUTH_MODE)
    if auth_error:
        raise HTTPException(status_code=503, detail=auth_error)
    identity = browser_identity(request, authorization)
    if identity is not None:
        roster = request_roster(request)
        _refuse_reserved(identity.user)
        _refuse_ambiguous(identity.user, roster)
        _refuse_inactive(identity.user, roster)
        return identity.user, True, list(identity.groups)
    if authorization.startswith("Bearer ") and authorization[7:].startswith(PREFIX):
        owner = _cached(request, "auth_key_owner") or verify_key(authorization[7:])
        # A SKEIN_API_TOKEN can begin with sk-skein- and is not a key: it goes
        # on to the name picker below. Checked after verify_key, because a
        # token that is also a real personal key must keep its strong identity.
        if not owner and not is_shared_token(authorization, request):
            raise HTTPException(status_code=401, detail=INVALID_KEY)
        if owner:
            # An agent's key on REST reaches every human route without a
            # review, with origin=human.
            roster = request_roster(request)
            if is_agent(owner, roster):
                raise HTTPException(status_code=403, detail=agent_on_rest(owner))
            _refuse_ambiguous(owner, roster)
            # This door never calls ensure_user. A row from before the
            # reserved-name wall, or one renamed into it, writes as a system
            # actor, and the activity feed shows a system actor's rows to every
            # reader.
            _refuse_reserved(owner)
            _refuse_inactive(owner, roster)
            return owner, True, []
    if auth_mode == "oidc":
        if authorization.startswith("Bearer "):
            from .. import oidc

            try:
                claims = _cached(request, "auth_claims")
                if claims is None:
                    claims = oidc.validate(authorization[7:])
                issuer, subject = oidc.identity(claims)
                display_name, _ = oidc.principal(claims)
                groups = oidc.groups(claims, authorization[7:])
            except oidc.OIDCProviderError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            except oidc.OIDCUnavailable as exc:
                # 503, not 401: the token was never judged. A 401 sends the
                # whole team to sign in again at the provider that is down.
                raise HTTPException(
                    status_code=503,
                    detail=str(exc),
                    headers={"Retry-After": "60"},
                ) from exc
            except oidc.OIDCError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            try:
                name = _cached(request, "auth_human_owner")
                if name is None:
                    from ..services import oidc_identities

                    name = oidc_identities.resolve(issuer, subject, display_name)["name"]
            except db.BUSY_ERRORS as exc:
                raise HTTPException(
                    status_code=503,
                    detail="The database is busy. Wait 5 seconds, then send the request again.",
                    headers={"Retry-After": "5"},
                ) from exc
            except ValueError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            # After the bind, which can add this person's row.
            roster = request_roster(request)
            # New content can take the name of this bound roster row after the
            # bind.
            _refuse_ambiguous(name, roster)
            if is_agent(name, roster):
                if is_content_identity(name):
                    raise HTTPException(
                        status_code=403,
                        detail=content_on_signin(),
                    )
                raise HTTPException(status_code=403, detail=agent_on_signin(name))
            # The perimeter's walls again, for a direct dependency call, which
            # does not pass through it.
            _refuse_reserved(name)
            _refuse_inactive(name, roster)
            return name, True, groups
        raise HTTPException(status_code=401, detail=NEED_LOGIN)
    if auth_mode == "api-key":
        raise HTTPException(status_code=401, detail=NEED_KEY)
    supplied_name = (x_user or "").strip()[:64]
    # A weak write makes a roster row of whatever the header holds ("../etc",
    # "a b"). A roster name must be one @mention token.
    if supplied_name and not _NAME_SHAPE.fullmatch(supplied_name):
        raise HTTPException(
            status_code=400,
            detail="The X-User name must start with a letter or digit and use only"
            " letters, digits, dots, dashes and underscores. Pick another name.",
        )
    name = supplied_name or "anonymous"
    # before the return for a read below, which makes no roster row
    if supplied_name:
        _refuse_reserved(name)
    roster = request_roster(request)
    _refuse_inactive(name, roster)
    if supplied_name:
        _refuse_ambiguous(name, roster)
    if is_agent(name, roster):
        raise HTTPException(
            status_code=403,
            detail=f"'{name}' is an agent identity - agents authenticate with"
            " their API key, not the name picker",
        )
    if method in ("GET", "HEAD", "OPTIONS"):
        return name, False, []
    if not supplied_name:
        # The unnamed weak identity is synthetic. It cannot become strong, and
        # it owns no private record.
        from ..services.users import ensure_user

        return ensure_user("anonymous")["name"], False, []
    try:
        return ensure_human_identity(name)["name"], False, []
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def forge_webhook_off() -> HTTPException:
    """The refusal for an unconfigured forge webhook. Returned rather than
    raised so the route can refuse BEFORE it reads a body, and raised again
    here so no caller can reach the door with the feature switched off."""
    return HTTPException(
        status_code=503,
        detail="the forge webhook is off. Set SKEIN_FORGE_WEBHOOK_SECRET,"
        " then use the same secret in the repository webhook settings.",
    )


def verify_forge_signature(body: bytes, signature: str) -> None:
    """The forge webhook's whole identity: HMAC-SHA256 over the raw body with
    a shared secret. It lives here because every other door in Skein is
    decided in this file, and a caller that proves possession of a secret is
    a door - the ICS feed token is the same shape.

    No secret configured means the endpoint is CLOSED, not open: it moves
    tasks, so an unsigned caller must never reach it. compare_digest, not
    ==, or the reject time leaks the expected prefix byte by byte."""
    import hmac
    from hashlib import sha256

    if not config.FORGE_WEBHOOK_SECRET:
        raise forge_webhook_off()
    expected = hmac.new(config.FORGE_WEBHOOK_SECRET.encode(), body, sha256).hexdigest()
    # Gitea sends the bare hex digest and GitHub's "sha256=" form. Compared as
    # bytes, as in is_shared_token: on a str, one 0xFF byte from an unsigned
    # caller is a 500.
    sent = signature.strip().removeprefix("sha256=").encode("utf-8", "replace")
    if not hmac.compare_digest(expected.encode(), sent):
        raise HTTPException(status_code=401, detail="the webhook signature does not match")


def gitlab_webhook_off() -> HTTPException:
    """The refusal for an unconfigured GitLab webhook, returned for the same
    reason forge_webhook_off is."""
    return HTTPException(
        status_code=503,
        detail="the GitLab webhook is off. Set SKEIN_GITLAB_WEBHOOK_TOKEN,"
        " then put the same value in the secret token field of the project webhook.",
    )


def verify_gitlab_token(sent: str) -> None:
    """The GitLab webhook's identity: the project webhook's secret token,
    sent in X-Gitlab-Token on every request. It proves the caller holds the
    token, not what the bytes say, so receipts and the body fingerprint do
    that part (services/forge.py::apply_delivery).

    compare_digest over the SHA-256 of both values, so neither the token's
    content nor its length leaks through the reject time. "replace" for the
    0xFF reason verify_forge_signature gives."""
    import hmac
    from hashlib import sha256

    if not config.GITLAB_WEBHOOK_TOKEN:
        raise gitlab_webhook_off()
    expected = sha256(config.GITLAB_WEBHOOK_TOKEN.encode("utf-8", "replace")).digest()
    if not hmac.compare_digest(expected, sha256(sent.encode("utf-8", "replace")).digest()):
        raise HTTPException(
            status_code=401,
            detail="the webhook token does not match. Put the token that whoever runs"
            " the server set in the secret token field of the project webhook.",
        )


def _is_admin(user: str, groups: list[str], request: Request | None = None) -> bool:
    """SKEIN_ADMINS names administrators; in oidc mode an IdP group
    (SKEIN_OIDC_ADMIN_GROUP) grants it too. With NEITHER configured,
    trusted-header mode lets every key holder administer: there a key is the
    only strong identity, and a person holds one only because the operator
    minted it. In api-key and oidc modes every person signs in or holds a
    key, so the same fallback would make everyone an administrator, and it
    stays closed until SKEIN_ADMINS is set.

    Names match case-insensitively, the way resolve_teammate matches the
    roster: SKEIN_ADMINS=Casey must not lock out the roster's `casey`. Group
    names stay exact - those come from the IdP, not from a person typing."""
    if is_named_admin(user, groups):
        return True
    return (
        not config.ADMINS
        and not config.OIDC_ADMIN_GROUP
        and _app_setting(request, "auth_mode", config.AUTH_MODE) == "trusted-header"
    )


def administrator_possible(auth_mode: str) -> bool:
    """Whether any caller can pass _is_admin in this mode. Keys and key-backed
    browser sessions carry no IdP groups, so the admin group grants only in
    oidc mode, and a configured group closes the trusted-header fallback.
    delegation.review_authority files nothing when this is False: an
    authority change only an administrator can approve would wait forever."""
    from ..services.users import is_claimable

    # A deactivated name, or a name that a rename freed, is refused at every
    # door. A name with no roster row yet can still sign in.
    if any(is_claimable(name) for name in config.ADMINS):
        return True
    if config.OIDC_ADMIN_GROUP:
        return auth_mode == "oidc"
    # any SKEIN_ADMINS value closes the trusted-header fallback in _is_admin,
    # also one that names only deactivated people
    return auth_mode == "trusted-header" and not config.ADMINS


def is_administrator(user: str, request: Request) -> bool:
    """Whether this resolved request passed the AdminUser identity rules."""
    return bool(getattr(request.state, "strong_auth", False)) and _is_admin(
        user,
        list(getattr(request.state, "auth_groups", ())),
        request,
    )


def is_named_admin(user: str, groups: list[str]) -> bool:
    """Administrator by CONFIGURATION, without the scarcity fallback above.

    The fallback exists because a deployment that mints every key by hand has
    already decided who it trusts. That reasoning does not carry to a boundary
    that decides what a person READS: with it, any key holder could make
    themselves the steward of any crew and evict the one who was there
    (routes/api.py::_crew_admin_override passes this answer to
    services/crews.py::assert_steward). Membership is that boundary, so it
    takes the strict test - and an operator who wants an administrator to
    repair a crew names one in SKEIN_ADMINS.
    """
    if any(user.casefold() == admin.casefold() for admin in config.ADMINS):
        return True
    return bool(config.OIDC_ADMIN_GROUP and config.OIDC_ADMIN_GROUP in groups)


# A read registers the person without raising the action tally
# (adoption.record_use).
_READS = frozenset({"GET", "HEAD", "OPTIONS"})
# A POST that only reads: its text must not be in a URL, which proxies log.
_READ_POSTS = frozenset({"/api/capture/preview"})


def roster_method(request: Request) -> str:
    """The method for the roster row and the usage count."""
    return "GET" if request.url.path in _READ_POSTS else request.method


def _surface(request: Request, x_client: str) -> str:
    if request.url.path.startswith("/api/chat"):
        return "chat"
    return x_client if x_client in ("web", "cli") else "api"


def current_user(
    request: Request,
    x_user: Annotated[str, Header()] = "",
    x_client: Annotated[str, Header()] = "",
    authorization: Annotated[str, Header()] = "",
) -> str:
    """Every resolved identity also counts toward adoption telemetry (day/
    user/surface tallies - reach of the tool, never content or output)."""
    user, strong, groups = _resolve(x_user, authorization, roster_method(request), request)
    _stash(request, user, strong, groups, authentication_source(request, authorization, strong))
    record_use(user, _surface(request, x_client), counts=roster_method(request) not in _READS)
    return user


def authentication_source(request: Request, authorization: str, strong: bool) -> str:
    """Return the stable source that proved one request identity."""
    browser = _cached(request, "auth_browser_identity")
    if browser is not None and strong:
        return browser.source
    if strong and authorization.startswith("Bearer "):
        if authorization[7:].startswith(PREFIX):
            return "api-key"
        if _app_setting(request, "auth_mode", config.AUTH_MODE) == "oidc":
            return "oidc"
    return "trusted-header"


def _stash(
    request: Request,
    user: str,
    strong: bool,
    groups: list[str],
    source: str = "trusted-header",
) -> None:
    """What a handler can read back off the request.

    All three dependencies stash, not only current_user: a route helper that
    re-derives admin-ness off the request (routes/api.py::_crew_admin_override)
    reads these, and an empty group list silently refuses every administrator
    identified only by SKEIN_OIDC_ADMIN_GROUP. Stashing in one door and not
    the others makes that a property of which dependency the next route
    happens to pick.
    """
    request.state.strong_auth = strong
    request.state.auth_groups = groups
    request.state.auth_source = source
    # The one Viewer that a route's scoped reads filter on, so no read has to
    # remember the strong-identity bar (services/scope.py::Viewer). It reads
    # the crews once per request, and a weak name costs no query.
    request.state.viewer = scope.Viewer(user, strong)


def _require_strong(strong: bool) -> None:
    if not strong:
        raise HTTPException(status_code=403, detail=wording.strong_identity_required())


def strong_user(
    request: Request,
    x_user: Annotated[str, Header()] = "",
    x_client: Annotated[str, Header()] = "",
    authorization: Annotated[str, Header()] = "",
) -> str:
    """Strong identity ONLY - private records and self-scoped credentials.
    The self-asserted X-User header is never sufficient here. A personal API
    key or a validated OIDC sign-in both qualify: each one proves the caller
    is who the record says."""
    user, strong, groups = _resolve(x_user, authorization, roster_method(request), request)
    _require_strong(strong)
    _stash(request, user, True, groups, authentication_source(request, authorization, True))
    record_use(user, _surface(request, x_client), counts=roster_method(request) not in _READS)
    return user


def admin_user(
    request: Request,
    x_user: Annotated[str, Header()] = "",
    x_client: Annotated[str, Header()] = "",
    authorization: Annotated[str, Header()] = "",
) -> str:
    """Administrator identity: strong AND named an administrator. Guards what
    changes OTHER people's rows or the whole team's configuration - roster
    changes, key visibility and the kill switch, agent authority, team theme,
    context strategy, backups, the full export. Self-scoped strong surfaces
    (own keys, private notes) stay on StrongUser: locking a person out of
    their own records is not a privilege boundary, it is a dead end."""
    user, strong, groups = _resolve(x_user, authorization, roster_method(request), request)
    _require_strong(strong)
    _stash(request, user, True, groups, authentication_source(request, authorization, True))
    if not _is_admin(user, groups, request):
        raise HTTPException(status_code=403, detail=wording.not_administrator(user))
    record_use(user, _surface(request, x_client), counts=roster_method(request) not in _READS)
    return user


def viewer(request: Request, _user: Annotated[str, Depends(current_user)]) -> "scope.Viewer":
    """What the caller may read.

    `_user` is unused on purpose: it ORDERS the two, so current_user has
    resolved and stashed before this reads request.state. FastAPI caches a
    dependency per request, so a route taking both pays for one resolution.

    The `getattr` default is unreachable while `_user` is here: _stash sets
    request.state.viewer unconditionally. It is the fail-closed landing if
    somebody drops that parameter - which would also drop the ordering, so the
    default going live is the SYMPTOM of that edit, not a case to design for.
    """
    return getattr(request.state, "viewer", scope.NOBODY)


CurrentUser = Annotated[str, Depends(current_user)]
StrongUser = Annotated[str, Depends(strong_user)]
AdminUser = Annotated[str, Depends(admin_user)]
ViewerDep = Annotated["scope.Viewer", Depends(viewer)]
