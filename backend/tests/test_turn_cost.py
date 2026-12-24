"""Turn cost as a durable record: the thread→engagement link, price-table
cost estimates, the honest unpriced counts, and the budget findings rule.

Costs are ESTIMATES from the operator's price table, computed at write time so
a later price change never rewrites history. No price means cost NULL - never
zero, because zero would silently understate spend."""

import importlib
from datetime import UTC

import pytest

from app import config, db
from app.services import chat_threads, engagements, usage


@pytest.fixture(autouse=True)
def _restore_config():
    yield
    importlib.reload(config)


def _thread(owner: str = "tester", tid: str = "t1") -> str:
    chat_threads.log_message(tid, owner, "user", "hello")
    return tid


def test_prices_parse_and_degrade(monkeypatch):
    monkeypatch.setenv("SKEIN_MODEL_PRICES", '{"m1": [3, 15]}')
    cfg = importlib.reload(config)
    assert cfg.MODEL_PRICES == {"m1": (3.0, 15.0)}
    assert cfg.MODEL_PRICES_ERROR == ""

    monkeypatch.setenv("SKEIN_MODEL_PRICES", '{"m1": "cheap"}')
    cfg = importlib.reload(config)
    assert cfg.MODEL_PRICES == {}
    assert "SKEIN_MODEL_PRICES" in cfg.MODEL_PRICES_ERROR

    monkeypatch.setenv("SKEIN_MODEL_PRICES", '{"m1": [3, -1]}')
    cfg = importlib.reload(config)
    assert cfg.MODEL_PRICES == {}  # a negative price is a typo, not a rebate


@pytest.mark.parametrize("bad", ["lots", "nan", "1e999", "-5"])
def test_a_bad_budget_degrades_and_says_so(monkeypatch, bad):
    monkeypatch.setenv("SKEIN_MONTHLY_BUDGET_USD", bad)
    cfg = importlib.reload(config)
    assert cfg.MONTHLY_BUDGET_USD == 0.0
    assert "SKEIN_MONTHLY_BUDGET_USD" in cfg.MODEL_PRICES_ERROR
    # the model summary blames the price file for this one
    assert cfg.MODEL_PRICE_TABLE_ERROR == ""


def test_cost_is_computed_at_write_time_and_null_without_a_price(fresh_db, monkeypatch):
    monkeypatch.setattr(config, "MODEL_PRICES", {"priced": (2.0, 10.0)})
    usage.record_chat_usage("t1", "chief-of-staff", "priced", 1_000_000, 100_000)
    usage.record_chat_usage("t1", "chief-of-staff", "mystery", 1_000_000, 100_000)
    rows = db.query("SELECT model_id, cost_usd FROM usage_log ORDER BY id")
    assert rows[0]["cost_usd"] == pytest.approx(2.0 + 1.0)
    assert rows[1]["cost_usd"] is None  # honest, not zero

    # a later price change must not rewrite history
    monkeypatch.setattr(config, "MODEL_PRICES", {"priced": (200.0, 1000.0)})
    assert db.query("SELECT cost_usd FROM usage_log ORDER BY id")[0]["cost_usd"] == pytest.approx(
        3.0
    )


def test_summary_counts_what_the_estimate_cannot_see(fresh_db, monkeypatch):
    monkeypatch.setattr(config, "MODEL_PRICES", {"priced": (1.0, 1.0)})
    usage.record_chat_usage("t1", "a", "priced", 500_000, 500_000)
    usage.record_chat_usage("t1", "a", "mystery", 500_000, 500_000)
    by_model = {r["model_id"]: r for r in usage.usage_summary()}
    assert by_model["priced"]["cost_usd"] == pytest.approx(1.0)
    assert by_model["priced"]["unpriced_calls"] == 0
    assert by_model["mystery"]["cost_usd"] is None
    assert by_model["mystery"]["unpriced_calls"] == 1


