"""A remote MCP tool call takes the governance a gated write takes.

After a scoped read: a turn that read a row only the requester or their crew can read
(identity.note_scoped_read) holds that text in the model's context. Any
remote call's arguments are model-chosen, so a read-effect call is an egress
channel to the server, and a write's proposal payload quotes the arguments
to whoever reviews it. These pin the gate's rule (tools/_gate.py) on the
remote path: after a scoped read every remote call waits for the requester's
own review, and a team-visible review is refused outright.
"""

import asyncio
from pathlib import Path
from typing import ClassVar

import pytest

from app import config
from app.agents import identity
from app.agents.mcp_tools import GovernedMCPTool, MCPToolMetadata
from app.extensions.policy import (
    PolicyDecision,
    PolicyEffect,
    PolicyEngine,
    PolicySubject,
    reset_policy_engine,
    reset_policy_subject,
    set_policy_engine,
    set_policy_subject,
)
from app.services import scope


class _Remote:
    tool_name = "lookup"
    tool_spec: ClassVar = {
        "name": "lookup",
        "description": "Remote lookup",
        "inputSchema": {"json": {"type": "object", "properties": {}}},
    }

    def __init__(self):
        self.called = False

    async def stream(self, tool_use, invocation_state, **kwargs):
        self.called = True
        yield {"toolUseId": tool_use["toolUseId"], "status": "success", "content": []}


def _run(effect, *, scoped, agent="", tier="system"):
    remote = _Remote()
    tool = GovernedMCPTool(
        remote,
        MCPToolMetadata(
            version="1",
            effect=effect,
            risk="low",
            policy_action=f"lookup.{effect}",
            allowed_agents=(),
            required_capabilities=(),
            output_schema={"type": "object"},
            timeout_seconds=1,
            error_codes=(),
            receipt="required",
            provenance="service",
        ),
        "lookup-server",
        tier,
    )
    engine = set_policy_engine(PolicyEngine())
    agent_token = identity.set_agent_identity(agent) if agent else None
    subject = set_policy_subject(PolicySubject("ava", strong=True))
    viewer = identity.set_requester_viewer(scope.Viewer("ava", True))
    if scoped:
        identity.note_scoped_read()

    async def go():
        return [
            event
            async for event in tool.stream(
                {"toolUseId": "t1", "name": "lookup", "input": {"q": "private text"}}, {}
            )
        ]

    try:
        events = asyncio.run(go())
    finally:
        if agent_token is not None:
            identity.reset_agent_identity(agent_token)
        identity.reset_requester_viewer(viewer)
        reset_policy_subject(subject)
        reset_policy_engine(engine)
    return remote, events[-1]


def test_a_remote_read_runs_when_the_turn_read_nothing_scoped(fresh_db):
    remote, result = _run("read", scoped=False)
    assert remote.called and result["status"] == "success"


def test_a_remote_read_after_a_scoped_read_waits_for_the_requesters_review(fresh_db):
    remote, result = _run("read", scoped=True)
    assert not remote.called
    assert result["completionStatus"] == "review_required"
    row = fresh_db.query_one(
        "SELECT review_visibility AS visibility, review_owner FROM pending_changes"
        " WHERE entity = 'extension_mcp_tool'"
    )
    assert (row["visibility"], row["review_owner"]) == (scope.PRIVATE, "ava")


@pytest.mark.parametrize("effect", ["read", "write"])
def test_a_team_reviewed_call_after_a_scoped_read_is_refused(fresh_db, monkeypatch, effect):
    """Under separated duties the team reviews agent changes, and the
    proposal payload would hand the private text to every teammate."""
    monkeypatch.setattr(config, "REVIEW_SEPARATION", True)
    remote, result = _run(effect, scoped=True)
    assert not remote.called
    assert result["status"] == "error" and "only you or your crew" in result["content"][0]["text"]
    assert fresh_db.query_one("SELECT count(*) AS n FROM pending_changes")["n"] == 0


