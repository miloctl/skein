"""Meeting-notes ingestion: deterministic pass → review
proposals, fb: lines flagged and never stored, batch approve."""

import pytest

NOTES = """
Standup sync 2026-07-24
- todo: update the deploy runbook
- q: who owns the staging cluster?
- decided: we ship on Fridays now
- blocked on the vendor API key
- fb: dana - spoke up well in the design review
- some ambient chatter that matches nothing at all
- promised: revised beta date to ops by Friday
"""


def test_ingest_creates_proposals_not_records(client, fresh_db):
    r = client.post("/api/ingest", json={"text": NOTES}, headers={"X-User": "manager"})
    assert r.status_code == 200
    body = r.json()
    kinds = sorted(p["kind"] for p in body["proposals"])
    assert kinds == ["blocker", "decision", "promise", "question", "task"]
    assert body["skipped_private"] == 1
    assert any("ambient chatter" in u for u in body["unclassified"])
    # nothing written directly - everything is a pending proposal
    assert fresh_db.query("SELECT * FROM tasks") == []
    assert fresh_db.query("SELECT * FROM questions") == []
    pending = fresh_db.query("SELECT * FROM pending_changes WHERE status = 'pending'")
    assert len(pending) == 5
    assert all(p["origin"] == "human" and p["proposed_by"] == "manager" for p in pending)
    # fb: content never persisted anywhere in the platform db
    import json as j

    assert "dana" not in j.dumps(fresh_db.query("SELECT * FROM pending_changes")).lower()


def test_ingest_one_notification_not_per_line(client, fresh_db):
    client.post("/api/ingest", json={"text": NOTES}, headers={"X-User": "manager"})
    notif = fresh_db.query("SELECT * FROM notifications WHERE message LIKE '%ingested%'")
    review_notifs = fresh_db.query(
        "SELECT * FROM notifications WHERE message LIKE 'Review needed%'"
    )
    assert len(notif) == 1
    assert review_notifs == []


def test_ingest_size_limits(client):
    r = client.post("/api/ingest", json={"text": "x" * (65 * 1024)})
    assert r.status_code == 400
    r = client.post("/api/ingest", json={"text": "todo: a\n" * 501})
    assert r.status_code == 400


def test_a_meeting_under_a_wrong_key_is_refused(client, fresh_db):
    """Ignored, every line is filed without its meeting and nobody is told."""
    r = client.post("/api/ingest", json={"text": "todo: ship it", "meeting_id": 1})
    assert r.status_code == 422
    assert fresh_db.query("SELECT id FROM pending_changes") == []


def test_batch_approve_applies_and_reports(client, fresh_db):
    client.post("/api/ingest", json={"text": NOTES}, headers={"X-User": "manager"})
    ids = [p["id"] for p in fresh_db.query("SELECT id FROM pending_changes")]
    r = client.post(
        "/api/review/approve-batch", json={"ids": [*ids, 9999]}, headers={"X-User": "reviewer"}
    )
    results = {x["id"]: x["status"] for x in r.json()["results"]}
    assert all(results[i] == "approved" for i in ids)
    assert results[9999] == "error"
    assert len(fresh_db.query("SELECT * FROM tasks")) == 1
    assert len(fresh_db.query("SELECT * FROM questions")) == 1


def test_failed_compound_apply_rolls_back_and_stays_pending(fresh_db, monkeypatch):
    from app.services import review, schedule

    p = review.propose_change(
        "playbook",
        "create",
        {"slug": "prototype", "engagement_name": "Doomed"},
        actor="agent",
    )
    original = schedule.schedule_event

    def explode(**kwargs):
        raise ValueError("ritual failed")

    monkeypatch.setattr(schedule, "schedule_event", explode)
    with pytest.raises(ValueError, match="could not apply"):
        review.approve_change(p["id"], actor="alice")
    row = fresh_db.query_one("SELECT * FROM pending_changes WHERE id = ?", (p["id"],))
    assert row["status"] == "pending"  # atomic rollback → safe to retry
    assert fresh_db.query("SELECT * FROM engagements") == []
    assert fresh_db.query("SELECT * FROM milestones") == []
    # and the same proposal applies cleanly once the failure is gone
    monkeypatch.setattr(schedule, "schedule_event", original)
    review.approve_change(p["id"], actor="alice")
    assert len(fresh_db.query("SELECT * FROM engagements")) == 1


