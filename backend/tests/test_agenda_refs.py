"""References in a meeting's agenda: a person's words, so an apostrophe is a
word and not a quoted title, and each reference links only for a reader who
may open the record it names."""

import re
from datetime import timedelta
from pathlib import Path

from conftest import authored_repo_root
from fastapi.testclient import TestClient

from app.services import refs


def _agenda_event(client, agenda):
    r = client.post(
        "/api/events", json={"title": "planning", "starts_at": "2026-10-02T10:00", "agenda": agenda}
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_an_apostrophe_does_not_hide_a_reference(client, fresh_db):
    from app.services import blockers, collab, work

    q = collab.ask_question("who owns staging?", "tester", actor="tester")["id"]
    b = blockers.raise_blocker("vendor key", actor="tester")["id"]
    t = work.create_task("draft the plan", actor="tester")["id"]
    eid = _agenda_event(
        # both apostrophes on one line: a generated frame's quote pairs
        # never span a newline (refs._QUOTED)
        client,
        f"Discuss question #{q} and Mira's blocker #{b}, and don't skip task #{t}.",
    )
    got = client.get(f"/api/events/{eid}").json()["agenda_refs"]
    assert [(r["entity"], r["id"], r["title"]) for r in got] == [
        ("question", q, "who owns staging?"),
        ("blocker", b, "vendor key"),
        ("task", t, "draft the plan"),
    ]


def test_a_reference_to_a_hidden_record_is_plain_text(client, fresh_db):
    from app.services import collab, users

    users.ensure_user("ana")
    hidden = collab.ask_question("ana's secret?", "ana", actor="ana", visibility="private")["id"]
    eid = _agenda_event(client, f"Raise question #{hidden}")
    body = client.get(f"/api/events/{eid}")
    assert body.json()["agenda_refs"] == [] and "ana's secret" not in body.text


def test_an_agenda_reference_honors_the_project_rule(fresh_db):
    from test_policy_axis import CANARY, _app, _engagements

    from app.services import schedule, work

    std, reg = _engagements("mallory")
    ok = work.create_task("standard", engagement_id=std, actor="mallory")["id"]
    denied = work.create_task(f"task {CANARY}", engagement_id=reg, actor="mallory")["id"]
    eid = schedule.schedule_event(
        "review", "2026-10-02T10:00", agenda=f"task #{ok} then task #{denied}", actor="mallory"
    )["id"]
    with TestClient(_app(), headers={"X-User": "mallory"}) as c:
        body = c.get(f"/api/events/{eid}")
        assert [r["id"] for r in body.json()["agenda_refs"]] == [ok]
        assert CANARY not in body.text


def test_a_named_finding_is_judged_by_the_record_it_quotes(fresh_db):
    """The link's title is the finding's message, and that holds the text of
    one record. `finding #N` typed anywhere showed it to a reader whom GET
    /api/findings refuses."""
    from test_policy_axis import CANARY, _app, _due, _engagements

    from app.services import comments, insights, promises, schedule, work

    std, reg = _engagements("mallory")
    promises.add_promise("standard promise", "acme", _due(), std, actor="mallory")
    promises.add_promise(f"promise {CANARY}", "acme", _due(), reg, actor="mallory")
    insights.run_findings()
    found = {CANARY in f["message"]: f["id"] for f in insights.list_findings()}
    words = f"finding #{found[False]} then finding #{found[True]}"
    task = work.create_task("standard", engagement_id=std, actor="mallory")["id"]
    comments.add_comment(words, actor="mallory", task_id=task)
    eid = schedule.schedule_event("review", "2026-10-02T10:00", agenda=words, actor="mallory")["id"]
    with TestClient(_app(), headers={"X-User": "mallory"}) as c:
        assert c.get("/api/findings").status_code == 403
        agenda = c.get(f"/api/events/{eid}")
        thread = c.get(f"/api/tasks/{task}/comments")
    for named, body in (
        (agenda.json()["agenda_refs"], agenda),
        (thread.json()[0]["refs"], thread),
    ):
        assert [r["id"] for r in named] == [found[False]]
        assert CANARY not in body.text


def test_a_finding_about_a_meeting_series_is_judged_by_its_meetings(fresh_db):
    """The message quotes the title, and one title can be on two projects."""
    import json

    from test_policy_axis import CANARY, _app, _engagements

    from app import config, db
    from app.services import comments, insights, intervention, schedule, scope, work

    std, reg = _engagements("mallory")
    past = [(db.today() - timedelta(days=7 * n)).isoformat() + "T10:00" for n in (1, 2, 3)]
    for title, projects in (
        ("Open sync", (std, std, std)),
        (f"Sync {CANARY}", (reg, reg, reg)),
        ("Mixed sync", (std, std, reg)),
    ):
        for at, project in zip(past, projects, strict=True):
            schedule.schedule_event(title, at, engagement_id=project, actor="mallory")
    insights.run_findings()
    found = {
        f["receipt"]["title"]: f["id"]
        for f in insights.list_findings()
        if f["rule_id"] == "meeting_no_outcome"
    }
    assert len(found) == 3
    words = " ".join(f"finding #{i}" for i in found.values())
    task = work.create_task("standard", engagement_id=std, actor="mallory")["id"]
    comments.add_comment(words, actor="mallory", task_id=task)

    def linked():
        with TestClient(_app(), headers={"X-User": "mallory"}) as c:
            assert c.get("/api/findings").status_code == 403
            thread = c.get(f"/api/tasks/{task}/comments")
            assert CANARY not in thread.text
            return [r["id"] for r in thread.json()[0]["refs"]]

    assert linked() == [found["Open sync"]]
    path = Path(config.DATA_DIR) / "artifacts" / "series.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(words, encoding="utf-8")
    report = db.execute(
        "INSERT INTO artifacts (kind, title, path, created_by, created_at, engagement_id)"
        " VALUES ('digest', 'Series', ?, 'mallory', ?, ?) RETURNING id",
        (str(path), db.now(), std),
    )
    with TestClient(_app(), headers={"X-User": "mallory"}) as c:
        body = c.get(f"/api/artifacts/{report}").json()
    assert [t["id"] for t in body["threads"]] == [found["Open sync"]]
    queued = intervention.interventions(
        scope.Viewer("mallory", True),
        resource_filter=lambda _entity, _id, context: context.get("project_type") != "regulated",
    )
    shown = [row["entity_id"] for row in queued if row["entity"] == "finding"]
    assert "event ids" not in str(queued)
    assert found["Open sync"] in shown
    assert not {found[f"Sync {CANARY}"], found["Mixed sync"]} & set(shown)
    # a finding from before the ids were stored names no meeting to judge
    old = {"title": "Open sync", "instances": 3}
    db.execute(
        "UPDATE findings SET receipt = ? WHERE id = ?", (json.dumps(old), found["Open sync"])
    )
    assert linked() == []


def test_every_target_has_a_destination_in_a_report():
    """A kind that is missing there is never linked, and neither is a finding
    that quotes a record of that kind. A proposal has its own filter."""
    from app.routes.api import _ARTIFACT_THREAD_DESTINATIONS
    from app.services import refs

    assert set(_ARTIFACT_THREAD_DESTINATIONS) == set(refs.TARGETS) - {"proposal"}


def test_every_target_has_a_page_in_the_frontend():
    """services/refs.py and frontend/lib/entity-ref.ts each say the other
    keeps step. A target with no href renders as plain text: the server
    parses the reference and the page links it nowhere."""
    source = (authored_repo_root(Path(__file__)) / "frontend/lib/entity-ref.ts").read_text()
    table = source[source.index("const HREF") : source.index("};", source.index("const HREF"))]
    hrefs = set(re.findall(r"^\s+(\w+): \(", table, re.MULTILINE))
    assert set(refs.TARGETS) <= hrefs, set(refs.TARGETS) - hrefs
