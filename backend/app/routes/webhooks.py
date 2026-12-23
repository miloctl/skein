import asyncio
import json
from hashlib import sha256

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .. import config, ratelimit
from ..extensions.fastapi import PolicySubjectDep, enforce_decision
from ..extensions.policy import PolicyInput, PolicyResource
from ..public.errors import PublicError
from ..services import ci, forge
from .deps import (
    StrongUser,
    forge_webhook_off,
    gitlab_webhook_off,
    verify_forge_signature,
    verify_gitlab_token,
)

router = APIRouter()

# The body is read into memory to verify the HMAC, so it is bounded here.
MAX_FORGE_BODY = 262_144
# Without a deadline, an unsigned caller holds a connection open by sending one
# byte at a time: uvicorn has no body timeout, and this route is outside the
# perimeter.
FORGE_READ_TIMEOUT = 10


class CIEventIn(BaseModel):
    # both go into a blocker's title and detail, which cap at 200 and 4000
    repo: str = Field("", max_length=200)
    branch: str = Field("", max_length=200)
    status: str = Field("", max_length=20)
    run_url: str = Field("", max_length=4000)
    # raw GitHub Actions payloads are accepted too
    workflow_run: dict | None = None
    repository: dict | None = None


@router.post("/api/webhooks/ci")
def ci_webhook(
    body: CIEventIn,
    user: StrongUser,
    request: Request,
    subject: PolicySubjectDep,
):
    # a new run_url files a new blocker, so the caller sets the growth rate
    ratelimit.check("write", user)
    # The repository that the write targets, resolved before the policy. A
    # GitHub Actions payload also has `repository.full_name`, and a caller
    # could pass the policy under one name and file against the other.
    mapped = None
    if body.workflow_run is not None:
        raw = ci.parse_github_actions(body.model_dump())
        if raw is None:
            return {"ignored": "not a completed pass/fail workflow_run"}
        # Validated again: `repository` is a dict without a schema, so
        # full_name can be a nested dict, and a policy rule that calls .lower()
        # on it raises.
        mapped = CIEventIn(**raw).model_dump(exclude={"workflow_run", "repository"})
    repository = mapped["repo"] if mapped is not None else body.repo
    enforce_decision(
        request.app.state.skein_registry.policy_engine.decide(
            PolicyInput(
                subject,
                "skein.integration.ci",
                PolicyResource("integration", "ci", attributes={"repository": repository}),
                "ci",
                tool="ci.webhook",
                tool_effect="write",
                tool_risk="high",
            )
        )
    )
    if mapped is not None:
        return ci.ci_event(**mapped, actor=user)
    return ci.ci_event(body.repo, body.branch, body.status, body.run_url, actor=user)


async def _read_bounded(request: Request) -> bytes:
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_FORGE_BODY:
            raise HTTPException(400, "the webhook payload is too large")
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_body(request: Request) -> bytes:
    # A caller can lie in Content-Length, so the stream is counted too.
    declared = request.headers.get("content-length") or "0"
    if not declared.isdecimal() or int(declared) > MAX_FORGE_BODY:
        raise HTTPException(400, "the webhook payload is too large")
    try:
        async with asyncio.timeout(FORGE_READ_TIMEOUT):
            return await _read_bounded(request)
    except TimeoutError as exc:
        raise HTTPException(400, "the webhook payload did not arrive in time") from exc


def _parse_object(body: bytes) -> dict:
    # Deeply nested JSON raises RecursionError, and main.py's
    # RequestValidationError handler never sees a body that is parsed here.
    try:
        payload = json.loads(
            body, object_pairs_hook=config._json_object, parse_constant=config._json_constant
        )
    except (ValueError, RecursionError) as exc:
        raise HTTPException(400, "the webhook payload is not valid JSON") from exc
    # a JSON array parses, and a parser then fails with AttributeError, a 500
    if not isinstance(payload, dict):
        raise HTTPException(400, "the webhook payload must be a JSON object")
    return payload


def _refuse_ambiguous(request: Request, names: tuple[str, ...]) -> None:
    if any(len(request.headers.getlist(name)) > 1 for name in names):
        raise HTTPException(
            400, "The webhook headers are ambiguous. Send one set of provider headers."
        )


