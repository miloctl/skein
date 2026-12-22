"""Tests for the Insights layer: trends, findings rules, dedupe, digest."""

from datetime import UTC, datetime, timedelta

from conftest import _ago


def _mk_blocker(db, title, created_days_ago, resolved_days_ago, escalated=False):
    ts = db.now()
    bid = db.execute(
        "INSERT INTO blockers (title, status, resolved_at, escalated_at,"
        " created_at, updated_at) VALUES (?, 'resolved', ?, ?, ?, ?)"
        " RETURNING id",
        (
            title,
            _ago(resolved_days_ago),
            _ago(created_days_ago) if escalated else None,
            _ago(created_days_ago),
            ts,
        ),
    )
    return bid


def test_mttr_windows_and_small_n_gate(fresh_db):
    from app.services import insights

    # 4 blockers in the current window: below the n>=8 gate - no finding
    for i in range(4):
        _mk_blocker(fresh_db, f"b{i}", 5, 4)
    w = insights.mttr_windows()
    assert w["current"]["n"] == 4
    assert insights._r_mttr() == []


def test_mttr_regression_fires_with_receipts(fresh_db):
    from app.services import insights

    for i in range(8):  # prior window: fast clears (~2.4h)
        _mk_blocker(fresh_db, f"old{i}", 40.1, 40)
    for i in range(8):  # current window: slow clears (~48h)
        _mk_blocker(fresh_db, f"new{i}", 12, 10)
    out = insights._r_mttr()
    assert len(out) == 1
    f = out[0]
    assert f["rule_id"] == "mttr_regression" and f["severity"] == "high"
    assert f["n"] == 8 and len(f["receipt"]["slowest"]) == 3


def test_mttr_improvement_is_positive(fresh_db):
    from app.services import insights

    for i in range(8):
        _mk_blocker(fresh_db, f"old{i}", 42, 40)  # ~48h
    for i in range(8):
        _mk_blocker(fresh_db, f"new{i}", 10.1, 10)  # ~2.4h
    out = insights._r_mttr()
    assert out and out[0]["rule_id"] == "mttr_improvement"
    assert out[0]["severity"] == "positive"


def test_aging_wip_threshold(client, fresh_db):
    from app.services import insights

    assert insights._r_aging_wip() == []
    for i in range(4):
        t = client.post("/api/tasks", json={"title": f"stuck{i}"}).json()
        client.patch(f"/api/tasks/{t['id']}", json={"status": "in_progress"})
        fresh_db.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (_ago(20), t["id"]))
    out = insights._r_aging_wip()
    assert out and out[0]["n"] == 4
    assert len(out[0]["receipt"]["tasks"]) == 4


def test_aging_work_counts_no_private_task(fresh_db):
    """The receipt lists task titles, and a finding has no tier: it reaches the
    digest, so a private title there is published to the team."""
    from app.services import insights, work

    for i in range(5):
        tier = "private" if i == 0 else "workspace"
        t = work.create_task(f"{tier} stuck {i}", actor="ava", visibility=tier)["id"]
        work.update_task(t, status="in_progress", actor="ava")
    fresh_db.execute("UPDATE tasks SET updated_at = ?", (_ago(20),))
    out = insights._r_aging_wip()
    assert out and out[0]["n"] == 4
    assert "private stuck" not in str(out)


def test_a_proposal_on_a_private_row_stays_out_of_the_review_receipts(fresh_db):
    """Both review rules store proposal summaries in `findings`, which has no
    tier and is never pruned. A summary quotes the row it would change."""
    from app.services import insights, review, scope, users, work

    users.ensure_user("scribe", kind="agent")
    hidden = work.create_task("ZZSECRETZZ", actor="ava", visibility="private")["id"]
    open_row = work.create_task("open work", actor="ava")["id"]
    ids = [
        review.propose_change(
            "task", "update", {"title": f"x{i}"}, summary, entity_id=target, actor="scribe"
        )["id"]
        for i, (summary, target) in enumerate(
            [("ZZSECRETZZ", hidden)] + [("open work", open_row)] * 9
        )
    ]
    fresh_db.execute("UPDATE pending_changes SET created_at = ?", (_ago(9),))
    stalled = insights._r_review_stall()
    assert stalled and "open work" in str(stalled)
    assert "ZZSECRETZZ" not in str(stalled)

    for change_id in ids:
        review.reject_change(
            change_id, "no", actor="ava", strong=True, viewer=scope.Viewer("ava", True)
        )
    spike = insights._r_rejection_spike()
    assert spike and "open work" in str(spike)
    assert "ZZSECRETZZ" not in str(spike)