def test_linking_a_thread_requires_owning_it_and_a_real_engagement(fresh_db):
    _thread(owner="ava")
    engagements.create_engagement("probe", actor="ava")
    with pytest.raises(ValueError):
        chat_threads.update_thread("t1", "intruder", engagement_id=1)
    with pytest.raises(db.NotFound):
        chat_threads.update_thread("t1", "ava", engagement_id=99)
    row = chat_threads.update_thread("t1", "ava", engagement_id=1)
    assert row["engagement_id"] == 1
    row = chat_threads.update_thread("t1", "ava", engagement_id=0)  # 0 clears
    assert row["engagement_id"] is None


def test_engagement_costs_join_through_the_link(fresh_db, monkeypatch):
    monkeypatch.setattr(config, "MODEL_PRICES", {"m": (1.0, 1.0)})
    engagements.create_engagement("linked one", actor="ava")
    _thread(owner="ava", tid="linked")
    _thread(owner="ava", tid="loose")
    chat_threads.update_thread("linked", "ava", engagement_id=1)
    usage.record_chat_usage("linked", "a", "m", 1_000_000, 0)
    usage.record_chat_usage("loose", "a", "m", 0, 2_000_000)
    usage.record_chat_usage("gone-thread", "a", "mystery", 9, 9)

    rows = {r["engagement"]: r for r in usage.engagement_costs()}
    assert rows["linked one"]["cost_usd"] == pytest.approx(1.0)
    # unlinked and deleted threads land in one honest bucket, not nowhere
    assert rows["(unlinked)"]["cost_usd"] == pytest.approx(2.0)
    assert rows["(unlinked)"]["unpriced_calls"] == 1


def test_a_run_without_a_chat_thread_bills_its_own_engagement(fresh_db):
    """The agent runner's thread is no chat thread, so the row carries the
    engagement. Read from the thread alone, the spend links to nothing."""
    eid = engagements.create_engagement("wake work", actor="ava")["id"]
    usage.record_chat_usage("wake:scout:1", "scout", "m", 9, 9, engagement_id=eid)
    (row,) = usage.engagement_costs()
    assert (row["engagement"], row["engagement_id"]) == ("wake work", eid)


def test_month_to_date_reports_budget_and_blind_spots(fresh_db, monkeypatch, pinned_clock):
    monkeypatch.setattr(config, "MODEL_PRICES", {"m": (1.0, 1.0)})
    monkeypatch.setattr(config, "MONTHLY_BUDGET_USD", 50.0)
    usage.record_chat_usage("t1", "a", "m", 1_000_000, 0)
    usage.record_chat_usage("t1", "a", "mystery", 1, 1)
    month = usage.month_to_date()
    assert month["cost_usd"] == pytest.approx(1.0)
    assert month["unpriced_calls"] == 1
    assert month["budget_usd"] == 50.0


def test_budget_rule_is_off_without_a_budget(fresh_db, monkeypatch):
    from app.services import insights

    monkeypatch.setattr(config, "MONTHLY_BUDGET_USD", 0.0)
    assert insights._r_budget() == []


def test_budget_rule_fires_at_the_ceiling(fresh_db, monkeypatch, pinned_clock):
    from app.services import insights

    monkeypatch.setattr(config, "MODEL_PRICES", {"m": (1.0, 1.0)})
    monkeypatch.setattr(config, "MONTHLY_BUDGET_USD", 2.0)
    usage.record_chat_usage("t1", "a", "m", 1_000_000, 0)
    assert insights._r_budget() == []  # $1 of a $2 budget
    usage.record_chat_usage("t1", "a", "m", 1_000_000, 0)
    fired = insights._r_budget()
    assert len(fired) == 1
    assert fired[0]["rule_id"] == "budget"
    assert fired[0]["severity"] == "high"
    assert "$2.00" in fired[0]["message"]


def test_budget_rule_refuses_to_claim_under_budget_when_it_cannot_measure(
    fresh_db, monkeypatch, pinned_clock
):
    """Budget set, calls made, nothing priced: silence would read as 'under
    budget' while nothing was being counted."""
    from app.services import insights

    monkeypatch.setattr(config, "MODEL_PRICES", {})
    monkeypatch.setattr(config, "MONTHLY_BUDGET_USD", 10.0)
    usage.record_chat_usage("t1", "a", "mystery", 1000, 1000)
    fired = insights._r_budget()
    assert len(fired) == 1
    assert "cannot be measured" in fired[0]["message"]
    assert fired[0]["severity"] == "medium"


