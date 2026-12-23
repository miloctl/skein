"""The numbers the product shows a team as fact.

docs/INSIGHTS.md states the discipline these pin: medians over means, n
printed everywhere, and person-level data that plans the future but never
judges the past.
"""

from app.services import stats


def test_median_is_a_median_not_the_upper_middle():
    """flow_metrics used sorted(days)[n // 2], which returns the UPPER of the
    two middle values - a systematically inflated cycle time on every even-n
    window, on the headline number of /portfolio and the exec readout."""
    assert stats.median([1.0, 9.0]) == 5.0
    assert stats.median([1.0, 2.0, 3.0, 4.0]) == 2.5
    assert stats.median([1.0, 2.0, 3.0]) == 2.0
    assert stats.median([5.0]) == 5.0
    assert stats.median([]) is None  # a median of nothing is not zero


def test_p85_is_nearest_rank_including_the_multiple_of_twenty_case():
    """int(0.85n) matches nearest-rank except when 0.85n is exactly an
    integer, where it lands one rank too high."""
    assert stats.p85([float(i) for i in range(1, 21)]) == 17.0  # was 18.0
    assert stats.p85([float(i) for i in range(1, 9)]) == 7.0
    assert stats.p85([3.0]) == 3.0
    assert stats.p85([]) is None


def test_one_median_implementation_shared_by_both_services():
    """The duplicate is how the two disagreed for so long."""
    from app.services import insights, portfolio

    assert insights._median is stats.median
    assert insights._p85 is stats.p85
    assert portfolio._median is stats.median


def test_flow_metrics_reports_the_real_median(fresh_db):
    from app.services import portfolio, work

    a = work.create_task(title="fast", actor="mira")["id"]
    b = work.create_task(title="slow", actor="mira")["id"]
    fresh_db.execute(
        "UPDATE tasks SET completed_at = CURRENT_DATE::text, created_at = (CURRENT_DATE - 1)::text"
        " WHERE id = ?",
        (a,),
    )
    fresh_db.execute(
        "UPDATE tasks SET completed_at = CURRENT_DATE::text, created_at = (CURRENT_DATE - 9)::text"
        " WHERE id = ?",
        (b,),
    )
    cycle = portfolio.flow_metrics()["cycle_time"]
    assert cycle["tasks_done"] == 2
    assert cycle["median_days"] == 5.0  # not 9.0
    assert cycle["avg_days"] == 5.0


def test_slip_forecast_uses_the_median_so_one_outlier_cannot_move_it(fresh_db):
    """A mean let nine on-time milestones plus one 200 days late push EVERY
    open milestone 20 days. docs/INSIGHTS.md promises medians."""
    from app.services import engagements, portfolio, work

    e = engagements.create_engagement("slip probe", actor="mira")["id"]
    for i in range(9):
        m = work.create_milestone(f"on time {i}", due_date="2026-01-10", actor="mira")["id"]
        fresh_db.execute(
            "UPDATE milestones SET status='done', completed_at='2026-01-10', engagement_id=?"
            " WHERE id=?",
            (e, m),
        )
    late = work.create_milestone("very late", due_date="2026-01-10", actor="mira")["id"]
    fresh_db.execute(
        "UPDATE milestones SET status='done', completed_at='2026-07-29', engagement_id=?"
        " WHERE id=?",
        (e, late),
    )
    open_m = work.create_milestone("upcoming", due_date="2026-09-01", actor="mira")["id"]
    fresh_db.execute("UPDATE milestones SET engagement_id=? WHERE id=?", (e, open_m))

    out = portfolio.slip_forecast()
    assert out["basis"]["median_slip_days"] == 0.0  # the median, not ~20
    row = next(m for m in out["forecasts"] if m["milestone_id"] == open_m)
    assert row["forecast_date"] == "2026-09-01"


def _scored(db, first_forecast: int, last_forecast: int, count: int) -> None:
    """`count` milestones that finished today. Each had two snapshots, the
    first one older than the scoring window, and each forecast is a number of
    days before today."""
    from datetime import timedelta

    from app.services import work

    today = db.today()
    for i in range(count):
        m = work.create_milestone(f"m{i}", due_date=today.isoformat(), actor="mira")["id"]
        work.update_milestone(m, status="done", actor="mira")
        for age, early in ((300, first_forecast), (1, last_forecast)):
            db.execute(
                "INSERT INTO forecast_snapshots (day, milestone_id, due_date, forecast_date,"
                " created_at) VALUES (?, ?, ?, ?, ?)",
                (
                    (today - timedelta(days=age)).isoformat(),
                    m,
                    today.isoformat(),
                    (today - timedelta(days=early)).isoformat(),
                    db.local_midnight_utc(today - timedelta(days=age)),
                ),
            )


def test_the_forecast_is_scored_on_the_first_date_the_team_was_given(fresh_db):
    """The last snapshot before a finish is nearly always close. Scored on it,
    or on the first one inside the window, the forecast looks better than the
    date the manager was given."""
    from app.services import insights

    _scored(fresh_db, first_forecast=20, last_forecast=0, count=8)
    got = insights.forecast_calibration()
    assert (got["n"], got["median_error_days"], got["hit_rate"]) == (8, 20.0, 0.0)


