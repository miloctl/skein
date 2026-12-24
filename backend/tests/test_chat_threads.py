"""Chat threads: folders, transcripts, rehydration, deletion."""

import pytest


def _read_chat(client, message, thread="t-hist"):
    with client.stream("POST", "/api/chat", json={"thread_id": thread, "message": message}) as resp:
        assert resp.status_code == 200
        return resp.read().decode()


def test_transcript_logged_and_titled(client):
    _read_chat(client, "todo: prep the sprint review deck", thread="th-1")
    chats = client.get("/api/chats").json()
    assert chats[0]["id"] == "th-1"
    assert chats[0]["title"].startswith("todo: prep the sprint review")
    msgs = client.get("/api/chats/th-1/messages").json()
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert "sprint review deck" in msgs[0]["content"]


def test_solo_message_pages_reach_the_full_transcript_and_keep_legacy_shape(client):
    from app import db
    from app.services import chat_threads

    with db.transaction():
        for n in range(1204):
            chat_threads.log_message(
                "long-chat", "tester", "user" if n % 2 == 0 else "assistant", str(n)
            )
    path = "/api/chats/long-chat/messages"
    legacy = client.get(path).json()
    assert len(legacy) == 1000
    assert set(legacy[0]) == {"role", "content", "created_at"}
    assert legacy[0]["content"] == "204"

    response = client.get(f"{path}/page")
    assert response.status_code == 200
    page = response.json()
    assert len(page["messages"]) == 50
    assert [m["content"] for m in page["messages"]] == [str(n) for n in range(1154, 1204)]
    newest = page["messages"]
    cursor = page["next_before"]
    assert cursor == newest[0]["id"]
    # A new turn between pages cannot shift an ID cursor's older boundary.
    chat_threads.log_message("long-chat", "tester", "user", "new turn")
    while cursor is not None:
        response = client.get(f"{path}/page", params={"before": cursor, "limit": 200})
        assert response.status_code == 200
        page = response.json()
        assert 1 <= len(page["messages"]) <= 200
        assert all(m["id"] < cursor for m in page["messages"])
        assert [m["id"] for m in page["messages"]] == sorted(m["id"] for m in page["messages"])
        newest = page["messages"] + newest
        cursor = page["next_before"]
    assert [m["content"] for m in newest] == [str(n) for n in range(1204)]
    assert len({m["id"] for m in newest}) == 1204
    assert client.get(f"{path}/page", params={"before": newest[0]["id"]}).json() == {
        "messages": [],
        "next_before": None,
    }


def test_solo_page_ownership_cursors_and_bounds(client):
    from app.services import chat_threads

    chat_threads.log_message("mine", "tester", "user", "mine")
    chat_threads.log_message("foreign", "other", "user", "foreign")
    mine = client.get("/api/chats/mine/messages/page")
    assert mine.status_code == 200
    foreign = client.get("/api/chats/foreign/messages/page", headers={"X-User": "other"}).json()
    foreign_id = foreign["messages"][0]["id"]
    for cursor in (None, foreign_id, 9223372036854775807):
        params = {} if cursor is None else {"before": cursor}
        hidden = client.get("/api/chats/foreign/messages/page", params=params)
        absent = client.get("/api/chats/absent/messages/page", params=params)
        assert hidden.status_code == absent.status_code == 404
        assert hidden.json() == absent.json()
    invalid_cursor = client.get("/api/chats/mine/messages/page", params={"before": foreign_id})
    missing_cursor = client.get(
        "/api/chats/mine/messages/page", params={"before": 9223372036854775807}
    )
    assert invalid_cursor.status_code == missing_cursor.status_code == 404
    assert invalid_cursor.json() == missing_cursor.json()
    for params in (
        {"limit": 0},
        {"limit": 201},
        {"before": 0},
        {"before": -1},
        {"before": 2**63},
        {"before": "secret-invalid"},
    ):
        refused = client.get("/api/chats/mine/messages/page", params=params)
        assert 400 <= refused.status_code < 500
        assert "secret-invalid" not in refused.text
    chat_threads.claim_thread("empty", "tester")
    assert client.get("/api/chats/empty/messages/page").json() == {
        "messages": [],
        "next_before": None,
    }


def test_persona_chat_titles_without_plumbing(client):
    _read_chat(client, "/as growth-mentor help me plan a learning goal", thread="th-2")
    chats = {c["id"]: c for c in client.get("/api/chats").json()}
    assert chats["th-2"]["title"].startswith("help me plan a learning goal")
    msgs = client.get("/api/chats/th-2/messages").json()
    assert "Growth Mentor" in msgs[1]["content"]  # masthead in the transcript


def test_command_output_is_in_transcript(client):
    _read_chat(client, "/personas", thread="th-3")
    msgs = client.get("/api/chats/th-3/messages").json()
    assert "The bench" in msgs[1]["content"]
    assert "🔧" in msgs[1]["content"]  # tool markers survive rehydration


def test_fb_never_reaches_transcript(client):
    _read_chat(client, "fb: mira - sensitive", thread="th-fb")
    assert all(c["id"] != "th-fb" for c in client.get("/api/chats").json())