def test_budget_rule_states_its_blind_spot_when_partially_priced(
    fresh_db, monkeypatch, pinned_clock
):
    from app.services import insights

    monkeypatch.setattr(config, "MODEL_PRICES", {"m": (1.0, 1.0)})
    monkeypatch.setattr(config, "MONTHLY_BUDGET_USD", 1.0)
    usage.record_chat_usage("t1", "a", "m", 1_000_000, 0)
    usage.record_chat_usage("t1", "a", "mystery", 1, 1)
    fired = insights._r_budget()
    assert len(fired) == 1
    assert "unpriced" in fired[0]["message"]


def test_patch_link_via_route_and_reject_typos(client, fresh_db):
    from app.services import engagements as eng

    eng.create_engagement("probe", actor="tester")
    client.post("/api/chat", json={"thread_id": "t-link", "message": "todo: seed the thread"})
    r = client.patch("/api/chats/t-link", json={"engagement_id": 1})
    assert r.status_code == 200
    assert r.json()["engagement_id"] == 1

    r = client.patch("/api/chats/t-link", json={"engagment_id": 0})  # typo'd field
    assert r.status_code == 422  # not a silent no-op

    assert client.patch("/api/chats/t-link", json={"engagement_id": 99}).status_code == 404


def test_usage_endpoint_shape(client, fresh_db):
    body = client.get("/api/usage").json()
    assert set(body) == {"models", "engagements", "month", "prices_error"}
    assert body["month"]["budget_usd"] is None  # off by default


def test_the_thread_list_carries_the_link(client, fresh_db):
    """The sidebar drives three behaviors off engagement_id - the update path
    returned it while the LIST path silently dropped it, so the link was
    invisible and unclearable from the UI."""
    from app.services import engagements as eng

    eng.create_engagement("probe", actor="tester")
    client.post("/api/chat", json={"thread_id": "t-list", "message": "todo: seed"})
    client.patch("/api/chats/t-list", json={"engagement_id": 1})
    rows = client.get("/api/chats").json()
    row = next(r for r in rows if r["id"] == "t-list")
    assert row["engagement_id"] == 1


@pytest.mark.parametrize(
    "raw",
    [
        '{"m": [Infinity, 1]}',  # json.loads parses the bare Infinity token
        '{"m": [true, 5]}',  # bool is an int in Python
        '{"m": [1e999, 1]}',  # parses as inf
    ],
)
def test_prices_refuse_values_the_operator_never_wrote(monkeypatch, raw):
    """inf would 500 /api/usage at render (JSONResponse forbids NaN/inf), and
    true would price a model at $1.00 - both silently, both wrong."""
    monkeypatch.setenv("SKEIN_MODEL_PRICES", raw)
    cfg = importlib.reload(config)
    assert cfg.MODEL_PRICES == {}
    assert "SKEIN_MODEL_PRICES" in cfg.MODEL_PRICES_ERROR


def test_engagement_costs_since_overrides_the_trailing_window(fresh_db, monkeypatch):
    """The discriminating case the first version of this test missed: a turn
    INSIDE the trailing 30 days but BEFORE the bound must be excluded. (The
    first version seeded 40 days back - outside both windows - so it passed
    against the unfixed code and pinned nothing.)"""
    from datetime import datetime, timedelta

    from app.services import chat_threads as ct

    monkeypatch.setattr(config, "MODEL_PRICES", {"m": (1.0, 1.0)})
    engagements.create_engagement("recent but out of bounds", actor="ava")
    ct.log_message("old", "ava", "user", "x")
    ct.update_thread("old", "ava", engagement_id=1)
    usage.record_chat_usage("old", "a", "m", 90_000_000, 0)
    ten_days_ago = (datetime.now(UTC) - timedelta(days=10)).isoformat(timespec="seconds")
    db.execute("UPDATE usage_log SET created_at = ? WHERE thread_id = 'old'", (ten_days_ago,))

    assert usage.engagement_costs()  # trailing window sees it
    five_days_ago = (datetime.now(UTC) - timedelta(days=5)).isoformat(timespec="seconds")
    assert usage.engagement_costs(since=five_days_ago) == []  # the bound wins


