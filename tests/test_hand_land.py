"""alloy-cgf.4: `alloy manager land`, a durable hand-landing operation.

One operation per bead (id = bead + sha) moves started -> decided -> closed ->
reconciled. Each step is idempotent, a crash between steps is finished by the
next `alloy reconcile --apply` (or scheduler start), and the bead ends with
one decision record and exactly one terminal event, counted as landed.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from conftest import bd_create
from typer.testing import CliRunner

from alloy import beads as bd
from alloy import hand_land
from alloy.cli import app
from alloy.engine import Engine
from alloy.events import EVENT_HAND_LANDED
from alloy.hand_land import LandingError, land, recover_landings
from alloy.manager_memory import DecisionLog, outcome, signature
from alloy.reconcile import reconcile
from alloy.store import RUN_DONE, RUN_RUNNING, RUN_WAITING_HUMAN

TERMINAL = {"done", "cancelled", "budget-landed", EVENT_HAND_LANDED}


@pytest.fixture
def engine(beads_project, alloy_home):
    return Engine.open(beads_project, alloy_home)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, message: str, name: str = "work.txt") -> str:
    path = repo / name
    path.write_text(path.read_text() + "x\n" if path.exists() else "x\n", encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _parked(engine: Engine, repo: Path, title: str = "parked work") -> tuple[str, str, str]:
    """A bead whose run waits at the human gate, plus the commit that lands it by hand."""
    bead = bd_create(repo, title)
    run_id = f"run-{bead}"
    engine.beads.claim(bead, run_id=run_id)
    engine.store.create_run(
        run_id=run_id,
        bead_id=bead,
        thread_id=run_id,
        recipe="tdd-loop",
        repo=engine.repo,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    engine.store.update_run(run_id, status=RUN_WAITING_HUMAN, pid=None, event_reason="max_wall_time: 95 > 90 min")
    engine.beads.set_status(bead, bd.STATUS_WAITING_HUMAN)
    sha = _commit(repo, f"{bead}: {title}")
    return bead, run_id, sha


def _journal(engine: Engine) -> DecisionLog:
    return DecisionLog(engine.paths.root / "manager-decisions.jsonl")


def _terminal_events(engine: Engine, bead: str) -> list[dict]:
    return [e for e in engine.store.events.read() if e.get("bead") == bead and e["event"] in TERMINAL]


def _assert_landed(engine: Engine, bead: str, run_id: str | None, sha: str) -> None:
    op = engine.store.landing_for_bead(bead)
    assert op is not None and op["state"] == hand_land.STATE_RECONCILED
    assert op["sha"] == sha and op["op_id"] == f"{bead}@{sha}"

    decisions = [d for d in _journal(engine).read() if d.get("bead") == bead]
    assert [d["action"] for d in decisions] == ["hand-land"]
    assert decisions[0]["extra"]["commit"] == sha

    terminal = _terminal_events(engine, bead)
    assert [e["event"] for e in terminal] == [EVENT_HAND_LANDED]
    assert terminal[0]["operation"] == op["op_id"]
    assert outcome(decisions[0], engine.store.events.read(), decisions) == "landed"

    assert engine.beads.show(bead).status == bd.STATUS_DONE
    if run_id is not None:
        run = engine.store.get_run(run_id)
        assert run["status"] == RUN_DONE and run["committed_sha"] == sha
    assert reconcile(engine, [bead]) == []


def test_land_records_decision_one_terminal_event_and_closes_the_bead(engine, beads_project):
    bead, run_id, sha = _parked(engine, beads_project)
    (needs_human,) = [e for e in engine.store.events.read() if e["event"] == "needs-human"]

    result = land(engine, bead, why="Landed by hand after the wall-time park")

    assert not result.noop
    _assert_landed(engine, bead, run_id, sha)
    (decision,) = _journal(engine).read()
    assert decision["why"] == "Landed by hand after the wall-time park"
    assert decision["signature"] == signature(needs_human)
    assert decision["run"] == run_id


def test_a_repeat_call_is_a_no_op(engine, beads_project):
    bead, run_id, sha = _parked(engine, beads_project)
    land(engine, bead, why="first")
    events_before = engine.store.events.read()

    again = land(engine, bead, why="second")
    same_sha = land(engine, bead, why="third", commit=sha)

    assert again.noop and same_sha.noop
    assert engine.store.events.read() == events_before
    _assert_landed(engine, bead, run_id, sha)


def test_steps_are_idempotent_when_replayed(engine, beads_project):
    bead, run_id, sha = _parked(engine, beads_project)
    land(engine, bead, why="landed")
    op = engine.store.landing_for_bead(bead)

    hand_land._decide(engine, op)
    hand_land._announce(engine, op)

    _assert_landed(engine, bead, run_id, sha)


@pytest.mark.parametrize("step", ["_decide", "_close", "_deliver", "_announce"])
def test_a_crash_at_each_step_is_finished_by_reconcile(engine, beads_project, monkeypatch, step):
    bead, run_id, sha = _parked(engine, beads_project)

    def crash(*_args, **_kwargs):
        raise RuntimeError("simulated crash")

    with monkeypatch.context() as patch:
        patch.setattr(hand_land, step, crash)
        with pytest.raises(RuntimeError, match="simulated crash"):
            land(engine, bead, why="landed by hand")

    op = engine.store.landing_for_bead(bead)
    assert op["state"] != hand_land.STATE_RECONCILED
    findings = reconcile(engine, [bead])
    assert any(f.action is not None and "hand-land" in f.problem for f in findings)
    assert engine.store.landing_for_bead(bead)["state"] == op["state"], "reconcile without --apply changes nothing"

    reconcile(engine, apply=True)

    _assert_landed(engine, bead, run_id, sha)


def test_recovery_finds_an_unfinished_operation_after_the_bead_closed(engine, beads_project, monkeypatch):
    bead, run_id, sha = _parked(engine, beads_project)
    with monkeypatch.context() as patch:
        patch.setattr(hand_land, "_announce", lambda *_: (_ for _ in ()).throw(RuntimeError("crash")))
        with pytest.raises(RuntimeError):
            land(engine, bead, why="landed")
    assert engine.beads.show(bead).status == bd.STATUS_DONE

    assert [op["op_id"] for op in recover_landings(engine)] == [f"{bead}@{sha}"]
    _assert_landed(engine, bead, run_id, sha)


def test_reconcile_of_a_hand_landed_bead_does_not_book_it_cancelled(engine, beads_project, monkeypatch):
    """A crash before the close step, then a human `bd close`: the closed bead
    with an active run is finished as a landing, not booked cancelled."""
    bead, run_id, sha = _parked(engine, beads_project)
    with monkeypatch.context() as patch:
        patch.setattr(hand_land, "_close", lambda *_: (_ for _ in ()).throw(RuntimeError("crash")))
        with pytest.raises(RuntimeError):
            land(engine, bead, why="landed")
    engine.beads.close(bead)

    reconcile(engine, [bead], apply=True)

    assert engine.store.get_run(run_id)["status"] == RUN_DONE
    _assert_landed(engine, bead, run_id, sha)


def test_cancel_run_books_a_hand_landed_run_done(engine, beads_project):
    from alloy.reconcile import _cancel_run

    bead, run_id, sha = _parked(engine, beads_project)
    land(engine, bead, why="landed")
    # A run row that is active again on the landed bead (old data, a manual edit).
    engine.store.update_run(run_id, status=RUN_WAITING_HUMAN, event_reason="")
    events_before = len(_terminal_events(engine, bead))

    _cancel_run(engine, engine.store.get_run(run_id))

    assert engine.store.get_run(run_id)["status"] == RUN_DONE
    assert len(_terminal_events(engine, bead)) == events_before


def test_a_retry_with_a_different_sha_is_refused(engine, beads_project, monkeypatch):
    bead, _run_id, sha = _parked(engine, beads_project)
    with monkeypatch.context() as patch:
        patch.setattr(hand_land, "_close", lambda *_: (_ for _ in ()).throw(RuntimeError("crash")))
        with pytest.raises(RuntimeError):
            land(engine, bead, why="landed")
    other = _commit(beads_project, f"{bead}: follow-up", name="other.txt")

    with pytest.raises(LandingError, match=sha):
        land(engine, bead, why="again", commit=other)

    land(engine, bead, why="finish it")
    with pytest.raises(LandingError, match=sha):
        land(engine, bead, why="again", commit=other)


def test_a_stale_commit_is_refused(engine, beads_project):
    bead, _run_id, _sha = _parked(engine, beads_project)
    _git(beads_project, "checkout", "-qb", "elsewhere")
    off_branch = _commit(beads_project, f"{bead}: on another branch", name="side.txt")
    _git(beads_project, "checkout", "-q", "main")

    with pytest.raises(LandingError, match="not on the current branch"):
        land(engine, bead, why="landed", commit=off_branch)
    with pytest.raises(LandingError, match="not a commit"):
        land(engine, bead, why="landed", commit="0" * 40)
    assert engine.store.landing_for_bead(bead) is None
    assert engine.beads.show(bead).status == bd.STATUS_WAITING_HUMAN


def test_the_commit_must_be_given_when_none_or_several_name_the_bead(engine, beads_project):
    bead = bd_create(beads_project, "open work")
    with pytest.raises(LandingError, match="--commit"):
        land(engine, bead, why="landed")

    _commit(beads_project, f"{bead}: part one")
    _commit(beads_project, f"{bead}: part two")
    with pytest.raises(LandingError, match="--commit"):
        land(engine, bead, why="landed")
    # A longer id that merely starts with this one does not name it.
    lone = bd_create(beads_project, "lone work")
    _commit(beads_project, f"{lone}.1: a child, not {lone}x")
    with pytest.raises(LandingError, match="--commit"):
        land(engine, lone, why="landed")


def test_an_open_bead_without_a_run_lands(engine, beads_project):
    bead = bd_create(beads_project, "open work")
    sha = _commit(beads_project, f"{bead}: open work")

    land(engine, bead, why="done by hand")

    _assert_landed(engine, bead, None, sha)


def test_a_dismissed_bead_is_refused(engine, beads_project):
    bead, _run_id, sha = _parked(engine, beads_project)
    engine.beads.close(bead)  # `bd human dismiss` closes with a reason

    with pytest.raises(LandingError, match="closed"):
        land(engine, bead, why="landed", commit=sha)
    assert engine.store.landing_for_bead(bead) is None
    assert not _journal(engine).read()


def test_a_live_run_owner_is_refused(engine, beads_project):
    bead, run_id, sha = _parked(engine, beads_project)
    owner = subprocess.Popen(["sleep", "60"])
    try:
        engine.store.update_run(run_id, status=RUN_RUNNING, pid=owner.pid, event_reason="")
        with pytest.raises(LandingError, match="alloy cancel"):
            land(engine, bead, why="landed", commit=sha)
    finally:
        owner.kill()
        owner.wait()
    assert engine.store.landing_for_bead(bead) is None
    assert not _terminal_events(engine, bead)


def test_cli_manager_land(engine, beads_project, alloy_home):
    bead, run_id, sha = _parked(engine, beads_project)
    runner = CliRunner()
    args = ["manager", "land", bead, "--why", "landed by hand", "--repo", str(beads_project)]
    args += ["--root", str(alloy_home), "--json"]

    first = runner.invoke(app, args)
    again = runner.invoke(app, args)
    missing_why = runner.invoke(app, ["manager", "land", bead, "--repo", str(beads_project)])

    assert first.exit_code == 0, first.output
    payload = json.loads(first.stdout)
    assert payload["operation"] == f"{bead}@{sha}" and payload["state"] == "reconciled"
    assert payload["noop"] is False
    assert json.loads(again.stdout)["noop"] is True
    assert missing_why.exit_code != 0
    _assert_landed(engine, bead, run_id, sha)


def test_a_dead_run_after_a_reopen_is_still_booked_cancelled(engine, beads_project):
    from alloy.reconcile import _cancel_run

    bead, _run_id, _sha = _parked(engine, beads_project)
    land(engine, bead, why="landed")
    engine.beads.set_status(bead, bd.STATUS_READY)  # reopened for more work
    later = "run-after-reopen"
    engine.store.create_run(
        run_id=later,
        bead_id=bead,
        thread_id=later,
        recipe="tdd-loop",
        repo=engine.repo,
        worktree=None,
        branch=None,
        log_dir=None,
    )

    _cancel_run(engine, engine.store.get_run(later))

    assert engine.store.get_run(later)["status"] == "cancelled"