def test_review_stall_and_question_aging(client, fresh_db):
    from app.services import insights, review

    p = review.propose_change("note", "create", {"topic": "t", "content": "c"})
    fresh_db.execute("UPDATE pending_changes SET created_at = ? WHERE id = ?", (_ago(9), p["id"]))
    out = insights._r_review_stall()
    assert out and out[0]["severity"] == "high"

    q = client.post("/api/questions", json={"question": "anyone?"}).json()
    fresh_db.execute("UPDATE questions SET created_at = ? WHERE id = ?", (_ago(6), q["id"]))
    qf = insights._r_question_aging()
    assert qf and qf[0]["subject"] == f"question-{q['id']}"


def test_promise_rules(client, fresh_db):
    from app.services import insights

    c = client.post(
        "/api/promises",
        json={
            "promise": "board demo",
            "to_whom": "CEO",
            "due_date": (datetime.now(UTC).date() + timedelta(days=3)).isoformat(),
        },
    ).json()
    out = insights._r_promises_external()
    assert any(f["rule_id"] == "promise_due" for f in out)

    client.post(f"/api/promises/{c['id']}/status", json={"status": "missed"})
    out = insights._r_promises_external()
    assert any(f["rule_id"] == "promise_missed" and f["severity"] == "high" for f in out)


def test_only_a_promise_the_team_gave_an_outsider_files_a_finding(fresh_db):
    """A received promise also defaults to the external audience. Counted here,
    the other party's miss reaches the digest as a promise the team broke."""
    from app.services import insights, promises

    soon = (insights._today() + timedelta(days=3)).isoformat()
    received = promises.add_promise(
        "vendor patch", "us", due_date=soon, direction="received", actor="ava"
    )["id"]
    internal = promises.add_promise(
        "team demo", "the team", due_date=soon, audience="team", actor="ava"
    )["id"]
    assert insights._r_promises_external() == []
    for promise_id in (received, internal):
        promises.update_promise(promise_id, "missed", actor="ava")
    assert insights._r_promises_external() == []


def test_decision_decay_rule(client, fresh_db):
    from app.services import collab, insights

    for i in range(3):
        client.post(
            "/api/decisions", json={"title": f"d{i}", "decision": "x", "review_by": "2026-01-01"}
        )
    collab.sweep_stale_decisions()
    out = insights._r_decision_decay()
    assert out and out[0]["n"] == 3


def test_evidence_gap_fires_on_delegated_work_with_no_worklog(fresh_db, monkeypatch):
    """The trust loop measuring itself: a sponsor accepted an agent's work
    with nothing to audit. A delegated task with a worklog note stays silent,
    and a plain human task stays silent however it closes - judging every
    person's closing hygiene is what the anti-surveillance rule refuses."""
    from app import config
    from app.services import delegation, insights, users, work

    monkeypatch.setattr(config, "AGENT_REVIEW", False)
    users.ensure_user("mira")

    bare = work.create_task(title="accepted on trust", actor="mira")
    delegation.delegate_task(bare["id"], "scout", "mira", actor="mira", mint_authorized=True)
    work.update_task(bare["id"], status="done", actor="mira")

    noted = work.create_task(title="accepted with notes", actor="mira")
    delegation.delegate_task(noted["id"], "scout", "mira", actor="mira", mint_authorized=True)
    delegation.report_progress(noted["id"], "probe scaffolded, tests pass", actor="scout")
    work.update_task(noted["id"], status="done", actor="mira")

    human = work.create_task(title="a person's own task", actor="mira")
    work.update_task(human["id"], status="done", actor="mira")

    fired = insights._r_evidence_gap()
    assert [f["subject"] for f in fired] == [f"task-{bare['id']}"]
    assert fired[0]["receipt"]["agent"] == "scout"
    assert fired[0]["receipt"]["sponsor"] == "mira"