def test_budget_receipt_is_month_bounded(fresh_db, monkeypatch, pinned_clock):
    """A finding that says THIS month is over budget must not name last
    month's biggest spender as its evidence. Seeds the prior month at one hour
    before the month start - inside the trailing-30d window on most calendar
    days, so the buggy trailing-window receipt would include it."""
    from datetime import timedelta

    from app.services import chat_threads as ct
    from app.services import insights

    monkeypatch.setattr(config, "MODEL_PRICES", {"m": (1.0, 1.0)})
    monkeypatch.setattr(config, "MONTHLY_BUDGET_USD", 0.5)
    engagements.create_engagement("last month", actor="ava")
    engagements.create_engagement("this month", actor="ava")
    ct.log_message("old", "ava", "user", "x")
    ct.log_message("new", "ava", "user", "x")
    ct.update_thread("old", "ava", engagement_id=1)
    ct.update_thread("new", "ava", engagement_id=2)

    usage.record_chat_usage("old", "a", "m", 90_000_000, 0)  # $90, last month
    month_start = pinned_clock.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    just_before = (month_start - timedelta(hours=1)).isoformat(timespec="seconds")
    db.execute("UPDATE usage_log SET created_at = ? WHERE thread_id = 'old'", (just_before,))
    usage.record_chat_usage("new", "a", "m", 1_000_000, 0)  # $1, this month

    fired = insights._r_budget()
    assert len(fired) == 1
    tops = [t["engagement"] for t in fired[0]["receipt"]["top_engagements"]]
    assert "this month" in tops
    assert "last month" not in tops


def test_engagement_names_dedupe_case_insensitively(fresh_db):
    """The chat panel snaps case-insensitively against the OPEN list only, so
    a case-variant of a CLOSED engagement's name reached create() - which was
    case-sensitive, silently forking usage rollups across near-duplicates."""
    engagements.create_engagement("Alpha", actor="ava")
    engagements.update_engagement(1, status="closed", conclusion="stopped", actor="ava")
    with pytest.raises(ValueError, match="already exists"):
        engagements.create_engagement("alpha", actor="ava")


def test_rename_cannot_reopen_the_case_variant_fork(fresh_db):
    """A rename must not create a case variant of another engagement:
    update_engagement(name="APOLLO") beside "Apollo" forks rollups exactly the
    way the create check prevents. Re-casing an engagement's OWN name stays
    legal."""
    engagements.create_engagement("Apollo", actor="ava")
    engagements.create_engagement("Beta", actor="ava")
    with pytest.raises(ValueError, match="already exists"):
        engagements.update_engagement(2, name="APOLLO", actor="ava")
    result = engagements.update_engagement(1, name="APOLLO", actor="ava")  # own re-case
    assert "name" in result["updated"]


class _MeteredAgent:
    """A metrics-bearing fake: what mock never provides, which is why the
    usage-recording path had zero route-level coverage and two real bugs
    (persona-suffixed thread id, hardcoded model id) survived the suite."""

    def __init__(self, model_id: str = "persona-model"):
        from types import SimpleNamespace

        self.event_loop_metrics = SimpleNamespace(
            accumulated_usage={"inputTokens": 1_000_000, "outputTokens": 0},
            accumulated_metrics={"latencyMs": 5},
            cycle_count=1,
        )
        self.model = SimpleNamespace(get_config=lambda: {"model_id": model_id})

    async def stream_async(self, message):
        yield {"data": "done"}


