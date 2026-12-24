import logging
from collections.abc import Sequence
from contextlib import asynccontextmanager
from functools import partial
from inspect import isawaitable, signature
from typing import Any, cast

import psycopg
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from . import config, db, ratelimit
from .extensions import AppSettings, ExtensionRegistry, ExtensionValidationError, SkeinModule
from .extensions.contracts import (
    CORE_VERSION_IS_INSTALLED,
    SKEIN_CORE_VERSION,
    JobContribution,
    JobExecutionContext,
)
from .extensions.core import core_module
from .extensions.fastapi import contributed_route_policy, enforce_mutation_policy
from .extensions.registry import DirectoryOutage, validate_core_tool_names
from .identity_names import (
    activate_runtime_machine_subjects,
    deactivate_runtime_machine_subjects,
)
from .public.errors import PublicError
from .services import handoff, uploads
from .services.activity import chain_health
from .services.jobs import JOBS, JobSpec, current_firing, job_health, run_job
from .services.personas import unlisted_model_warnings
from .services.settings import context_strategy_override, model_pick_state
from .telemetry import setup_telemetry

__all__ = ["create_app"]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# At INFO, both clients log each URL with its query, and a personal MCP
# server's URL is private (tests/test_log_redaction.py).
for _client_log in ("httpx", "httpx2"):
    logging.getLogger(_client_log).setLevel(logging.WARNING)
log = logging.getLogger("skein")


def _job_specs(registry: ExtensionRegistry, settings: AppSettings) -> tuple[JobSpec, ...]:
    from .public.work import WorkItems

    policy = registry.policy_engine
    work_items = WorkItems(policy)

    def invoke(contribution: JobContribution) -> Any:
        from .extensions.policy import PolicyEffect, PolicyInput, PolicyResource

        subject = registry.service_subject(contribution.service_identity)
        decision = policy.decide(
            PolicyInput(
                subject,
                contribution.policy_action,
                PolicyResource("job", contribution.name),
                "background",
                agent=subject.name,
                tool=contribution.name,
                tool_effect=contribution.effect,
                tool_risk=contribution.risk,
            )
        )
        if decision.effect != PolicyEffect.PERMIT:
            return {
                "status": "error",
                "error_code": (
                    "POLICY_REVIEW_UNSUPPORTED"
                    if decision.effect == PolicyEffect.REVIEW
                    else "POLICY_DENIED"
                ),
            }
        run_id = f"{contribution.name}:{current_firing()}"
        from .public.work import _bind_execution_context

        if contribution.name == "skein.core.authority-review":
            # The auth mode decides whether an administrator can exist. The job
            # context has no settings, and create_app(settings) can differ from
            # the environment, so the mode is passed here.
            from .services.delegation import review_authority

            return review_authority(actor="scheduler", auth_mode=settings.auth_mode)
        if contribution.name == "skein.core.agent-run":
            # The full registry and policy: each tool in an unattended turn is
            # judged as in a person's turn. JobExecutionContext stays narrow
            # for private jobs.
            from .services.agent_runner import run as run_agents

            return run_agents(actor=subject.name, extensions=registry, policy=policy)
        if contribution.name.startswith("skein.core."):
            return contribution.handler(
                _bind_execution_context(
                    work_items,
                    JobExecutionContext(policy, work_items, subject, run_id, contribution.name),
                    subject=subject,
                    namespace=contribution.name,
                    receipt_namespace=f"job:{contribution.name}",
                    correlation_id=run_id,
                    effect=contribution.effect,
                    risk=contribution.risk,
                )
            )
        from .public._owner_work import run_bounded_work_handler

        # run_bounded_work_handler closes the job's WorkItems at the deadline.
        # With an executor, a handler that keeps running still writes after the
        # run is recorded as COMPLETION_UNKNOWN.
        def invoke_handler(services: JobExecutionContext, _request: Any) -> Any:
            return contribution.handler(services)

        try:
            bounded = run_bounded_work_handler(
                policy,
                lambda bound_work_items: _bind_execution_context(
                    bound_work_items,
                    JobExecutionContext(
                        policy,
                        bound_work_items,
                        subject,
                        run_id,
                        contribution.name,
                    ),
                    subject=subject,
                    namespace=contribution.name,
                    receipt_namespace=f"job:{contribution.name}",
                    correlation_id=run_id,
                    effect=contribution.effect,
                    risk=contribution.risk,
                ),
                invoke_handler,
                None,
                contribution.timeout_seconds,
                thread_name="skein-extension-job",
            )
            if bounded.timed_out:
                return {
                    "status": "error",
                    "error_code": (
                        "COMPLETION_UNKNOWN"
                        if contribution.effect in ("write", "unknown")
                        else "JOB_TIMEOUT"
                    ),
                }
            result = bounded.value
            if isawaitable(result):
                close = getattr(result, "close", None)
                if close is not None:
                    close()
                return {"status": "error", "error_code": "ASYNC_HANDLER_UNSUPPORTED"}
            if not isinstance(result, dict):
                return {
                    "status": "error",
                    "error_code": (
                        "COMPLETION_UNKNOWN"
                        if contribution.effect in ("write", "unknown")
                        else "INVALID_JOB_RESULT"
                    ),
                }
            return result
        except PublicError as exc:
            # only the declared code: the error's cause can hold a provider's
            # private details
            log.warning(
                "extension job failed",
                extra={"job": contribution.name, "error_code": exc.code},
            )
            return {
                "status": "error",
                "error_code": exc.code,
                "retryable": exc.retryable,
            }
        except Exception:
            log.exception("extension job failed", extra={"job": contribution.name})
            return {
                "status": "error",
                "error_code": (
                    "COMPLETION_UNKNOWN"
                    if contribution.effect in ("write", "unknown")
                    else "JOB_FAILED"
                ),
            }

    specs = []
    for contribution in registry.jobs:
        name = contribution.name
        if name.startswith("skein.core."):
            name = name.removeprefix("skein.core.")
        specs.append(
            JobSpec(
                name=name,
                fn=partial(invoke, contribution),
                trigger=dict(contribution.trigger),
                period_hours=contribution.period_hours,
                catch_up=contribution.catch_up,
                retry_safe=(
                    next((spec.retry_safe for spec in JOBS if spec.name == name), False)
                    if contribution.name.startswith("skein.core.")
                    else False
                ),
                timezone=settings.timezone,
            )
        )
    from .extensions.contracts import EventExecutionContext
    from .public.events import dispatch_events, open_deliveries

    event_context = EventExecutionContext(policy, work_items, registry.service_subject)

    def dispatch_extension_events() -> dict[str, Any]:
        counts = dict(dispatch_events(registry.events, event_context))
        still_open = open_deliveries(registry.events)
        if any(still_open.values()):
            # run_job records `partial` as an error. The counts of this run
            # are zero while an event waits and after it is dead, so with them
            # alone the job is green on /api/health.
            return {**counts, **still_open, "status": "partial"}
        return counts

    specs.append(
        JobSpec(
            name="extension-events",
            fn=dispatch_extension_events,
            trigger={"trigger": "interval", "minutes": 1},
            period_hours=1 / 60,
            # A catch-up runs before the server is ready, and one slow
            # subscriber costs its full timeout per event. The interval covers
            # the boot.
            catch_up=False,
        )
    )
    return tuple(specs)