def test_folders_rename_and_owner_scoping(client):
    _read_chat(client, "note: folder me", thread="th-4")
    r = client.patch("/api/chats/th-4", json={"folder": "1:1 prep", "title": "Goals chat"}).json()
    assert r["folder"] == "1:1 prep" and r["title"] == "Goals chat"
    # another user cannot see or touch it
    other = client.get("/api/chats", headers={"X-User": "intruder"}).json()
    assert all(c["id"] != "th-4" for c in other)
    # 404, not 400: a lookup miss is not a malformed request, and answering
    # 404 to an intruder also declines to confirm that th-4 exists at all
    assert client.get("/api/chats/th-4/messages", headers={"X-User": "intruder"}).status_code == 404


def test_delete_removes_transcript(client):
    _read_chat(client, "note: delete me soon", thread="th-5")
    assert client.delete("/api/chats/th-5").json()["deleted"] is True
    assert client.get("/api/chats/th-5/messages").status_code == 404


def test_log_message_never_cross_files_on_id_collision(client, fresh_db):
    from app.services import chat_threads

    chat_threads.log_message("shared-id", "alice", "user", "alice's thread")
    chat_threads.log_message("shared-id", "bob", "user", "bob's message")
    msgs = chat_threads.get_messages("shared-id", "alice")
    assert all("bob" not in m["content"] for m in msgs)


def test_delete_removes_both_session_stores_precisely(client, fresh_db, tmp_path):
    """The database rows AND the leftover session files from before sessions
    became rows, persona variants included - and never a thread that merely
    shares the prefix."""
    from strands.types.session import Session, SessionType

    from app import config
    from app.agents.session_store import DatabaseSessionRepository
    from app.services import chat_threads

    chat_threads.log_message("abc", "tester", "user", "mine")
    repo = DatabaseSessionRepository()
    for sid in ("abc", "abc--growth-mentor", "abc2"):
        repo.create_session(Session(session_id=sid, session_type=SessionType.AGENT))
    (config.SESSIONS_DIR / "session_abc").mkdir(parents=True, exist_ok=True)
    (config.SESSIONS_DIR / "session_abc--growth-mentor").mkdir(exist_ok=True)
    (config.SESSIONS_DIR / "session_abc2").mkdir(exist_ok=True)  # different thread
    chat_threads.delete_thread("abc", "tester")
    assert repo.read_session("abc") is None
    assert repo.read_session("abc--growth-mentor") is None
    assert repo.read_session("abc2") is not None  # untouched
    assert not (config.SESSIONS_DIR / "session_abc").exists()
    assert not (config.SESSIONS_DIR / "session_abc--growth-mentor").exists()
    assert (config.SESSIONS_DIR / "session_abc2").exists()  # untouched


def test_folder_snap_is_case_insensitive(client):
    def chat(thread, msg):
        with client.stream("POST", "/api/chat", json={"thread_id": thread, "message": msg}) as resp:
            resp.read()

    chat("f-1", "note: one")
    chat("f-2", "note: two")
    client.patch("/api/chats/f-1", json={"folder": "ops"})
    r = client.patch("/api/chats/f-2", json={"folder": "OPS"}).json()
    assert r["folder"] == "ops"


def test_a_folder_past_the_list_cap_absorbs_its_other_spelling(client, monkeypatch):
    """The list is capped and the match is not. The primary key compares case,
    so a match over the capped list files `Zebra` beside `zebra`."""
    from app.services import chat_threads

    monkeypatch.setattr(chat_threads, "FOLDER_LIMIT", 1)
    for name in ("alpha", "zebra"):
        client.post("/api/chats/folders", json={"name": name})
    assert client.get("/api/chats/folders").json() == ["alpha"]
    assert client.post("/api/chats/folders", json={"name": "Zebra"}).json()["name"] == "zebra"


def test_remember_refuses_fb(client):
    with client.stream(
        "POST", "/api/chat", json={"thread_id": "fbm", "message": "/remember fb: mira struggles"}
    ) as resp:
        out = resp.read().decode()
    assert "private" in out
    assert client.get("/api/memories").json() == []


def test_empty_folders_persist(client):
    client.post("/api/chats/folders", json={"name": "Research"})
    assert "Research" in client.get("/api/chats/folders").json()
    # case-insensitive create returns the existing spelling
    client.post("/api/chats/folders", json={"name": "research"})
    folders = client.get("/api/chats/folders").json()
    assert folders.count("Research") == 1 and "research" not in folders


def test_emptied_folder_survives_and_delete_unfiles(client):
    def chat(thread, msg):
        with client.stream("POST", "/api/chat", json={"thread_id": thread, "message": msg}) as r:
            r.read()

    chat("ef-1", "note: hello")
    client.patch("/api/chats/ef-1", json={"folder": "Keep"})
    client.patch("/api/chats/ef-1", json={"folder": ""})  # emptied
    assert "Keep" in client.get("/api/chats/folders").json()  # survives
    client.patch("/api/chats/ef-1", json={"folder": "Keep"})
    out = client.delete("/api/chats/folders/Keep").json()
    assert out["unfiled"] == 1
    assert "Keep" not in client.get("/api/chats/folders").json()
    chats = {c["id"]: c for c in client.get("/api/chats").json()}
    assert chats["ef-1"]["folder"] == ""