def test_usage_logs_the_base_thread_and_the_agents_own_model(client, fresh_db, monkeypatch):
    """Two route-level pins the suite lacked. The thread id must be the BASE
    id - the persona session id carries a --slug suffix that matches no
    chat_threads row, silently dropping linked-persona spend to (unlinked).
    The model id must be the AGENT's - a persona override priced at the
    deployment model's rate misattributes and miscosts every overridden turn."""
    monkeypatch.setattr(config, "MODEL_PRICES", {"persona-model": (1.0, 1.0)})
    monkeypatch.setattr(
        "app.routes.chat.build_agent", lambda *a, **k: _MeteredAgent("persona-model")
    )
    r = client.post(
        "/api/chat", json={"thread_id": "t-metered", "message": "/as code-reviewer hello"}
    )
    assert r.status_code == 200
    row = db.query_row("SELECT thread_id, model_id, cost_usd, agent_name FROM usage_log")
    assert row["thread_id"] == "t-metered"  # base id, not t-metered--code-reviewer
    assert row["model_id"] == "persona-model"  # the agent's model, not config.MODEL_ID
    assert row["cost_usd"] == pytest.approx(1.0)  # priced at the RIGHT model's rate
    assert row["agent_name"] == "code-reviewer"


def test_record_chat_usage(fresh_db):
    from app.services.usage import record_chat_usage

    record_chat_usage("thread-1", "chief-of-staff", "mock", 10, 20, cycles=2, latency_ms=5)
    row = fresh_db.query_row("SELECT * FROM usage_log")
    assert row["input_tokens"] == 10 and row["output_tokens"] == 20


def test_a_flock_turn_logs_spend_per_member_via_the_close(client, fresh_db, monkeypatch):
    """Member spend rides the member queues into _close_turn, which runs in a
    threadpool on the success path. An inline INSERT in each member's finally
    runs on the event loop, once per member, and one slow write there stalls
    every open SSE stream in the process. Same rows, off the loop."""
    monkeypatch.setattr("app.routes.chat.build_agent", lambda *a, **k: _MeteredAgent("m"))
    with client.stream(
        "POST", "/api/chat", json={"thread_id": "fm", "message": "/flock engineering hello"}
    ) as resp:
        assert resp.status_code == 200
        resp.read()
    rows = db.query("SELECT agent_name, thread_id FROM usage_log ORDER BY id")
    assert [r["agent_name"] for r in rows] == [
        "backend-architect",
        "code-reviewer",
        "minimal-change-engineer",
    ]
    assert all(r["thread_id"] == "fm" for r in rows)


def test_a_stopped_flock_turn_still_records_what_it_spent(client, fresh_db, monkeypatch):
    """services/flocks.py::record_trace exists because a stopped turn still
    produced spend. Moving the spend row onto the member queue broke that for
    usage_log: a cancelled member reaches its finally on a LATER loop
    iteration, so cancel-and-move-on left every row on a queue nobody would
    read again, and three members that had already burned tokens recorded
    zero."""
    import asyncio

    from app.routes import chat as chat_route
    from app.services import flocks

    class Slow(_MeteredAgent):
        async def stream_async(self, message):
            # spend FIRST, then hang: a member cancelled before build_agent
            # returns has genuinely nothing to record, and testing that shape
            # proves nothing about the row this test is about
            yield {"data": "spent"}
            await asyncio.sleep(3600)

    monkeypatch.setattr("app.routes.chat.build_agent", lambda *a, **k: Slow("m"))
    fdef = flocks.get_flock("engineering")

    async def drive():
        agen = chat_route._flock_stream(fdef, "stopped-spend", "tester", "hi", "/flock x hi")
        # exactly two: the masthead and the member's one chunk. A third
        # __anext__ blocks on the reader's queue forever, because the member
        # is asleep - the test would hang before it ever reached aclose
        for _ in range(2):
            await agen.__anext__()
        await asyncio.create_task(agen.aclose())

    asyncio.run(drive())
    # The FIRST member specifically, not a count: the reader consumed its
    # chunk, so it provably built an agent and spent. Members 2 and 3 race -
    # cancellation can land while they are still inside build_agent, and a
    # member that never built one has honestly nothing to record. Asserting
    # three made this pass or fail on scheduling.
    spent = [r["agent_name"] for r in db.query("SELECT agent_name FROM usage_log")]
    assert fdef["members"][0] in spent, spent