def _build_scheduler(specs: Sequence[JobSpec], timezone: str | None):
    """A scheduler that holds the jobs and does not run. Composition builds one
    too, so a wrong trigger stops there and not at the first production start."""
    from apscheduler.schedulers.background import (
        BackgroundScheduler,
    )

    scheduler = BackgroundScheduler(daemon=True, timezone=timezone or config.TZ_NAME)
    for spec in specs:
        try:
            scheduler.add_job(lambda spec=spec: run_job(spec), id=spec.name, **spec.trigger)
        except Exception as exc:
            raise ExtensionValidationError(
                f"job {spec.name!r} has a trigger that the scheduler refuses: {exc}"
            ) from exc
    return scheduler


def _start_scheduler(
    specs: Sequence[JobSpec] = JOBS,
    timezone: str | None = None,
):
    """Background jobs in the team's zone, from the composed registry.

    services/jobs.py::run_job claims each firing with a lease, so a second
    process running the same schedule skips what the first one holds.

    The hours in JOBS are the hours a person experiences: the 07:00 digest is
    07:00 where the team works. APScheduler resolves the DST edges - a job at
    an hour that a spring-forward skips runs once, not zero times."""
    scheduler = _build_scheduler(specs, timezone)
    scheduler.start()
    return scheduler


class AccessLogWithoutQuery(logging.Filter):
    """Drop the query string from uvicorn's access line.

    Search terms, /ask questions, memory searches and 1:1 note lookups travel
    as `?q=` and `?person=`, and the access log kept them with whatever
    retention and readers the cluster's logging has. The path, status and
    timing are what an operator debugs with."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        # uvicorn: (client_addr, method, full_path, http_version, status_code)
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
        return True


def install_access_log_filter() -> None:
    """Idempotent: a second app in one process (the test suite) adds none."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessLogWithoutQuery) for f in access.filters):
        access.addFilter(AccessLogWithoutQuery())


