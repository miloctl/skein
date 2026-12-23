"""A person's own data: what Skein holds, the delete of a private record,
and the export.

Standups, questions, decisions, promises, blockers, requests, tasks and
lessons had no delete at all, so a private one stayed until an erasure, and
a person could see what Skein held about them only one surface at a time."""

import io
import json

from conftest import _strong

from app import db
from app.services import my_data, private_notes, scope
from app.services.projection_policy import ProjectionPolicy


def test_the_label_map_and_the_own_surfaces_cover_every_scoped_table():
    """A scoped kind in neither map has no delete here and no other surface."""
    assert set(my_data.LABELS) | set(my_data.OWN_SURFACE) == set(scope.CLASSIFIED)
    assert not set(my_data.LABELS) & set(my_data.OWN_SURFACE)


def test_a_person_sees_counts_and_deletes_a_private_record(client):
    ava = _strong(client, "ava")
    standup = client.post(
        "/api/standups", json={"yesterday": "y", "today": "interview at noon"}, headers=ava
    ).json()["id"]
    shared = client.post(
        "/api/standups",
        json={"yesterday": "y", "today": "shipped", "visibility": "workspace"},
        headers=ava,
    ).json()["id"]
    summary = client.get("/api/my-data", headers=ava).json()
    assert summary["counts"]["standups"] == 1

    listed = client.get("/api/my-data/standups", headers=ava).json()
    assert [(r["id"], r["label"]) for r in listed] == [(standup, "interview at noon")]
    assert client.delete(f"/api/my-data/standups/{standup}", headers=ava).status_code == 200
    assert not db.query_one("SELECT 1 FROM standups WHERE id = ?", (standup,))
    ledger = db.query_row("SELECT detail FROM activity WHERE action = 'delete_private_record'")
    assert "interview" not in ledger["detail"]

    # a shared record and another person's private one read as absent, with
    # the same sentence an id nobody holds gets
    bo = _strong(client, "bo")
    theirs = client.post("/api/standups", json={"yesterday": "y", "today": "t"}, headers=bo).json()[
        "id"
    ]
    absent = client.delete("/api/my-data/standups/999999", headers=ava)
    for row_id in (shared, theirs):
        refused = client.delete(f"/api/my-data/standups/{row_id}", headers=ava)
        assert refused.status_code == absent.status_code == 404
        assert refused.json()["detail"] == absent.json()["detail"].replace("999999", str(row_id))
    assert db.query_one("SELECT 1 FROM standups WHERE id = ?", (shared,))


def test_a_self_asserted_name_reads_nobody_s_data(client):
    """In trusted-header mode a name is whatever the caller typed."""
    assert client.get("/api/my-data", headers={"X-User": "ava"}).status_code == 403
    assert client.get("/api/my-data/export", headers={"X-User": "ava"}).status_code == 403


def test_a_record_others_point_at_is_not_deleted_under_them(client):
    ava = _strong(client, "ava")
    engagement = client.post(
        "/api/engagements", json={"name": "Side project", "visibility": "private"}, headers=ava
    ).json()["id"]
    task = client.post(
        "/api/tasks",
        json={"title": "draft", "visibility": "private", "engagement_id": engagement},
        headers=ava,
    ).json()["id"]
    refused = client.delete(f"/api/my-data/engagements/{engagement}", headers=ava)
    assert refused.status_code == 400
    assert client.delete(f"/api/my-data/tasks/{task}", headers=ava).status_code == 200
    assert client.delete(f"/api/my-data/engagements/{engagement}", headers=ava).status_code == 200


