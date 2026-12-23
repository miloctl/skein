"""Token and cost accounting for agent runs - the service-layer write path
for usage_log (read side: /api/usage and insights).

Costs are ESTIMATES from the operator's SKEIN_MODEL_PRICES table, computed at
write time so a later price change never rewrites history. A model with no
price gets cost NULL - honest, not zero - and every rollup reports how many
rows went unpriced, so a sum is never mistaken for a total.
"""

import contextlib
from datetime import UTC, datetime

from .. import config, db
from . import scope


def model_price(model_id: str) -> tuple[tuple[float, float] | None, str]:
    """The price for future calls and its safe source, never historical cost.

    A (0, 0) pair is unpriced, not free: an unfilled rate and a real $0 are
    indistinguishable in a table, and "honest, not zero" (module docstring)
    must hold on every surface - the menu, the settings summary, and cost_for
    all read THIS merge, so the rule lives here and nowhere else.
    """

    def _known(pair: tuple[float, float] | None) -> tuple[float, float] | None:
        return None if not pair or pair == (0.0, 0.0) else pair

    entry = config.MODELS.get(model_id)
    if entry and entry["price"] is not None:
        # An explicit (0, 0) means unknown and must not fall through to the
        # global table.
        return _known(entry["price"]), "model_menu"
    if pair := _known(config.MODEL_PRICES.get(model_id)):
        return pair, config.MODEL_PRICES_SOURCE
    return None, "unset"


def cost_for(model_id: str, input_tokens: int, output_tokens: int) -> float | None:
    """Estimated USD for one turn, or None when the model has no price.

    model_price() is the ONLY place the two price tables merge: the model
    registry entry wins, and SKEIN_MODEL_PRICES covers everything else.
    """
    pair, _source = model_price(model_id)
    if pair is None:
        return None
    return (input_tokens / 1_000_000) * pair[0] + (output_tokens / 1_000_000) * pair[1]


def row_from_agent(agent, thread_id: str, agent_name: str = "chief-of-staff") -> dict | None:
    """Token accounting from strands event-loop metrics, EXTRACTED only - all
    in-memory reads, no DB. The INSERT is the caller's problem, and where the
    caller runs matters: the flock path extracts on the event loop in a
    cancelled-safe finally, then hands the row to routes/chat.py::_close_turn's threadpool.
    Written inline where it was extracted, one INSERT per member ran on the
    loop that carries every open SSE stream - a round trip per member, on the
    thread every concurrent chat shares.

    Lives in the service layer, not in routes/chat.py where its callers are,
    because agents/team_agent.py's consult and planner tools record their own
    sub-agents' spend: an agents -> routes import to reach it would invert the
    layering, and a sub-agent whose spend nobody records is invisible to
    /api/usage and to the monthly budget.
    """
    try:
        metrics = agent.event_loop_metrics
        usage = dict(getattr(metrics, "accumulated_usage", {}) or {})
        latency = dict(getattr(metrics, "accumulated_metrics", {}) or {})
        input_t = int(usage.get("inputTokens", 0))
        output_t = int(usage.get("outputTokens", 0))
        if not (input_t or output_t):
            return None
        # The agent's own model: a persona can run another model than the
        # deployment's.
        model_id = config.MODEL_ID
        with contextlib.suppress(Exception):
            model_id = agent.model.get_config().get("model_id") or model_id
        return {
            "thread_id": thread_id,
            "agent_name": agent_name,
            "model_id": model_id,
            "input_tokens": input_t,
            "output_tokens": output_t,
            "cycles": int(getattr(metrics, "cycle_count", 0)),
            "latency_ms": int(latency.get("latencyMs", 0)),
        }
    except Exception:
        return None


def record_agent_spend(agent, thread_id: str, agent_name: str, **extra) -> None:
    """The turn's row plus the side rows its conversation manager queued
    (agents/team_agent.py::_PlainSummaries.pending_rows). One call from the
    threadpool that closes a turn, so no path records the turn and forgets
    the summary. Best effort, like every usage write: accounting must never
    fail the turn it describes."""
    row = row_from_agent(agent, thread_id, agent_name)
    if row:
        with contextlib.suppress(Exception):
            record_chat_usage(**row, **extra)
    manager = getattr(agent, "conversation_manager", None)
    pending = getattr(manager, "pending_rows", None)
    if not pending:
        return
    rows, pending[:] = list(pending), []
    for side in rows:
        with contextlib.suppress(Exception):
            record_chat_usage(thread_id=thread_id, **side, **extra)