@asynccontextmanager
async def lifespan(app: FastAPI):
    install_access_log_filter()
    log.info("Skein %s starts", SKEIN_CORE_VERSION)
    settings: AppSettings = app.state.skein_settings
    registry: ExtensionRegistry = app.state.skein_registry
    specs = _job_specs(registry, settings)
    db.init_db()  # a failed migration MUST abort startup
    from .services.users import identity_ownership_conflicts

    for conflict in identity_ownership_conflicts():
        log.error(
            "conflicting identity ownership (%s): %s. Run python -m app.identity_audit"
            " before these identities authenticate or run as machines.",
            conflict["kind"],
            ", ".join(conflict["names"]),
        )
    for contribution in registry.migrations:
        contribution.store.migrate(contribution.migrations)
    # a bad content file stops the boot, not the first request that reads it
    from .services import fieldguide, playbooks

    fieldguide.registry()
    content_errors = playbooks.validate_startup(
        {contribution.name for contribution in registry.workflow_actions}
    )
    if content_errors:
        raise RuntimeError("invalid playbook content: " + "; ".join(content_errors))
    from .extensions.action_names import warn_about_rules

    warn_about_rules(registry)
    from .extensions.registry import validate_machine_identity_ownership

    # A private package with a bad machine name stops the boot. A bad
    # SKEIN_MCP_USER turns off only the local MCP server that uses it.
    validate_machine_identity_ownership(registry)
    mcp_identity_available = True
    try:
        validate_machine_identity_ownership(
            registry,
            (("MCP actor", settings.mcp_user),),
        )
    except RuntimeError as exc:
        mcp_identity_available = False
        log.error(
            "SKEIN_MCP_USER=%r cannot be reserved: %s. The MCP identity is"
            " unavailable until this is changed. The REST API is unaffected.",
            settings.mcp_user,
            exc,
        )
    # The built-in agent has a roster row, for its authority, trust and inbox.
    from .services.activity import SYSTEM_ACTORS
    from .services.users import _reserve_core_agent_identity, ensure_agent_identity

    try:
        _reserve_core_agent_identity("agent")
    except ValueError as exc:
        # An old roster can have a person named `Agent`. The boot must not
        # stop: the rename route repairs it.
        log.error("the built-in 'agent' identity is unavailable: %s", exc)
    for specialist in registry.specialists:
        try:
            ensure_agent_identity(specialist.name, owner=f"specialist:{specialist.name}")
        except ValueError as exc:
            raise RuntimeError(
                f"specialist identity {specialist.name!r} is already owned: {exc}"
            ) from exc
    for identity in registry.service_identities:
        # Core actors need no row: no door accepts their names. A private
        # service gets one, so nobody can claim its name later.
        if identity.subject not in SYSTEM_ACTORS:
            try:
                ensure_agent_identity(identity.subject, owner=f"service:{identity.name}")
            except ValueError as exc:
                raise RuntimeError(
                    f"service identity {identity.subject!r} is already owned: {exc}"
                ) from exc
    # People set SKEIN_MCP_USER to their own name. If that person exists, the
    # local MCP server is off and REST stays on: an agent's name is refused on
    # REST and on every private page.
    mcp_user = settings.mcp_user
    minted = False
    if mcp_identity_available:
        minted = db.query_one("SELECT 1 FROM users WHERE name = ?", (mcp_user,)) is None
        try:
            ensure_agent_identity(mcp_user, owner="mcp")
        except ValueError as exc:
            minted = False
            mcp_identity_available = False
            log.error(
                "SKEIN_MCP_USER=%r cannot be reserved: %s. The MCP identity is"
                " unavailable until this is changed. The REST API is unaffected.",
                mcp_user,
                exc,
            )
    if minted and mcp_user != "mcp-agent":
        log.warning(
            "reserved %r as an AGENT identity (SKEIN_MCP_USER). Agent identities cannot"
            " use REST or the private surfaces. If that is your own name, free it with"
            " POST /api/users/%s/rename before picking it in the UI.",
            mcp_user,
            mcp_user,
        )
    if config.TZ_ERROR:
        # the rejected value is for the log only (config.py::TZ_REJECTED)
        log.warning(
            "time zone is misconfigured (SKEIN_TZ=%r): %s",
            config.TZ_REJECTED,
            config.TZ_ERROR,
        )
    if settings.auth_error:
        # The rejected value is for the log only. Callers with no identity read
        # the 503, and the operator can have pasted a secret here.
        log.error(
            "auth is misconfigured (SKEIN_AUTH_MODE=%r): %s - every /api request"
            " that needs an identity is refused until this is fixed",
            settings.auth_mode,
            settings.auth_error,
        )
    elif settings.auth_mode == "trusted-header":
        log.warning(
            "SKEIN_AUTH_MODE=trusted-header: identity is the self-asserted X-User"
            " header. This mode is for a trusted network or local development. If the"
            " deployment is shared, set SKEIN_AUTH_MODE=api-key or oidc."
        )
    # A row from before this name was reserved. Every door refuses it, so the
    # person cannot work until a rename moves it. Not a migration: rename_user
    # knows every attribution column and the consent rule for private notes.
    from .services.users import reserved_name_rows

    for stuck in reserved_name_rows():
        log.warning(
            "roster row '%s' holds a name reserved for the system, so every"
            " request as that identity is refused. An administrator moves it"
            " with POST /api/users/%s/rename",
            stuck,
            stuck,
        )

    if settings.api_token and settings.auth_mode != "trusted-header":
        log.warning(
            "SKEIN_API_TOKEN has no effect with SKEIN_AUTH_MODE=%s - that mode"
            " already demands a per-caller credential on every request",
            settings.auth_mode,
        )
    # runs once (a flag in app_settings), or a deleted chat comes back
    from .agents.session_store import import_file_sessions

    import_file_sessions()
    scheduler = None
    runtime_subjects = {
        *(identity.subject for identity in registry.service_identities),
        *(specialist.name for specialist in registry.specialists),
    }
    if mcp_identity_available:
        runtime_subjects.add(mcp_user)
    from .services import flocks as flocks_svc
    from .services import personas as personas_svc

    # A persona file reserves its name also when it does not parse. A flock
    # file does not, so a new or a repaired flock needs a restart.
    configured_content_owners = personas_svc.bench_slugs() | {
        item["slug"] for item in flocks_svc.list_flocks()
    }
    from .services.users import reserve_content_identities

    runtime_content_owners, content_identity_conflicts = reserve_content_identities(
        configured_content_owners
    )
    for conflict in content_identity_conflicts:
        log.error(
            "content identity %r is unavailable because roster ownership belongs to: %s",
            conflict["claim"],
            ", ".join(conflict["names"]),
        )
    runtime_subject_token = activate_runtime_machine_subjects(
        runtime_subjects, runtime_content_owners
    )
    try:
        # Before the catch-up jobs: the tracer reads its redaction setting
        # once, at the first agent. A job that builds one earlier exports whole
        # conversations until the process ends.
        setup_telemetry()
        from .services import agent_wakeups, leases, shared_chat_agents

        agent_wakeups.configure(registry)
        shared_chat_agents.configure(registry)
        # A catch-up can run longer than its first lease, so the renewal starts
        # now. The recovery waits for the rest of this function.
        leases.start(wake_kicks=settings.scheduler_enabled, recover=False)
        # For the firings missed while the server was down. A restore starts
        # with SKEIN_SCHEDULER=0, so no old notification or agent run goes out.
        if settings.scheduler_enabled:
            for spec in specs:
                if spec.catch_up:
                    run_job(spec)
        from .agents.narrator import register_narrator

        register_narrator()  # composition root: agents plug into services here
        # two separate pools (config.py::THREAD_POOL, TOOL_THREADS)
        import asyncio
        from concurrent.futures import ThreadPoolExecutor

        import anyio.to_thread

        # The only place that applies the sizes, so an administrator's change
        # needs a restart (services/tuning.py marks both live=False).
        pools = {"thread_pool": settings.thread_pool, "tool_threads": settings.tool_threads}
        try:
            from .services.tuning import override_of

            # not effective(): its default is the environment, and
            # create_app(settings) can have other sizes
            pools = {name: override_of(name) or size for name, size in pools.items()}
        except Exception:
            # the configured sizes work, so a failed read does not stop the
            # boot
            log.exception("could not read the stored pool sizes - using the configured values")
        anyio.to_thread.current_default_thread_limiter().total_tokens = pools["thread_pool"]
        db.size_pool(pools["thread_pool"], pools["tool_threads"])
        asyncio.get_running_loop().set_default_executor(
            ThreadPoolExecutor(max_workers=pools["tool_threads"], thread_name_prefix="skein-tool")
        )
        scheduler = (
            _start_scheduler(specs, settings.timezone) if settings.scheduler_enabled else None
        )
        # Recovery takes a row only when its lease has ended, because another
        # process can still be running it. It repeats on a heartbeat: a process
        # that died just before this boot has a lease that is not over yet.
        # With the scheduler off, a shared-chat turn still runs, because a
        # person asked for it.
        leases.enable_recovery(wake_kicks=settings.scheduler_enabled)
        from .mcp_server import session_manager

        app.state.skein_mcp_manager = session_manager()
        async with app.state.skein_mcp_manager.run():
            yield
    finally:
        # Each step on its own: a failure must not skip the ones after it.
        try:
            from .services import leases

            leases.disable_recovery()
        except Exception:
            log.exception("execution recovery shutdown failed")
        if scheduler:
            try:
                scheduler.shutdown(wait=False)
            except Exception:
                log.exception("scheduler shutdown failed")
        try:
            from .agents.mcp_tools import shutdown_mcp

            shutdown_mcp()
        except Exception:
            log.exception("MCP shutdown failed")
        wake_idle = False
        try:
            from .services import agent_wakeups

            wake_idle = agent_wakeups.shutdown()
        except Exception:
            log.exception("agent wake shutdown failed")
        shared_chat_idle = True
        try:
            from .services import shared_chat_agents

            shared_chat_idle = shared_chat_agents.shutdown()
        except Exception:
            shared_chat_idle = False
            log.exception("shared-chat agent shutdown failed")
        try:
            # After the drains, which had time to finish. From here, no thread
            # can claim work or commit it. A job that is cut off still records
            # its error.
            leases.stop()
        except Exception:
            log.exception("execution lease heartbeat shutdown failed")
        try:
            from .services import adoption

            adoption.flush()
        except Exception:
            log.exception("adoption flush failed")
        try:
            if shared_chat_idle and wake_idle and not leases.workers_active():
                db.close_pool()
            else:
                # The process closes it at exit. If it is closed here, a late
                # thread opens a new one.
                log.warning("database pool left open for an active agent turn")
        finally:
            deactivate_runtime_machine_subjects(runtime_subject_token)