def test_the_forecast_error_keeps_its_sign(fresh_db):
    """Always early and always late are different problems, and the absolute
    error alone hides which one the team has."""
    from app.services import insights

    _scored(fresh_db, first_forecast=-5, last_forecast=-5, count=8)
    got = insights.forecast_calibration()
    assert (got["median_error_days"], got["median_abs_error_days"]) == (-5.0, 5.0)
    assert (got["hit_rate"], got["hits"]) == (1.0, 8)


def test_a_hit_rate_under_the_floor_is_withheld_with_its_count(fresh_db):
    """hits / n is the hit rate, so `hits` alone gives back the number the
    floor withholds."""
    from app.services import insights

    _scored(fresh_db, first_forecast=0, last_forecast=0, count=7)
    got = insights.forecast_calibration()
    assert got["n"] == 7
    assert got["hit_rate"] is None and got["hits"] is None


def test_insights_returns_no_person_keyed_rows(fresh_db):
    """docs/FEATURES.md: 'no person-keyed insight endpoints exist'. adoption()
    carried active_users - per-person action counts over a PAST window, which
    is the leaderboard input the anti-surveillance rule refuses."""
    from app.services import adoption, insights, users

    users.ensure_user("mira")
    adoption.record_use("mira", "web")

    out = insights.insights()
    assert "active_users" not in out["adoption"]
    assert out["adoption"]["weekly_active_users"] >= 1  # team-rolled facts stay
    # nothing anywhere in the payload names a person
    assert "mira" not in str(out["adoption"])
    # closed at the SOURCE, not just in this wrapper: the next endpoint over
    # (GET /api/adoption) serves adoption() raw, and it had no filter of its own
    assert "active_users" not in adoption.adoption()
    assert "mira" not in str(adoption.adoption())


def test_the_two_rolling_windows_are_the_same_width(fresh_db, pinned_clock):
    """The current window counted back a full WINDOW_DAYS from an inclusive
    today, giving 29 days against the prior window's 28."""
    from datetime import timedelta

    from app.services import blockers, insights

    # the service windows in UTC, so the fixture must seed in UTC too - local
    # date.today() drifts a day whenever the two calendars disagree, and the
    # boundary count then reads 27 or 29 instead of 28
    today = insights._today()
    for i in range(60):
        b = blockers.raise_blocker(title=f"b{i}", actor="mira")["id"]
        day = (today - timedelta(days=i)).isoformat()
        fresh_db.execute(
            "UPDATE blockers SET status='resolved', created_at=?, resolved_at=? WHERE id=?",
            (day, day, b),
        )
    w = insights.mttr_windows()
    assert w["current"]["n"] == w["previous"]["n"] == w["window_days"]


def test_a_blocker_resolved_before_it_was_raised_never_reaches_a_median(fresh_db):
    """A negative duration is a data fault, not a fast resolve. Averaged in,
    the card printed "median -8.5h" - the wrongest possible receipt on the
    surface whose creed is that one wrong receipt discredits its rule. The
    row is excluded and COUNTED, so the card can say the data needs eyes."""
    from app.services import blockers, insights

    good = blockers.raise_blocker("real", owner="ava", actor="ava")
    blockers.resolve_blocker(good["id"], actor="ava")
    bad = blockers.raise_blocker("imported sideways", owner="ava", actor="ava")
    blockers.resolve_blocker(bad["id"], actor="ava")
    # created AFTER resolved, both inside the rolling window - the shape an
    # imported backup or a hand-edited timestamp actually produces
    fresh_db.execute(
        "UPDATE blockers SET created_at = (now() + interval '1 day')::text WHERE id = ?",
        (bad["id"],),
    )

    w = insights.mttr_windows()
    assert w["current"]["n"] == 1
    assert w["current"]["median_hours"] >= 0
    assert w["impossible_rows"] == 1

    from app.services import pulse

    for row in pulse.blocker_speedrun():
        assert row["avg_hours"] >= 0 and row["best_hours"] >= 0


def test_the_season_counts_milestones_as_ships(fresh_db):
    """Most six-week seasons close zero engagements, so a counter of
    engagements alone read 0 over a season where milestones landed - a
    scoreboard that only says failure stops being read."""
    from app.services import pulse, users, work

    users.ensure_user("ada")
    m = work.create_milestone("Lands mid-season", actor="ada")
    work.update_milestone(m["id"], status="done", actor="ada")
    totals = pulse.pulse()["season_totals"]
    assert totals["milestones_shipped"] == 1


def test_the_finished_count_holds_no_private_milestone(fresh_db):
    """Every reader sees this count on Insights, and a private milestone in it
    tells the team that somebody finished hidden work."""
    from app.services import insights, work

    for title, tier in (("shared", "workspace"), ("mine", "private")):
        mid = work.create_milestone(title, actor="ava", visibility=tier)["id"]
        work.update_milestone(mid, status="done", actor="ava")
    assert insights.forecast_calibration()["finished_milestones"] == 1