def test_the_export_holds_the_person_s_own_data_and_no_file_contents(client):
    ava = _strong(client, "ava")
    client.post("/api/standups", json={"yesterday": "y", "today": "private plan"}, headers=ava)
    client.post(
        "/api/standups",
        json={"yesterday": "y", "today": "team update", "visibility": "workspace"},
        headers=ava,
    )
    bo = _strong(client, "bo")
    client.post("/api/standups", json={"yesterday": "y", "today": "bo's plan"}, headers=bo)
    client.post(
        "/api/files",
        files={"file": ("cv.md", io.BytesIO(b"resume bytes"), "text/plain")},
        headers=ava,
    )
    client.post("/api/chat", json={"thread_id": "ava-chat", "message": "/help"}, headers=ava)
    private_notes.add_note("ava", "bo", "bo wants to lead")
    for who, text in ((ava, "ava's question"), (bo, "bo's question")):
        client.post(
            "/api/feedback",
            json={"kind": "chat", "input_text": text, "output": "r", "verdict": "down"},
            headers=who,
        )
    assert client.get("/api/my-data", headers=ava).json()["counts"]["feedback"] == 1

    response = client.get("/api/my-data/export", headers=ava)
    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith("attachment;")
    body = response.json()
    # private records only: a shared one is the team's, and its readers change
    assert [row["today"] for row in body["records"]["standups"]] == ["private plan"]
    assert [f["title"] for f in body["files"]] == ["cv.md"]
    assert "resume bytes" not in response.text and "bo's plan" not in response.text
    assert [c["id"] for c in body["chats"]] == ["ava-chat"] and body["chats"][0]["messages"]
    assert [n["body"] for n in body["journal_notes"]] == ["bo wants to lead"]
    assert [f["input"] for f in body["feedback"]] == ["ava's question"]
    assert "bo's question" not in response.text
    assert db.query_one("SELECT 1 FROM private.audit WHERE author = 'ava' AND action = 'export'")
    ledger = db.query_row("SELECT detail FROM activity WHERE action = 'export_my_data'")
    assert "plan" not in json.dumps(ledger)


class _DenyRegulated(ProjectionPolicy):
    """A workplace rule that denies regulated projects on REST reads."""

    def permits(self, entity, entity_id, attributes):
        return attributes.get("project_type") != "regulated"

    def allows_unclassified(self):
        return False


def _policy(person: str) -> ProjectionPolicy:
    return _DenyRegulated(None, None, "skein.rest.get.my-data", "rest", scope.Viewer(person, True))


def test_the_list_and_the_export_pass_the_workplace_policy(client):
    """Every other read of a regulated project's rows passes the workplace
    policy. The export asked only who wrote them."""
    ava = _strong(client, "ava")
    regulated = client.post(
        "/api/engagements",
        json={"name": "Audit prep", "project_class": "regulated", "visibility": "private"},
        headers=ava,
    ).json()["id"]
    client.post(
        "/api/engagements",
        json={"name": "Side project", "visibility": "private"},
        headers=ava,
    )
    client.post(
        "/api/tasks",
        json={"title": "regulated draft", "visibility": "private", "engagement_id": regulated},
        headers=ava,
    )
    listed = my_data.list_private("engagements", "ava", _policy("ava"))
    assert [row["label"] for row in listed] == ["Side project"]
    body = my_data.export("ava", _policy("ava"))
    assert [row["name"] for row in body["records"]["engagements"]] == ["Side project"]
    assert body["records"]["tasks"] == []


def test_a_delete_refuses_a_record_others_point_at(client):
    """An allocation cascades with its engagement and names another person's
    time, and a superseded decision names its successor: deleting under them
    took the first and stranded the second."""
    from app.services import collab, engagements

    ava = _strong(client, "ava")
    engagement = client.post(
        "/api/engagements", json={"name": "Side project", "visibility": "private"}, headers=ava
    ).json()["id"]
    engagements.allocate("ava", engagement, 50, actor="ava")
    assert client.delete(f"/api/my-data/engagements/{engagement}", headers=ava).status_code == 400
    assert db.query_one("SELECT 1 FROM allocations WHERE engagement_id = ?", (engagement,))

    first = collab.record_decision("Ship weekly", "yes", actor="ava", visibility="private")["id"]
    second = collab.supersede_decision(first, "Ship daily", "yes", actor="ava")["id"]
    db.execute("UPDATE decisions SET visibility = 'private' WHERE id = ?", (second,))
    assert client.delete(f"/api/my-data/decisions/{second}", headers=ava).status_code == 400


def test_a_delete_refuses_a_record_a_task_waits_on(client):
    """A wait is a type and an id with no foreign key. Deleting its target
    leaves the task blocked on nothing, with no way to see why."""
    ava = _strong(client, "ava")
    target, waiting = (
        client.post(
            "/api/tasks", json={"title": title, "visibility": "private"}, headers=ava
        ).json()["id"]
        for title in ("first", "second")
    )
    linked = client.patch(
        f"/api/tasks/{waiting}",
        json={"waiting_on": f"task:{target}"},
        headers=ava,
    )
    assert linked.status_code == 200, linked.text
    assert client.delete(f"/api/my-data/tasks/{target}", headers=ava).status_code == 400
    assert client.delete(f"/api/my-data/tasks/{waiting}", headers=ava).status_code == 200