def test_chat_thread_id_sanitized(client):
    with client.stream(
        "POST", "/api/chat", json={"thread_id": "../../etc/passwd", "message": "/help"}
    ) as r:
        assert r.status_code == 200
        assert "Mock agent" in r.read().decode()


def test_mid_stream_error_reaches_sse_and_transcript(client, monkeypatch):
    class ExplodingAgent:
        async def stream_async(self, message):
            yield {"data": "partial "}
            raise RuntimeError("model fell over")

    monkeypatch.setattr("app.routes.chat.build_agent", lambda *a, **k: ExplodingAgent())
    body = client.post("/api/chat", json={"thread_id": "t-err", "message": "hi"}).text
    # the SSE protocol must survive the failure: an error event, then done -
    # a dropped connection here loses the turn with no test failing
    assert '"type": "error"' in body
    assert '"type": "done"' in body
    msgs = client.get("/api/chats/t-err/messages").json()
    assert msgs[-1]["role"] == "assistant"
    assert "partial" in msgs[-1]["content"]
    assert (
        "The agent turn failed (RuntimeError). Ask whoever runs the server to check the"
        " server log. Then try again." in msgs[-1]["content"]
    )
    assert "model fell over" not in msgs[-1]["content"]
    assert "⚠" not in msgs[-1]["content"]


def test_provider_faults_classify_load_and_configuration(client, monkeypatch):
    """An upstream 429 and a bad API key must stop reading identically: one
    says retry, the other says fix the deployment (the main.py error-class
    rule, applied inside the stream). The provider's own message never
    surfaces - it carries request IDs and credential fragments."""

    def exploding(kind):
        class Exploding:
            async def stream_async(self, message):
                raise kind
                yield  # pragma: no cover - makes this an async generator

        return Exploding()

    class RateLimitError(Exception):
        status_code = 429

    monkeypatch.setattr(
        "app.routes.chat.build_agent",
        lambda *a, **k: exploding(RateLimitError("rl-req-123 secret-fragment")),
    )
    body = client.post("/api/chat", json={"thread_id": "t-429", "message": "hi"}).text
    assert "overloaded or unreachable" in body
    assert "send the message again" in body
    assert "rl-req-123" not in body

    class AuthenticationError(Exception):
        status_code = 401

    monkeypatch.setattr(
        "app.routes.chat.build_agent",
        lambda *a, **k: exploding(AuthenticationError("sk-live-abc")),
    )
    body = client.post("/api/chat", json={"thread_id": "t-401", "message": "hi"}).text
    assert "refused this deployment's configuration" in body
    assert "check the provider credentials" in body
    assert "sk-live-abc" not in body


def test_attachments_and_agent_build_share_one_model_snapshot(client, monkeypatch):
    seen = {}

    def attachments(message, ids, user, model_id="", thread_id=""):
        seen["attachments"] = model_id
        return message, []

    class Quiet:
        async def stream_async(self, message):
            yield {"data": "ok"}

    def build(*args, **kwargs):
        seen["agent"] = kwargs["resolved_model"]
        return Quiet()

    monkeypatch.setattr("app.routes.chat.model_in_force", lambda _persona="": "one-snapshot")
    monkeypatch.setattr("app.routes.chat._attachment_prompt", attachments)
    monkeypatch.setattr("app.routes.chat.build_agent", build)
    response = client.post("/api/chat", json={"thread_id": "t-model-snapshot", "message": "hi"})
    assert response.status_code == 200
    assert seen == {"attachments": "one-snapshot", "agent": "one-snapshot"}


def test_direct_turn_freezes_the_team_model_through_stream_and_title(client, monkeypatch):
    from app.agents import team_agent
    from app.routes import chat as chat_route

    current = {"model": "old-pick"}
    seen = {}
    monkeypatch.setattr(team_agent, "_picked_model", lambda: current["model"])

    class Quiet:
        async def stream_async(self, message):
            seen["stream"] = team_agent.model_in_force()
            yield {"data": "ok"}

    def build(*_args, **kwargs):
        seen["agent"] = kwargs["resolved_model"]
        current["model"] = "new-pick"
        return Quiet()

    def title():
        seen["title"] = team_agent.model_in_force()
        return None

    monkeypatch.setattr(chat_route, "build_agent", build)
    monkeypatch.setattr(chat_route, "build_titler", title)

    response = client.post("/api/chat", json={"thread_id": "t-frozen", "message": "hi"})
    assert response.status_code == 200
    assert seen == {"agent": "old-pick", "stream": "old-pick", "title": "old-pick"}