def test_ingest_counts_short_fb_lines(client, fresh_db):
    r = client.post("/api/ingest", json={"text": "todo: real work item\nfb: d - x"})
    assert r.json()["skipped_private"] == 1  # short fb: still counted, never stored


def test_an_awaiting_line_in_pasted_notes_is_proposed_not_refused(client):
    """`awaiting:` shipped in capture without its ingest half, so a paste
    containing one raised past the lines already stored: the reader got an
    error, half their notes had landed, and re-pasting duplicated them."""
    r = client.post(
        "/api/ingest",
        json={
            "text": "todo: ship the API\n"
            "awaiting: acme corp - the signed SOW by 2026-09-01\n"
            "todo: write the client"
        },
    )
    assert r.status_code == 200, r.json()
    from app.services import review

    props = review.list_changes("pending")
    awaiting = [p for p in props if p["entity"] == "promise"]
    assert len(awaiting) == 1, [p["entity"] for p in props]
    payload = awaiting[0]["payload"]
    assert payload["direction"] == "received"
    assert payload["to_whom"] == "acme corp"
    assert payload["due_date"] == "2026-09-01"
    assert len([p for p in props if p["entity"] == "task"]) == 2, "the paste was cut short"


def test_an_awaiting_proposal_applies_at_the_verdict(client):
    """A payload that cannot be applied is a row that can only ever be
    rejected, and it wedges the queue."""
    from app.services import review

    client.post("/api/ingest", json={"text": "awaiting: legal - the redlines by 2026-09-01"})
    prop = next(p for p in review.list_changes("pending") if p["entity"] == "promise")
    review.approve_change(prop["id"], actor="ava")
    from app import db

    row = db.query_one("SELECT * FROM promises WHERE to_whom = 'legal'")
    assert row and row["direction"] == "received" and row["due_date"] == "2026-09-01"


def test_a_strong_pasters_proposals_are_theirs_alone(client, fresh_db):
    """The payloads reached every reader of the queue before anyone approved
    them. A strong paster's proposals are private to them, with no team
    notice; the approval is the share (a weak name reads no private row, so
    its proposals keep the team queue)."""
    from conftest import _strong

    r = client.post("/api/ingest", json={"text": NOTES}, headers=_strong(client, "manager"))
    assert r.status_code == 200 and len(r.json()["proposals"]) == 5
    assert {
        (p["review_visibility"], p["review_owner"])
        for p in fresh_db.query("SELECT review_visibility, review_owner FROM pending_changes")
    } == {("private", "manager")}
    assert fresh_db.query("SELECT 1 FROM notifications WHERE message LIKE '%ingested%'") == []
    assert client.get("/api/review?status=pending", headers={"X-User": "bob"}).json() == []
    mine = client.get("/api/review?status=pending", headers=_strong(client, "manager")).json()
    assert len(mine) == 5


def test_a_line_with_an_invisible_character_does_not_abandon_the_paste(client):
    text = "todo: fix the login page\u200b later\ntodo: second line here is long enough"
    r = client.post("/api/ingest", json={"text": text})
    assert r.status_code == 200, r.text
    assert [p["kind"] for p in r.json()["proposals"]] == ["task"]
    assert any("login page" in line for line in r.json()["unclassified"])


def test_a_line_with_an_impossible_date_is_handed_back_not_proposed(client, fresh_db):
    """The service refuses the date at apply time, so the proposal came back
    to pending on every approval and nobody could fix it - the person who
    pasted the line is the one who can, while the text is still in front of
    them (review.unappliable is where this is decided)."""
    text = (
        "- decided: use postgres review by 2026-13-45\n"
        "- awaiting: acme - the contract by 2026-10-32\n"
        "- decided: ship on fridays review by 2026-10-30\n"
    )
    body = client.post("/api/ingest", json={"text": text}, headers={"X-User": "manager"}).json()
    assert [p["kind"] for p in body["proposals"]] == ["decision"]
    assert len(body["unclassified"]) == 2
    assert all("2026-1" in line for line in body["unclassified"])