def test_the_export_drops_a_link_to_work_the_person_can_no_longer_read(client):
    """A private task can wait on a crew's task. After its author leaves the
    crew, the id still says which hidden task it is."""
    from app.services import crews, users, work

    for name in ("ava", "bo"):
        users.ensure_human_identity(name)
    ava = _strong(client, "ava")
    crew = crews.create_crew("Ops", actor="bo")["id"]
    crews.add_member(crew, "ava", actor="bo")
    target = work.create_task("theirs", actor="bo", visibility="crew", crew_id=crew)["id"]
    mine = work.create_task("mine", actor="ava", visibility="private")["id"]
    work.update_task(mine, waiting_on=f"task:{target}", actor="ava")

    def exported():
        body = client.get("/api/my-data/export", headers=ava).json()
        return [row["waiting_on_id"] for row in body["records"]["tasks"]]

    assert exported() == [target]
    crews.remove_member(crew, "ava", actor="bo")
    assert exported() == [None]


def test_a_private_handoff_is_listed_deleted_and_counted_apart_from_files(client):
    """A handoff made for a private engagement is private, and it was counted
    under Attached files, where nothing lists or deletes it."""
    ava = _strong(client, "ava")
    engagement = client.post(
        "/api/engagements", json={"name": "Side project", "visibility": "private"}, headers=ava
    ).json()["id"]
    handoff = client.post(f"/api/engagements/{engagement}/handoff", headers=ava).json()
    client.post(
        "/api/files",
        files={"file": ("cv.md", io.BytesIO(b"resume"), "text/plain")},
        headers=ava,
    )
    counts = client.get("/api/my-data", headers=ava).json()["counts"]
    assert (counts["uploads"], counts["artifacts"]) == (1, 1)
    listed = client.get("/api/my-data/artifacts", headers=ava).json()
    assert [row["id"] for row in listed] == [handoff["artifact_id"]]
    # a server path maps the data volume
    exported = client.get("/api/my-data/export", headers=ava).json()["records"]["artifacts"]
    assert exported and not any("path" in row for row in exported)
    path = db.query_row("SELECT path FROM artifacts WHERE id = ?", (handoff["artifact_id"],))[
        "path"
    ]
    assert (
        client.delete(f"/api/my-data/artifacts/{handoff['artifact_id']}", headers=ava).status_code
        == 200
    )
    from pathlib import Path

    assert not Path(path).exists()
    upload = db.query_row("SELECT id FROM artifacts WHERE kind = 'upload'")["id"]
    assert client.delete(f"/api/my-data/artifacts/{upload}", headers=ava).status_code == 404


def test_the_export_carries_every_revision_of_a_private_document(client):
    """A private document's text is its author's alone, and the export held
    the row without a body."""
    ava = _strong(client, "ava")
    doc = client.post(
        "/api/documents",
        json={"title": "Draft", "content": "first draft", "visibility": "private"},
        headers=ava,
    ).json()["id"]
    client.put(
        f"/api/documents/{doc}", json={"content": "second draft", "base_revision": 1}, headers=ava
    )
    body = client.get("/api/my-data/export", headers=ava).json()
    exported = next(a for a in body["records"]["artifacts"] if a["id"] == doc)
    assert [(r["revision"], r["body"]) for r in exported["revisions"]] == [
        (1, "first draft"),
        (2, "second draft"),
    ]


def test_a_comment_passes_the_policy_of_the_record_it_is_on(client):
    """The rule removed the regulated task from the export, and the text of
    the person's comment on it stayed."""
    ava = _strong(client, "ava")
    regulated = client.post(
        "/api/engagements",
        json={"name": "Audit prep", "project_class": "regulated", "visibility": "private"},
        headers=ava,
    ).json()["id"]
    for title, engagement in (("audit plan", regulated), ("garden", 0)):
        task = client.post(
            "/api/tasks",
            json={"title": title, "visibility": "private", "engagement_id": engagement},
            headers=ava,
        ).json()["id"]
        r = client.post(f"/api/tasks/{task}/comments", json={"body": f"on {title}"}, headers=ava)
        assert r.status_code == 200, r.text
    listed = my_data.list_private("comments", "ava", _policy("ava"))
    assert [set(row) for row in listed] == [{"id", "label", "created_at"}]
    assert listed[0]["label"] == "on garden"
    rows = my_data.export("ava", _policy("ava"))["records"]["comments"]
    assert [row["body"] for row in rows] == ["on garden"]