def test_a_persisting_condition_is_one_row_across_weeks(fresh_db, monkeypatch):
    """run_findings mints one row per ISO week while a condition holds, and the
    feed showed both - the same broken cron as two problems, last week's badge
    beside this week's blank. One row per (rule, subject) now, and a verdict on
    any week's row travels to the surviving one."""
    from datetime import timedelta

    from app import config
    from app.services import insights

    monkeypatch.setattr(config, "SCHEDULER_ENABLED", True)
    fresh_db.execute(
        "INSERT INTO job_outcomes (job, status, detail, duration_ms, created_at)"
        " VALUES ('daily-digest', 'ok', '', 0, '2020-01-01T00:00:00+00:00')"
    )
    first = insights.run_findings(actor="tester")
    old_row = next(f for f in first["findings"] if f["rule_id"] == "job_stale")

    week_later = insights._today() + timedelta(weeks=1)
    monkeypatch.setattr(insights, "_today", lambda: week_later)
    second = insights.run_findings(actor="tester")
    assert any(f["rule_id"] == "job_stale" for f in second["findings"])

    stale = [f for f in insights.list_findings() if f["rule_id"] == "job_stale"]
    assert len(stale) == 1
    assert stale[0]["weeks_firing"] == 2
    assert stale[0]["first_week"] < stale[0]["week"]
    assert stale[0]["audience"] == "system"
    assert stale[0]["label"] == "Scheduled job"

    # the verdict lands on last week's row id; the feed's surviving row carries it
    insights.disposition_finding(old_row["id"], "dismissed", actor="tester")
    stale = [f for f in insights.list_findings() if f["rule_id"] == "job_stale"]
    assert stale[0]["disposition"] == "dismissed"


def test_run_findings_dedupes_within_week(client, fresh_db):
    from app.services import insights

    q = client.post("/api/questions", json={"question": "still open?"}).json()
    fresh_db.execute("UPDATE questions SET created_at = ? WHERE id = ?", (_ago(6), q["id"]))
    first = insights.run_findings()
    assert first["new"] >= 1
    second = insights.run_findings()
    assert second["new"] == 0  # same week, same subjects - silence

    stored = insights.list_findings()
    question = next(f for f in stored if f["rule_id"] == "question_aging")
    assert question["audience"] == "team"
    assert question["label"] == "Question aging"


def test_adoption_findings_cannot_crowd_a_team_finding_out_of_the_list(client, fresh_db):
    """feature_unadopted files one low finding per unadopted field-guide card,
    after every team rule. Newest-id-first let those rows fill the cap, so the
    list dropped the team's aging question once 50 cards were past grace."""
    from app.services import insights

    q = client.post("/api/questions", json={"question": "still open?"}).json()
    fresh_db.execute("UPDATE questions SET created_at = ? WHERE id = ?", (_ago(6), q["id"]))
    minted = insights.run_findings()["findings"]
    adoption = [f for f in minted if f["rule_id"] == "feature_unadopted"]
    assert adoption, "the field guide has cards past their grace window"

    capped = insights.list_findings(limit=len(adoption))
    assert "question_aging" in [f["rule_id"] for f in capped]
    everything = insights.list_findings(limit=len(minted))
    adoption_order = [f["rule_id"] == "feature_unadopted" for f in everything]
    assert adoption_order == sorted(adoption_order)


def test_digest_carries_top_findings(client, fresh_db):
    from app.services import digest, insights

    q = client.post("/api/questions", json={"question": "digest me?"}).json()
    fresh_db.execute("UPDATE questions SET created_at = ? WHERE id = ?", (_ago(6), q["id"]))
    insights.run_findings()
    md = digest.build_digest()
    assert "Findings this week" in md
    assert "digest me" in md


def test_digest_findings_capped_at_three(client, fresh_db):
    from app.services import insights

    for i in range(5):
        q = client.post("/api/questions", json={"question": f"q{i}?"}).json()
        fresh_db.execute("UPDATE questions SET created_at = ? WHERE id = ?", (_ago(6), q["id"]))
    insights.run_findings()
    assert len(insights.digest_findings()) == 3


def test_insights_endpoint_shape(client):
    out = client.get("/api/insights").json()
    for key in (
        "mttr",
        "automation_ratio",
        "review_trend",
        "intake_funnel",
        "token_spend_weekly",
        "adoption",
        "findings",
    ):
        assert key in out
    assert client.get("/api/findings").json() == []


def test_finding_feedback_kind_accepted(client):
    r = client.post(
        "/api/feedback",
        json={"kind": "finding", "input_text": "mttr_regression #4", "verdict": "up"},
    )
    assert r.status_code == 200