def test_a_stored_proposal_with_an_impossible_date_leaves_the_queue_on_approval(client, fresh_db):
    """A row filed before the date check existed, written the way an old
    database holds it. Approving it failed at the service and reset it to
    pending on every verdict. It settles as rejected, the way a vanished
    target does, so the queue stops asking."""
    import json

    from conftest import _strong

    payload = {"title": "t", "decision": "d", "decided_by": "mira", "review_by": "2026-13-45"}
    pid = fresh_db.execute(
        "INSERT INTO pending_changes (entity, action, payload, summary, proposed_by, origin,"
        " created_at, status) VALUES ('decision', 'create', ?, 'legacy', 'mira', 'human', ?,"
        " 'pending') RETURNING id",
        (json.dumps(payload), fresh_db.now()),
    )
    r = client.post(f"/api/review/{pid}/approve", json={}, headers=_strong(client))
    assert r.status_code == 400 and "auto-rejected" in r.json()["detail"]
    row = fresh_db.query_one("SELECT status FROM pending_changes WHERE id = ?", (pid,))
    assert row["status"] == "rejected"


def test_the_same_notes_pasted_twice_name_the_pending_proposals(client, fresh_db):
    """A twin proposal is one the reviewer has to reject, and that rejection
    counted against the paster (review.DuplicateProposal)."""
    first = client.post("/api/ingest", json={"text": NOTES}, headers={"X-User": "manager"}).json()
    again = client.post("/api/ingest", json={"text": NOTES}, headers={"X-User": "manager"})
    assert again.status_code == 200
    body = again.json()
    assert all(p.get("already_pending") for p in body["proposals"])
    assert sorted(p["id"] for p in body["proposals"]) == sorted(p["id"] for p in first["proposals"])
    assert body["unclassified"] == first["unclassified"]
    assert len(fresh_db.query("SELECT 1 FROM pending_changes WHERE status = 'pending'")) == len(
        first["proposals"]
    )
    # the re-paste filed nothing: the ledger says so and the team is not told twice
    ledger = fresh_db.query("SELECT detail FROM activity WHERE action = 'ingest_notes' ORDER BY id")
    assert [row["detail"][:1] for row in ledger] == ["5", "0"]
    notices = fresh_db.query(
        "SELECT 1 FROM notifications WHERE message LIKE '%ingested meeting notes%'"
    )
    assert len(notices) == 1


def test_a_slash_prefix_does_not_carry_feedback_into_the_queue(client, fresh_db):
    """Chat and capture treat "/remember fb: ..." as private feedback. Read
    as an ordinary line here, it went to the team queue as a note."""
    text = "/remember fb: sam - decided: talks over people\n- /capture fb: sam - todo: talk to him"
    body = client.post("/api/ingest", json={"text": text}).json()
    assert body["skipped_private"] == 2
    assert body["proposals"] == [] and body["unclassified"] == []
    assert fresh_db.query("SELECT 1 FROM pending_changes") == []


@pytest.mark.parametrize(
    "label",
    [
        "note: ",
        "todo:",
        "decided: ",
        "waiting for: ",
        "blocked ",
        "/as bosun ",
        "/remember note: ",
        "\ufeff",
    ],
)
def test_a_label_does_not_carry_feedback_into_the_queue(client, fresh_db, label):
    """The first words name a command or a record type, so the rest of the
    line was proposed to the whole team."""
    body = client.post("/api/ingest", json={"text": f"{label}fb: sam - blocked by them?"}).json()
    assert body["skipped_private"] == 1
    assert body["proposals"] == [] and body["unclassified"] == []
    assert fresh_db.query("SELECT 1 FROM pending_changes") == []


def test_a_promise_in_pasted_notes_keeps_its_date(client, fresh_db):
    """The due date drives every reminder, and capture reads it from the same
    words. Left in the text, the promise is never chased."""
    import json

    client.post("/api/ingest", json={"text": "promised: the beta plan by 2027-01-15"})
    row = fresh_db.query_one("SELECT payload FROM pending_changes")
    payload = json.loads(row["payload"])
    assert (payload["promise"], payload["due_date"]) == ("the beta plan", "2027-01-15")