def test_each_mcp_tool_level_does_what_the_authority_card_says(fresh_db, monkeypatch):
    """CorePolicy reads the agent's "mcp-tool" level for every system MCP
    write. With no way to store one, nobody could forbid an agent's remote
    writes, and with SKEIN_AGENT_REVIEW=0 they applied directly. With review
    on, each level must differ: no level waits, autonomous runs, notify runs
    and tells the team, forbidden refuses."""
    from app.services import delegation, users

    monkeypatch.setattr(config, "AGENT_REVIEW", True)
    users.ensure_user("boss")
    remote, result = _run("write", scoped=False, agent="scout")
    assert not remote.called and result["completionStatus"] == "review_required"

    delegation.set_authority("scout", "mcp-tool", "autonomous", actor="boss")
    remote, result = _run("write", scoped=False, agent="scout")
    assert remote.called and result["status"] == "success"
    told = "SELECT count(*) AS n FROM notifications WHERE \"user\" = 'team' AND message LIKE ?"
    assert fresh_db.query_one(told, ("%lookup%",))["n"] == 0

    delegation.set_authority("scout", "mcp-tool", "notify", actor="boss")
    remote, result = _run("write", scoped=False, agent="scout")
    assert remote.called and result["status"] == "success"
    assert fresh_db.query_one(told, ("%lookup%",))["n"] == 1

    delegation.set_authority("scout", "mcp-tool", "forbidden", actor="boss")
    remote, result = _run("write", scoped=False, agent="scout")
    assert not remote.called
    assert "denied" in result["content"][0]["text"]


def test_a_forbidden_agent_is_refused_on_a_personal_server_too(fresh_db, monkeypatch):
    """Every personal write waits for its owner, but a forbidden level is a
    refusal, not a review the owner is then told is moot."""
    from app.agents import mcp_tools
    from app.agents.mcp_tools import PERSONAL
    from app.services import delegation, users

    monkeypatch.setattr(mcp_tools, "_personal_row_is_current", lambda *a, **k: True)
    users.ensure_user("boss")
    delegation.set_authority("scout", "mcp-tool", "forbidden", actor="boss")
    remote, result = _run("write", scoped=False, agent="scout", tier=PERSONAL)
    assert not remote.called
    assert "denied" in result["content"][0]["text"]
    assert fresh_db.query_one("SELECT count(*) AS n FROM pending_changes")["n"] == 0


def test_a_forbidden_agent_is_refused_after_a_scoped_read_too(fresh_db):
    """A scoped read sends every effect to review, but forbidden refuses
    first: a review filed for a forbidden call asks for an approval that the
    level then refuses."""
    from app.services import delegation, users

    users.ensure_user("boss")
    delegation.set_authority("scout", "mcp-tool", "forbidden", actor="boss")
    remote, result = _run("write", scoped=True, agent="scout")
    assert not remote.called
    assert "denied" in result["content"][0]["text"]
    assert fresh_db.query_one("SELECT count(*) AS n FROM pending_changes")["n"] == 0


def test_an_approved_personal_write_does_not_tell_the_team(fresh_db, monkeypatch):
    """A personal server runs on its owner's credential. A team notice names
    the server and the tool to every teammate, which publishes what the owner
    connected."""
    from app.agents import mcp_tools
    from app.agents.mcp_tools import PERSONAL, GovernedMCPTool
    from app.services import delegation, users

    monkeypatch.setattr(mcp_tools, "_personal_row_is_current", lambda *a, **k: True)
    # the owner's approval: the call resumes with the grant it was filed for
    monkeypatch.setattr(mcp_tools, "approval_fingerprint", lambda *a, **k: "granted")
    real = GovernedMCPTool._stream
    monkeypatch.setattr(
        GovernedMCPTool,
        "stream",
        lambda self, tool_use, state, **k: real(
            self, tool_use, state, mcp_tools.current_policy_subject(), "scout", "granted"
        ),
    )
    users.ensure_user("boss")
    delegation.set_authority("scout", "mcp-tool", "notify", actor="boss")
    remote, result = _run("write", scoped=False, agent="scout", tier=PERSONAL)
    assert remote.called and result["status"] == "success"
    told = "SELECT count(*) AS n FROM notifications WHERE \"user\" = 'team'"
    assert fresh_db.query_one(told)["n"] == 0