def test_a_persona_keeps_its_model_while_nested_builds_use_the_frozen_team_model(
    client, monkeypatch
):
    from app.agents import team_agent
    from app.routes import chat as chat_route

    current = {"model": "old-pick"}
    seen = {}
    monkeypatch.setattr(team_agent, "_picked_model", lambda: current["model"])
    monkeypatch.setattr(
        chat_route.personas,
        "behavior",
        lambda _slug: {"model": "persona-model", "temperature": None, "tools": None},
    )

    class Quiet:
        async def stream_async(self, message):
            seen["nested"] = team_agent.model_in_force()
            yield {"data": "ok"}

    def build(*_args, **kwargs):
        seen["agent"] = kwargs["resolved_model"]
        current["model"] = "new-pick"
        return Quiet()

    def title():
        seen["title"] = team_agent.model_in_force()
        return None

    def attachments(message, ids, user, model_id="", thread_id=""):
        seen["attachments"] = model_id
        return message, []

    monkeypatch.setattr(chat_route, "_attachment_prompt", attachments)
    monkeypatch.setattr(chat_route, "build_agent", build)
    monkeypatch.setattr(chat_route, "build_titler", title)

    response = client.post(
        "/api/chat",
        json={"thread_id": "t-persona-frozen", "message": "/as growth-mentor hi"},
    )
    assert response.status_code == 200
    assert seen == {
        "attachments": "persona-model",
        "agent": "persona-model",
        "nested": "old-pick",
        "title": "old-pick",
    }