def test_agent_run_spend_attributes_through_the_sole_delegation(fresh_db, monkeypatch):
    """The unattended runner's turns have no linkable chat thread, so all of
    its spend sat under '(unlinked)' however clearly it was one engagement's
    work. Attribution only when EVERY open delegated task resolves to the same
    engagement - a second engagement, or one task outside any, means 0: the
    honest bucket, never a guess."""
    from app.services import delegation, users, work

    monkeypatch.setattr(config, "MODEL_PRICES", {"m": (1.0, 1.0)})
    users.ensure_user("ava")
    eid = engagements.create_engagement("Atlas", actor="ava")["id"]
    t1 = work.create_task("scout the docs", engagement_id=eid, actor="ava")["id"]
    delegation.delegate_task(t1, "scout", "ava", actor="ava", mint_authorized=True)

    assert usage.sole_delegation_engagement("scout") == eid
    usage.record_chat_usage(
        "agent-run-x",
        "scout",
        "m",
        1_000_000,
        0,
        engagement_id=usage.sole_delegation_engagement("scout"),
    )
    rows = {r["engagement"]: r for r in usage.engagement_costs()}
    assert rows["Atlas"]["cost_usd"] == pytest.approx(1.0)

    # a second open delegation OUTSIDE any engagement makes the run ambiguous
    t2 = work.create_task("loose end", actor="ava")["id"]
    delegation.delegate_task(t2, "scout", "ava", actor="ava", mint_authorized=True)
    assert usage.sole_delegation_engagement("scout") == 0


def test_sole_delegation_resolves_through_the_milestone(fresh_db):
    from app.services import delegation, users, work

    users.ensure_user("ava")
    eid = engagements.create_engagement("Atlas", actor="ava")["id"]
    mid = work.create_milestone("m1", actor="ava")["id"]
    work.update_milestone(mid, engagement_id=eid, actor="ava")
    tid = work.create_task("via milestone", milestone_id=mid, actor="ava")["id"]
    delegation.delegate_task(tid, "scout", "ava", actor="ava", mint_authorized=True)
    assert usage.sole_delegation_engagement("scout") == eid


def test_the_spend_card_answers_for_one_window(client, fresh_db, monkeypatch):
    """The header names the calendar month; every section answers for it.
    Unbounded by-model rows and a trailing-30d engagement split under that
    header were three call counts nobody could reconcile on one card."""
    from datetime import date

    monkeypatch.setattr(db, "today", lambda: date(2026, 10, 1))
    # SQL now()::text uses a space instead of db.now()'s T and sorts before
    # the month boundary on its first day.
    for thread_id, created_at in (
        ("t1", "2026-09-30T23:59:59+00:00"),
        ("t2", "2026-10-01T00:00:00+00:00"),
    ):
        monkeypatch.setattr(db, "now", lambda created_at=created_at: created_at)
        usage.record_chat_usage(thread_id, "agent", "m", 10, 10, cycles=1, latency_ms=5)
    out = client.get("/api/usage", headers={"X-User": "tester"}).json()
    month = out["month"]["calls"]
    assert month == 1
    assert sum(m["calls"] for m in out["models"]) == month
    assert sum(e["calls"] for e in out["engagements"]) == month


def test_the_spend_month_starts_at_the_team_midnight(client, fresh_db, monkeypatch):
    """A bare local date against UTC created_at anchored the month to UTC
    midnight: in Tokyo, a call at 03:00 on the 1st counted in the month
    before, and the budget finding named the wrong month's spend."""
    from datetime import date
    from zoneinfo import ZoneInfo

    from app import config, db
    from app.services import usage

    monkeypatch.setattr(config, "TZ", ZoneInfo("Asia/Tokyo"))
    monkeypatch.setattr(db, "today", lambda: date(2026, 9, 15))
    fresh_db.execute(
        "INSERT INTO usage_log (thread_id, agent_name, model_id, input_tokens,"
        " output_tokens, cycles, latency_ms, created_at, cost_usd) VALUES"
        " ('t1', 'agent', 'm', 10, 10, 1, 5, '2026-08-31T18:00:00+00:00', 42),"
        " ('t2', 'agent', 'm', 10, 10, 1, 5, '2026-08-31T14:00:00+00:00', 7)"
    )
    month = usage.month_to_date()
    assert (month["calls"], float(month["cost_usd"])) == (1, 42.0)
    out = client.get("/api/usage", headers={"X-User": "tester"}).json()
    assert sum(m["calls"] for m in out["models"]) == 1