# The body is read and parsed before a model's max_length runs, so without this
# anyone can make the process hold a body of any size. The largest field is a
# document of 512 KB (services/documents.py), and one with many escaped
# characters can pass this limit.
MAX_JSON_BODY = 1024 * 1024
# By route, never by the caller's Content-Type: with a multipart label, a JSON
# route reads up to the file limit. The extra 64 KB is for the multipart
# headers.
UPLOAD_PATH = "/api/files"
MAX_UPLOAD_BODY = uploads.MAX_UPLOAD_BYTES + 64 * 1024
_TOO_LARGE = "The request body is too large. Send less than 1 MB."
_OPTIONS_BODY = "An OPTIONS request cannot have a body. Send it without a body."
_UPLOAD_TOO_LARGE = (
    "The request body is too large."
    f" Send a file smaller than {uploads.MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
)


class BodyCap:
    """Refuse an /api body over its route's cap, declared or streamed."""

    def __init__(self, app, exempt: frozenset[str] = frozenset()):
        self.app, self.exempt = app, exempt

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or not scope["path"].startswith("/api/")
            or scope["path"] in self.exempt
        ):
            return await self.app(scope, receive, send)
        headers = dict(scope["headers"])
        upload = scope["path"] == UPLOAD_PATH and scope["method"] == "POST"
        limit = MAX_UPLOAD_BODY if upload else MAX_JSON_BODY
        detail = _UPLOAD_TOO_LARGE if upload else _TOO_LARGE
        if scope["method"] == "OPTIONS":
            # No credential is checked for OPTIONS, and no route reads its
            # body.
            limit, detail = 0, _OPTIONS_BODY
        too_large = JSONResponse(status_code=413, content={"detail": detail})
        declared = headers.get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            return await too_large(scope, receive, send)
        # A chunked body has no length, so it is read here and replayed. A
        # refusal from inside the app's own read becomes a 400 in FastAPI.
        messages, seen = [], 0
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break
            seen += len(message.get("body", b""))
            if seen > limit:
                return await too_large(scope, receive, send)
            if not message.get("more_body"):
                break
        replay = iter(messages)

        async def replayed():
            return next(replay, None) or await receive()

        await self.app(scope, replayed, send)


async def perimeter_auth(request: Request, call_next):
    # This runs outside FastAPI's exception handlers, so a database fault here
    # needs the same answer.
    try:
        response = await _perimeter_auth(request, call_next)
    except db.BUSY_ERRORS as exc:
        response = await database_busy_handler(request, exc)
    except psycopg.OperationalError as exc:
        response = await database_operation_error_handler(request, exc)
    if request.url.path.startswith("/api"):
        current = response.headers.get("Cache-Control", "")
        if "no-store" not in {part.strip().lower() for part in current.split(",")}:
            response.headers["Cache-Control"] = f"{current}, no-store" if current else "no-store"
    return response