class BudgetSpent(ValueError):
    """An agent has spent its day's allowance. A ValueError so every existing
    catch still works, and its own class so the unattended runner can tell
    "stop, and it is not your fault" from a real failure and settle the run
    instead of retrying into the ceiling."""


def spent_today(agent: str) -> dict:
    """What one agent identity has spent since the start of the team day.

    Tokens, not dollars: an unpriced model costs NULL, and a ceiling that only
    binds on priced models is no ceiling at all on the deployment most likely
    to need one (keyless local or subscription cloud). Cost rides along for
    the report.

    Counts the rows on this agent's own run and wake threads too
    (agent_runner.run_one names them run:<agent>:… and wake:<agent>:…): a
    consult or planner turn records under its own name there, and counted by
    name alone it escapes the daily ceiling."""
    row = (
        db.query_one(
            "SELECT COUNT(*) AS calls, COALESCE(SUM(input_tokens + output_tokens), 0) AS tokens,"
            " SUM(cost_usd) AS cost FROM usage_log WHERE created_at >= ? AND ("
            " agent_name = ? OR (split_part(thread_id, ':', 1) IN ('run', 'wake')"
            " AND split_part(thread_id, ':', 2) = ?))",
            (db.local_midnight_utc(db.today()), agent, agent),
        )
        or {}
    )
    return {
        "agent": agent,
        "calls": int(row.get("calls") or 0),
        "tokens": int(row.get("tokens") or 0),
        "cost_usd": row.get("cost"),
    }


def assert_within_budget(agent: str) -> None:
    """Refuse the NEXT turn once an agent is past its daily token ceiling.

    Checked before a turn, never mid-turn: a partial turn leaves the agent's
    tool loop half-applied, and the gate has no undo. So the ceiling is a
    threshold that stops the following run, not a hard cap on any one.

    OFF by default (0). It exists for the unattended runner
    (services/agent_runner.py), where no human is watching the stream. The
    monthly budget finding does not cover that case: it is denominated in
    DOLLARS, so on the deployment most likely to want a ceiling - keyless, or
    a subscription cloud where every model is unpriced - it reports "cannot be
    measured" and never fires at all.

    A human chat turn is watched by the human in it, and capping that would
    refuse a person mid-conversation for an agent's overnight behavior."""
    ceiling = config.AGENT_DAILY_TOKENS
    if not ceiling:
        return
    spend = spent_today(agent)
    if spend["tokens"] >= ceiling:
        raise BudgetSpent(
            f"{agent} spent {spend['tokens']:,} tokens today, at or over the"
            f" {ceiling:,} daily ceiling. The next run is tomorrow, in the team's time zone."
            " To raise the ceiling, set a larger SKEIN_AGENT_DAILY_TOKENS."
        )


def record_chat_usage(
    thread_id: str,
    agent_name: str,
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    cycles: int = 0,
    latency_ms: int = 0,
    engagement_id: int = 0,
    requested_by: str = "",
    trigger_message_id: int = 0,
    chat_agent_run_id: str = "",
) -> None:
    # engagement_id is for turns with no chat thread (the agent runner). A chat
    # turn leaves it 0 and attributes through its thread, so a later link bills
    # its past turns.
    db.execute(
        "INSERT INTO usage_log (thread_id, agent_name, model_id, input_tokens,"
        " output_tokens, cycles, latency_ms, cost_usd, created_at, engagement_id,"
        " requested_by, trigger_message_id, chat_agent_run_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            thread_id,
            agent_name,
            model_id,
            input_tokens,
            output_tokens,
            cycles,
            latency_ms,
            cost_for(model_id, input_tokens, output_tokens),
            db.now(),
            engagement_id or None,
            requested_by,
            trigger_message_id or None,
            chat_agent_run_id or None,
        ),
    )


def sole_delegation_engagement(agent: str) -> int:
    """The one engagement an unattended run of this agent can be about, or 0.

    A wake turn works the agent's whole delegated inbox, so a run is honestly
    attributable only when every open delegated task resolves to the SAME
    engagement - directly, or through its milestone. One task outside any
    engagement, or a second engagement, and the answer is 0: '(unlinked)' is
    the honest bucket, never a guess (the docstring rule engagement_costs
    already follows).
    """
    rows = db.query(
        "SELECT DISTINCT COALESCE(t.engagement_id, m.engagement_id) AS eid"
        " FROM tasks t LEFT JOIN milestones m ON m.id = t.milestone_id"
        " WHERE t.delegated_agent = ? AND t.status NOT IN ('done', 'void')",
        (agent,),
    )
    eids = {r["eid"] for r in rows}
    if len(eids) == 1:
        only = eids.pop()
        return int(only) if only else 0
    return 0