def test_agent_construction_failure_streams_an_error(client, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr("app.routes.chat.build_agent", boom)
    body = client.post("/api/chat", json={"thread_id": "t-err2", "message": "hi"}).text
    assert '"type": "error"' in body
    assert '"type": "done"' in body
    assert "The agent turn failed (RuntimeError)." in body
    assert "provider exploded" not in body
    messages = client.get("/api/chats/t-err2/messages").json()
    assert "The agent turn failed (RuntimeError)." in messages[-1]["content"]
    assert "provider exploded" not in messages[-1]["content"]
    assert "⚠" not in messages[-1]["content"]


def test_agent_construction_failure_keeps_attachment_names(client, monkeypatch):
    import io

    uploaded = client.post(
        "/api/files",
        files={"file": ("failure-notes.md", io.BytesIO(b"notes"), "text/plain")},
    )
    assert uploaded.status_code == 200

    def boom(*_args, **_kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr("app.routes.chat.build_agent", boom)
    response = client.post(
        "/api/chat",
        json={
            "thread_id": "t-attachment-build-error",
            "message": "read this",
            "attachments": [uploaded.json()["id"]],
        },
    )
    assert response.status_code == 200
    messages = client.get("/api/chats/t-attachment-build-error/messages").json()
    assert "1 file attached: failure-notes.md" in messages[0]["content"]


def test_a_provider_error_reaches_the_ui_as_a_class_name_not_a_body(client, monkeypatch):
    """A provider SDK error carries its raw HTTP body - request ids, key
    prefixes - and the SSE error line is served to the chat window and
    written into the saved transcript. Only the class name may travel; the
    full detail belongs to the server log."""

    class ExplodingAgent:
        async def stream_async(self, message):
            yield {"data": "partial "}
            raise RuntimeError("401: api key sk-SECRET-abc123, request id req_deadbeef")

    monkeypatch.setattr("app.routes.chat.build_agent", lambda *a, **k: ExplodingAgent())
    body = client.post("/api/chat", json={"thread_id": "t-leak", "message": "hi"}).text
    assert "sk-SECRET-abc123" not in body
    assert "req_deadbeef" not in body
    assert "RuntimeError" in body
    msgs = client.get("/api/chats/t-leak/messages").json()
    assert "sk-SECRET-abc123" not in msgs[-1]["content"]


def test_chat_refuses_another_owners_thread(client):
    """The transcript write already refused a cross-file, but silently and
    only AFTER build_agent had restored the model-side conversation - the
    stream carried the other person's history while their sidebar showed
    nothing. The claim runs first, and a miss is a 404."""
    _read_chat(client, "note: mine alone", thread="th-own")
    resp = client.post(
        "/api/chat",
        json={"thread_id": "th-own", "message": "what were we discussing?"},
        headers={"X-User": "intruder"},
    )
    assert resp.status_code == 404
    # and the refusal did not file the intruder a thread of that name
    theirs = client.get("/api/chats", headers={"X-User": "intruder"}).json()
    assert theirs == []


def test_a_persona_session_id_cannot_be_typed(client):
    """The ownership claim guards thread ROWS, and a persona session id names
    none - `th-p--growth-mentor` was the session of whoever owned `th-p`, and
    it sanitized clean, so the claim waved it through to build_agent. The
    separator now sits outside _THREAD_ID's charset, which is the whole
    guarantee: routes/chat.py strips it from anything a caller sends."""
    import re

    from app.services.chat_threads import _THREAD_ID, PERSONA_SEP, persona_session_id

    minted = persona_session_id("th-p", "growth-mentor")
    assert not _THREAD_ID.fullmatch(minted)
    assert re.sub(r"[^A-Za-z0-9_-]", "", minted) != minted

    # `--` is just characters in a thread id: an intruder sending it gets a
    # thread of their own by that literal name, reaching no session but theirs
    _read_chat(client, "/as growth-mentor plan my week", thread="th-p")
    resp = client.post(
        "/api/chat",
        json={"thread_id": "th-p--growth-mentor", "message": "continue"},
        headers={"X-User": "intruder"},
    )
    assert resp.status_code == 200
    theirs = [c["id"] for c in client.get("/api/chats", headers={"X-User": "intruder"}).json()]
    assert theirs == ["th-p--growth-mentor"]
    assert PERSONA_SEP not in "th-p--growth-mentor"


def test_the_unnamed_thread_cannot_be_squatted(client):
    """default_thread_id hashes a name every caller can read off the roster,
    and the claim is first-come. One POST to a teammate's computed id took
    their unnamed thread for good: every later message of theirs answered
    404, and they could not delete it to take it back."""
    from app.services.chat_threads import default_thread_id

    victim = default_thread_id("tester")
    squat = client.post(
        "/api/chat", json={"thread_id": victim, "message": "mine now"}, headers={"X-User": "thief"}
    )
    assert squat.status_code == 404
    # the rightful owner still lands on it
    client.post("/api/chat", json={"message": "hello"}).read()
    assert [c["id"] for c in client.get("/api/chats").json()] == [victim]


def test_an_unnamed_thread_is_one_per_person(client):
    """The ChatRequest default made an omitted thread id and an explicit
    'default' the same row for everyone, so every scripted caller restored
    the same model session."""
    client.post("/api/chat", json={"message": "note: no thread id"}).read()
    client.post(
        "/api/chat", json={"message": "note: also none"}, headers={"X-User": "other"}
    ).read()
    mine = [c["id"] for c in client.get("/api/chats").json()]
    theirs = [c["id"] for c in client.get("/api/chats", headers={"X-User": "other"}).json()]
    # Asserted as PROPERTIES, not against default_thread_id: comparing the
    # route's output to the very function the route calls moves both sides
    # together, so it cannot fail on a change to how the id is derived.
    assert len(mine) == 1 and len(theirs) == 1
    assert mine != theirs, "one shared row would restore one model session for everyone"
    # and neither is 'default': an omitted thread id must not land on a name
    # any caller can also send
    assert "default" not in (mine[0], theirs[0])
    # each caller's own id is stable across requests
    assert [c["id"] for c in client.get("/api/chats").json()] == mine


def test_a_folder_differing_only_in_accent_case_is_the_same_folder(client):
    """_snap_folder folds with users.fold, so a non-ASCII name differing only
    in case reuses the existing folder - that duplicate is what it exists to
    stop."""
    from app.services import chat_threads

    chat_threads.create_folder("ava", "Été")
    chat_threads.create_folder("ava", "été")
    folders = chat_threads.list_folders("ava")
    assert folders.count("Été") + folders.count("été") == 1, folders


def test_a_held_turn_answers_with_its_own_sentence(client, fresh_db):
    """A turn still running is not a busy database. The generic 503 sent the
    reader to wait for a database that was fine, while the provider hang
    holding the turn was the thing to stop."""
    from app.services import chat_threads

    chat_threads.claim_thread("t-held", "tester")
    chat_threads.start_model_turn("t-held", "tester")
    response = client.post("/api/chat", json={"thread_id": "t-held", "message": "again"})
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert response.json()["detail"] == (
        "The model session is in use. Wait for the current turn to finish."
    )


def _stop_a_turn(client, thread: str, message: str, seen: bytes) -> None:
    """Send one chat turn and disconnect when `seen` was sent. With b"", the
    client is gone as soon as it sent the request. The test client cannot stop
    a stream."""
    import json

    import anyio

    body = json.dumps({"thread_id": thread, "message": message}).encode()
    inbox = [{"type": "http.request", "body": body, "more_body": False}]
    stopped = anyio.Event()

    async def receive():
        if inbox:
            return inbox.pop(0)
        if seen:
            await stopped.wait()
        return {"type": "http.disconnect"}

    async def send(frame):
        if seen and seen in frame.get("body", b""):
            stopped.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/chat",
        "raw_path": b"/api/chat",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-user", b"tester"),
            (b"host", b"testserver"),
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
    }
    client.portal.call(client.app, scope, receive, send)


def test_a_disconnect_before_the_first_frame_releases_the_turn(client, fresh_db):
    """The turn lock stayed held until its lease ran out, and every resend in
    that time got a 503."""
    from app.services import chat_threads

    _stop_a_turn(client, "t-drop", "hello", b"")
    assert not chat_threads.model_turn_active("t-drop")
    assert (
        client.post("/api/chat", json={"thread_id": "t-drop", "message": "again"}).status_code
        == 200
    )


def test_a_stream_that_never_starts_releases_the_turn(client, monkeypatch):
    """A client can leave while the agent is built. The generator then never
    starts, and no finally in it runs."""
    from app.routes import chat as chat_route
    from app.services import chat_threads

    real, unstarted = chat_route.StreamingResponse, []

    def never_starts(frames, **kwargs):
        unstarted.append(frames)
        return real(iter(()), **kwargs)

    monkeypatch.setattr(chat_route, "StreamingResponse", never_starts)
    client.post("/api/chat", json={"thread_id": "t-unstarted", "message": "hello"})
    assert unstarted and not chat_threads.model_turn_active("t-unstarted")


@pytest.mark.parametrize("message", ["hello", "/briefing"], ids=["agent", "command"])
def test_a_stopped_answer_is_saved_and_the_next_message_is_accepted(client, monkeypatch, message):
    import asyncio

    from app.agents import commands
    from app.routes import chat as chat_route

    async def half_an_answer(*_args):
        yield {"data": "the first half"}
        await asyncio.sleep(60)

    class Slow:
        stream_async = staticmethod(half_an_answer)

    spent = []
    monkeypatch.setattr(chat_route, "build_agent", lambda *a, **k: Slow())
    monkeypatch.setattr(chat_route, "record_agent_spend", lambda *a, **k: spent.append(a[1]))
    if message.startswith("/"):
        monkeypatch.setattr(commands, "dispatch", lambda *a, **k: half_an_answer())
    _stop_a_turn(client, "t-stop", message, b"the first half")
    monkeypatch.undo()
    saved = client.get("/api/chats/t-stop/messages").json()
    assert [(row["role"], row["content"]) for row in saved] == [
        ("user", message),
        ("assistant", "the first half"),
    ]
    assert spent == ([] if message.startswith("/") else ["t-stop"])
    again = client.post("/api/chat", json={"thread_id": "t-stop", "message": "/help"})
    assert again.status_code == 200


def test_a_chat_cannot_be_deleted_while_a_turn_answers_it(client, fresh_db):
    """The turn closes by logging its reply, which recreated the deleted
    thread with one orphan message."""
    from app.services import chat_threads

    chat_threads.claim_thread("t-busy", "tester")
    chat_threads.log_message("t-busy", "tester", "user", "hello")
    key = chat_threads.start_model_turn("t-busy", "tester")
    assert client.delete("/api/chats/t-busy").status_code == 409
    chat_threads.finish_model_turn("t-busy", key)
    assert client.delete("/api/chats/t-busy").status_code == 200


def test_a_turn_on_a_deleted_chat_is_refused(fresh_db):
    """The route claims the chat, then the turn. A delete between the two
    leaves a turn that writes a session with no chat, and delete, retention
    and erasure all find a session through its chat."""
    from app.services import chat_threads

    chat_threads.claim_thread("t-gone", "tester")
    chat_threads.delete_thread("t-gone", "tester")
    for session in ("t-gone", chat_threads.persona_session_id("t-gone", "growth-mentor")):
        with pytest.raises(fresh_db.NotFound):
            chat_threads.start_model_turn(session, "tester")
    assert fresh_db.query("SELECT 1 FROM job_runs WHERE job LIKE 'chat-turn:%'") == []


def test_a_turn_does_not_run_in_a_chat_that_somebody_else_took(fresh_db, monkeypatch):
    """The id is free after a delete. A turn or a command that started before
    it restores the next owner's conversation, and writes into it."""
    from app import config
    from app.agents import session_log
    from app.services import chat_threads

    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(config, "MODEL_PROVIDER_ERROR", "")
    chat_threads.claim_thread("t-reuse", "tester")
    chat_threads.delete_thread("t-reuse", "tester")
    chat_threads.claim_thread("t-reuse", "ava")
    with pytest.raises(fresh_db.NotFound):
        chat_threads.start_model_turn("t-reuse", "tester")
    session_log.log_exchange("t-reuse", "tester", "/help", "here is help")
    assert fresh_db.query("SELECT 1 FROM sessions WHERE session_id = 't-reuse'") == []


def test_a_delete_waits_for_a_turn_that_is_starting(fresh_db):
    """The delete reads the leases, then deletes. Without the hold it does not
    see a lease that commits in between, and removes the chat under the turn."""
    from concurrent.futures import ThreadPoolExecutor, wait

    from app.services import chat_threads

    chat_threads.claim_thread("t-race", "tester")
    with ThreadPoolExecutor(1) as pool:
        with fresh_db.transaction():
            chat_threads.start_model_turn("t-race", "tester")
            delete = pool.submit(chat_threads.delete_thread, "t-race", "tester")
            assert not wait([delete], timeout=1).done
        with pytest.raises(fresh_db.Conflict):
            delete.result(10)
    assert fresh_db.query("SELECT 1 FROM chat_threads WHERE id = 't-race'")


def test_a_second_delete_stops_when_the_first_one_wins(fresh_db, monkeypatch):
    """The second delete reads the chat, then waits for the first. If it goes
    on with no row held, it removes a chat that claimed the id since, under a
    turn whose lease it did not see, or under another owner."""
    from app.services import chat_threads

    chat_threads.claim_thread("t-twice", "someone-else")
    monkeypatch.setattr(chat_threads, "_own", lambda *_: {})
    with pytest.raises(fresh_db.NotFound):
        chat_threads.delete_thread("t-twice", "tester")
    assert fresh_db.query("SELECT 1 FROM chat_threads WHERE id = 't-twice'")


def test_a_reply_that_meets_a_delete_is_dropped(fresh_db):
    """The reply reads the chat, then inserts its message. A delete between
    the two failed the insert on its foreign key."""
    from concurrent.futures import ThreadPoolExecutor, wait

    from app.services import chat_threads

    chat_threads.claim_thread("t-late", "tester")
    with ThreadPoolExecutor(1) as pool:
        with fresh_db.transaction():
            fresh_db.query("SELECT 1 FROM chat_threads WHERE id = 't-late' FOR UPDATE")
            reply = pool.submit(chat_threads.log_message, "t-late", "tester", "assistant", "hi")
            assert not wait([reply], timeout=1).done
            chat_threads.remove_thread("t-late")
        reply.result(10)
    assert fresh_db.query("SELECT 1 FROM chat_messages WHERE thread_id = 't-late'") == []


def test_a_chat_cannot_be_deleted_while_a_specialist_answers_it(client, fresh_db):
    """A persona turn leases `<thread>:<slug>`, not the thread itself."""
    from app.services import chat_threads

    chat_threads.claim_thread("t-as", "tester")
    session = chat_threads.persona_session_id("t-as", "growth-mentor")
    key = chat_threads.start_model_turn(session, "tester")
    assert client.delete("/api/chats/t-as").status_code == 409
    chat_threads.finish_model_turn(session, key)
    assert client.delete("/api/chats/t-as").status_code == 200


def test_deleting_a_chat_takes_its_flock_traces(client, fresh_db):
    """A trace names the person and what each member spent, and
    GET /api/flocks/traces serves it without a look at the chat."""
    from app.services import chat_threads, flocks

    for thread in ("t-flock", "t-other"):
        chat_threads.claim_thread(thread, "tester")
        flocks.record_trace(thread, "tester", "delivery", [])
    assert client.delete("/api/chats/t-flock").status_code == 200
    assert [t["thread_id"] for t in client.get("/api/flocks/traces").json()] == ["t-other"]


def test_a_late_flock_leaves_no_trace_of_a_deleted_chat(client, fresh_db):
    """A flock holds no turn lease, so its chat can go while the members
    answer. Another person can then claim the id."""
    from app.services import chat_threads, flocks

    chat_threads.claim_thread("t-flock", "tester")
    assert client.delete("/api/chats/t-flock").status_code == 200
    flocks.record_trace("t-flock", "tester", "delivery", [])
    chat_threads.claim_thread("t-flock", "mallory")
    flocks.record_trace("t-flock", "tester", "delivery", [])
    assert fresh_db.query("SELECT id FROM flock_traces") == []


def test_a_late_reply_does_not_recreate_a_deleted_chat(client, fresh_db):
    """Flock and command turns hold no turn lease, so the reply they log after
    a delete must not bring the chat back."""
    from app.services import chat_threads

    chat_threads.claim_thread("t-late", "tester")
    chat_threads.log_message("t-late", "tester", "user", "hello")
    assert client.delete("/api/chats/t-late").status_code == 200
    chat_threads.log_message("t-late", "tester", "assistant", "the reply")
    assert fresh_db.query_one("SELECT id FROM chat_threads WHERE id = 't-late'") is None
    assert fresh_db.query("SELECT id FROM chat_messages WHERE thread_id = 't-late'") == []


def test_a_refused_persona_command_cannot_squat_a_teammates_default_chat(client, fresh_db):
    """The /as and /flock refusals logged the exchange before claim_thread, so
    one POST to a teammate's derived default id took it for good."""
    from app.services import chat_threads

    theirs = chat_threads.default_thread_id("tester")
    r = client.post(
        "/api/chat", json={"thread_id": theirs, "message": "/as"}, headers={"X-User": "mallory"}
    )
    assert r.status_code == 404
    assert fresh_db.query_one("SELECT id FROM chat_threads WHERE id = ?", (theirs,)) is None


def test_a_refused_persona_command_never_stores_a_private_line(client, fresh_db):
    for message in ("/as nosuch fb: mira - ZZPRIVATEZZ", "/flock nosuch fb: mira - ZZPRIVATEZZ"):
        with client.stream(
            "POST", "/api/chat", json={"thread_id": "t-fb", "message": message}
        ) as r:
            assert r.status_code == 200
            r.read()
    assert fresh_db.query("SELECT id FROM chat_messages WHERE content LIKE '%ZZPRIVATEZZ%'") == []


def test_claiming_someone_elses_chat_repeats_nothing_back(client):
    """An error response never echoes the rejected value (CLAUDE.md). The
    refusal named the thread id and the caller, the same sentence as for an
    absent chat but with the caller's own input in it."""
    assert (
        client.post(
            "/api/chat",
            json={"thread_id": "ava-plans", "message": "/help"},
            headers={"X-User": "ava"},
        ).status_code
        == 200
    )
    refused = client.post(
        "/api/chat", json={"thread_id": "ava-plans", "message": "/help"}, headers={"X-User": "bo"}
    )
    assert refused.status_code == 404
    assert refused.json()["detail"] == "No chat was found."


def test_deleting_a_chat_takes_its_sessions_and_no_other_chat_s(client):
    """`--` is inside the thread-id charset, so a LIKE on `abc--` deleted the
    session of another person's chat named `abc--x`, and one on `run:` the
    unattended run's sessions when a chat named `run` went."""
    from strands.types.session import Session, SessionType

    from app import db
    from app.agents.session_store import DatabaseSessionRepository, delete_thread_sessions
    from app.services import chat_threads

    repo = DatabaseSessionRepository()
    chat_threads.claim_thread("abc--x", "bo")
    for session_id in ("abc", "abc:scout", "abc--scout", "abc--x", "run:scout:2026-09-01"):
        repo.create_session(Session(session_id=session_id, session_type=SessionType.AGENT))
    delete_thread_sessions("abc")
    delete_thread_sessions("run")
    left = {r["session_id"] for r in db.query("SELECT session_id FROM sessions")}
    assert left == {"abc--x", "run:scout:2026-09-01"}


def test_a_bridge_after_a_delete_writes_no_session_and_a_claim_starts_empty(
    client, fresh_db, monkeypatch
):
    """A command turn holds no turn lease, so a delete can land while its
    stream is open. The bridge then wrote a session no thread owned, which
    delete, retention and erasure all miss, and the next claim of the id
    replayed it into the claimant's turn."""
    from strands.types.session import Session, SessionType

    from app import config
    from app.agents import session_log
    from app.agents.session_store import DatabaseSessionRepository
    from app.services import chat_threads

    monkeypatch.setattr(config, "EFFECTIVE_PROVIDER", "ollama")
    monkeypatch.setattr(config, "MODEL_PROVIDER_ERROR", "")
    chat_threads.claim_thread("t-gone", "tester")
    chat_threads.delete_thread("t-gone", "tester")
    session_log.log_exchange("t-gone", "tester", "/help", "here is help")
    assert fresh_db.query("SELECT 1 FROM sessions WHERE session_id = 't-gone'") == []

    repo = DatabaseSessionRepository()
    repo.create_session(Session(session_id="t-orphan", session_type=SessionType.AGENT))
    assert fresh_db.query("SELECT 1 FROM sessions WHERE session_id = 't-orphan'")
    chat_threads.claim_thread("t-orphan", "tester")
    assert fresh_db.query("SELECT 1 FROM sessions WHERE session_id = 't-orphan'") == []
    # an existing claim keeps its history
    session_log.log_exchange("t-orphan", "tester", "/help", "again")
    chat_threads.claim_thread("t-orphan", "tester")
    assert fresh_db.query("SELECT 1 FROM sessions WHERE session_id = 't-orphan'")


def test_a_title_or_folder_past_the_limit_is_refused_not_cut(client):
    client.post("/api/chat", json={"thread_id": "caps", "message": "/help"})
    for body in ({"title": "x" * 61}, {"folder": "x" * 41}):
        assert client.patch("/api/chats/caps", json=body).status_code == 422
    fits = {"title": "x" * 60, "folder": "y" * 40}
    saved = client.patch("/api/chats/caps", json=fits).json()
    assert (saved["title"], saved["folder"]) == (fits["title"], fits["folder"])


@pytest.mark.parametrize("message", ["/as growth-mentor hello", "hello"])
def test_a_reader_who_left_loses_no_answer_and_holds_no_lock(client, monkeypatch, message):
    """An abandoned stream is closed from another task. There, a reset of a
    context variable raises, and the first frame of a persona turn is sent
    before the try that saves the answer."""
    import asyncio

    from app.routes import chat as chat_route
    from app.services import chat_threads

    class Says:
        event_loop_metrics = None

        async def stream_async(self, _message):
            yield {"data": "the first half"}
            yield {"data": "the second half"}

    streams = []
    real = chat_route.StreamingResponse

    def keep(frames, **_kwargs):
        streams.append(frames)
        return real(iter(()), media_type="text/event-stream")

    monkeypatch.setattr(chat_route, "build_agent", lambda *a, **k: Says())
    monkeypatch.setattr(chat_route, "StreamingResponse", keep)
    client.post("/api/chat", json={"thread_id": "t-left", "message": message})

    async def leave():
        frame = await streams[0].__anext__()
        await asyncio.create_task(streams[0].aclose())
        return frame

    persona = message.startswith("/as")
    session = chat_threads.persona_session_id("t-left", "growth-mentor") if persona else "t-left"
    assert chat_threads.model_turn_active(session)
    frame = client.portal.call(leave)
    assert not chat_threads.model_turn_active(session)
    saved = client.get("/api/chats/t-left/messages").json()
    if persona:
        assert '"type": "masthead"' in frame
    else:
        assert [row["content"] for row in saved] == ["hello", "the first half"]


def test_a_question_for_a_teammate_is_filed_from_chat(client):
    """Finding the teammate reads the roster, which must be off the event loop
    (conftest.py checks that)."""
    from app import db
    from app.services import users

    users.ensure_user("mira")
    _read_chat(client, "q: mira - is it ready?")
    rows = db.query("SELECT question, assigned_to FROM questions")
    assert rows == [{"question": "is it ready?", "assigned_to": "mira"}]


def test_a_turn_that_ends_normally_uses_no_exception_of_the_event_loop(client, _loop_queries):
    """conftest.py excuses the close and the release of a STOPPED stream. A
    normal turn on them holds every open chat for its writes."""
    _loop_queries.excused.clear()
    for message in ("hello", "/flock engineering assess this", "/delta"):
        assert '"type": "done"' in _read_chat(client, message)
    assert _loop_queries.excused == []