async def _perimeter_auth(request: Request, call_next):
    """Perimeter gate, by SKEIN_AUTH_MODE. Route dependencies (routes/deps.py)
    resolve WHO the caller is; this layer only refuses requests that carry no
    valid credential at all - so a future route that forgets a user dependency
    is still not open in api-key/oidc mode. /health stays open for container
    checks.

    In trusted-header mode a request with no credential passes, unless
    SKEIN_API_TOKEN sets a shared perimeter token. A credential that is sent
    is checked in every mode.
    """
    # Each route here makes its own check, and a new route below one of these
    # paths gets none from here.
    #
    # calendar.ics: a calendar client sends no headers, so the route checks
    # ?token=. /api/auth/: the caller has no credential yet, or has a session
    # that ended (routes/auth.py). The webhooks: a forge cannot sign in. Gitea
    # signs the body, and GitLab sends a token (routes/deps.py).
    open_paths = (
        "/health",
        "/api/calendar.ics",
        "/api/auth/",
        "/api/webhooks/forge",
        "/api/webhooks/gitlab",
    )
    # a CORS preflight has no Authorization header, and must reach
    # CORSMiddleware
    if (
        request.method == "OPTIONS"
        or not request.url.path.startswith("/api")
        or request.url.path.startswith(open_paths)
    ):
        return await call_next(request)
    settings: AppSettings = request.app.state.skein_settings
    if not request.app.state.skein_explicit_settings:
        settings = AppSettings.from_config()
    if settings.auth_error:
        # a typo in the mode must not open the deployment
        return JSONResponse(status_code=503, content={"detail": settings.auth_error})
    from .routes.auth import CSRF_HEADER
    from .routes.deps import browser_identity
    from .services.browser_sessions import COOKIE_NAME

    auth = request.headers.get("Authorization", "")
    # Before the open door of trusted-header mode: an ended session must not
    # become whoever X-User names.
    if COOKIE_NAME in request.cookies or CSRF_HEADER in request.headers:
        try:
            identity = await run_in_threadpool(browser_identity, request, auth)
        except PublicError as exc:
            return await public_error_handler(request, exc)
        except db.BUSY_ERRORS as exc:
            return await database_busy_handler(request, exc)
        if identity is not None:
            return await call_next(request)
    if settings.auth_mode == "trusted-header" and not settings.api_token and not auth:
        return await call_next(request)
    from .routes.deps import (
        INACTIVE,
        INVALID_KEY,
        NEED_KEY,
        NEED_LOGIN,
        agent_on_rest,
        agent_on_signin,
        content_on_signin,
        is_shared_token,
        request_roster,
    )
    from .services.api_keys import PREFIX, verify_key
    from .services.users import (
        identity_collision_refusal,
        is_active,
        is_agent,
        is_content_identity,
        reserved_refusal,
    )

    auth = request.headers.get("Authorization", "")
    # Before the key prefix: a SKEIN_API_TOKEN that begins with sk-skein- is
    # not a key. routes/deps.py checks it after verify_key, because it also
    # decides who the caller is.
    if is_shared_token(auth, request):
        return await call_next(request)
    if auth.startswith(f"Bearer {PREFIX}"):
        # In a worker: a database or a network call here stops every open
        # request.
        owner = await run_in_threadpool(verify_key, auth[7:])
        if owner is None:
            return JSONResponse(status_code=401, content={"detail": INVALID_KEY})
        # The walls of routes/deps.py, which repeats them. Here they come
        # before any handler and before a body is read.
        roster = await run_in_threadpool(request_roster, request)
        if await run_in_threadpool(is_agent, owner, roster):
            from . import mcp_server

            detail = (
                mcp_server.PERSON_KEY_ONLY
                if request.url.path.rstrip("/") == mcp_server.REMOTE_PATH
                else agent_on_rest(owner)
            )
            return JSONResponse(status_code=403, content={"detail": detail})
        collision = await run_in_threadpool(identity_collision_refusal, owner, roster)
        if collision:
            return JSONResponse(status_code=403, content={"detail": collision})
        reserved = await run_in_threadpool(reserved_refusal, owner)
        if reserved:
            return JSONResponse(status_code=403, content={"detail": reserved})
        if not await run_in_threadpool(is_active, owner, roster):
            return JSONResponse(status_code=403, content={"detail": INACTIVE})
        request.state.auth_key_owner = owner
        return await call_next(request)
    if settings.auth_mode == "trusted-header":
        return JSONResponse(status_code=401, content={"detail": "invalid API token"})
    if settings.auth_mode == "oidc" and auth.startswith("Bearer "):
        from . import oidc

        try:
            claims = await run_in_threadpool(oidc.validate, auth[7:])
            issuer, subject = oidc.identity(claims)
            display_name, _ = oidc.principal(claims)
        except oidc.OIDCProviderError as exc:
            return JSONResponse(status_code=502, content={"detail": str(exc)})
        except oidc.OIDCUnavailable as exc:
            # the token was not judged, so a new sign-in does not help
            return JSONResponse(
                status_code=503,
                content={"detail": str(exc)},
                headers={"Retry-After": "60"},
            )
        except oidc.OIDCError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})
        from .services import oidc_identities

        try:
            human = await run_in_threadpool(oidc_identities.resolve, issuer, subject, display_name)
        except db.BUSY_ERRORS:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": "The database is busy. Wait 5 seconds, then send the request again."
                },
                headers={"Retry-After": "5"},
            )
        except ValueError as exc:
            return JSONResponse(status_code=403, content={"detail": str(exc)})
        name = human["name"]
        # By the bound identity, not the name in the token: a changed name must
        # not open another person's rows.
        roster = await run_in_threadpool(request_roster, request)
        collision = await run_in_threadpool(identity_collision_refusal, name, roster)
        if collision:
            return JSONResponse(status_code=403, content={"detail": collision})
        if await run_in_threadpool(is_agent, name, roster):
            if await run_in_threadpool(is_content_identity, name):
                return JSONResponse(
                    status_code=403,
                    content={"detail": content_on_signin()},
                )
            return JSONResponse(status_code=403, content={"detail": agent_on_signin(name)})
        reserved = await run_in_threadpool(reserved_refusal, name)
        if reserved:
            return JSONResponse(status_code=403, content={"detail": reserved})
        if not await run_in_threadpool(is_active, name, roster):
            return JSONResponse(status_code=403, content={"detail": INACTIVE})
        request.state.auth_claims = claims
        request.state.auth_human_owner = name
        return await call_next(request)
    detail = NEED_KEY if settings.auth_mode == "api-key" else NEED_LOGIN
    return JSONResponse(status_code=401, content={"detail": detail})


