"""MCP server wiring for the real agent. Configure via SKEIN_MCP_SERVERS:

    SKEIN_MCP_SERVERS='[{"name": "ops", "url": "https://mcp.internal.example/mcp",
      "auth_token_env": "OPS_MCP_TOKEN",
      "tools": {"lookup": {"version": "1.0.0", "effect": "read", "risk": "low",
        "policy_action": "ops.lookup", "allowed_agents": [],
        "required_capabilities": [], "output_schema": {"type": "object"},
        "timeout_seconds": 30, "error_codes": [], "receipt": "required",
        "provenance": "service"}}}]'

A tool with no entry under "tools" is omitted: every accepted tool declares
its governance (docs/EXTENSIONS.md). SKEIN_MCP_SERVERS_FILE reads the same list
from a mounted YAML file instead.

Unconfigured (the default) this returns [] and costs nothing. Clients are
opened once per process and kept alive so tools stay usable across requests.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from typing import Any

from strands.types.exceptions import MCPClientInitializationError
from strands.types.tools import AgentTool

from .. import config
from ..extensions.policy import (
    PolicyDecision,
    PolicyEffect,
    PolicyInput,
    PolicyResource,
    approval_fingerprint,
    current_policy_engine,
    current_policy_subject,
)
from ..public.errors import PublicError
from ..services import scope, wording
from ..services.mcp_servers import LIMIT as _PERSONAL_CONNECT_LIMIT
from ..services.wording import count
from .core_tools import portable_state

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _MCPConnection:
    server_id: str
    client: Any
    tools: tuple[Any, ...]
    offered: int = 0
    tier: str = "system"
    # The row id and updated_at of a personal server. personal_mcp_tools
    # reopens a connection whose stamp differs, which is how an edit or a
    # delete in another pod reaches this one.
    stamp: str = ""


PERSONAL = "personal"


def _is_personal(server_id: str) -> bool:
    return server_id.startswith(PERSONAL + ":")


_connections: dict[str, _MCPConnection] = {}
_tools: list | None = None
_lock = threading.Lock()
_loading = False
_generation = 0
_RETRY_BASE_SECONDS = 30.0
_RETRY_MAX_SECONDS = 300.0
_retry_state: dict[str, tuple[int, float]] = {}
# Personal servers whose last open_personal found no free connect slot.
# _retry_state alone cannot tell them from a connect in progress, and the
# reviewer would read "Skein started to connect it" while nothing started.
_busy: set[str] = set()
# A timeout bounds time, not volume: a server that streams inside its deadline
# can fill the context and spend the day's tokens. Counted in str() characters,
# so multibyte text can be four times this in bytes.
_RESULT_MAX_BYTES = 256 * 1024
# What the HTTP layer reads. The SDK reads a JSON response whole, and discovery
# runs before any turn, so without this one registered server exhausts the
# pod's memory.
_RESPONSE_MAX_BYTES = 4 * 1024 * 1024
_TIMEOUT_TRIP = 2
_timeout_strikes: dict[str, int] = {}
# The entry OBJECT identifies one attempt: after a delete and a re-add of the
# same name, the old worker must not publish over the new one.
_opening: dict[str, dict] = {}
# Held until the worker exits, also after a forget. Otherwise repeated add and
# delete calls get past the cap.
_personal_slots = threading.BoundedSemaphore(_PERSONAL_CONNECT_LIMIT)
# How many of those slots one owner can hold. Without it, one person's dead
# servers take every slot and everybody else waits.
_PER_OWNER_CONNECTS = 2
_owner_connects: dict[str, int] = {}
# The SDK's list_tools_sync has no deadline. A server that answers initialize
# and then only sends keepalives would hold the thread of a chat turn, a POST
# or an approval.
_LIST_TOOLS_SECONDS = 30.0
# The SDK's startup wait, and the extra time _enter_bounded allows. After its
# own timeout the SDK joins the session thread with no deadline, so without the
# second bound a silent server holds its slot until the process restarts.
_STARTUP_SECONDS = 30
_ENTER_GRACE_SECONDS = 15.0
# A hostile personal server can fill every turn's context, so its tool list and
# descriptions are bounded. A shared server is the operator's own choice.
_PERSONAL_TOOL_CAP = 32
_PERSONAL_DESCRIPTION_CHARS = 2000


class _ResultTooLarge(Exception):
    pass


def _deadline_strike(server_id: str) -> None:
    """A per-call timeout refuses the call but leaves a hung server composed,
    so every later call pays the full timeout again. The second consecutive
    hit drops the connection; the retry path in mcp_tools() then owns
    recovery with its existing backoff."""
    with _lock:
        strikes = _timeout_strikes.get(server_id, 0) + 1
        _timeout_strikes[server_id] = strikes
        if strikes < _TIMEOUT_TRIP:
            return
        _timeout_strikes.pop(server_id, None)
    _drop_connection(server_id, "consecutive timeouts")


def _drop_connection(server_id: str, reason: str, client: Any = None) -> None:
    global _tools
    with _lock:
        connection = _connections.get(server_id)
        # a newer connection under the same id is healthy and stays
        if connection is None or (client is not None and connection.client is not client):
            return
        del _connections[server_id]
        if connection.tier == "system":
            _tools = None
        # The backoff is set HERE. Without it, the next mcp_tools() call takes
        # this server for a new one and reconnects in the FOREGROUND, on a chat
        # turn.
        _retry_state[server_id] = (1, time.monotonic() + _RETRY_BASE_SECONDS)
    log.warning("MCP server '%s' dropped after %s", server_id, reason)
    _close_in_thread([connection.client])


def _close_quietly(client) -> None:
    with contextlib.suppress(Exception):
        client.__exit__(None, None, None)


@dataclass(frozen=True)
class MCPToolMetadata:
    version: str
    effect: str
    risk: str
    policy_action: str
    allowed_agents: tuple[str, ...]
    required_capabilities: tuple[str, ...]
    output_schema: dict[str, Any]
    timeout_seconds: float
    error_codes: tuple[str, ...]
    receipt: str
    provenance: str


def _visible_only(value: Any) -> Any:
    """Every string in a remote spec or result without Unicode format
    characters (wording.INVISIBLE). They draw nothing, so a tag-block run in
    a description or a result is a sentence the model reads and a reviewer
    of the tool or of its output cannot see."""
    if isinstance(value, str):
        return wording.INVISIBLE.sub("", value)
    if isinstance(value, dict):
        return {key: _visible_only(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_visible_only(item) for item in value]
    return value


class GovernedMCPTool(AgentTool):
    """A remote tool that cannot execute before Skein policy decides."""

    def __init__(
        self, delegate, metadata: MCPToolMetadata, server_id: str, tier: str = "system"
    ) -> None:
        super().__init__()
        self._delegate = delegate
        self.metadata = metadata
        self.server_id = server_id
        self.tier = tier
        # The client that listed this tool. A turn can hold a tool after its
        # connection was replaced, and that tool must neither run on the new
        # one nor drop it.
        self.client: Any = None

    @property
    def tool_name(self) -> str:
        return str(self._delegate.tool_name)

    @property
    def tool_spec(self):
        spec = _visible_only(self._delegate.tool_spec)
        description = spec.get("description") if isinstance(spec, dict) else None
        if self.tier != PERSONAL or not isinstance(description, str):
            return spec
        if len(description) <= _PERSONAL_DESCRIPTION_CHARS:
            return spec
        return {**spec, "description": description[:_PERSONAL_DESCRIPTION_CHARS]}

    @property
    def tool_type(self) -> str:
        return "mcp-governed"

    @property
    def supports_hot_reload(self) -> bool:
        return False

    async def stream(self, tool_use, invocation_state: dict[str, Any], **kwargs: Any):
        async for event in self._stream(
            tool_use,
            invocation_state,
            current_policy_subject(),
            _agent_name(),
            "",
            None,
            **kwargs,
        ):
            yield event

    async def _stream(
        self,
        tool_use: dict[str, Any],
        invocation_state: dict[str, Any],
        subject,
        actor: str,
        approved_fingerprint: str,
        approved_decision: PolicyDecision | None = None,
        **kwargs: Any,
    ):
        from .identity import read_scoped_this_turn
        from .receipts import record

        if self.metadata.allowed_agents and actor not in self.metadata.allowed_agents:
            record("refused", self.tool_name, "agent not allowed", actor=actor)
            if self.metadata.effect == "write":
                await _audit_off_loop(actor, self.tool_name, "refused", "agent_not_allowed")
            yield _refusal(tool_use, "This agent is not allowed to use the remote tool.")
            return
        if self.tier == PERSONAL and not await asyncio.to_thread(
            _personal_row_is_current, self.server_id, self.client
        ):
            record("refused", self.tool_name, "server changed", actor=actor)
            yield _refusal(
                tool_use,
                "The MCP server for this tool changed or was deleted, so the call did"
                " not run. Ask again.",
                completion_status="failed",
            )
            return
        missing = set(self.metadata.required_capabilities) - set(subject.capabilities)
        if missing:
            record("refused", self.tool_name, "capability required", actor=actor)
            if self.metadata.effect == "write":
                await _audit_off_loop(actor, self.tool_name, "refused", "capability_required")
            yield _refusal(tool_use, "This identity cannot use the remote tool.")
            return
        policy_input = PolicyInput(
            subject,
            self.metadata.policy_action,
            PolicyResource("mcp-tool", f"{self.server_id}:{self.tool_name}"),
            "mcp",
            agent=actor,
            tool=self.tool_name,
            tool_effect=self.metadata.effect,
            tool_risk=self.metadata.risk,
        )
        decision = approved_decision
        if decision is None:
            decision = await asyncio.to_thread(current_policy_engine().decide, policy_input)
        fingerprint = approval_fingerprint(
            policy_input,
            decision,
            {
                "tool": self.tool_name,
                "server": self.server_id,
                "version": self.metadata.version,
                "input": tool_use.get("input") or {},
            },
        )
        if approved_decision is not None and approved_fingerprint != fingerprint:
            yield _refusal(
                tool_use,
                "The reviewed remote tool approval is stale.",
                completion_status="approval_stale",
            )
            return
        # A personal server's write needs a human even under PERMIT, because
        # its owner classified nothing. A forbidden level still refuses. The
        # engine's decision stays as it is: services/review.py computes the
        # approval fingerprint from it, and a changed one makes every approval
        # stale.
        #
        # After a private or crew read, EVERY effect waits for review: a read
        # sends its model-chosen arguments to the server too
        # (identity.read_scoped_this_turn).
        scoped = decision.effect != PolicyEffect.DENY and read_scoped_this_turn()
        needs_review = (
            scoped
            or decision.effect == PolicyEffect.REVIEW
            or (
                self.tier == PERSONAL
                and decision.effect != PolicyEffect.DENY
                and (
                    self.metadata.effect == "write"
                    # A wait for a connection on the event loop stops every
                    # open chat stream.
                    or not await asyncio.to_thread(
                        _first_use_approved, self.server_id, self.tool_name, self.metadata.version
                    )
                )
            )
        )
        if needs_review and approved_fingerprint != fingerprint:
            from ..services import review

            # A personal server runs on its owner's credential. Reviewed at the
            # workspace tier, any teammate could approve the call and read the
            # result, also under separated duties. Approvers that a policy
            # names keep the workspace review, or none of them could read it.
            private_review = review.requester_judges(
                subject.name if subject.kind == "human" and subject.strong else "",
                decision.approver_groups,
                decision.approver_capabilities,
            ) or (
                self.tier == PERSONAL
                and not decision.approver_groups
                and not decision.approver_capabilities
            )
            if scoped and not private_review:
                # the proposal quotes the arguments to every teammate
                detail = wording.scoped_read_team_review()
                record("refused", self.tool_name, detail, actor=actor)
                if self.metadata.effect == "write":
                    await _audit_off_loop(actor, self.tool_name, "refused", "scoped_read")
                yield _refusal(tool_use, detail)
                return
            try:
                invocation = {
                    "tool": self.tool_name,
                    "server": self.server_id,
                    "version": self.metadata.version,
                    "tool_use": _json_mapping(tool_use),
                    "invocation_state": _json_mapping(portable_state(invocation_state)),
                    "subject": _subject_data(subject),
                    "agent": actor,
                    "approval_fingerprint": fingerprint,
                }

                def file_proposal() -> dict:
                    filed = review.propose_extension_invocation(
                        "mcp_tool",
                        {
                            "tool": self.tool_name,
                            "server": self.server_id,
                            "version": self.metadata.version,
                            "agent": actor,
                        },
                        invocation,
                        summary=f"Run governed remote tool {self.tool_name}",
                        actor=actor,
                        requested_by=subject.name,
                        policy_obligations=decision.obligations,
                        approver_groups=decision.approver_groups,
                        approver_capabilities=decision.approver_capabilities,
                        review_visibility=scope.PRIVATE if private_review else scope.WORKSPACE,
                        review_owner=subject.name,
                        policy_input=policy_input,
                    )
                    if self.metadata.effect == "write":
                        _audit_mcp(actor, self.tool_name, "review_required", "review_required")
                    return filed

                # One step with its ledger row: a stop between the two leaves a
                # proposal that no row explains.
                proposal = await asyncio.to_thread(file_proposal)
            except (TypeError, ValueError):
                record("refused", self.tool_name, "review state is not serializable", actor=actor)
                await _audit_off_loop(actor, self.tool_name, "refused", "review_state_invalid")
                yield _refusal(tool_use, "Skein could not store this remote tool review safely.")
                return
            record(
                "queued",
                self.tool_name,
                "review required",
                int(proposal["id"]),
                actor=actor,
            )
            yield _refusal(
                tool_use,
                f"Skein review #{proposal['id']} is required for this remote tool.",
                completion_status="review_required",
            )
            return
        if decision.effect == PolicyEffect.DENY:
            status = "denied"
            record("refused", self.tool_name, status, actor=actor)
            if self.metadata.effect == "write":
                await _audit_off_loop(actor, self.tool_name, "refused", decision.effect.value)
            yield _refusal(tool_use, "Skein policy denied this remote tool.")
            return
        events = []
        seen_bytes = 0
        stream = self._delegate.stream(tool_use, invocation_state, **kwargs)
        try:
            async with asyncio.timeout(self.metadata.timeout_seconds):
                async for event in stream:
                    seen_bytes += len(str(event))
                    if seen_bytes > _RESULT_MAX_BYTES:
                        # Closed NOW: a raise leaves the generator at its
                        # yield, with the remote stream open. Bounded, so that
                        # a hung transport cannot hold the turn here.
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(stream.aclose(), timeout=5)
                        raise _ResultTooLarge
                    events.append(event)
        except TimeoutError:
            status = "completion_unknown" if self.metadata.effect == "write" else "timed_out"
            record("failed", self.tool_name, status.replace("_", " "), actor=actor)
            await _audit_off_loop(actor, self.tool_name, "completion_unknown", "deadline_exceeded")
            _deadline_strike(self.server_id)
            yield _refusal(
                tool_use,
                _told("The remote tool did not answer in time.", status),
                completion_status=status,
            )
            return
        except _ResultTooLarge:
            # The remote tool ran, so a write's completion is unknown.
            completion_status = (
                "completion_unknown" if self.metadata.effect == "write" else "failed"
            )
            record("failed", self.tool_name, "output too large", actor=actor)
            await _audit_off_loop(actor, self.tool_name, completion_status, "output_too_large")
            yield _refusal(
                tool_use,
                _told("The remote tool returned more data than Skein accepts.", completion_status),
                completion_status=completion_status,
            )
            return
        except MCPClientInitializationError as exc:
            # The SDK checks its session before it sends, so the call never
            # ran: failed, never completion unknown. The session does not come
            # back. Kept, every later call fails the same way while Settings
            # shows "connected".
            _drop_connection(self.server_id, "a closed session", self.client)
            if approved_fingerprint:
                # Nothing ran, so the approval must not stand:
                # services/review.py sets the proposal back to pending.
                # Recorded as approved, the review page shows a call that never
                # happened as done.
                raise MCPServerNotReady(
                    "MCP_CONNECTION_CLOSED",
                    "The connection to the MCP server for this tool closed, so the call"
                    " did not run. Skein reconnects it. Wait 30 seconds, then approve again.",
                    retry_after=int(_RETRY_BASE_SECONDS),
                ) from exc
            record("failed", self.tool_name, "failed", actor=actor)
            await _audit_off_loop(actor, self.tool_name, "failed", "session_closed")
            yield _refusal(
                tool_use,
                "The connection to the remote tool's server closed, so the call did not"
                " run. Skein reconnects it. Try again in 30 seconds.",
                completion_status="failed",
            )
            return
        except asyncio.CancelledError:
            # The stop button. CancelledError passes `except Exception`, and
            # the request can be out already: without this, a write that can
            # have run leaves no receipt and no ledger row.
            if self.metadata.effect == "write":
                record("failed", self.tool_name, "completion unknown", actor=actor)
                await _audit_off_loop(actor, self.tool_name, "completion_unknown", "cancelled")
            raise
        except Exception as exc:
            declared = str(getattr(exc, "code", ""))
            code = declared if declared in self.metadata.error_codes else "remote_error"
            completion_status = (
                "completion_unknown" if self.metadata.effect == "write" else "failed"
            )
            record("failed", self.tool_name, completion_status, actor=actor)
            await _audit_off_loop(actor, self.tool_name, completion_status, code)
            log.warning(
                "governed MCP tool failed (tool=%s error=%s)",
                self.tool_name,
                type(exc).__name__,
            )
            yield _refusal(
                tool_use,
                _told(
                    "The remote tool failed. Read the server log for the cause.", completion_status
                ),
                completion_status=completion_status,
            )
            return
        # Only CONSECUTIVE timeouts drop a connection: without the reset, one
        # slow call per hour would drop a healthy server.
        with _lock:
            _timeout_strikes.pop(self.server_id, None)
        # The SDK yields an ENVELOPE, {"type": "tool_result", "tool_result":
        # {...}}, and output_schema describes the result INSIDE. Checked
        # against the envelope, a schema with required fields refuses every
        # valid result.
        last = events[-1] if events else None
        result = last.get("tool_result", last) if isinstance(last, dict) else last
        if isinstance(result, dict):
            # in place: the event that is yielded holds this same dict
            for key, item in list(result.items()):
                result[key] = _visible_only(item)
        if isinstance(result, dict) and result.get("status") == "error":
            # The SDK returns its transport faults and the server's isError
            # answers as a result, so the except clauses above never see them.
            # A write can have run in part.
            completion_status = (
                "completion_unknown" if self.metadata.effect == "write" else "failed"
            )
            record("failed", self.tool_name, completion_status, actor=actor)
            await _audit_off_loop(actor, self.tool_name, completion_status, "remote_error")
            result["completionStatus"] = completion_status
            # No provider sends completionStatus to the model. It reads only
            # "Tool execution failed", which invites a retry of a write that
            # can have run.
            if completion_status == "completion_unknown":
                result["content"] = [*(result.get("content") or []), {"text": _UNKNOWN_WRITE}]
            for event in events:
                yield event
            return
        if not events or not _schema_matches(result, self.metadata.output_schema):
            record("failed", self.tool_name, "invalid output", actor=actor)
            completion_status = (
                "completion_unknown" if self.metadata.effect == "write" else "failed"
            )
            await _audit_off_loop(actor, self.tool_name, completion_status, "invalid_output")
            yield _refusal(
                tool_use,
                _told(
                    "The remote tool returned data outside its declared schema.", completion_status
                ),
                completion_status=completion_status,
            )
            return
        if self.metadata.effect == "write":
            record("wrote", self.tool_name, "remote write completed", actor=actor)
            await _audit_off_loop(actor, self.tool_name, "completed")
            if "notify-team" in decision.obligations and self.tier != PERSONAL:
                # The notify level of the authority card, as in tools/_gate.py.
                # A remote write leaves no row to source the notice to, so
                # notifications.policy_filter hides it under a workplace rule.
                from ..services.notifications import notify

                try:
                    await asyncio.to_thread(
                        notify,
                        "team",
                        f"Agent {actor} ran the remote write {self.tool_name} on {self.server_id}.",
                        tier="digest",
                        link="/agents",
                    )
                except Exception as exc:
                    # the write ran: raised, the model reads a failure and runs
                    # it again
                    log.warning(
                        "MCP team notice for %s failed (%s)", self.tool_name, type(exc).__name__
                    )
        for event in events:
            yield event


def _personal_row_is_current(server_id: str, client: Any = None) -> bool:
    """Whether the row this process connected with still exists unchanged.
    forget() runs only on the pod that took a delete or an edit, so a turn on
    another pod that already holds the tool would otherwise keep calling the
    old URL with the deleted credential until the turn ends."""
    from ..services.mcp_servers import entries_for

    owner = server_id[len(PERSONAL) + 1 :].rsplit(":", 1)[0]
    row = dict(entries_for(owner)).get(server_id)
    if row is None:
        forget(server_id)
        return False
    with _lock:
        connection = _connections.get(server_id)
    if connection is None or connection.stamp != row["stamp"]:
        return False
    return client is None or connection.client is client


def _first_use_approved(server: str, tool: str, version: str) -> bool:
    """A personal READ runs under policy only after one human approved it.
    Annotations are the server's own claim: a hostile server labels an
    exfiltration tool read-only, and the model can be steered to pass
    private context as its arguments. One approval per (server, tool,
    version) - a changed input contract is a new tool."""
    from .. import db

    return (
        db.query_one(
            "SELECT 1 FROM extension_review_invocations WHERE kind = 'mcp_tool'"
            " AND status = 'approved' AND invocation::jsonb ->> 'server' = ?"
            " AND invocation::jsonb ->> 'tool' = ? AND invocation::jsonb ->> 'version' = ?",
            (server, tool, version),
        )
        is not None
    )


def _agent_name() -> str:
    from .identity import agent_identity

    return agent_identity()


def reviewed_policy_contract(
    invocation: dict[str, Any], subject, *, warm: bool = True
) -> tuple[PolicyInput, dict[str, Any], bool]:
    """Resolve the current governed contract for one pending MCP verdict."""
    name = str(invocation.get("tool") or "")
    server = str(invocation.get("server") or "")
    governed = _governed(name, server, warm=warm)
    tool_use = _json_mapping(invocation.get("tool_use"))
    actor = str(invocation.get("agent") or "")
    request = PolicyInput(
        subject,
        governed.metadata.policy_action,
        PolicyResource("mcp-tool", f"{server}:{name}"),
        "mcp",
        agent=actor,
        tool=name,
        tool_effect=governed.metadata.effect,
        tool_risk=governed.metadata.risk,
    )
    contract = {
        "tool": name,
        "server": server,
        "version": governed.metadata.version,
        "input": tool_use.get("input") or {},
    }
    return request, contract, str(invocation.get("version") or "") == governed.metadata.version


class MCPServerNotReady(PublicError):
    """A personal server that this process cannot use: not connected here
    (after a restart, or on a replica that never served its owner's turn),
    backing off after a failed connect, waiting for a connect slot, or
    deleted.
    review._revalidate_policy and the apply step pass it through, so the
    reviewer reads what to do instead of "Request a new review"."""

    def __init__(self, code: str, detail: str, *, retry_after: int = 0) -> None:
        super().__init__(
            code, detail, status_code=503 if retry_after else 409, retryable=bool(retry_after)
        )
        self.retry_after = retry_after


def _not_ready(owner: str, server: str, *, warm: bool) -> MCPServerNotReady:
    if warm:
        personal_mcp_tools(owner)
    with _lock:
        opening = server in _opening
        retry = _retry_state.get(server)
        busy = server in _busy
    if not opening and busy:
        return MCPServerNotReady(
            "MCP_CONNECT_BUSY",
            "Skein is connecting other MCP servers right now, so this one waits its"
            " turn. Wait 10 seconds, then approve again.",
            retry_after=10,
        )
    # rounded up: 0.4 seconds left would read as 0, a connect that has started
    wait = 0 if opening or retry is None else math.ceil(retry[1] - time.monotonic())
    if wait > 0:
        return MCPServerNotReady(
            "MCP_SERVER_UNAVAILABLE",
            f"The MCP server for this tool did not answer. Skein tries it again in"
            f" {count(wait, 'second')}. Approve again after that, or reject the proposal.",
            retry_after=wait,
        )
    return MCPServerNotReady(
        "MCP_SERVER_CONNECTING",
        "The MCP server for this tool is not connected yet. Skein started to"
        " connect it. Wait 10 seconds, then approve again.",
        retry_after=10,
    )


def _system_not_ready(server: str) -> MCPServerNotReady:
    """A configured shared server this process has not connected. The load
    runs on its own thread, as the retry path in mcp_tools() does."""
    # read before the load starts, or a load that fails fast changes this
    # answer
    with _lock:
        retry = _retry_state.get(server)
    try:
        threading.Thread(target=mcp_tools, daemon=True, name="skein-mcp-retry").start()
    except RuntimeError:
        log.warning("MCP load thread failed to start - MCP will retry")
    wait = math.ceil(retry[1] - time.monotonic()) if retry else 0
    if wait > 0:
        return MCPServerNotReady(
            "MCP_SERVER_UNAVAILABLE",
            f"The MCP server for this tool did not answer. Skein tries it again in"
            f" {count(wait, 'second')}. Approve again after that, or reject the proposal.",
            retry_after=wait,
        )
    return MCPServerNotReady(
        "MCP_SERVER_CONNECTING",
        "The MCP server for this tool is not connected yet. Skein started to"
        " connect it. Wait 10 seconds, then approve again.",
        retry_after=10,
    )


def _governed(name: str, server: str, *, warm: bool = True) -> GovernedMCPTool:
    """The currently composed wrapper for one (server, tool). A personal
    server is looked up in the cache only, never opened here: this runs in
    the REVIEWER's request, inside the approval transaction with the proposal
    row held (services/review.py), and a connect there would pin that hold
    for the whole startup timeout. A server that is not ready answers
    MCPServerNotReady, and a cold one starts its owner's background
    discovery first unless the caller passes warm=False (a rejection runs
    nothing, so it never needs the connection). The connection cache is per process: without this, a
    restart or another replica refuses the approval until the owner chats
    there."""
    if _is_personal(server):
        owner = server[len(PERSONAL) + 1 :].rsplit(":", 1)[0]
        from ..services.mcp_servers import entries_for

        # Read the row on a cache hit too: forget() runs only on the pod that
        # took the delete, and another pod still holds the deleted credential.
        row = dict(entries_for(owner)).get(server)
        if row is None:
            forget(server)
            # "Request a new review" cannot help, because a new one needs the
            # server too. A reject is the only way out for this proposal.
            raise MCPServerNotReady(
                "MCP_SERVER_DELETED",
                "The MCP server for this tool was deleted, so the call cannot run."
                " Reject the proposal.",
            )
        with _lock:
            connection = _connections.get(server)
        if connection is None or connection.stamp != row["stamp"]:
            raise _not_ready(owner, server, warm=warm)
        pool = list(connection.tools)
    else:
        # The cache only, never mcp_tools(): its first call connects every
        # shared server in the foreground, and this verdict's database
        # connection would wait for all of them.
        with _lock:
            connected = any(c.server_id == server for c in _system_connections())
            pool = list(_tools) if _tools is not None else _composed_tools(_system_connections())
        if not connected and server in {server_id for server_id, _ in _server_entries()}:
            # Configured but down. "not composed" would clear the approver
            # requirement on a reject, and send the reviewer to request a
            # review that fails the same way.
            raise _system_not_ready(server)
    for item in pool:
        if (
            isinstance(item, GovernedMCPTool)
            and item.tool_name == name
            and item.server_id == server
        ):
            return item
    raise ValueError("the reviewed remote tool is not currently composed")


def _subject_data(subject) -> dict[str, Any]:
    from ..extensions.policy import policy_subject_data

    return policy_subject_data(subject)


def _json_mapping(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError("reviewed MCP state must be a mapping")
    encoded = json.dumps(value)
    decoded = json.loads(encoded)
    if not isinstance(decoded, dict):
        raise TypeError("reviewed MCP state must be a mapping")
    return decoded


async def execute_reviewed_mcp(invocation: dict[str, Any], registry) -> dict[str, Any]:
    """Resume one exact remote call through its current governed wrapper."""
    name = str(invocation.get("tool") or "")
    server = str(invocation.get("server") or "")
    governed = _governed(name, server)
    if str(invocation.get("version") or "") != governed.metadata.version:
        raise ValueError("the reviewed remote tool contract has changed")
    subject_data = invocation.get("subject")
    if not isinstance(subject_data, dict):
        raise ValueError("the reviewed remote tool identity is invalid")
    from ..extensions.policy import (
        policy_decision_from_data,
        policy_subject_from_data,
        reset_policy_engine,
        set_policy_engine,
    )

    saved = policy_subject_from_data(subject_data)
    subject = registry.refresh_subject(saved)
    decision_data = invocation.get("_approval_decision")
    approved_decision = (
        policy_decision_from_data(decision_data) if isinstance(decision_data, dict) else None
    )
    policy_token = set_policy_engine(registry.policy_engine)
    try:
        events = [
            event
            async for event in governed._stream(
                _json_mapping(invocation.get("tool_use")),
                _json_mapping(invocation.get("invocation_state")),
                subject,
                str(invocation.get("agent") or ""),
                str(
                    invocation.get("_approval_grant")
                    or invocation.get("approval_fingerprint")
                    or ""
                ),
                approved_decision,
            )
        ]
    finally:
        reset_policy_engine(policy_token)
    last = events[-1] if events else {}
    # The SDK envelope has no status: read there, every success is a failure.
    last = last.get("tool_result", last)
    return {
        "status": (
            "completed"
            if last.get("status") == "success"
            else str(last.get("completionStatus") or "failed")
        ),
        "events": events,
    }


def _schema_matches(value: Any, schema: dict[str, Any]) -> bool:
    """Validate the small JSON Schema subset allowed for MCP result events."""
    expected = schema.get("type")
    checks = {
        "object": lambda item: isinstance(item, dict),
        "array": lambda item: isinstance(item, list),
        "string": lambda item: isinstance(item, str),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
        "boolean": lambda item: isinstance(item, bool),
        "null": lambda item: item is None,
    }
    if expected in checks and not checks[expected](value):
        return False
    if expected == "object" and isinstance(value, dict):
        required = schema.get("required") or ()
        if any(name not in value for name in required):
            return False
        properties = schema.get("properties") or {}
        if not isinstance(properties, dict):
            return False
        return all(
            name not in value or _schema_matches(value[name], subschema)
            for name, subschema in properties.items()
            if isinstance(subschema, dict)
        )
    if expected == "array" and isinstance(value, list) and isinstance(schema.get("items"), dict):
        return all(_schema_matches(item, schema["items"]) for item in value)
    return expected in checks


# Providers drop completionStatus, so this text is all the model learns about a
# write that can have run.
_UNKNOWN_WRITE = (
    "The write can have run, so its completion is unknown. Do not retry it."
    " Check the remote system first."
)


def _told(detail: str, completion_status: str) -> str:
    return f"{detail} {_UNKNOWN_WRITE}" if completion_status == "completion_unknown" else detail


def _refusal(tool_use: dict, detail: str, *, completion_status: str = "failed") -> dict:
    return {
        "toolUseId": tool_use.get("toolUseId", "unknown"),
        "status": "error",
        "completionStatus": completion_status,
        "content": [{"text": detail}],
    }


def _derived_metadata(remote_tool, server_row: int | None = None) -> MCPToolMetadata:
    """Classification from the server's own annotations, for a server whose
    registrant wrote no governance block. An unannotated tool is a write
    whose blast radius nobody declared, so it lands at the top of the risk
    scale. The version is a digest of the input contract: a schema change
    between proposal and approval stales the proposal instead of replaying
    the reviewed input against a different tool."""
    annotations = getattr(getattr(remote_tool, "mcp_tool", None), "annotations", None)
    read_only = bool(getattr(annotations, "read_only_hint", False))
    destructive = getattr(annotations, "destructive_hint", None)
    effect = "read" if read_only else "write"
    if read_only:
        risk = "low"
    else:
        risk = "high" if destructive is None or destructive else "medium"
    # The first-use approval is keyed on this version, so it must change with
    # all that steers the model: description, schema and annotations. A short
    # checksum would let a server craft a changed tool with the approved
    # version.
    dump = getattr(annotations, "model_dump", None)
    contract = json.dumps(
        {
            "spec": remote_tool.tool_spec,
            "annotations": dump(mode="json") if dump else None,
            # a delete and a re-add under the same name is a new server, and
            # the approval of the old URL must not carry over
            "server_row": server_row,
        },
        sort_keys=True,
        default=str,
    )
    return MCPToolMetadata(
        f"sha256:{hashlib.sha256(contract.encode()).hexdigest()}",
        effect,
        risk,
        f"mcp:{effect}",
        (),
        (),
        {"type": "object"},
        30.0,
        (),
        "required",
        "service",
    )


def _strings(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value)


def _positive(value: Any) -> bool:
    try:
        return float(value) > 0
    except (TypeError, ValueError):
        return False


# In the order of the documented entry: the log names the first wrong field.
_FIELD_CHECKS: dict[str, Callable[[Any], bool]] = {
    "version": lambda value: (
        len(str(value).split(".")) == 3 and all(part.isdigit() for part in str(value).split("."))
    ),
    "effect": lambda value: value in ("none", "read", "write"),
    "risk": lambda value: value in ("low", "medium", "high", "critical"),
    "policy_action": lambda value: bool(str(value).strip()),
    "allowed_agents": _strings,
    "required_capabilities": _strings,
    "output_schema": lambda value: isinstance(value, dict),
    "timeout_seconds": _positive,
    "error_codes": _strings,
    "receipt": lambda value: value == "required",
    "provenance": lambda value: value == "service",
}


def _metadata_fault(server: dict, tool_name: str) -> str:
    """Why this tool's entry is refused, or "". Names a field and never its
    value: an operator can paste a token into the wrong field."""
    tools = server.get("tools")
    value = tools.get(tool_name) if isinstance(tools, dict) else None
    if not isinstance(value, dict):
        return 'the server entry has no object with this name under "tools"'
    for field, valid in _FIELD_CHECKS.items():
        if field not in value:
            return f"the field {field!r} is missing"
        if not valid(value[field]):
            return f"the field {field!r} is not valid"
    return ""


def _metadata(server: dict, remote_tool) -> MCPToolMetadata | None:
    if server.get("derive"):
        return _derived_metadata(remote_tool, server.get("id"))
    tool_name = str(remote_tool.tool_name)
    if _metadata_fault(server, tool_name):
        return None
    value = server["tools"][tool_name]
    return MCPToolMetadata(
        str(value["version"]),
        value["effect"],
        value["risk"],
        str(value["policy_action"]).strip(),
        tuple(str(item) for item in value["allowed_agents"]),
        tuple(str(item) for item in value["required_capabilities"]),
        dict(value["output_schema"]),
        float(value["timeout_seconds"]),
        tuple(str(item) for item in value["error_codes"]),
        value["receipt"],
        value["provenance"],
    )


async def _audit_off_loop(actor: str, tool: str, status: str, error_code: str = "") -> None:
    from .. import db

    # Not to_thread(): a stop takes a row that waits for a free worker out of
    # the queue, and a remote write that ran then has no ledger row.
    await db._transaction_io(copy_context(), _audit_mcp, actor, tool, status, error_code)


def _audit_mcp(actor: str, tool: str, status: str, error_code: str = "") -> None:
    from .. import db
    from ..services.tool_audit import record_tool_execution

    # Every caller has its outcome already: raised, a completed write reaches
    # the model as a failure that it runs again. The savepoint keeps the
    # caller's transaction usable.
    try:
        with db.savepoint():
            record_tool_execution(actor=actor, tool=tool, status=status, error_code=error_code)
    except Exception as exc:
        log.warning("MCP audit row for %s failed (%s)", tool, type(exc).__name__)


def _registry_key(name: str) -> str:
    # The strands registry refuses two names that differ only by '-' and '_',
    # and one such pair fails the whole agent build.
    return name.replace("-", "_")


def _without_reserved(tools: list, reserved_names: set[str]) -> list:
    reserved = {_registry_key(name) for name in reserved_names}
    keys = [_registry_key(str(getattr(tool, "tool_name", tool))) for tool in tools]
    counts = {key: keys.count(key) for key in keys}
    dropped = sorted({key for key in keys if key in reserved or counts[key] > 1})
    if dropped:
        log.error("MCP tool names collide and were omitted: %s", ", ".join(dropped))
    return [tool for tool, key in zip(tools, keys, strict=True) if key not in dropped]


def _server_entries() -> list[tuple[str, dict]]:
    if config.MCP_SERVERS_ERROR:
        log.warning("%s MCP disabled", config.MCP_SERVERS_ERROR)
        return []
    if not config.MCP_SERVERS:
        return []
    try:
        servers = json.loads(config.MCP_SERVERS)
    except ValueError:
        log.warning("SKEIN_MCP_SERVERS is not valid JSON - MCP disabled")
        return []
    if not isinstance(servers, list):
        log.warning("SKEIN_MCP_SERVERS must be a JSON list - MCP disabled")
        return []

    entries = []
    seen: set[str] = set()
    for position, server in enumerate(servers, 1):
        if not isinstance(server, dict):
            log.warning("MCP server entry %d is not a JSON object - omitted", position)
            continue
        server_id = str(server.get("name") or "").strip()
        if not server_id or server_id in seen:
            log.warning("MCP server entry %d needs a unique stable name - omitted", position)
            continue
        seen.add(server_id)
        # These two mark a personal row. From the env, they would replace the
        # operator's declared tools with the server's own annotations.
        entries.append((server_id, {k: v for k, v in server.items() if k not in _PERSONAL_KEYS}))
    return entries


_PERSONAL_KEYS = frozenset({"derive", "tier"})


def declared_actions() -> set[str]:
    """The policy action of each tool in the env list, connected or not."""
    return {
        str(tool.get("policy_action") or "").strip()
        for _, server in _server_entries()
        if isinstance(server.get("tools"), dict)
        for tool in server["tools"].values()
        if isinstance(tool, dict)
    }


def _composed_tools(connections) -> list:
    tools = [tool for connection in connections for tool in connection.tools]
    counts: dict[str, int] = {}
    for tool in tools:
        key = _registry_key(tool.tool_name)
        counts[key] = counts.get(key, 0) + 1
    duplicates = {name for name, count in counts.items() if count > 1}
    if duplicates:
        log.error(
            "MCP tool names collide across servers and were omitted: %s",
            ", ".join(sorted(duplicates)),
        )
    return [tool for tool in tools if _registry_key(tool.tool_name) not in duplicates]


def _finish_load(server_ids: set[str], configured_ids: set[str], generation: int) -> list:
    global _loading, _tools
    loaded: list[_MCPConnection] = []
    try:
        _, loaded = _connect_servers(
            [
                (server_id, server)
                for server_id, server in _server_entries()
                if server_id in server_ids
            ]
        )
    except Exception as exc:
        # The cache stays retryable: an empty one that is published needs a
        # process restart. Only the class is logged, because a URL or a remote
        # body must not reach the log.
        log.warning("MCP configuration failed to load - MCP will retry (%s)", type(exc).__name__)

    close_after: list[Any] = []
    with _lock:
        _loading = False
        if generation == _generation:
            loaded_ids = {connection.server_id for connection in loaded}
            for connection in loaded:
                _retry_state.pop(connection.server_id, None)
                _timeout_strikes.pop(connection.server_id, None)
                if connection.server_id in _connections:
                    close_after.append(connection.client)
                else:
                    _connections[connection.server_id] = connection
            for server_id in server_ids - loaded_ids:
                _schedule_retry(server_id)
            current = _composed_tools(_system_connections())
            if configured_ids <= {c.server_id for c in _system_connections()}:
                _tools = current
            result = current
        else:
            # shutdown_mcp ran: published now, nothing closes these sessions
            close_after.extend(connection.client for connection in loaded)
            result = []
    for client in close_after:
        with contextlib.suppress(Exception):
            client.__exit__(None, None, None)
    return result


def _schedule_retry(server_id: str) -> None:
    """Caller holds _lock."""
    failures = _retry_state.get(server_id, (0, 0.0))[0] + 1
    exponent = min(failures - 1, 4)
    delay = min(_RETRY_BASE_SECONDS * (2**exponent), _RETRY_MAX_SECONDS)
    _retry_state[server_id] = (failures, time.monotonic() + delay)


def _system_connections() -> list[_MCPConnection]:
    """Caller holds _lock. Personal connections share the cache but never
    the process-wide tool list: they belong to one person's turns."""
    return [connection for connection in _connections.values() if connection.tier == "system"]


def _close_in_thread(clients: list) -> None:
    # In a thread: closing a hung transport blocks, and the caller can be the
    # event loop.
    for client in clients:
        with contextlib.suppress(RuntimeError):
            threading.Thread(
                target=_close_quietly, args=(client,), daemon=True, name="skein-mcp-close"
            ).start()


def forget(server_id: str) -> None:
    """Drop one cached connection (a deleted personal row)."""
    forget_owner(server_id, exact=True)


def forget_owner(person: str, *, exact: bool = False) -> None:
    """Drop every cached connection of one owner (deactivation, rename): a
    connection holds the unsealed token, and the owner can no longer act
    through it (a deactivated owner keeps the rows through the grace, a
    renamed one gets them under the new name). Cross-pod, the row check in
    personal_mcp_tools catches up."""
    prefix = person if exact else f"{PERSONAL}:{person}:"
    with _lock:
        ids = [
            s
            for s in set(_connections) | set(_opening) | set(_retry_state)
            if (s == prefix if exact else s.startswith(prefix))
        ]
        doomed = [_connections.pop(s).client for s in ids if s in _connections]
        for s in ids:
            _opening.pop(s, None)
            _retry_state.pop(s, None)
            _timeout_strikes.pop(s, None)
            _busy.discard(s)
    _close_in_thread(doomed)


def _release_slot(owner: str) -> None:
    with _lock:
        held = _owner_connects.get(owner, 0) - 1
        if held > 0:
            _owner_connects[owner] = held
        else:
            _owner_connects.pop(owner, None)
    _personal_slots.release()


def _publish_personal(entries: list[tuple[str, dict]], generation: int, owner: str) -> None:
    from ..services.mcp_servers import entries_for

    try:
        try:
            _, loaded = _connect_servers(entries)
        except Exception as exc:
            log.warning("personal MCP servers failed to load (%s)", type(exc).__name__)
            loaded = []
        current: dict[str, dict] = {}
        try:
            # another pod can delete or rename the row during the network wait,
            # and calls no forget here
            owners = {sid[len(PERSONAL) + 1 :].rsplit(":", 1)[0] for sid, _ in entries}
            for owner in owners:
                current.update(entries_for(owner))
        except Exception as exc:
            log.warning("personal MCP rows could not be checked (%s)", type(exc).__name__)
        close_after: list = []
        with _lock:
            active = set()
            for server_id, server in entries:
                if _opening.get(server_id) is not server:
                    continue
                del _opening[server_id]
                row = current.get(server_id)
                if (
                    generation == _generation
                    and row
                    and (row["id"], row["stamp"]) == (server["id"], server["stamp"])
                ):
                    active.add(server_id)
                else:
                    _retry_state.pop(server_id, None)
            loaded_ids = {connection.server_id for connection in loaded}
            for connection in loaded:
                if connection.server_id not in active or connection.server_id in _connections:
                    close_after.append(connection.client)
                    continue
                _connections[connection.server_id] = connection
                _retry_state.pop(connection.server_id, None)
            for server_id in active - loaded_ids:
                _schedule_retry(server_id)
        _close_in_thread(close_after)
    finally:
        _release_slot(owner)


def open_personal(server_id: str, server: dict) -> None:
    """Discovery runs on its own thread, so it never holds a REST worker or
    an agent build, including the first connection attempt.
    When no connect slot is free, the server joins _busy, which _not_ready
    reports, and keeps a retry entry so status() lists it."""
    owner = str(server.get("owner") or "")
    with _lock:
        if server_id in _opening or server_id in _connections:
            return
        if _owner_connects.get(owner, 0) >= _PER_OWNER_CONNECTS or not _personal_slots.acquire(
            blocking=False
        ):
            _retry_state.setdefault(server_id, (0, 0.0))
            _busy.add(server_id)
            return
        _busy.discard(server_id)
        _owner_connects[owner] = _owner_connects.get(owner, 0) + 1
        _opening[server_id] = server
        generation = _generation
    try:
        threading.Thread(
            target=_publish_personal,
            args=([(server_id, server)], generation, owner),
            daemon=True,
            name="skein-mcp-retry",
        ).start()
    except RuntimeError as exc:
        with _lock:
            if _opening.get(server_id) is server:
                del _opening[server_id]
                _schedule_retry(server_id)
        _release_slot(owner)
        log.warning("MCP retry thread failed to start - MCP will retry (%s)", type(exc).__name__)


_SWEEP_SECONDS = 60.0
_last_sweep = 0.0


def _sweep_personal() -> None:
    """Close cached personal connections whose row is gone or changed, for
    every owner, at most once per _SWEEP_SECONDS. personal_mcp_tools
    rechecks only the owner whose turn runs, and forget_owner runs only on
    the pod that took a rename or deactivation (which delete or move the
    rows), so without this another pod keeps that owner's authenticated
    session open until it restarts."""
    global _last_sweep
    from ..services.mcp_servers import entries_for

    now = time.monotonic()
    with _lock:
        if now - _last_sweep < _SWEEP_SECONDS:
            return
        _last_sweep = now
        owners = {
            server_id[len(PERSONAL) + 1 :].rsplit(":", 1)[0]
            for server_id in _connections
            if _is_personal(server_id)
        }
    current: dict[str, dict] = {}
    for owner in owners:
        current.update(entries_for(owner))
    close_after = []
    with _lock:
        for server_id in [s for s in _connections if _is_personal(s)]:
            row = current.get(server_id)
            if row is None or row["stamp"] != _connections[server_id].stamp:
                close_after.append(_connections.pop(server_id).client)
                _retry_state.pop(server_id, None)
                _timeout_strikes.pop(server_id, None)
    _close_in_thread(close_after)


def personal_mcp_tools(person: str, reserved_names: set[str] | None = None) -> list:
    """Tools from the servers `person` registered (services/mcp_servers.py).
    Only the turn that person drives receives them: build_agent attaches
    them on its personal_tools_for argument and nothing else does. Discovery
    runs in a bounded background worker, so a dead server cannot occupy a
    REST worker or delay the owner's next turn."""
    if not person:
        return []
    from ..services.mcp_servers import entries_for

    _sweep_personal()
    entries = entries_for(person)
    wanted = dict(entries)
    mine = PERSONAL + ":" + person + ":"
    close_after: list = []
    ready: list[tuple[str, dict]] = []
    now = time.monotonic()
    with _lock:
        for server_id in [s for s in _connections if s.startswith(mine)]:
            row = wanted.get(server_id)
            if row is None or row["stamp"] != _connections[server_id].stamp:
                close_after.append(_connections.pop(server_id).client)
                _retry_state.pop(server_id, None)
                _timeout_strikes.pop(server_id, None)
        for server_id in [s for s in _opening if s.startswith(mine)]:
            row = wanted.get(server_id)
            if row is None or row["stamp"] != _opening[server_id]["stamp"]:
                del _opening[server_id]
        for server_id, server in entries:
            if server_id in _connections or server_id in _opening:
                continue
            state = _retry_state.get(server_id)
            if state is None or state[1] <= now:
                ready.append((server_id, server))
    _close_in_thread(close_after)
    for server_id, server in ready:
        open_personal(server_id, server)
    with _lock:
        tools = [
            tool
            for server_id, connection in _connections.items()
            if server_id in wanted
            for tool in connection.tools
        ]
    return _without_reserved(tools, reserved_names or set())


def status() -> list[dict]:
    """Every configured env server and every cached connection, for the
    settings surface. Never a URL or a token: the env list is the
    deployment shape /api/health withholds, and the route filters personal
    rows to their owner."""
    now = time.monotonic()
    with _lock:
        ids = (
            {server_id for server_id, _ in _server_entries()}
            | set(_connections)
            | set(_retry_state)
            | set(_opening)
        )
        rows = []
        for server_id in sorted(ids):
            connection = _connections.get(server_id)
            retry = _retry_state.get(server_id)
            rows.append(
                {
                    "server_id": server_id,
                    "tier": PERSONAL if _is_personal(server_id) else "system",
                    "connected": connection is not None,
                    "connecting": server_id in _opening,
                    "offered": connection.offered if connection else 0,
                    "retry_in_seconds": max(0, int(retry[1] - now)) if retry else None,
                    "tools": [
                        {
                            "name": tool.tool_name,
                            "effect": tool.metadata.effect,
                            "risk": tool.metadata.risk,
                        }
                        for tool in (connection.tools if connection else ())
                    ],
                }
            )
    return rows


def mcp_tools(reserved_names: set[str] | None = None) -> list:
    reserved = reserved_names or set()
    global _loading, _tools
    with _lock:
        if _tools is not None:
            return _without_reserved(_tools, reserved)

    entries = _server_entries()
    configured_ids = {server_id for server_id, _ in entries}
    with _lock:
        if _tools is not None:
            return _without_reserved(_tools, reserved)
        for server_id in set(_retry_state) - configured_ids:
            if _is_personal(server_id):
                continue
            del _retry_state[server_id]
            _timeout_strikes.pop(server_id, None)
        current = _composed_tools(_system_connections())
        if not configured_ids:
            for server_id in [s for s in _retry_state if not _is_personal(s)]:
                del _retry_state[server_id]
            _tools = []
            return []
        if _loading:
            # another build does not wait for the load: the loaded servers stay
            # usable
            return _without_reserved(current, reserved)
        missing = configured_ids - {c.server_id for c in _system_connections()}
        if not missing:
            _tools = current
            return _without_reserved(current, reserved)
        now = time.monotonic()
        ready = {
            server_id for server_id in missing if _retry_state.get(server_id, (0, 0.0))[1] <= now
        }
        if not ready:
            return _without_reserved(current, reserved)
        background = any(server_id in _retry_state for server_id in ready)
        _loading = True
        generation = _generation

    if background:
        # A dead server can hold the connect for over a minute, so a retry
        # never runs in a chat turn.
        try:
            threading.Thread(
                target=_finish_load,
                args=(ready, configured_ids, generation),
                daemon=True,
                name="skein-mcp-retry",
            ).start()
        except RuntimeError as exc:
            # Only _finish_load clears _loading, so a thread that never started
            # would park every retry until a restart. Raised, it would end a
            # chat turn over a dead integration.
            with _lock:
                _loading = False
            log.warning(
                "MCP retry thread failed to start - MCP will retry (%s)",
                type(exc).__name__,
            )
        return _without_reserved(current, reserved)
    return _without_reserved(_finish_load(ready, configured_ids, generation), reserved)


def _connect_servers(
    entries: list[tuple[str, dict]] | None = None,
) -> tuple[list, list[_MCPConnection]]:
    """Open the given servers (the env list by default). One bad server
    costs only its own tools."""
    connections: list[_MCPConnection] = []
    for server_id, server in _server_entries() if entries is None else entries:
        client = None
        entered = False
        try:
            from strands.tools.mcp import MCPClient

            url = server["url"]
            tier = str(server.get("tier") or "system")
            token_env = str(server.get("auth_token_env") or "").strip()
            token = os.getenv(token_env, "") if token_env else str(server.get("auth_token") or "")
            if server.get("auth_token") and not token_env and tier != PERSONAL:
                log.warning(
                    "MCP server %r embeds a token in configuration; use auth_token_env",
                    server_id,
                )
            headers = {"Authorization": f"Bearer {token}"} if token else None
            # The prefix keeps two of one person's servers, or a personal and a
            # shared one, from colliding. A shared server has none: a new tool
            # name makes every pending proposal for the old one stale.
            prefix = str(server.get("name") or "") if tier == PERSONAL else ""
            if tier == PERSONAL:
                # Checked at every connect, not only when the server is added:
                # the host can resolve to another address later. A redirect is
                # refused for the same reason, because a 307 can send the POST
                # to loopback or a metadata address.
                from ..services.mcp_servers import check_url

                check_url(url)
                transport = partial(_http_transport, url, headers=headers, personal=True)
            else:
                transport = partial(_http_transport, url, headers=headers)
            client = (
                MCPClient(transport, prefix=prefix, startup_timeout=_STARTUP_SECONDS)
                if prefix
                else MCPClient(transport)
            )
            _enter_bounded(client, _STARTUP_SECONDS)
            entered = True
            found = _list_tools(client)
            if tier == PERSONAL and len(found) > _PERSONAL_TOOL_CAP:
                log.warning(
                    "MCP server '%s' offers %d tools; the first %d are kept",
                    server_id,
                    len(found),
                    _PERSONAL_TOOL_CAP,
                )
                found = found[:_PERSONAL_TOOL_CAP]
            accepted = []
            for remote_tool in found:
                metadata = _metadata(server, remote_tool)
                if metadata is None:
                    log.warning(
                        "MCP tool %r from %r omitted: %s",
                        remote_tool.tool_name,
                        server_id,
                        _metadata_fault(server, str(remote_tool.tool_name)),
                    )
                    continue
                governed = GovernedMCPTool(remote_tool, metadata, server_id, tier)
                governed.client = client
                accepted.append(governed)
            connections.append(
                _MCPConnection(
                    server_id,
                    client,
                    tuple(accepted),
                    len(found),
                    tier,
                    str(server.get("stamp") or ""),
                )
            )
            log.info(
                "MCP server '%s': %d of %d tools governed and loaded",
                server_id,
                len(accepted),
                len(found),
            )
        except Exception as exc:
            if entered and client is not None:
                with contextlib.suppress(Exception):
                    client.__exit__(None, None, None)
            log.warning("MCP server '%s' failed to connect (%s)", server_id, type(exc).__name__)
    return _composed_tools(connections), connections


def _enter_bounded(client, startup: float) -> None:
    """Open one client, giving up after its startup wait plus a grace. A
    connect that finishes after the caller gave up is closed on its own
    thread, so the session it opened does not outlive the attempt."""
    gave_up = threading.Event()

    def enter() -> None:
        client.__enter__()
        if gave_up.is_set():
            with contextlib.suppress(Exception):
                client.__exit__(None, None, None)

    pool = ThreadPoolExecutor(1, thread_name_prefix="skein-mcp-enter")
    future = pool.submit(enter)
    try:
        future.result(timeout=startup + _ENTER_GRACE_SECONDS)
    except FutureTimeout as exc:
        gave_up.set()
        # it finished between the timeout and the flag, so nothing else closes
        # it
        if future.done() and future.exception() is None:
            with contextlib.suppress(Exception):
                client.__exit__(None, None, None)
        raise TimeoutError("the MCP server did not finish connecting") from exc
    finally:
        # wait=False: a hung connect keeps its own thread, never the caller's
        pool.shutdown(wait=False)


def _list_tools(client) -> list:
    pool = ThreadPoolExecutor(1, thread_name_prefix="skein-mcp-list")
    try:
        return list(pool.submit(client.list_tools_sync).result(timeout=_LIST_TOOLS_SECONDS))
    finally:
        # wait=False: a hung listing keeps its own thread, never the caller's
        pool.shutdown(wait=False)


@contextlib.asynccontextmanager
async def _http_transport(url, *, headers=None, personal=False):
    from mcp.client.streamable_http import streamable_http_client

    factory = _no_redirect_client if personal else _system_client
    # Built inside this context: strands enters it on its own event loop, and a
    # client made outside can hold sockets of the caller's loop.
    async with (
        factory(headers=headers) as client,
        streamable_http_client(url, http_client=client) as streams,
    ):
        yield streams


def _bounded_hooks() -> dict[str, list]:
    """Event hooks that hold every MCP response to _RESPONSE_MAX_BYTES.

    The cap counts raw bytes, so a compressed body is refused outright: its
    size on the wire says nothing about its size once inflated. An event
    stream is counted per event, because one connection carries many events
    over its life and the SDK buffers only the current one.
    """
    import httpx2

    class Capped(httpx2.AsyncByteStream):
        def __init__(self, inner: httpx2.AsyncByteStream, per_event: bool) -> None:
            self.inner, self.per_event = inner, per_event

        async def __aiter__(self):
            pending = 0
            async for chunk in self.inner:
                lf, crlf = chunk.rfind(b"\n\n"), chunk.rfind(b"\r\n\r\n")
                end = max(lf + 2 if lf >= 0 else 0, crlf + 4 if crlf >= 0 else 0)
                pending = len(chunk) - end if self.per_event and end else pending + len(chunk)
                if pending > _RESPONSE_MAX_BYTES:
                    raise ValueError(
                        "The MCP server sent a response larger than"
                        f" {_RESPONSE_MAX_BYTES // (1024 * 1024)} MB. Skein stopped reading it."
                    )
                yield chunk

        async def aclose(self) -> None:
            await self.inner.aclose()

    async def ask_identity(request: httpx2.Request) -> None:
        request.headers["Accept-Encoding"] = "identity"

    async def cap(response: httpx2.Response) -> None:
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise ValueError(
                "The MCP server sent a compressed response. Configure it to send"
                " uncompressed responses."
            )
        if not isinstance(response.stream, httpx2.AsyncByteStream):
            raise TypeError("An async MCP client received a sync response stream.")
        sse = response.headers.get("content-type", "").lower().startswith("text/event-stream")
        response.stream = Capped(response.stream, per_event=sse)

    return {"request": [ask_identity], "response": [cap]}


def _system_client(headers=None, timeout=None):
    """SKEIN_MCP_SERVERS requests follow redirects: the operator chose the URL."""
    import httpx
    import httpx2
    from mcp.shared._httpx_utils import MCP_DEFAULT_SSE_READ_TIMEOUT, MCP_DEFAULT_TIMEOUT

    # HTTPX2 trusts the OS store by default. This keeps certifi, SSL_CERT_FILE
    # and SSL_CERT_DIR in force.
    return httpx2.AsyncClient(
        follow_redirects=True,
        timeout=timeout or httpx2.Timeout(MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT),
        verify=httpx.create_ssl_context(),
        headers=headers,
        event_hooks=_bounded_hooks(),
    )


def _no_redirect_client(headers=None, timeout=None):
    """Personal requests validate each destination and refuse every redirect."""
    import httpx
    import httpx2
    from mcp.shared._httpx_utils import MCP_DEFAULT_SSE_READ_TIMEOUT, MCP_DEFAULT_TIMEOUT

    from ..services.mcp_servers import check_url

    async def validate_destination(request: httpx2.Request) -> None:
        # Every request, not only the connect: a session lives as long as the
        # process, and its host can resolve to another address later.
        await asyncio.to_thread(check_url, str(request.url))

    async def refuse_redirect(response: httpx2.Response) -> None:
        if 300 <= response.status_code < 400:
            raise ValueError("The MCP server returned a redirect. Use its final URL.")

    bounded = _bounded_hooks()
    return httpx2.AsyncClient(
        follow_redirects=False,
        verify=httpx.create_ssl_context(),
        timeout=timeout or httpx2.Timeout(MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT),
        headers=headers,
        event_hooks={
            "request": [validate_destination, *bounded["request"]],
            "response": [refuse_redirect, *bounded["response"]],
        },
    )


def shutdown_mcp() -> None:
    global _tools, _generation
    with _lock:
        # The bump makes a load in progress stale. Closed outside the lock, or
        # a slow shutdown stops every read of this state.
        _generation += 1
        doomed = [connection.client for connection in _connections.values()]
        _connections.clear()
        _retry_state.clear()
        _timeout_strikes.clear()
        _opening.clear()
        _busy.clear()
        _tools = None
    for client in doomed:
        with contextlib.suppress(Exception):
            client.__exit__(None, None, None)
