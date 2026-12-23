"""Per-request agent identity for the chat tool surface.

The chat route sets the acting identity here per request, and every chat
tool reads it - a tool that hardcodes actor="agent" collapses every
chat-side agent into one identity, and the per-agent authority matrix and
trust scores cannot tell a persona from the default Chief of Staff.
Contextvars propagate through the async call chain, so concurrent chats
with different personas do not cross-attribute. The MCP server resolves
its actor itself (mcp_server._current_actor), then sets it here.
"""

from contextvars import ContextVar, Token

_current_agent: ContextVar[str] = ContextVar("current_agent", default="agent")


def agent_identity() -> str:
    return _current_agent.get()


def set_agent_identity(name: str) -> Token:
    return _current_agent.set(name)


def reset_agent_identity(token: Token) -> None:
    _current_agent.reset(token)


_current_requester: ContextVar[str] = ContextVar("current_requester", default="")


def requester_identity() -> str:
    """The human whose message caused the acting agent's writes ('' when
    unknown, e.g. MCP over stdio, where the agent IS the caller)."""
    return _current_requester.get()


def set_requester_identity(name: str) -> Token:
    return _current_requester.set(name)


def reset_requester_identity(token: Token) -> None:
    _current_requester.reset(token)


def strong_requester() -> str:
    """The requester's name when a key or a validated sign-in proved it, else "".

    Read from the turn's policy subject, which every door builds from the
    credential it checked (routes/chat.py and mcp_server.py via
    extensions/fastapi.py::subject_for, shared_chat_agents.py from the saved
    member). Never infer it from the requester Viewer below: that is a READ
    scope, and a shared chat reads as scope.NOBODY for a strong member while
    a resumed core tool sets no Viewer at all.
    """
    from ..extensions.policy import current_policy_subject

    subject = current_policy_subject()
    requester = requester_identity()
    if not requester or subject.kind != "human" or not subject.strong:
        return ""
    return requester if subject.name == requester else ""


# The Viewer of the person whose message caused this turn. A tool must read
# this one and never build its own: scope.Viewer carries the strong-identity
# bar. It cannot use the agent identity alone, because `/as <persona>` lets a
# person take one. None: MCP over stdio, the scheduler, and a resumed core
# tool.
_current_requester_viewer: ContextVar[object | None] = ContextVar(
    "current_requester_viewer", default=None
)


def requester_viewer() -> object | None:
    """The Viewer of the human whose message caused this turn, or None when
    the agent is the caller (MCP over stdio, a scheduled job)."""
    return _current_requester_viewer.get()


def set_requester_viewer(v: object | None) -> Token:
    # a fresh box, so an earlier turn's private read does not follow into this
    # one
    _scoped_reads.set([False])
    return _current_requester_viewer.set(v)


def reset_requester_viewer(token: Token) -> None:
    _current_requester_viewer.reset(token)
    _scoped_reads.set(None)


# Whether a read in this turn returned a row that only the requester or their
# crew can read. A later write or remote call can carry that text to the team,
# and a note in the result can ask the model to do that. extensions/policy.py,
# tools/_gate.py and agents/mcp_tools.py act on it.
#
# A LIST, as _consults below: each strands tool call runs in a COPIED context,
# so a flag that the read sets never reaches the write.
_scoped_reads: ContextVar[list[bool] | None] = ContextVar("scoped_reads", default=None)


def note_scoped_read() -> None:
    box = _scoped_reads.get()
    if box is not None:
        box[0] = True


def read_scoped_this_turn() -> bool:
    box = _scoped_reads.get()
    return bool(box and box[0])


_force_review: ContextVar[bool] = ContextVar("force_review", default=False)


def force_review() -> bool:
    """True while the acting agent's writes must queue for a human whatever
    the authority matrix says. Set per flock member task and per consulted
    specialist (docs/FLOCKS.md, docs/PERSONAS.md): both turns are
    consultative, and one human message must not become N unreviewed writes
    because the agents earned autonomy one at a time. tools/_gate.py and
    refuse_when_consultative below are the only readers - a write path that
    reaches neither is ungoverned in both modes."""
    return _force_review.get()


def set_force_review(on: bool) -> Token:
    return _force_review.set(on)


_workspace_only_tools: ContextVar[bool] = ContextVar("workspace_only_tools", default=False)


def workspace_only_tools() -> bool:
    return _workspace_only_tools.get()


def set_workspace_only_tools(on: bool) -> Token:
    return _workspace_only_tools.set(on)


def refuse_when_consultative(action: str) -> None:
    """Guard for the write paths that skip tools/_gate.py BY DESIGN - the
    delegation trio, a delegate's comment on its own task, and the handoff
    generator (tests/test_gate_coverage.py holds that list). The gate is the
    only place force_review turns a write into a proposal, so a path that
    never reaches it would let a consultative agent write directly during a
    turn whose whole promise is that every such write is reviewed. Refusal,
    not a proposal: status motion and artifact projection have no proposal
    shape, the delegate's comment skips the gate on purpose, and the agent
    was asked for an opinion, not for work.

    The message names the MODE, not the flock: a consulted specialist reaches
    this too (team_agent.py::build_agent), and a message naming a flock sends
    that reader looking for a flock they never started."""
    if _force_review.get():
        raise ValueError(
            f"this agent was asked for an opinion, not for work, and does not {action}"
            " - ask the agent directly in its own chat"
        )


# The MODEL chooses how many specialists run in a turn, so without a cap it
# also chooses the spend. routes/chat.py::_consult_budget raises it to the
# number of specialists the person named.
MAX_CONSULTS_PER_TURN = 2

_consults: ContextVar[list[int] | None] = ContextVar("consults", default=None)


def start_consults(budget: int = MAX_CONSULTS_PER_TURN) -> None:
    """Open the turn's consult budget.

    A LIST, not an int, for the reason agents/receipts.py holds one: strands
    runs each tool call in its own asyncio task, which COPIES the context, so
    an int incremented inside one consult is invisible to the next and the cap
    never binds.
    """
    _consults.set([0, max(1, budget)])


def reset_consults() -> None:
    """Close the turn's budget. Without this a box set by one turn survives
    into the next context that shares it - tests share worker threads, so
    conftest resets it the way it resets receipts."""
    _consults.set(None)


def take_consult() -> bool:
    """Claim one consult, or False when the turn's budget is spent.

    An unopened budget REFUSES. Fails closed on purpose: the depth cap is
    structural, but this cap lives at a call site, so a build_agent caller
    with persona == "" that forgets start_consults must get no consult rather
    than an unbounded one. Opening a box here does not bind either: each
    strands tool call runs in a COPIED context, so each call would open its
    own box and the cap would never count past one.

    The ContextVar default stays None because a mutable default is ONE list
    shared by every context in the process."""
    box = _consults.get()
    if box is None:
        return False
    if box[0] >= box[1]:
        return False
    box[0] += 1
    return True