async def not_found_handler(request: Request, exc: db.NotFound):
    # Another person's row is a 404 too: any other status confirms that it
    # exists.
    return JSONResponse(status_code=404, content={"detail": str(exc)})


async def directory_outage_handler(request: Request, exc: Exception):
    # The directory did not answer, so the same request can succeed later. A
    # 403 says that this person may not.
    return JSONResponse(
        status_code=503, content={"detail": str(exc)}, headers={"Retry-After": "30"}
    )


async def permission_error_handler(request: Request, exc: PermissionError):
    if exc.errno is not None or exc.filename is not None:
        # a fault of the server's storage, and its text holds a path
        logging.getLogger("skein").exception("storage permission failure", exc_info=exc)
        return JSONResponse(
            status_code=500,
            content={
                "detail": "Skein cannot access its storage. Ask whoever runs the server to check storage permissions."
            },
        )
    # Not a 404: every caller can list the crews, so "no such crew" hides
    # nothing and is false. A 404 protects the rows inside one.
    return JSONResponse(status_code=403, content={"detail": str(exc)})


async def conflict_error_handler(request: Request, exc: db.Conflict):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


async def value_error_handler(request: Request, exc: ValueError):
    if isinstance(exc, ValidationError):
        # A model that a route validates by itself. Its text holds the rejected
        # input, so only the place and the reason go back.
        first: dict[str, Any] = dict(next(iter(exc.errors()), {}))
        loc = ".".join(str(p) for p in first.get("loc", ())) or "request body"
        detail = f"{loc}: {str(first.get('msg', 'is not valid'))[:300]}"
        return JSONResponse(status_code=400, content={"detail": detail})
    return JSONResponse(status_code=400, content={"detail": str(exc)})


async def public_error_handler(request: Request, exc: PublicError):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
            "code": exc.code,
            "retryable": exc.retryable,
            "obligations": list(exc.obligations),
            **({"review_id": exc.review_id} if exc.review_id else {}),
        },
        headers={"Retry-After": str(getattr(exc, "retry_after", 60))}
        if exc.retryable and exc.status_code in (429, 503)
        else None,
    )


async def rate_limited_handler(request: Request, exc: ratelimit.RateLimited):
    # wins over the ValueError handler: Starlette takes the nearest class
    return JSONResponse(
        status_code=429,
        content={"detail": str(exc)},
        headers={"Retry-After": str(exc.retry_after)},
    )


async def database_busy_handler(request: Request, exc: Exception):
    # for db.BUSY_ERRORS
    return JSONResponse(
        status_code=503,
        content={"detail": "The database is busy. Wait 5 seconds, then send the request again."},
        headers={"Retry-After": "5"},
    )


async def database_operation_error_handler(request: Request, exc: psycopg.OperationalError):
    state = exc.sqlstate
    # No SQLSTATE: the connection failed. 08: it was lost. 53: no resources.
    # 57P0x: the server restarts. A bad password or another setting is a 500,
    # because a retry does not help.
    if state is None or state.startswith(("08", "53")) or state in {"57P01", "57P02", "57P03"}:
        logging.getLogger("skein").warning("database unavailable (%s)", type(exc).__name__)
        return JSONResponse(
            status_code=503,
            content={
                "detail": "The database is unavailable. Check the operation's outcome before trying again."
            },
            headers={"Retry-After": "5"},
        )
    return await unhandled_error_handler(request, exc)