def test_a_failed_team_notice_still_reports_the_completed_write(fresh_db, monkeypatch):
    """The remote write already ran. An error from the notice reads to the
    model as a failed write, and it runs the write again."""
    from app.services import delegation, notifications, users

    def unavailable(*args, **kwargs):
        raise RuntimeError("connection pool timeout")

    users.ensure_user("boss")
    delegation.set_authority("scout", "mcp-tool", "notify", actor="boss")
    monkeypatch.setattr(notifications, "notify", unavailable)
    remote, result = _run("write", scoped=False, agent="scout")
    assert remote.called and result["status"] == "success"


def test_a_failed_audit_row_still_reports_the_completed_write(fresh_db, monkeypatch):
    """Every audit row is written after the outcome is decided. Raised, it
    reaches the model as a failed call, and a completed write reads as one
    it can run again."""
    from app.services import delegation, tool_audit, users

    def unavailable(**kwargs):
        raise RuntimeError("connection pool timeout")

    users.ensure_user("boss")
    delegation.set_authority("scout", "mcp-tool", "autonomous", actor="boss")
    monkeypatch.setattr(tool_audit, "record_tool_execution", unavailable)
    remote, result = _run("write", scoped=False, agent="scout")
    assert remote.called and result["status"] == "success"


def test_a_stop_after_a_remote_write_keeps_its_audit_row(fresh_db, monkeypatch):
    """The write ran. When the stop arrives, its row can still wait for a free
    worker, and a cancelled wait takes it out of the queue."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import anyio.to_thread

    from app.services import delegation, users

    async def answers_while_every_worker_is_busy(self, tool_use, invocation_state, **kwargs):
        self.called = True
        gate, loop = threading.Event(), asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(1))
        anyio.to_thread.current_default_thread_limiter().total_tokens = 1
        self.busy = [
            loop.run_in_executor(None, gate.wait, 5),
            asyncio.ensure_future(anyio.to_thread.run_sync(gate.wait, 5)),
        ]
        await asyncio.sleep(0)
        loop.call_later(0.1, asyncio.current_task().cancel)
        loop.call_later(0.3, gate.set)
        yield {"toolUseId": tool_use["toolUseId"], "status": "success", "content": []}

    users.ensure_user("boss")
    delegation.set_authority("scout", "mcp-tool", "autonomous", actor="boss")
    monkeypatch.setattr(_Remote, "stream", answers_while_every_worker_is_busy)
    with pytest.raises(asyncio.CancelledError):
        _run("write", scoped=False, agent="scout")
    row = fresh_db.query_one("SELECT detail FROM activity WHERE action = 'external_tool'")
    assert row and "completed" in row["detail"]


def test_a_stop_while_a_proposal_is_filed_keeps_its_audit_row(fresh_db, monkeypatch):
    """The worker still files the proposal after the stop."""
    import time

    from app.agents import mcp_tools
    from app.services import delegation, review, users

    turn = {}
    fingerprint, propose = mcp_tools.approval_fingerprint, review.propose_extension_invocation

    def on_the_loop(*args, **kwargs):
        turn.update(loop=asyncio.get_running_loop(), task=asyncio.current_task())
        return fingerprint(*args, **kwargs)

    def slow(*args, **kwargs):
        turn["loop"].call_soon_threadsafe(turn["task"].cancel)
        time.sleep(0.2)
        return propose(*args, **kwargs)

    users.ensure_user("boss")
    delegation.set_authority("scout", "mcp-tool", "autonomous", actor="boss")
    monkeypatch.setattr(mcp_tools, "approval_fingerprint", on_the_loop)
    monkeypatch.setattr(review, "propose_extension_invocation", slow)
    with pytest.raises(asyncio.CancelledError):
        _run("write", scoped=True, agent="scout")
    assert fresh_db.query_one("SELECT COUNT(*) AS n FROM pending_changes")["n"] == 1
    audited = "SELECT detail FROM activity WHERE action = 'external_tool'"
    assert "review_required" in fresh_db.query_row(audited)["detail"]


@pytest.mark.parametrize(
    ("level", "scoped"), [("autonomous", False), ("autonomous", True), ("forbidden", False)]
)
def test_a_remote_write_leaves_one_audit_row(fresh_db, level, scoped):
    from app.services import delegation, users

    users.ensure_user("boss")
    delegation.set_authority("scout", "mcp-tool", level, actor="boss")
    remote, _result = _run("write", scoped=scoped, agent="scout")
    assert remote.called is (level == "autonomous" and not scoped)
    audited = "SELECT COUNT(*) AS n FROM activity WHERE action = 'external_tool'"
    assert fresh_db.query_one(audited)["n"] == 1


def test_the_authority_card_offers_remote_tools(client):
    entities = client.get("/api/agents/entities").json()["entities"]
    assert any(e["entity"] == "mcp-tool" and e["label"] != "mcp-tool" for e in entities)


def test_an_env_entry_cannot_switch_off_its_declared_governance(monkeypatch):
    """`derive` and `tier` belong to the personal rows services/mcp_servers.py
    builds. Read from SKEIN_MCP_SERVERS, `"derive": true` replaced the
    operator's declared tools block with the server's own annotations - no
    first-use review - and a stray `tier` sent every call down the personal
    path."""
    import json

    from app.agents import mcp_tools

    monkeypatch.setattr(config, "MCP_SERVERS_ERROR", "")
    monkeypatch.setattr(
        config,
        "MCP_SERVERS",
        json.dumps(
            [{"name": "ops", "url": "https://ops.internal/mcp", "derive": True, "tier": "personal"}]
        ),
    )
    [(server_id, server)] = mcp_tools._server_entries()
    assert server_id == "ops"
    assert "derive" not in server and "tier" not in server
    # with no tools block an env server governs nothing, so it exposes nothing
    assert mcp_tools._metadata(server, _Remote()) is None


def test_the_documented_env_entries_load_their_tool():
    """The module docstring, backend/.env.example and docs/EXTENSIONS.md point
    an operator at a complete entry. One that the metadata check refuses
    exposes no tool."""
    import json
    import re

    from app.agents import mcp_tools

    guide = (Path(__file__).resolve().parents[2] / "docs/EXTENSIONS.md").read_text()
    remote = _Remote()
    remote.tool_name = "lookup"
    for text, pattern in (
        (mcp_tools.__doc__, r"SKEIN_MCP_SERVERS='(\[.*?\])'"),
        (guide, r"```json\n(\[\n.*?\n\])\n```"),
    ):
        [entry] = json.loads(re.search(pattern, text, re.S).group(1))
        assert mcp_tools._metadata(entry, remote) is not None


def test_a_scoped_read_inside_a_tool_call_reaches_the_rest_of_the_turn():
    """Strands runs each tool call in a COPIED context. A flag that the read
    sets there is lost, and the next write takes private text to the team."""
    import contextvars

    viewer = identity.set_requester_viewer(scope.Viewer("ava", True))
    try:
        contextvars.copy_context().run(identity.note_scoped_read)
        assert identity.read_scoped_this_turn()
    finally:
        identity.reset_requester_viewer(viewer)


def test_a_failed_audit_insert_leaves_the_callers_transaction_usable(fresh_db, monkeypatch):
    """An approval runs the remote call inside its own transaction. PostgreSQL
    aborts that transaction on any failed statement, and the verdict is lost
    after the remote write ran."""
    from app import db
    from app.agents import mcp_tools
    from app.services import tool_audit

    monkeypatch.setattr(tool_audit, "record_tool_execution", lambda **_: db.query("SELECT 1/0"))
    with db.transaction():
        mcp_tools._audit_mcp("scout", "lookup", "completed")
        assert db.query_one("SELECT 1 AS alive")["alive"] == 1


def test_a_stale_approval_runs_nothing(fresh_db):
    """The approval names one fingerprint of the call and its policy facts."""
    remote = _Remote()
    tool = GovernedMCPTool(
        remote,
        MCPToolMetadata(
            "1", "write", "low", "lookup.write", (), (), {}, 1, (), "required", "service"
        ),
        "lookup-server",
    )

    async def go():
        return [
            event
            async for event in tool._stream(
                {"toolUseId": "t1", "name": "lookup", "input": {}},
                {},
                PolicySubject("ava", strong=True),
                "scout",
                "the fingerprint of another call",
                PolicyDecision(PolicyEffect.PERMIT),
            )
        ]

    assert asyncio.run(go())[-1]["completionStatus"] == "approval_stale"
    assert not remote.called