def test_automation_ratio_counts_origins(client, fresh_db):
    from app.services import insights, work

    client.post("/api/tasks", json={"title": "human task"})
    work.create_task("agent task", actor="agent", origin="agent")
    ratio = insights.automation_ratio()
    assert ratio and ratio[-1]["total"] >= 2
    assert 0 < ratio[-1]["automation_share"] < 1


def test_every_findings_rule_runs(fresh_db):
    """Call each rule DIRECTLY, so a broken one fails here.

    run_findings catches per rule and logs, which is right in production - one
    broken rule must not take the weekly digest down - but it means a rule
    whose SQL no longer parses returns silently forever, and silence is what a
    clean run looks like. Every other test in this file goes through
    run_findings, so none of them can tell the difference. A PostgreSQL
    migration left `SUM(<boolean>)` in one rule and every suite still passed.
    """
    from app.services.insights import RULES

    broken = []
    for rule in RULES:
        try:
            rule()
        except Exception as exc:
            broken.append(f"{rule.__name__}: {type(exc).__name__}: {exc}")
    assert not broken, "findings rules that cannot run:\n" + "\n".join(broken)


def test_one_broken_rule_is_logged_and_costs_only_its_own_finding(fresh_db, monkeypatch, caplog):
    """Silence is a valid output only when the rules ran, so a rule that
    crashes must say so, and the rules after it must still file."""
    from app.services import insights

    def _r_broken():
        raise RuntimeError("no such column")

    def _r_after():
        return [insights._finding("aging_wip", "medium", "still filed", {})]

    monkeypatch.setattr(insights, "RULES", (_r_broken, _r_after))
    assert insights.run_findings()["new"] == 1
    assert "_r_broken crashed" in caplog.text


def test_task_abandoned_fires_on_spike_then_silence_only(client, fresh_db):
    from app.services import delegation, insights, work
    from app.services.users import ensure_user

    ensure_user("research-agent", kind="agent")
    ensure_user("sponsor", kind="human")
    t = work.create_task("port the exporter", actor="sponsor")
    delegation.delegate_task(
        t["id"], agent="research-agent", sponsor="sponsor", actor="sponsor", mint_authorized=True
    )
    for actor in ("research-agent", "sponsor", "research-agent"):
        delegation.report_progress(t["id"], "moved it forward", actor=actor)
    # recently active: not abandoned, whatever the note count
    assert insights._r_task_abandoned() == []

    fresh_db.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (_ago(20), t["id"]))
    fresh_db.execute(
        "UPDATE task_worklog SET created_at = ? WHERE task_id = ?", (_ago(20), t["id"])
    )
    out = insights._r_task_abandoned()
    assert out and out[0]["subject"] == f"task:{t['id']}"
    assert "3 worklog notes from 2 people" in out[0]["message"]
    # the receipt names the work, never the people
    assert "sponsor" not in str(out[0]["receipt"])

    # one author working alone is aging_wip's territory, not a walk-away
    fresh_db.execute("UPDATE task_worklog SET author = 'sponsor' WHERE task_id = ?", (t["id"],))
    assert insights._r_task_abandoned() == []


def test_a_finding_that_fires_again_after_its_disposition_lapses_is_unlabelled(
    client, fresh_db, monkeypatch
):
    """_suppressed() lets a finding fire again once a dismissal is 28 days old
    or a deferral has passed. Labelled with the old verdict, the new row never
    reached Needs a call (intervention.py keeps unlabelled rows only), and
    /insights hid the buttons that would act on it."""
    from datetime import timedelta

    from app import config
    from app.services import insights

    monkeypatch.setattr(config, "SCHEDULER_ENABLED", True)
    fresh_db.execute(
        "INSERT INTO job_outcomes (job, status, detail, duration_ms, created_at)"
        " VALUES ('daily-digest', 'ok', '', 0, '2020-01-01T00:00:00+00:00')"
    )
    first = next(
        f for f in insights.run_findings(actor="tester")["findings"] if f["rule_id"] == "job_stale"
    )
    insights.disposition_finding(first["id"], "dismissed", actor="tester")
    fresh_db.execute("UPDATE finding_dispositions SET created_at = '2020-01-01T00:00:00+00:00'")
    later = insights._today() + timedelta(weeks=5)
    monkeypatch.setattr(insights, "_today", lambda: later)
    insights.run_findings(actor="tester")
    stale = next(f for f in insights.list_findings() if f["rule_id"] == "job_stale")
    assert stale["id"] != first["id"]
    assert stale["disposition"] == ""