async def artifact_unreadable_handler(request: Request, exc: RuntimeError):
    # The row can be read and its file cannot, so this is a 500. Its own
    # handler, because the message tells the operator what to do. Not for
    # RuntimeError, which would put any library's text into an answer.
    logging.getLogger("skein").exception("artifact unreadable", exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": str(exc)})


async def overflow_error_handler(request: Request, exc: OverflowError):
    # a number too large for date arithmetic is the caller's error
    return JSONResponse(status_code=400, content={"detail": "value out of range"})


async def client_disconnect_handler(request: Request, exc: ClientDisconnect):
    # The caller left while the body was read. A 400, so that it does not count
    # as a server error.
    return JSONResponse(
        status_code=400,
        content={"detail": "The request body was not received. Send the request again."},
    )


async def unhandled_error_handler(request: Request, exc: Exception):
    """Anything with no handler above, as JSON with NOTHING from the exception.

    "An error response is always JSON" (CLAUDE.md): without this handler, a
    KeyError or a bad-SQL OperationalError answers `Internal Server Error` in
    text/plain, and lib/api.ts falls back to the status line. The body carries
    no message on purpose: these are unclassified, so the text is as likely to
    be a filesystem path or a library's internals as anything a reader can act
    on.
    The log is where the detail belongs, and the 500 puts it in the error
    rate. A handler that echoed str(exc) here would publish every stub's
    NotImplementedError message to whoever tripped it.
    """
    logging.getLogger("skein").exception("unhandled error", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={"detail": "Something failed on the server. Read the server log for the cause."},
    )


async def validation_error_handler(request: Request, exc: RequestValidationError):
    """FastAPI's default handler renders the rejected value back into the body
    with jsonable_encoder. That recurses on a deeply nested body (2000 nested
    arrays hit RecursionError and returned a plain-text 500 to an unauthorized
    caller), and it echoed a 50 MB string back verbatim, turning every write
    endpoint into a 1:1 bandwidth amplifier. The value the caller already sent
    is worth nothing back to them, so this drops it and keeps the part that
    helps: where the error is and what was wrong.
    """
    errors = []
    for err in exc.errors()[:20]:
        loc = ".".join(str(p) for p in err.get("loc", ()))
        errors.append({"loc": loc, "msg": str(err.get("msg", ""))[:300], "type": err.get("type")})
    first = errors[0] if errors else {}
    detail = f"{first.get('loc', 'request body')}: {first.get('msg', 'is not valid')}"
    if "Expected UploadFile" in str(first.get("msg", "")):
        # FastAPI's own text names a Python type
        detail = "The upload has no file name. Attach a file with a name."
    return JSONResponse(status_code=422, content={"detail": detail, "errors": errors})


def _public_auth_mode(settings: AppSettings) -> str:
    return settings.auth_mode if settings.auth_mode in config.AUTH_MODES else "invalid"


async def public_health(settings: AppSettings | None = None):
    """The unauthenticated payload: enough for a probe and a sign-in flow.

    Everything else lives on /api/health behind identity. This endpoint is
    on the perimeter's open list and the backend can sit on a public route,
    so every field here is read by anonymous callers: provider, model, job
    schedule and chain state are deployment topology and stay off it.
    auth_error is the one fault detail that belongs here - a broken auth
    config refuses every authenticated request with a 503, so an open
    endpoint is the only place an operator can read the reason.
    """
    selected = settings or AppSettings.from_config()
    return {
        "ok": True,
        "auth_mode": _public_auth_mode(selected),
        "auth_error": selected.auth_error,
    }


async def readiness(settings: AppSettings | None = None):
    """Bounded database and authentication readiness without private topology."""
    from .services.readiness import database_ready

    selected = settings or AppSettings.from_config()
    error = selected.auth_error
    ready = not error and await database_ready()
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "ok": ready,
            "auth_mode": _public_auth_mode(selected),
            "auth_error": error,
        },
    )


def health(specs: Sequence[JobSpec] = JOBS, settings: AppSettings | None = None):
    from .services.users import identity_ownership_error

    selected = settings or AppSettings.from_config()
    # each read once: a value and its source from two reads can disagree
    pick = model_pick_state()
    strategy_override = context_strategy_override()
    return {
        "ok": True,
        # Never on the open /health or /ready: the version tells an anonymous
        # caller which known faults to try.
        "version": SKEIN_CORE_VERSION,
        "auth_mode": _public_auth_mode(selected),
        "auth_error": selected.auth_error,
        # here too, because nobody opens the startup log again
        "auth_warnings": (
            [
                "SKEIN_AUTH_MODE=trusted-header: identity is the self-asserted"
                " X-User header. If the deployment is shared, set"
                " SKEIN_AUTH_MODE=api-key or oidc."
            ]
            if selected.auth_mode == "trusted-header"
            else []
        ),
        "provider": config.MODEL_PROVIDER,
        # the model in force: an administrator's pick replaces config.MODEL_ID
        "model": pick["model"],
        # Only this and the long-chat strategy name their source: every
        # signed-in user reads this, and a full table shows how the deployment
        # is built.
        "model_origin": pick["origin"],
        "provider_error": config.MODEL_PROVIDER_ERROR,
        "models_error": config.MODELS_ERROR,
        "model_prices_error": config.MODEL_PRICES_ERROR,
        # At run time, not in lint: SKEIN_MODELS is in the environment, and CI
        # does not have it.
        "model_warnings": unlisted_model_warnings() + config.menu_warnings(),
        "embeddings_error": config.EMBEDDINGS_ERROR,
        # the search box warns that search terms leave the server when this is
        # on
        "semantic_search": bool(config.EMBED_READY),
        "overlay_errors": config.overlay_errors(),
        "database_warnings": db.privilege_warnings(),
        "identity_ownership_error": identity_ownership_error(),
        # the strategy in force: the Settings choice replaces
        # config.CONTEXT_STRATEGY
        "context_strategy": strategy_override or config.CONTEXT_STRATEGY,
        "context_strategy_origin": "admin" if strategy_override else "env",
        "context_error": config.CONTEXT_STRATEGY_ERROR,
        "timezone": selected.timezone,
        "timezone_error": config.TZ_ERROR,
        "jobs": job_health(specs),
        "activity_chain": chain_health(),
    }


# FastAPI 0.142 and later export telemetry by themselves when an OTLP endpoint
# is set, and telemetry.py sets one. That would send request URLs with their
# search terms past our redaction, or stop the boot without the
# fastapi[opentelemetry] extra. An older FastAPI refuses the argument, so this
# asks first.
_NO_NATIVE_TELEMETRY: dict[str, Any] = (
    {"telemetry": {"auto_configure": False, "tracing": False, "metrics": False, "logs": False}}
    if "telemetry" in signature(FastAPI.__init__).parameters
    else {}
)


