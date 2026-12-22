"""A routine's acceptances are counted apart from hand work, and they build
no streak (docs/intent/routines.md D11)."""

from datetime import datetime

import pytest


@pytest.fixture
def team(fresh_db, monkeypatch):
    from app import config
    from app.services import users

    monkeypatch.setattr(config, "AGENT_REVIEW", False)
    users.ensure_user("mira")
    users.ensure_user("scout", kind="agent")


def _accept(task_id: int) -> None:
    from app.services import delegation, review, scope

    delegation.claim_task(task_id, actor="scout")
    pid = delegation.submit_completion(task_id, "done", actor="scout")["proposal_id"]
    review.approve_change(pid, actor="mira", strong=True, viewer=scope.Viewer("mira", True))


def _fire(fresh_db, rid: int) -> int:
    from app.services import routines

    due = datetime.fromisoformat(
        fresh_db.query_one("SELECT next_at FROM routines WHERE id = ?", (rid,))["next_at"]
    )
    assert routines.fire_due(rid, due) == "fired"
    return fresh_db.query_one(
        "SELECT id FROM tasks WHERE routine_id = ? ORDER BY id DESC LIMIT 1", (rid,)
    )["id"]


def _completion_row():
    from app.services import delegation

    return next(r for r in delegation.trust_scores() if r["entity"] == "task_completion")


def test_a_routine_acceptance_is_counted_apart(team, fresh_db):
    from app.services import delegation, routines, work

    rid = routines.create_routine(
        {"title": "Sweep", "weekdays": "1", "at_time": "07:00", "agent": "scout"}, actor="mira"
    )["id"]
    _accept(_fire(fresh_db, rid))
    hand = work.create_task("By hand", actor="mira")["id"]
    delegation.delegate_task(hand, "scout", "mira", actor="mira")
    _accept(hand)
    row = _completion_row()
    assert (row["proposed"], row["approved"]) == (1, 1)
    assert (row["routine_approved"], row["routine_rejected"]) == (1, 0)
    # the tasks keep routine_id, so a deleted routine's acceptance stays apart
    routines.delete_routine(rid, actor="mira")
    assert _completion_row()["routine_approved"] == 1


def test_routine_acceptances_build_no_streak(team, fresh_db):
    from app.services import routines

    rid = routines.create_routine(
        {"title": "Sweep", "weekdays": "1", "at_time": "07:00", "agent": "scout"}, actor="mira"
    )["id"]
    for _ in range(5):
        _accept(_fire(fresh_db, rid))
    row = _completion_row()
    assert row["routine_approved"] == 5
    assert (row["recent_streak"], row["last_verified_verdict"]) == (0, "")


def test_routine_verdicts_alone_make_no_approval_record(team, fresh_db):
    """The card would state "0 of 0 approved" beside the acceptance."""
    from app.services import delegation, review, routines, scope

    rid = routines.create_routine(
        {"title": "Sweep", "weekdays": "1", "at_time": "07:00", "agent": "scout"}, actor="mira"
    )["id"]
    _accept(_fire(fresh_db, rid))
    task_id = _fire(fresh_db, rid)
    delegation.claim_task(task_id, actor="scout")
    delegation.submit_completion(task_id, "done", actor="scout")
    (row,) = review.list_changes("pending", scope.Viewer("mira", True))
    assert row["record"] is None


def test_the_season_readout_reads_hand_work_and_shows_routines_apart(team, fresh_db):
    from app.services import delegation, review, routines, work

    rid = routines.create_routine(
        {"title": "Sweep", "weekdays": "1", "at_time": "07:00", "agent": "scout"}, actor="mira"
    )["id"]
    _accept(_fire(fresh_db, rid))
    hand = work.create_task("By hand", actor="mira")["id"]
    delegation.delegate_task(hand, "scout", "mira", actor="mira")
    _accept(hand)
    season = review.season_readout("mira", admin=True)
    assert (season["verdicts"]["settled"], season["verdicts"]["approved"]) == (1, 1)
    assert season["proposals"] == 1
    assert season["delegations"] == {"started": 1, "accepted": 1}
    assert season["routine"] == {
        "verdicts": {"settled": 1, "approved": 1, "rejected": 0},
        "proposals": 1,
        # the started split reads the task id at the start of the
        # delegate_task ledger detail: a new detail shape fails here
        "delegations": {"started": 1, "accepted": 1},
    }
    scout = next(r for r in season["by_agent"] if r["proposed_by"] == "scout")
    assert (scout["proposed"], scout["routine"]) == (1, 1)
