"""Turn-end guard: the deterministic check that runs as a chat turn closes.

The platform's promise is that an agent write is either applied or queued for a
verdict, and the UI states which. That promise has a mirror image nobody was
covering: a turn that ends with NOTHING written, on a message that plainly
asked for a write, says nothing at all - and silence reads as success. The
guard makes the absence of a write as visible as a write.

Keyless and model-free. `unfiled` matches prefixes only: content heuristics
(capture.PATTERNS) are deliberately NOT reused here - one of them classifies
any message ending in "?" as a question, which would fire the guard on ordinary
conversation. A typed prefix is an unambiguous request to file; nothing else
qualifies. `unnotified` reads the roster, which is a deterministic lookup, not
a heuristic.
"""

from .. import config
from ..services import capture

# A question about intent, never an instruction to write: the person can have
# talked ABOUT a task.
OBJECTION = (
    "The message you just answered starts with a capture prefix, and this turn"
    " wrote nothing. If the user asked you to file something, file it now with"
    " the matching tool. If they did not, reply with one short line saying what"
    " you did instead."
)


def reprompt_enabled() -> bool:
    """Off by default, and never on the mock provider - a re-prompt there costs
    a round trip and buys nothing, because the mock reply is deterministic."""
    return config.TURN_GUARD and config.EFFECTIVE_PROVIDER != "mock"


def unnotified(
    message: str,
    wrote: bool,
    actor: str = "",
    invoked: str = "",
    consulted: tuple[str, ...] = (),
) -> dict | None:
    """The receipt for an @mention that reached nobody.

    A mention notifies through the row it is written on (services/mentions.py):
    the notification names an entity and an id, and the named person opens it.
    A chat turn that files nothing has no such row, so the mention reaches no
    one.

    NOT the same trigger as `unfiled` below, which needs a typed capture
    prefix. A handle is its own intent signal - nobody types a teammate's name
    by accident - so this fires on prose, and states what happened rather than
    demanding a write the author may not want.

    `invoked` catches a REPEATED mention of the persona answering
    (`/as scout ... @scout ...`). A leading `@slug` WITH a message never
    reaches here - the route rewrites it into the /as form and `message` keeps
    only the remainder. A bare `@slug` does, and is reported like any name.
    """
    if wrote:
        return None
    from ..services import mentions

    people, agents = mentions.names_in(message, actor=actor)
    skip = invoked.lower()
    # a specialist that the turn consulted has answered above this receipt
    spoke = {s.lower() for s in consulted}
    named = [n for n in [*people, *agents] if n.lower() != skip and n.lower() not in spoke]
    if not named:
        return None
    # capped, or a pasted standup with twenty names is longer than the answer
    shown = ", ".join(named[:3])
    rest = len(named) - 3
    detail = "This turn filed nothing, so there is nothing to open."
    detail += " To reach them, start the message with a capture prefix such as `todo:`."
    # Last, and "instead": before the sentence above, its "them" would mean the
    # specialist.
    if any(a.lower() != skip and a.lower() not in spoke for a in agents):
        detail += " To ask a specialist instead, start the message with `@` and its name."
    return {
        "kind": "unnotified",
        "entity": f"{shown} and {rest} more" if rest > 0 else shown,
        "detail": detail,
        "ref": 0,
    }


def unfiled(message: str, wrote: bool) -> dict | None:
    """The receipt to show when a filing request produced no write at all.

    `wrote` is true if ANY receipt was emitted this turn, including refused and
    failed ones. Those already told the user the truth; only total silence is
    the case this guard exists for.
    """
    if wrote:
        return None
    if not capture.PREFIX.match(message):
        return None
    kind = capture.classify(message)
    return {
        "kind": "nothing",
        "entity": kind,
        # The action, never the key: chat renders this as markdown, without
        # components/shortcut.tsx, so a key shows raw and is wrong on most
        # keyboards.
        "detail": f"To file it as a {kind}, use quick capture with the same text.",
        "ref": 0,
    }