def test_a_converted_finding_keeps_its_label_when_it_fires_again(client, fresh_db, monkeypatch):
    from datetime import timedelta

    from app import config
    from app.services import insights

    monkeypatch.setattr(config, "SCHEDULER_ENABLED", True)
    fresh_db.execute(
        "INSERT INTO job_outcomes (job, status, detail, duration_ms, created_at)"
        " VALUES ('daily-digest', 'ok', '', 0, '2020-01-01T00:00:00+00:00')"
    )
    first = next(
        f for f in insights.run_findings(actor="tester")["findings"] if f["rule_id"] == "job_stale"
    )
    insights.disposition_finding(first["id"], "converted", actor="tester")
    later = insights._today() + timedelta(weeks=1)
    monkeypatch.setattr(insights, "_today", lambda: later)
    insights.run_findings(actor="tester")
    stale = next(f for f in insights.list_findings() if f["rule_id"] == "job_stale")
    assert stale["disposition"] == "converted"


def test_the_digest_keeps_team_findings_ahead_of_field_guide_adoption(client, fresh_db):
    """One adoption row per unused card, all low: filed first, they took all
    three digest slots and the aging question never reached the digest."""
    from app import db
    from app.services import insights

    week = insights._week()
    for card in ("capture", "model_pick", "chat_model"):
        fresh_db.execute(
            "INSERT INTO findings (rule_id, subject, severity, message, week, created_at)"
            " VALUES (?, ?, 'low', ?, ?, ?)",
            (insights.ADOPTION_RULE, card, f"{card} has zero first-uses", week, db.now()),
        )
    fresh_db.execute(
        "INSERT INTO findings (rule_id, subject, severity, message, week, created_at)"
        " VALUES ('question_aging', 'q1', 'low', 'question #1 has waited 6 days', ?, ?)",
        (week, db.now()),
    )
    assert insights.digest_findings()[0]["rule_id"] == "question_aging"


def test_a_runaway_turn_is_reported_once_across_a_week_boundary(client, fresh_db, monkeypatch):
    """The subject is one turn, but the dedupe keys on the ISO week, so the
    same turn filed again the next week while it stayed in the 7-day window."""
    from app import db
    from app.services import insights

    fresh_db.execute(
        "INSERT INTO usage_log (thread_id, agent_name, model_id, input_tokens,"
        " output_tokens, cycles, latency_ms, created_at) VALUES ('t', 'bot', 'm', 1, 1, ?, 5, ?)",
        (insights.TURN_CYCLE_ALARM + 5, db.now()),
    )
    insights.run_findings(actor="tester")
    monkeypatch.setattr(insights, "_week", lambda *a: "2099-W01")
    insights.run_findings(actor="tester")
    rows = fresh_db.query("SELECT week FROM findings WHERE rule_id = 'turn_runaway'")
    assert len(rows) == 1


def test_a_ledger_adoption_is_reported_once_across_a_week_boundary(client, fresh_db, monkeypatch):
    from app import db
    from app.services import insights

    db.log_activity("system", "adopt_unchained", "adopted 1 row (1 expected)")
    insights.run_findings(actor="tester")
    monkeypatch.setattr(insights, "_week", lambda *a: "2099-W01")
    insights.run_findings(actor="tester")
    rows = fresh_db.query("SELECT week FROM findings WHERE rule_id = 'ledger_rows_adopted'")
    assert len(rows) == 1


def test_a_standup_that_says_none_files_no_blocker(client, fresh_db):
    for text in ("None", "none.", "N/A", "nothing", "-"):
        client.post("/api/standups", json={"yesterday": "a", "today": "b", "blockers": text})
    assert fresh_db.query("SELECT id FROM blockers") == []


def test_the_oldest_token_week_is_a_whole_week(client, fresh_db, monkeypatch):
    """The window started 8 weeks back to the day, so the oldest bar counted
    only the days after that weekday and read as a drop in spend."""
    from datetime import date

    from app.services import insights

    monkeypatch.setattr(insights, "_today", lambda: date(2026, 9, 23))  # a Wednesday
    fresh_db.execute(
        "INSERT INTO usage_log (thread_id, agent_name, model_id, input_tokens,"
        " output_tokens, cycles, latency_ms, created_at) VALUES"
        " ('t', 'bot', 'm', 5, 5, 1, 5, '2026-07-27T12:00:00+00:00')"  # Monday of the oldest week
    )
    weeks = insights.token_spend_weekly()
    assert weeks and weeks[0]["tokens"] == 10
