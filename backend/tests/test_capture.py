"""Quick capture: prefix precedence over content heuristics, the grammar each
prefix parses, and the mock agent's capture acknowledgement."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest


def test_a_repeated_capture_key_files_nothing_twice(client):
    """D5: the CLI outbox re-sends a capture the server already accepted when
    a crash lands between the accept and the outbox rewrite."""
    body = {"text": "todo: ship the API", "capture_key": "abc123"}
    first = client.post("/api/capture", json=body).json()
    assert first["kind"] == "task"
    replay = client.post("/api/capture", json=body).json()
    assert replay == {"kind": "duplicate", "capture_key": "abc123"}
    assert len(client.get("/api/tasks").json()) == 1

    fresh = client.post(
        "/api/capture", json={"text": "todo: ship the docs", "capture_key": "def456"}
    ).json()
    assert fresh["kind"] == "task"
    assert len(client.get("/api/tasks").json()) == 2


def test_concurrent_replays_file_once(client, monkeypatch):
    from app.services import capture

    barrier = threading.Barrier(2)
    original = capture.db.claim_job

    def overlap(job, run_key):
        barrier.wait(timeout=3)
        return original(job, run_key)

    monkeypatch.setattr(capture.db, "claim_job", overlap)
    body = {"text": "todo: one concurrent row", "capture_key": "same-key"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _index: client.post("/api/capture", json=body), range(2)))
    payloads = [response.json() for response in responses]
    assert sorted(row["kind"] for row in payloads) == ["duplicate", "task"]
    assert len(client.get("/api/tasks").json()) == 1


def test_capture_keys_are_scoped_per_user(client):
    body = {"text": "todo: same token", "capture_key": "shared-token"}
    for user in ("mira", "ava"):
        assert (
            client.post("/api/capture", json=body, headers={"X-User": user}).json()["kind"]
            == "task"
        )
    assert len(client.get("/api/tasks").json()) == 2


def test_a_refused_capture_does_not_burn_its_key(client):
    """The claim row and the capture commit or roll back together, so a retry
    of a failed capture files normally."""
    body = {"text": "", "capture_key": "retry01"}
    assert client.post("/api/capture", json=body).status_code == 400
    body["text"] = "todo: the retry files"
    assert client.post("/api/capture", json=body).json()["kind"] == "task"


def test_a_capture_without_a_key_still_files(client):
    """Older CLIs and the web composer send no key - at-least-once stays."""
    for _ in range(2):
        assert client.post("/api/capture", json={"text": "note: same twice"}).status_code == 200
    assert len(client.get("/api/notes").json()) == 2


@pytest.mark.parametrize(
    "text",
    [
        "todo:",
        "q:",
        "blocked:",
        "blocked on",
        "decision:",
        "promised:",
        "awaiting:",
        "req:",
        "note:",
    ],
)
def test_explicit_capture_prefix_needs_a_body(client, fresh_db, text):
    from app.services import capture

    with pytest.raises(ValueError, match="Add text after the prefix"):
        capture.plan(text, actor="tester")

    response = client.post("/api/capture", json={"text": text})
    assert response.status_code == 400
    assert text not in response.text
    assert fresh_db.query_one("SELECT 1 FROM activity WHERE action = 'capture'") is None


def test_q_capture_assigns_known_user(client):
    client.post("/api/users/growth-interests", json={"interests": "x"}, headers={"X-User": "mira"})
    r = client.post("/api/capture", json={"text": "q: mira - where do the traces land?"})
    assert r.status_code == 200
    q = client.get("/api/questions").json()[0]
    assert q["assigned_to"] == "mira"
    assert q["question"] == "where do the traces land?"


def test_a_question_to_a_teammate_is_not_made_public_against_the_writers_choice(client):
    """With no tier sent, the question goes to the roster, because the
    teammate must read it. A tier that was sent is refused, not changed."""
    from conftest import _strong

    client.post("/api/users/growth-interests", json={"interests": "x"}, headers={"X-User": "mira"})
    headers, text = _strong(client), "q: mira - where do the traces land?"
    sent = client.post(
        "/api/capture", json={"text": text, "visibility": "private"}, headers=headers
    )
    assert sent.status_code == 400
    assert client.get("/api/questions", headers=headers).json() == []
    assert client.post("/api/capture", json={"text": text}, headers=headers).status_code == 200
    assert client.get("/api/questions", headers=headers).json()[0]["visibility"] == "workspace"


def test_q_capture_unknown_name_stays_text(client):
    r = client.post("/api/capture", json={"text": "q: zorblatt - is this a person?"})
    assert r.status_code == 200
    q = client.get("/api/questions").json()[0]
    assert q["assigned_to"] == ""
    assert "zorblatt" in q["question"]


def test_decision_capture_parses_review_by(client):
    client.post("/api/capture", json={"text": "decision: SVG only - review by 2026-10-01"})
    d = client.get("/api/decisions").json()[0]
    assert d["review_by"] == "2026-10-01"
    assert "review by" not in d["title"]


@pytest.mark.parametrize(
    "text,kind",
    [
        ("req: blocked on vendor sandbox", "request"),  # the live bug: prefix beats heuristic
        ("request: new dashboards", "request"),
        ("todo: fix login?", "task"),  # explicit prefix beats trailing "?"
        ("blocked: waiting on legal", "blocker"),
        ("note: we decided to punt", "note"),  # prefix beats decision heuristic
        ("q: blocked on CI", "question"),
        ("is prod ok?", "question"),  # bare trailing "?" still classifies
    ],
)
def test_capture_prefix_beats_content_heuristics(text, kind):
    from app.services import capture

    assert capture.classify(text) == kind


def test_capture_req_blocked_on_routes_to_intake_not_blockers(client):
    out = client.post("/api/capture", json={"text": "req: blocked on vendor sandbox"}).json()
    assert out["kind"] == "request"
    reqs = client.get("/api/intake").json()
    assert any(r["title"] == "blocked on vendor sandbox" for r in reqs)
    assert client.get("/api/blockers").json() == []


def test_human_task_capture_returns_to_my_day(client):
    out = client.post("/api/capture", json={"text": "todo: write the release note"}).json()

    task = client.get(f"/api/tasks/{out['id']}").json()
    assert task["assignee"] == "tester"
    assert out["id"] in {
        row["id"] for row in client.get("/api/briefing").json()["your_work"]["tasks"]
    }


def test_agent_task_capture_stays_unassigned(fresh_db):
    from app.services import capture

    kind, entity, payload = capture.plan("todo: inspect the queue", actor="scout", origin="agent")
    assert (kind, entity, payload["assignee"]) == ("task", "task", "")

    out = capture.capture("todo: inspect the queue", actor="scout", origin="agent")
    task = fresh_db.query_row("SELECT assignee FROM tasks WHERE id = ?", (out["id"],))
    assert task["assignee"] == ""


def test_mock_agent_promise_capture_ack(client):
    out = client.post("/api/chat", json={"thread_id": "t", "message": "promised: report to legal"})
    assert "error" not in out.text.lower() or "Promise" in out.text
    rows = client.get("/api/promises").json()
    assert len(rows) == 1
    assert "report to legal" in rows[0]["promise"]


def test_a_strong_requesters_mock_line_is_theirs_alone(client, fresh_db):
    """Under the keyless mock provider every freeform line became a workspace
    note the whole roster read; the REST capture default is "only you" for a
    strong caller, and the mock path takes the same one."""
    from conftest import _strong

    client.post(
        "/api/chat",
        json={"thread_id": "t-strong", "message": "todo: file the claim"},
        headers=_strong(client, "ava"),
    )
    client.post(
        "/api/chat",
        json={"thread_id": "t-weak", "message": "todo: file the other claim"},
        headers={"X-User": "bo"},
    )
    tiers = {
        r["title"]: r["visibility"] for r in fresh_db.query("SELECT title, visibility FROM tasks")
    }
    assert tiers == {"file the claim": "private", "file the other claim": "workspace"}


@pytest.mark.parametrize("split", ["split_by_date", "split_review_by"])
def test_a_long_run_of_separators_does_not_hold_the_server(split):
    """A pasted line can be 64 KB. With a match tried at each separator, the
    time grows with the square of the length, to about 40 seconds."""
    import time

    from app.services import capture

    started = time.perf_counter()
    assert getattr(capture, split)("a" + ", " * 8000 + "x")[0] == ""
    assert time.perf_counter() - started < 0.5


def test_a_question_typed_to_the_mock_agent_is_asked_by_the_person(client, fresh_db, monkeypatch):
    """The gate decides on the agent. The words are the person's, so the
    proposal and the notice that follows it must not name the agent. The write
    runs off the event loop, which carries every open chat stream."""
    import json
    import threading

    from app import config
    from app.agents import mock_agent

    threads: dict[str, int] = {}
    real_gate, real_dispatch = mock_agent.gated_write, mock_agent.commands.dispatch

    def gate(*args, **kwargs):
        threads["gate"] = threading.get_ident()
        return real_gate(*args, **kwargs)

    def dispatch(*args, **kwargs):
        threads["loop"] = threading.get_ident()
        return real_dispatch(*args, **kwargs)

    monkeypatch.setattr(config, "AGENT_REVIEW", True)
    monkeypatch.setattr(mock_agent, "gated_write", gate)
    monkeypatch.setattr(mock_agent.commands, "dispatch", dispatch)
    client.post("/api/chat", json={"thread_id": "t", "message": "q: is staging up?"})
    row = fresh_db.query_one("SELECT payload, proposed_by FROM pending_changes")
    assert json.loads(row["payload"])["asked_by"] == "tester"
    assert row["proposed_by"] == "agent"
    assert threads["gate"] != threads["loop"]


def _friday(day):
    """The Friday on or after this team day."""
    from datetime import timedelta

    return (day + timedelta(days=(4 - day.weekday()) % 7)).isoformat()


@pytest.mark.parametrize("offset", range(7))
def test_a_weekday_is_the_next_such_day_and_today_counts(monkeypatch, offset):
    from datetime import date, timedelta

    from app import db
    from app.services import capture

    today = date(2026, 12, 21) + timedelta(days=offset)  # from a Monday to a Sunday
    monkeypatch.setattr(db, "today", lambda: today)
    due, rest = capture.split_by_date("demo to client by Friday")
    assert rest == "demo to client"
    assert date.fromisoformat(due).weekday() == 4
    assert 0 <= (date.fromisoformat(due) - today).days < 7


@pytest.mark.parametrize("line", ["todo: {}", "promised: {}", "awaiting: legal - {}"])
@pytest.mark.parametrize("tail", ["by Friday", "by friday.", "by FRIDAY!", "by {iso}", "by {iso}."])
def test_the_date_at_the_end_of_a_line_is_its_due_date(client, fresh_db, pinned_clock, line, tail):
    """Capture, its receipt, its preview and the pasted notes name one date,
    and the title does not repeat it."""
    import json

    from app import db

    friday = _friday(db.today())
    text = line.format("the signed contract " + tail.format(iso=friday))
    assert client.post("/api/capture/preview", json={"text": text}).json()["due_date"] == friday
    assert fresh_db.query_one("SELECT 1 FROM activity") is None  # a preview leaves no trace
    made = client.post("/api/capture", json={"text": text}).json()
    assert made["due_date"] == friday
    table, title = ("tasks", "title") if made["kind"] == "task" else ("promises", "promise")
    row = fresh_db.query_one(
        f"SELECT {title} AS said, due_date FROM {table} WHERE id = ?",  # noqa: S608 - test table names
        (made["id"],),
    )
    assert row == {"said": "the signed contract", "due_date": friday}

    client.post("/api/ingest", json={"text": text})
    proposed = json.loads(fresh_db.query_row("SELECT payload FROM pending_changes")["payload"])
    assert (proposed[title], proposed["due_date"]) == ("the signed contract", friday)


@pytest.mark.parametrize(
    "words",
    [
        "send the deck by next Friday",
        "send the deck by Friday noon",
        "send the deck by Fridays",
        "send the deck Friday",
        "send the deck by 12/25",
        "walk by the river",
    ],
)
def test_words_that_are_not_clearly_a_date_stay_in_the_title(client, words):
    text = f"todo: {words}"
    assert client.post("/api/capture/preview", json={"text": text}).json()["due_date"] == ""
    made = client.post("/api/capture", json={"text": text}).json()
    assert (made["title"], made["due_date"]) == (words, "")


@pytest.mark.parametrize(
    "body",
    [
        {"text": "q: mira - where do the traces land?", "visibility": "private"},
        {"text": "q: mira - where do the traces land?", "visibility": "crew"},
        {"text": "todo: the deck by 2026-02-30", "visibility": "private"},
    ],
)
def test_the_preview_refuses_what_the_capture_refuses(client, fresh_db, body):
    from conftest import _strong

    from app.services import crews, users

    for name in ("tester", "mira"):
        users.ensure_user(name)
    if body["visibility"] == "crew":  # mira is not in it
        body = {**body, "crew_id": crews.create_crew("ops", actor="tester")["id"]}
    headers = _strong(client)
    shown = client.post("/api/capture/preview", json=body, headers=headers).json()["refusal"]
    filed = client.post("/api/capture", json=body, headers=headers)
    assert filed.status_code == 400
    assert shown and filed.json()["detail"] == shown


def test_a_question_to_a_teammate_previews_the_audience_the_server_picks(client):
    from conftest import _strong

    from app.services import users

    users.ensure_user("mira")
    headers, text = _strong(client), "q: mira - where do the traces land?"
    shown = client.post("/api/capture/preview", json={"text": text}, headers=headers).json()
    assert shown == {"due_date": None, "refusal": ""}
    made = client.post("/api/capture", json={"text": text}, headers=headers).json()
    assert made["visibility"] == "workspace"
    assert "due_date" not in made


def test_a_preview_names_no_member_of_a_crew_to_an_outsider(client, fresh_db):
    """Who is in a crew is shared inside it. The capture refuses the writer
    first, and the preview must too: "that assignee is not in the crew" for one
    name and nothing for the next reads off the list."""
    from app.services import crews, users
    from app.services.api_keys import create_key

    for name in ("ava", "mira", "bo", "eve"):
        users.ensure_user(name)
    crew = crews.create_crew("Ops", actor="mira")["id"]
    crews.add_member(crew, "ava", actor="mira")
    outsider = {"Authorization": f"Bearer {create_key('eve', 'k')['key']}"}

    def ask(route, name, headers):
        body = {"text": f"q: {name} - is it ready?", "visibility": "crew", "crew_id": crew}
        reply = client.post(route, json=body, headers=headers)
        return reply.status_code, reply.json()

    # a typed name is no proof, also the name of a member
    for headers in (outsider, {"X-User": "ava"}):
        member, stranger = (ask("/api/capture/preview", n, headers) for n in ("mira", "bo"))
        assert member == stranger
        assert member[1]["refusal"].startswith(f"no crew #{crew} for")
    crews.remove_member(crew, "ava", actor="mira")
    left = {"Authorization": f"Bearer {create_key('ava', 'k')['key']}"}
    shown = ask("/api/capture/preview", "mira", left)[1]["refusal"]
    assert ask("/api/capture", "mira", left) == (404, {"detail": shown})


def test_a_preview_is_a_read_for_the_roster_and_for_the_usage_count(client, fresh_db, monkeypatch):
    """The palette asks at each pause in the typing. Counted, one long line is
    many actions, and a half-typed name becomes a person."""
    from app.routes import deps

    counted = []
    monkeypatch.setattr(deps, "record_use", lambda *_a, counts=True: counted.append(counts))
    headers = {"X-User": "newcomer"}
    assert client.post("/api/capture/preview", json={"text": "todo: x"}, headers=headers).is_success
    assert fresh_db.query_one("SELECT 1 FROM users WHERE name = 'newcomer'") is None
    assert client.post("/api/capture", json={"text": "todo: x"}, headers=headers).is_success
    assert counted == [False, True]