@router.post("/api/webhooks/forge")
async def forge_webhook(
    request: Request,
    x_gitea_event: str = Header(""),
    x_gitea_signature: str = Header(""),
    x_hub_signature_256: str = Header(""),
    x_gitea_delivery: str = Header("", max_length=200),
    x_github_delivery: str = Header("", max_length=200),
    x_github_event: str = Header(""),
) -> dict:
    """Gitea authenticates with the raw-body HMAC, not a user key."""
    # Before the read: this path is outside the perimeter, and a server with
    # the webhook off must not buffer a body for an unsigned caller.
    if not config.FORGE_WEBHOOK_SECRET:
        raise forge_webhook_off()
    # by address, because an unsigned caller has no name
    await run_in_threadpool(ratelimit.check, "forge_addr", ratelimit.client_addr(request))
    body = await _read_body(request)
    # The HMAC covers the body and not the headers. With a duplicate header, a
    # caller selects a different parser for the signed bytes.
    _refuse_ambiguous(
        request,
        (
            "x-gitea-event",
            "x-gitea-signature",
            "x-gitea-delivery",
            "x-github-event",
            "x-hub-signature-256",
            "x-github-delivery",
            "x-github-hook-id",
        ),
    )
    # Gitea also sends GitHub's header names, so equal aliases pass. Only its
    # own event header selects the parser, and a native GitHub delivery is
    # refused.
    if (
        (x_github_event and x_github_event != x_gitea_event)
        or (x_github_delivery and x_github_delivery != x_gitea_delivery)
        or request.headers.get("x-github-hook-id")
    ):
        raise HTTPException(
            400, "The webhook headers conflict. Send the original provider headers."
        )
    event = x_gitea_event
    if (
        not event
        or len(event) > 100
        or not all(c.isascii() and (c.isalnum() or c == "_") for c in event)
    ):
        raise HTTPException(
            400, "The webhook event header is not valid. Send the original event header."
        )
    # Every signature sent must verify. With the first one only, a second one
    # that contradicts it passes, and a broken secret change stays hidden. In
    # the threadpool, because the HMAC of a large body blocks every open chat
    # stream.
    signatures = tuple(value for value in (x_gitea_signature, x_hub_signature_256) if value)
    for signature in signatures or ("",):
        await run_in_threadpool(verify_forge_signature, body, signature)
    payload = _parse_object(body)
    if event in ("push", "pull_request"):
        await run_in_threadpool(ratelimit.check, "forge", "forge")
    return await run_in_threadpool(
        forge.apply_delivery,
        request.app.state.skein_registry,
        event,
        payload,
        x_gitea_delivery,
        sha256(body).hexdigest(),
    )


# Every other GitLab event is acknowledged and not read
# (docs/intent/gitlab-forge.md, D1).
_GITLAB_EVENTS = {
    "Push Hook": "push",
    "Merge Request Hook": "merge_request",
    "Pipeline Hook": "pipeline",
}


@router.post("/api/webhooks/gitlab")
async def gitlab_webhook(
    request: Request,
    x_gitlab_token: str = Header(""),
    x_gitlab_event: str = Header(""),
    x_gitlab_event_uuid: str = Header("", max_length=200),
    idempotency_key: str = Header("", max_length=200),
) -> dict:
    """A GitLab project webhook. GitLab sends a token, not a signature, so
    the token is checked before a byte of the body is read."""
    if not config.GITLAB_WEBHOOK_TOKEN:
        raise gitlab_webhook_off()
    # before the token check too: this limits how fast a caller can guess it
    await run_in_threadpool(ratelimit.check, "forge_addr", ratelimit.client_addr(request))
    _refuse_ambiguous(
        request, ("x-gitlab-token", "x-gitlab-event", "x-gitlab-event-uuid", "idempotency-key")
    )
    verify_gitlab_token(x_gitlab_token)
    if x_gitlab_event == "System Hook":
        # a system hook carries every project on the instance, with other
        # teams' branch names (docs/intent/gitlab-forge.md, D3)
        raise HTTPException(
            400, "System hooks are not supported. Add a project webhook to each team repository."
        )
    kind = _GITLAB_EVENTS.get(x_gitlab_event)
    if kind is None:
        return {"ignored": "only push, merge request and pipeline events are read"}
    body = await _read_body(request)
    payload = _parse_object(body)
    if payload.get("object_kind") != kind:
        raise HTTPException(
            400, "The webhook event header does not match the payload. Send the original delivery."
        )
    # Before the rate cap: GitLab sends several pipeline events per push. If
    # they use up the cap, the merge after them gets a 429 and is lost.
    if forge.parse_gitlab(kind, payload) is None:
        return {"ignored": forge.GITLAB_IGNORED}
    await run_in_threadpool(ratelimit.check, "forge", "forge")
    try:
        return await run_in_threadpool(
            forge.apply_delivery,
            request.app.state.skein_registry,
            kind,
            payload,
            idempotency_key or x_gitlab_event_uuid,
            sha256(body).hexdigest(),
            provider="gitlab",
        )
    except PublicError as exc:
        if exc.code not in ("POLICY_DENIED", "POLICY_REVIEW_UNSUPPORTED"):
            raise
        # 200, not 403: GitLab disables a project hook after repeated failures,
        # so one refused event stops every push and merge of the project. The
        # refusal stored no receipt, so a resend applies after the rule
        # changes.
        return {"ignored": "Workplace policy refused this event. Nothing changed."}