def create_app(
    settings: AppSettings | None = None,
    modules: Sequence[SkeinModule] = (),
) -> FastAPI:
    """Compose one immutable Skein application from trusted modules.

    The caller supplies modules explicitly. Installed packages are never
    scanned or executed automatically.
    """
    explicit_settings = settings is not None
    selected_settings = settings or AppSettings.from_config()
    if not CORE_VERSION_IS_INSTALLED:
        # Each module's version range is checked against this number, so a
        # guess can refuse a good package.
        log.warning(
            "no installed skein-agents distribution: composing as core %s from the"
            " source fallback. Install the wheel to report the real version.",
            SKEIN_CORE_VERSION,
        )
    registry = ExtensionRegistry.build((core_module(), *tuple(modules)))
    from .extensions.data import ExtensionStore
    from .services import admin

    # registered from here, because services/admin.py imports no extension code
    stores = {
        contribution.name: contribution.store
        for contribution in registry.migrations
        if isinstance(contribution.store, ExtensionStore)
    }
    # All stores, and the ones that the local backup includes. The public
    # mirror holds none of them.
    admin.set_extension_stores(
        {name: store.schema for name, store in stores.items()},
        {name for name, store in stores.items() if store.include_in_backup},
    )
    from .tools import ALL_TOOLS

    validate_core_tool_names(
        registry,
        {
            str(getattr(item, "tool_name", ""))
            for item in ALL_TOOLS
            if getattr(item, "tool_name", "")
        }
        | {"plan_project"},
    )
    specs = _job_specs(registry, selected_settings)
    # _job_specs takes the prefix off a core name, so only private jobs match.
    private_names = {job.name for job in registry.jobs}
    private_jobs = [spec for spec in specs if spec.name in private_names]
    _build_scheduler(private_jobs, selected_settings.timezone)
    for spec in private_jobs:
        if not spec.trigger:
            log.warning(
                "job %r has no trigger. It runs one time when the scheduler starts, and"
                " never again. Add a trigger to its JobContribution.",
                spec.name,
            )

    # These paths are outside /api, so the perimeter does not protect them.
    application = FastAPI(
        title="Skein",
        description="Many strands. One formation.",
        lifespan=lifespan,
        docs_url="/docs" if selected_settings.docs_enabled else None,
        redoc_url="/redoc" if selected_settings.docs_enabled else None,
        openapi_url="/openapi.json" if selected_settings.docs_enabled else None,
        **_NO_NATIVE_TELEMETRY,
    )
    application.state.skein_settings = selected_settings
    application.state.skein_explicit_settings = explicit_settings
    application.state.skein_registry = registry
    application.state.skein_private_jobs = {spec.name: spec for spec in private_jobs}
    # Skein as an MCP server for the team's other agents. Under /api for the
    # perimeter. It checks the identity on each request
    # (mcp_server.remote_app), and the lifespan starts its session manager.
    from .mcp_server import REMOTE_PATH, remote_app

    application.add_route(REMOTE_PATH, remote_app(registry))

    # Added before perimeter_auth, so it runs inside it: Starlette puts each
    # later middleware around the earlier ones. Outside, a caller with no
    # credential makes the server read a whole body before the 401
    # (tests/test_input_bounds.py). The exempt routes limit their own body, and
    # a forge webhook that is off must refuse before it reads one
    # (tests/test_forge.py).
    application.add_middleware(
        BodyCap,
        exempt=frozenset({"/api/webhooks/forge", "/api/webhooks/gitlab", REMOTE_PATH}),
    )
    application.middleware("http")(perimeter_auth)
    # CORS is added last, so it is outermost: a 401 without its header reaches
    # the browser as a CORS fault, not as a sign-in error.
    #
    # Level 1, not 9: Starlette compresses a body under 128 KB on the event
    # loop, and level 9 takes about 8 times as long for a body that is a
    # quarter smaller.
    application.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=1)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=list(selected_settings.cors_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Skein-Filename"],
        max_age=7200,
    )

    # The status rule is in AGENTS.md, "Input errors are 4xx". No handler sends
    # the rejected value back.
    application.add_exception_handler(db.NotFound, cast(Any, not_found_handler))
    application.add_exception_handler(db.Conflict, cast(Any, conflict_error_handler))
    application.add_exception_handler(PermissionError, cast(Any, permission_error_handler))
    application.add_exception_handler(DirectoryOutage, cast(Any, directory_outage_handler))
    application.add_exception_handler(
        psycopg.OperationalError, cast(Any, database_operation_error_handler)
    )
    application.add_exception_handler(ValueError, cast(Any, value_error_handler))
    application.add_exception_handler(PublicError, cast(Any, public_error_handler))
    application.add_exception_handler(ratelimit.RateLimited, cast(Any, rate_limited_handler))
    for busy in db.BUSY_ERRORS:
        application.add_exception_handler(busy, cast(Any, database_busy_handler))
    application.add_exception_handler(
        handoff.ArtifactUnreadable, cast(Any, artifact_unreadable_handler)
    )
    application.add_exception_handler(OverflowError, cast(Any, overflow_error_handler))
    application.add_exception_handler(ClientDisconnect, cast(Any, client_disconnect_handler))
    application.add_exception_handler(Exception, unhandled_error_handler)
    application.add_exception_handler(RequestValidationError, cast(Any, validation_error_handler))

    for contribution in registry.routes:
        dependencies = None
        if not contribution.name.startswith("skein.core."):
            dependencies = [
                Depends(enforce_mutation_policy),
                Depends(contributed_route_policy(contribution)),
            ]
        application.include_router(contribution.router, dependencies=dependencies)
    health_settings = selected_settings if explicit_settings else None
    # Both are async. A sync probe waits behind request threads that wait on
    # the database, and the platform then restarts a healthy process
    # (tests/test_readiness.py).
    application.add_api_route("/health", partial(public_health, health_settings), methods=["GET"])
    application.add_api_route("/ready", partial(readiness, health_settings), methods=["GET"])
    # Not on the open list, so it needs a credential in api-key and oidc mode.
    # For everyone on the roster, not only an administrator.
    from .routes.deps import current_user

    application.add_api_route(
        "/api/health",
        lambda: health(specs, health_settings),
        methods=["GET"],
        dependencies=[Depends(current_user)],
    )
    return application


# The stock entry point. A private deployment has its own module that calls
# create_app(settings, modules).
app = create_app()
