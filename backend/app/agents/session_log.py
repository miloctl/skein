"""Bridge slash-command exchanges into a thread's model session.

Commands are deterministic and run no model, but their output is part of the
conversation the user sees - a follow-up like "more details on this
briefing?" must find the briefing in the agent's history, not open with a
blank slate. So the output DOES reach the provider, on the next agent turn,
with every row the command read for the caller. Writes use the same session store build_agent restores from,
via the SDK's own repository API, so the next agent turn replays the
exchange as ordinary history. Best-effort by contract: the command reply has
already streamed, so a session write failure only logs.
"""

import logging

from .. import config, db
from ..services.private_notes import FB_GUARD

# strands' _DEFAULT_AGENT_ID, which build_agent never overrides
SESSION_AGENT_ID = "default"


def log_exchange(thread_id: str, owner: str, user_text: str, assistant_text: str) -> None:
    if config.EFFECTIVE_PROVIDER == "mock" or config.MODEL_PROVIDER_ERROR:
        return  # no session to keep in sync
    if not assistant_text.strip():
        return
    # behind the chat route's own check: the model provider reads this history
    if any(FB_GUARD.match(ln) for ln in user_text.splitlines()):
        return
    try:
        _append_exchange(thread_id, owner, user_text, assistant_text)
    except Exception:
        logging.getLogger("skein.chat").exception(
            "session bridge write failed (thread=%s)", thread_id
        )


def _append_exchange(thread_id: str, owner: str, user_text: str, assistant_text: str) -> None:
    from strands.types.content import Message
    from strands.types.session import Session, SessionAgent, SessionMessage, SessionType

    from .session_store import DatabaseSessionRepository
    from .team_agent import _conversation_manager

    repo = DatabaseSessionRepository()
    # next_id comes from a read, and only the LOCK makes that safe: without it,
    # two commands derive the same id and one overwrites the other.
    with db.transaction():
        db.name_lock(db.LOCK_SESSION, thread_id)
        # start_model_turn publishes its lease under this lock, so a bridge
        # that is already inside finishes before the turn restores the history.
        if db.query_one(
            "SELECT 1 FROM job_runs WHERE job = ?"
            " AND NULLIF(lease_until, '')::timestamptz > clock_timestamp() LIMIT 1",
            (f"chat-turn:{thread_id}",),
        ):
            return
        # A command holds no lease, so a delete can land while it streams.
        # Without the row, this writes a session that no delete or erasure
        # finds, and FOR SHARE makes a concurrent delete wait. The owner too:
        # another person can claim the id after the delete.
        if not db.query_one(
            "SELECT 1 FROM chat_threads WHERE id = ? AND owner = ? AND kind = 'solo' FOR SHARE",
            (thread_id, owner),
        ):
            return
        messages: list = []
        if repo.read_agent(thread_id, SESSION_AGENT_ID) is None:
            repo.create_session(Session(session_id=thread_id, session_type=SessionType.AGENT))
            repo.create_agent(
                thread_id,
                SessionAgent(
                    agent_id=SESSION_AGENT_ID,
                    state={},
                    conversation_manager_state=_conversation_manager().get_state(),
                ),
            )
        else:
            messages = repo.list_messages(thread_id, SESSION_AGENT_ID)
        next_id = messages[-1].message_id + 1 if messages else 0
        if messages and messages[-1].to_message()["role"] == "user":
            # A failed model call leaves its user turn with no answer, and
            # Bedrock refuses two user messages in a row.
            last = messages[-1]
            target = last.redact_message if last.redact_message is not None else last.message
            target["content"].append({"text": user_text})
            repo.update_message(thread_id, SESSION_AGENT_ID, last)
        else:
            user_msg: Message = {"role": "user", "content": [{"text": user_text}]}
            repo.create_message(
                thread_id, SESSION_AGENT_ID, SessionMessage.from_message(user_msg, next_id)
            )
            next_id += 1
        assistant_msg: Message = {"role": "assistant", "content": [{"text": assistant_text}]}
        repo.create_message(
            thread_id, SESSION_AGENT_ID, SessionMessage.from_message(assistant_msg, next_id)
        )