def test_the_export_does_not_name_a_project_that_a_workplace_rule_denies(client):
    """The person can read the project, and the rule judges the project alone."""
    ava = _strong(client, "ava")
    for name in ("Atlas", "Garden"):
        client.post("/api/engagements", json={"name": name}, headers=ava)
        client.post(
            "/api/milestones",
            json={"title": f"in {name}", "project": name, "visibility": "private"},
            headers=ava,
        )
    atlas = db.query_row("SELECT id FROM engagements WHERE name = 'Atlas'")["id"]
    garden = db.query_row("SELECT id FROM engagements WHERE name = 'Garden'")["id"]

    class _DenyAtlas(_DenyRegulated):
        def permits(self, entity, entity_id, attributes):
            return (entity, entity_id) != ("engagement", atlas)

    policy = _DenyAtlas(None, None, "skein.rest.get.my-data", "rest", scope.Viewer("ava", True))
    rows = my_data.export("ava", policy)["records"]["milestones"]
    assert [(r["title"], r["engagement_id"], r["project"]) for r in rows] == [
        ("in Atlas", None, ""),
        ("in Garden", garden, "Garden"),
    ]


def test_a_workplace_rule_hides_a_comment_on_a_record_you_cannot_read(client):
    """The rule cannot judge a parent that this person cannot read, so the
    comment stays out and the page still answers."""
    from app.services import comments, users, work

    for name in ("ava", "bo"):
        users.ensure_human_identity(name)
    mine = work.create_task("mine", actor="ava", visibility="private")["id"]
    theirs = work.create_task("theirs", actor="bo", visibility="private")["id"]
    for body in ("kept", "moved"):
        comments.add_comment(body, task_id=mine, actor="ava")
    # Direct SQL, because no writer creates a comment on a hidden record now.
    db.execute("UPDATE comments SET task_id = ? WHERE body = 'moved'", (theirs,))
    assert [r["label"] for r in my_data.list_private("comments", "ava", _policy("ava"))] == ["kept"]


def test_a_private_record_stays_yours_when_you_leave_the_crew_above_it(client):
    """The hidden parent hid the person's own private rows too: the count said
    1, the list was empty, and nothing showed the id to delete it by."""
    from app.services import blockers, crews, users, work

    for name in ("ava", "bo"):
        users.ensure_human_identity(name)
    ava = _strong(client, "ava")
    crew = crews.create_crew("Ops", actor="bo")["id"]
    crews.add_member(crew, "ava", actor="bo")
    parent = work.create_milestone("Theirs", actor="bo", visibility="crew", crew_id=crew)["id"]
    shared = work.create_task("Shared", actor="bo", visibility="crew", crew_id=crew)["id"]
    mine = work.create_task("mine", milestone_id=parent, actor="ava", visibility="private")["id"]
    blockers.raise_blocker("stuck", task_id=shared, actor="ava", visibility="private")
    crews.remove_member(crew, "ava", actor="bo")
    assert [r["id"] for r in client.get("/api/my-data/tasks", headers=ava).json()] == [mine]
    records = client.get("/api/my-data/export", headers=ava).json()["records"]
    # an id alone still names the hidden record
    assert [(r["title"], r["milestone_id"]) for r in records["tasks"]] == [("mine", None)]
    assert [(r["title"], r["task_id"]) for r in records["blockers"]] == [("stuck", None)]


def test_the_export_does_not_name_a_project_you_can_no_longer_read(client):
    """A milestone carries its engagement's name, and a rename copies the new
    one onto it. Without its id alone, the export still tells the new name."""
    from app.services import crews, engagements, users, work

    for name in ("ava", "bo"):
        users.ensure_human_identity(name)
    ava = _strong(client, "ava")
    crew = crews.create_crew("Ops", actor="bo")["id"]
    crews.add_member(crew, "ava", actor="bo")
    eng = engagements.create_engagement("Atlas", actor="bo", visibility="crew", crew_id=crew)["id"]
    work.create_milestone("mine", project="Atlas", actor="ava", visibility="private")
    work.create_milestone("own label", project="Garden", actor="ava", visibility="private")
    crews.remove_member(crew, "ava", actor="bo")
    engagements.update_engagement(eng, name="Buy Acme", actor="bo")
    records = client.get("/api/my-data/export", headers=ava).json()["records"]
    assert [(r["title"], r["engagement_id"], r["project"]) for r in records["milestones"]] == [
        ("mine", None, ""),
        ("own label", None, "Garden"),
    ]