def usage_summary(since: str = "") -> list[dict]:
    """Per-model totals. `since` bounds the window; the /api/usage card passes
    the month start so its three sections answer for ONE window - unbounded,
    the by-model rows were all-time under a header naming the month, and the
    card showed three different call counts with no label saying why."""
    where = " WHERE created_at >= ?" if since else ""
    return db.query(
        "SELECT model_id, COUNT(*) AS calls, SUM(input_tokens) AS input_tokens,"  # noqa: S608 - `where` is a literal above
        " SUM(output_tokens) AS output_tokens, ROUND(SUM(cost_usd)::numeric, 4) AS cost_usd,"
        " COUNT(*) - COUNT(cost_usd) AS unpriced_calls"
        f" FROM usage_log{where} GROUP BY model_id",
        (since,) if since else (),
    )


def engagement_costs(
    days: int = 30, since: str = "", viewer: "scope.Viewer | None" = None
) -> list[dict]:
    """Spend per engagement over the window, via the thread link. Turns whose
    thread is unlinked (or predates the link) land in one honest 'unlinked'
    bucket instead of disappearing.

    `since` (ISO date/datetime) overrides the trailing-days window - the
    budget rule passes the calendar month start, because a month-to-date
    claim backed by a trailing-window receipt names the wrong evidence."""
    from datetime import timedelta

    if not since:
        since = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    # NULL first, not scope.visible_name: every tier test on a NULL engagement
    # is false, so that mask files an unlinked turn under "other work".
    frag, fp = scope.visible_filter(viewer or scope.NOBODY, "engagements", alias="e")
    # A row's own attribution wins over its thread's link.
    return db.query(
        "SELECT CASE WHEN COALESCE(u.engagement_id, t.engagement_id) IS NULL THEN '(unlinked)'"  # noqa: S608 - scope.visible_filter emits only bound marks
        f" WHEN {frag} THEN e.name ELSE ? END AS engagement,"
        # The id is masked with the name, and GROUP BY 1, 2 folds every hidden
        # engagement into one row, so neither their number nor each one's spend
        # shows.
        f" CASE WHEN {frag} THEN COALESCE(u.engagement_id, t.engagement_id) END AS engagement_id,"
        " COUNT(*) AS calls,"
        " SUM(u.input_tokens) AS input_tokens, SUM(u.output_tokens) AS output_tokens,"
        " ROUND(SUM(u.cost_usd)::numeric, 4) AS cost_usd,"
        " COUNT(*) - COUNT(u.cost_usd) AS unpriced_calls"
        " FROM usage_log u"
        " LEFT JOIN chat_threads t ON t.id = u.thread_id"
        " LEFT JOIN engagements e ON e.id = COALESCE(u.engagement_id, t.engagement_id)"
        " WHERE u.created_at >= ?"
        " GROUP BY 1, 2"
        " ORDER BY cost_usd DESC NULLS LAST",
        (*fp, scope.OTHER_WORK, *fp, since),
    )


def month_start() -> str:
    """The first instant of this team month, as a bound for created_at (UTC).
    A bare local date anchors it to UTC midnight: in Tokyo a call at 03:00 on
    the 1st lands in the month before."""
    return db.local_midnight_utc(db.today().replace(day=1))


def month_to_date() -> dict:
    """This calendar month's estimated spend, with the unpriced count that
    says how much of it the estimate cannot see."""
    start = month_start()
    row = db.query_row(
        "SELECT ROUND(SUM(cost_usd)::numeric, 4) AS cost_usd,"
        " COUNT(*) - COUNT(cost_usd) AS unpriced_calls, COUNT(*) AS calls"
        " FROM usage_log WHERE created_at >= ?",
        (start,),
    )
    return {
        "month": start[:7],
        "cost_usd": row["cost_usd"],
        "unpriced_calls": row["unpriced_calls"],
        "calls": row["calls"],
        "budget_usd": config.MONTHLY_BUDGET_USD or None,
    }
