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


# -- review3 cluster A: fencing, durable projections, failed runs --------------


def _run_rows(engine: Engine, bead: str) -> list[dict]:
    return engine.store.runs_for_bead(bead)


def test_a_claim_between_validation_and_start_refuses_the_landing(engine, beads_project, monkeypatch):
    """Finding 1: an unowned open bead is claimed by the scheduler's real
    claim path after `land` validated it but before the operation exists."""
    bead = bd_create(beads_project, "open work")
    sha = _commit(beads_project, f"{bead}: open work")
    resolve = hand_land._resolve_commit
    claimed: list[str] = []

    def claim_then_resolve(*args, **kwargs):
        run_id, _reverts, _bead = engine._claim(engine.beads.show(bead), "tdd-loop")
        claimed.append(run_id)
        return resolve(*args, **kwargs)

    monkeypatch.setattr(hand_land, "_resolve_commit", claim_then_resolve)
    with pytest.raises(LandingError):
        land(engine, bead, why="landed", commit=sha)

    assert claimed
    assert engine.store.landing_for_bead(bead) is None
    shown = engine.beads.show(bead)
    assert shown.status == bd.STATUS_IMPLEMENTING and shown.metadata.get(bd.META_RUN_ID) == claimed[0]
    assert engine.store.get_run(claimed[0])["status"] == RUN_RUNNING
    assert not _terminal_events(engine, bead)


@pytest.mark.parametrize("step", ["_decide", "_close", "_deliver"])
def test_a_started_landing_refuses_a_scheduler_claim(engine, beads_project, monkeypatch, step):
    """Finding 1: once the landing exists, a claim of the (initially unowned)
    bead through Alloy's claim path is refused, so the landing never closes
    newly claimed live work."""
    from alloy.engine import EngineError

    bead = bd_create(beads_project, "open work")
    sha = _commit(beads_project, f"{bead}: open work")
    original = getattr(hand_land, step)
    refused: list[str] = []

    def claim_then_step(*args, **kwargs):
        if not refused:
            try:
                engine._claim(engine.beads.show(bead), "tdd-loop")
            except EngineError as exc:
                refused.append(str(exc))
            else:
                refused.append("")
        return original(*args, **kwargs)

    monkeypatch.setattr(hand_land, step, claim_then_step)
    land(engine, bead, why="done by hand", commit=sha)

    assert refused and refused[0], "the claim must be refused while the landing is unfinished"
    assert all(row["status"] != RUN_RUNNING for row in _run_rows(engine, bead))
    _assert_landed(engine, bead, None, sha)


def test_delivery_is_fenced_when_an_unowned_bead_gets_an_owner(engine, beads_project, monkeypatch):
    """Finding 1: ownership absent at the start is part of the fence. A claim
    that reaches bd outside this store (another Alloy home, a manual claim)
    before delivery makes the landing's rows fenced off, not a blind close."""
    bead = bd_create(beads_project, "open work")
    sha = _commit(beads_project, f"{bead}: open work")
    deliver = hand_land._deliver

    def foreign_claim_then_deliver(*args, **kwargs):
        assert engine.beads.claim(bead, expect=engine.beads.show(bead).status, run_id="foreign-run")
        return deliver(*args, **kwargs)

    monkeypatch.setattr(hand_land, "_deliver", foreign_claim_then_deliver)
    with pytest.raises(LandingError, match="not closed"):
        land(engine, bead, why="landed", commit=sha)

    shown = engine.beads.show(bead)
    assert shown.status == bd.STATUS_IMPLEMENTING
    assert shown.metadata.get(bd.META_RUN_ID) == "foreign-run"
    assert shown.metadata.get(bd.META_STAGE) != "finished"
    assert engine.store.landing_for_bead(bead)["state"] != hand_land.STATE_RECONCILED
    assert not _terminal_events(engine, bead)


def test_concurrent_recoveries_project_one_decision_and_one_event(engine, beads_project, monkeypatch):
    """Finding 2: two recoveries of the same unfinished operation, both past
    their duplicate checks before either writes, still leave one journal line
    and one `hand-landed` event."""
    import threading

    from alloy.events import EventLog

    bead, run_id, sha = _parked(engine, beads_project)
    with monkeypatch.context() as patch:
        patch.setattr(hand_land, "_decide", lambda *_: (_ for _ in ()).throw(RuntimeError("crash")))
        with pytest.raises(RuntimeError):
            land(engine, bead, why="landed")
    assert engine.store.landing_for_bead(bead)["state"] == hand_land.STATE_STARTED

    barriers = {name: threading.Barrier(2) for name in ("events", "decisions")}

    def rendezvous(name, original):
        def read(self, *args, **kwargs):
            result = original(self, *args, **kwargs)
            if threading.current_thread() is not threading.main_thread():
                try:
                    barriers[name].wait(timeout=3)
                except threading.BrokenBarrierError:
                    pass
            return result

        return read

    monkeypatch.setattr(EventLog, "read", rendezvous("events", EventLog.read))
    monkeypatch.setattr(DecisionLog, "read", rendezvous("decisions", DecisionLog.read))
    errors: list[BaseException] = []

    def recover():
        try:
            recover_landings(engine, [bead])
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=recover) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    monkeypatch.undo()

    assert not errors, errors
    lines = (engine.paths.root / "manager-decisions.jsonl").read_text().splitlines()
    assert len([line for line in lines if json.loads(line).get("bead") == bead]) == 1
    raw_events = [json.loads(line) for line in engine.store.events.path.read_text().splitlines()]
    assert [e["event"] for e in raw_events if e.get("bead") == bead and e["event"] in TERMINAL] == [EVENT_HAND_LANDED]
    _assert_landed(engine, bead, run_id, sha)


def test_a_failed_event_write_does_not_reconcile_the_landing(engine, beads_project):
    """Finding 2: the `hand-landed` event is an acknowledged write. A write
    failure leaves the operation unfinished; recovery writes it once."""
    bead, run_id, sha = _parked(engine, beads_project)
    events = engine.store.events.path
    events.chmod(0o444)
    try:
        with pytest.raises(LandingError, match="hand-landed event"):
            land(engine, bead, why="landed")
        assert engine.store.landing_for_bead(bead)["state"] == hand_land.STATE_CLOSED
        assert not _terminal_events(engine, bead)
    finally:
        events.chmod(0o644)

    recover_landings(engine, [bead])

    _assert_landed(engine, bead, run_id, sha)


def test_a_failed_run_is_settled_done_without_a_done_event(engine, beads_project):
    """Finding 8: a hand landing of a bead whose run failed books that run
    done on the landing commit, with `hand-landed` its only terminal event."""
    from alloy.store import RUN_FAILED

    bead = bd_create(beads_project, "failed work")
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
    assert engine.store.finish_run(run_id, status=RUN_FAILED, outcome="failed", reason="checks red")
    engine.beads.set_status(bead, bd.STATUS_FAILED)
    sha = _commit(beads_project, f"{bead}: fixed by hand")
    finished_before = engine.store.finished_runs_since_last_review()

    land(engine, bead, why="fixed by hand after the failure")

    _assert_landed(engine, bead, run_id, sha)
    assert not [e for e in engine.store.events.read() if e.get("bead") == bead and e["event"] == "done"]
    assert engine.store.finished_runs_since_last_review() == finished_before


# -- review4 cluster D ----------------------------------------------------------


def _stalled(engine: Engine, repo: Path, title: str = "stalled work") -> tuple[str, str, str]:
    """A bead `implementing` for a run whose process is gone, plus its commit."""
    bead = bd_create(repo, title)
    run_id = f"run-{bead}"
    assert engine.beads.claim(bead, run_id=run_id)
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
    engine.store.update_run(run_id, status=RUN_RUNNING, pid=None)
    return bead, run_id, _commit(repo, f"{bead}: {title}")


def test_a_takeover_after_the_ownership_read_cannot_be_closed(engine, beads_project, tmp_path, monkeypatch):
    """Review4 #1: another Alloy home takes the `implementing` bead over
    (status unchanged, new owner) after delivery read and checked the owner
    but before the status write. The close must lose, in bd's own CAS."""
    from alloy import outbox

    bead, _run_id, sha = _stalled(engine, beads_project)
    foreign = Engine.open(beads_project, tmp_path / "foreign-home")
    fence = outbox._fence
    taken: list[str] = []

    def fence_then_takeover(row, payload, view):
        verdict = fence(row, payload, view)
        if verdict is None and row["kind"] == "status" and not taken:
            run_id, _reverts, _bead = foreign._claim(foreign.beads.show(bead), "tdd-loop")
            taken.append(run_id)
        return verdict

    monkeypatch.setattr(outbox, "_fence", fence_then_takeover)
    with pytest.raises(LandingError, match="not closed"):
        land(engine, bead, why="landed", commit=sha)

    assert taken
    shown = engine.beads.show(bead)
    assert shown.status == bd.STATUS_IMPLEMENTING
    assert shown.metadata.get(bd.META_RUN_ID) == taken[0]
    assert engine.store.landing_for_bead(bead)["state"] != hand_land.STATE_RECONCILED
    assert not _terminal_events(engine, bead)


def test_an_fsync_failure_after_the_event_append_is_not_reconciled(engine, beads_project, monkeypatch):
    """Review4 #2: the event line is written and flushed, then fsync fails.
    A retry finds that line; it must still sync it (and fail while syncing
    fails) before the landing counts as reconciled."""
    import os

    from alloy import events as events_module

    bead, run_id, sha = _parked(engine, beads_project)
    target = os.path.realpath(engine.store.events.path)
    real_fsync = os.fsync
    failing = [True]

    def fsync(fd):
        if failing[0] and os.path.realpath(f"/proc/self/fd/{fd}") == target:
            raise OSError(5, "simulated fsync failure")
        return real_fsync(fd)

    monkeypatch.setattr(events_module.os, "fsync", fsync)
    with pytest.raises(LandingError, match="hand-landed event"):
        land(engine, bead, why="landed")
    assert [e["event"] for e in _terminal_events(engine, bead)] == [EVENT_HAND_LANDED]  # appended, not synced

    with pytest.raises(LandingError, match="hand-landed event"):
        recover_landings(engine, [bead])
    assert engine.store.landing_for_bead(bead)["state"] == hand_land.STATE_CLOSED

    failing[0] = False
    recover_landings(engine, [bead])
    _assert_landed(engine, bead, run_id, sha)


@pytest.mark.parametrize("landed_in_bd", [True, False])
def test_a_dead_claiming_run_can_be_hand_landed(engine, beads_project, landed_in_bd):
    """Review4 #6: a `claiming` row whose process died (known before the
    landing validated the bead) does not block the landing; it is settled."""
    from test_recovery import dead_pid

    bead = bd_create(beads_project, "stalled claim")
    run_id = f"run-{bead}"
    engine.store.create_claiming_run(
        run_id=run_id,
        bead_id=bead,
        thread_id=run_id,
        recipe="tdd-loop",
        repo=engine.repo,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    engine.store.update_run(run_id, pid=dead_pid())
    if landed_in_bd:
        assert engine.beads.claim(bead, run_id=run_id)
    sha = _commit(beads_project, f"{bead}: finished by hand")

    land(engine, bead, why="the claim died; finished by hand", commit=sha)

    op = engine.store.landing_for_bead(bead)
    assert op is not None and op["state"] == hand_land.STATE_RECONCILED
    assert engine.beads.show(bead).status == bd.STATUS_DONE
    assert engine.store.get_run(run_id)["status"] == RUN_DONE
    assert [e["event"] for e in _terminal_events(engine, bead)] == [EVENT_HAND_LANDED]


def test_a_live_claiming_run_still_refuses_the_landing(engine, beads_project):
    bead = bd_create(beads_project, "being claimed")
    run_id = f"run-{bead}"
    engine.store.create_claiming_run(
        run_id=run_id,
        bead_id=bead,
        thread_id=run_id,
        recipe="tdd-loop",
        repo=engine.repo,
        worktree=None,
        branch=None,
        log_dir=None,
    )  # pid: this live process
    sha = _commit(beads_project, f"{bead}: work")

    with pytest.raises(LandingError):
        land(engine, bead, why="landed", commit=sha)
    assert engine.store.landing_for_bead(bead) is None


# -- review5/6 clusters E, F: human-assigned beads, foreign terminal updates ----
#
# The landing close is one bd CAS on status and assignee (no park). A takeover
# by a *different* Alloy home of a bead a human is assigned to changes neither,
# so it cannot be fenced; such a bead is landed only with `--allow-assigned`
# (cluster G below) and the rest is a documented known limitation (docs/plans/
# memory-lifecycle.md, "Known limitations").


def _assign(engine: Engine, bead: str, who: str) -> None:
    engine.beads._run(["update", bead, "-a", who])
    assert engine.beads.show(bead).assignee == who


def _status_writes(engine: Engine, monkeypatch) -> list[tuple[str, dict]]:
    writes: list[tuple[str, dict]] = []
    set_status = engine.beads.set_status

    def recording(bead_id, status, **kwargs):
        writes.append((status, kwargs))
        return set_status(bead_id, status, **kwargs)

    monkeypatch.setattr(engine.beads, "set_status", recording)
    return writes


def test_a_human_assigned_bead_without_a_takeover_is_landed(engine, beads_project, monkeypatch):
    """alice keeps her assignment; the landing closes the bead in one CAS on
    `implementing` + alice, never passing through another status."""
    bead, run_id, sha = _stalled(engine, beads_project)
    _assign(engine, bead, "alice")
    writes = _status_writes(engine, monkeypatch)

    land(engine, bead, why="landed", commit=sha, allow_assigned="alice")

    assert writes == [(bd.STATUS_DONE, {"if_status": bd.STATUS_IMPLEMENTING, "if_assignee": "alice"})]
    shown = engine.beads.show(bead)
    assert shown.status == bd.STATUS_DONE and shown.assignee == "alice"
    assert not [k for k in shown.metadata if k.startswith("alloy_settle")]
    _assert_landed(engine, bead, run_id, sha)


def test_a_reassigned_human_bead_is_not_closed(engine, beads_project, monkeypatch):
    """alice hands the bead to bob after the ownership read: the assignee in
    the close CAS no longer matches, so the stale close loses."""
    from alloy import outbox

    bead, _run_id, sha = _stalled(engine, beads_project)
    _assign(engine, bead, "alice")
    fence = outbox._fence
    moved: list[bool] = []

    def fence_then_reassign(row, payload, view):
        verdict = fence(row, payload, view)
        if verdict is None and row["kind"] == "status" and not moved:
            _assign(engine, bead, "bob")
            moved.append(True)
        return verdict

    monkeypatch.setattr(outbox, "_fence", fence_then_reassign)
    with pytest.raises(LandingError, match="not closed"):
        land(engine, bead, why="landed", commit=sha, allow_assigned="alice")

    assert moved
    shown = engine.beads.show(bead)
    assert shown.status == bd.STATUS_IMPLEMENTING and shown.assignee == "bob"
    assert engine.store.landing_for_bead(bead)["state"] != hand_land.STATE_RECONCILED
    assert not _terminal_events(engine, bead)


def _race_foreign_close(engine: Engine, foreign: Engine, bead: str, moment: str, monkeypatch):
    """Hooks the stale landing: `foreign` takes the bead over right after the
    landing's ownership read, then delivers its own `implementing -> closed`
    at `moment`. Returns (foreign run ids, its delivery results, the stale
    close CAS results)."""
    from alloy import outbox

    taken: list[str] = []
    delivered: list[outbox.DeliveryResult] = []
    stale_closes: list[bool] = []

    def foreign_finishes() -> None:
        foreign.store.enqueue_bd_status(bead, bd.STATUS_DONE, if_status=bd.STATUS_IMPLEMENTING, run_id=taken[0])
        delivered.extend(outbox.deliver_pending(foreign.store, foreign.beads, bead_id=bead))

    fence = outbox._fence

    def fence_then_takeover(row, payload, view):
        verdict = fence(row, payload, view)
        if verdict is None and row["kind"] == "status" and not taken:
            run_id, _reverts, _bead = foreign._claim(foreign.beads.show(bead), "tdd-loop")
            taken.append(run_id)
            if moment == "before_the_stale_write":
                foreign_finishes()
        return verdict

    set_status = engine.beads.set_status

    def stale_write_then_foreign(bead_id, status, **kwargs):
        ok = set_status(bead_id, status, **kwargs)
        if status == bd.STATUS_DONE:
            stale_closes.append(ok)
        if moment == "after_the_stale_write" and taken and not delivered:
            foreign_finishes()
        return ok

    monkeypatch.setattr(outbox, "_fence", fence_then_takeover)
    monkeypatch.setattr(engine.beads, "set_status", stale_write_then_foreign)
    return taken, delivered, stale_closes


@pytest.mark.parametrize("assignee", ["", "alice"])
@pytest.mark.parametrize("moment", ["before_the_stale_write", "after_the_stale_write"])
def test_a_foreign_close_is_never_lost(engine, beads_project, tmp_path, monkeypatch, assignee, moment):
    """Review6 P1: another Alloy home takes the bead over after the stale
    landing's ownership read, then delivers its own `implementing -> closed`
    either before or right after the stale landing's next bd write. That
    update must land, or (only where the stale close itself landed the same
    terminal status) find the bead already closed -- never be consumed while
    the bead is put back to `implementing`. Only the foreign *close* is
    covered here; a foreign `failed` after a stale close that landed is the
    known limitation (the bead stays closed). alice's bead is landed with
    `--allow-assigned alice`: without it the landing refuses up front."""
    bead, _run_id, sha = _stalled(engine, beads_project)
    if assignee:
        _assign(engine, bead, assignee)
    foreign = Engine.open(beads_project, tmp_path / "foreign-home")
    taken, delivered, stale_closes = _race_foreign_close(engine, foreign, bead, moment, monkeypatch)
    try:
        land(engine, bead, why="landed", commit=sha, allow_assigned=assignee or None)
    except LandingError:
        pass

    assert taken and [r.kind for r in delivered] == ["status"]
    assert not foreign.store.pending_bd_updates(bead)
    assert engine.beads.show(bead).status == bd.STATUS_DONE  # never lost
    if assignee and moment == "after_the_stale_write":
        # Known limitation, reachable only because the operator allowed
        # alice: the takeover changed neither status nor assignee, so the
        # stale close landed; the foreign close finds it closed.
        assert any(stale_closes)
    else:
        assert not any(stale_closes)
        assert delivered[0].ok and not delivered[0].conflict  # landed, not consumed
        assert engine.beads.show(bead).metadata.get(bd.META_RUN_ID) == taken[0]


# -- review7 cluster G: a foreign-assigned bead needs --allow-assigned ---------
#
# A takeover by another Alloy home of a bead a human is assigned to changes
# neither status nor assignee, so the close CAS cannot see it. The landing
# therefore refuses any bead assigned to someone other than Alloy (unassigned,
# or an `alloy:<run>` takeover stamp) unless the operator names that exact
# assignee with `--allow-assigned`; delivery checks it again inside the CAS.


@pytest.mark.parametrize("allow", [None, "bob", "Alice", "alic"])
def test_a_foreign_assigned_bead_is_refused(engine, beads_project, monkeypatch, allow):
    bead, run_id, sha = _stalled(engine, beads_project)
    _assign(engine, bead, "alice")
    writes = _status_writes(engine, monkeypatch)

    with pytest.raises(LandingError, match="alice"):
        land(engine, bead, why="landed", commit=sha, allow_assigned=allow)

    assert writes == []
    assert engine.store.landing_for_bead(bead) is None
    assert engine.beads.show(bead).status == bd.STATUS_IMPLEMENTING
    assert engine.store.get_run(run_id)["status"] == RUN_RUNNING
    assert not _terminal_events(engine, bead)


def test_a_matching_allow_assigned_lands_a_foreign_assigned_bead(engine, beads_project, monkeypatch):
    bead, run_id, sha = _stalled(engine, beads_project)
    _assign(engine, bead, "alice")
    writes = _status_writes(engine, monkeypatch)

    land(engine, bead, why="landed", commit=sha, allow_assigned="alice")

    assert writes == [(bd.STATUS_DONE, {"if_status": bd.STATUS_IMPLEMENTING, "if_assignee": "alice"})]
    assert engine.store.landing_for_bead(bead)["allow_assigned"] == "alice"
    _assert_landed(engine, bead, run_id, sha)


@pytest.mark.parametrize("assignee", ["", "alloy:run-elsewhere"])
def test_allow_assigned_must_match_an_alloy_owned_or_empty_assignee_too(engine, beads_project, assignee):
    bead, _run_id, sha = _stalled(engine, beads_project)
    if assignee:
        _assign(engine, bead, assignee)

    with pytest.raises(LandingError, match="--allow-assigned"):
        land(engine, bead, why="landed", commit=sha, allow_assigned="alice")
    assert engine.store.landing_for_bead(bead) is None


@pytest.mark.parametrize("assignee", ["", "alloy:run-elsewhere"])
def test_unassigned_and_alloy_owned_beads_land_as_before(engine, beads_project, monkeypatch, assignee):
    bead, run_id, sha = _stalled(engine, beads_project)
    if assignee:
        _assign(engine, bead, assignee)
    writes = _status_writes(engine, monkeypatch)

    land(engine, bead, why="landed", commit=sha)

    assert writes == [(bd.STATUS_DONE, {"if_status": bd.STATUS_IMPLEMENTING, "if_assignee": assignee})]
    _assert_landed(engine, bead, run_id, sha)


def test_a_stale_landing_of_a_human_assigned_bead_cannot_close_a_foreign_takeover(
    engine, beads_project, tmp_path, monkeypatch
):
    """Review7 #1, the reported interleaving: alice's bead, a foreign Alloy
    home takes it over (status and assignee unchanged) right after the stale
    landing's ownership read. Without `--allow-assigned alice` the landing
    refuses up front, so it never writes the close over the live takeover."""
    bead, _run_id, sha = _stalled(engine, beads_project)
    _assign(engine, bead, "alice")
    foreign = Engine.open(beads_project, tmp_path / "foreign-home")
    taken, _delivered, stale_closes = _race_foreign_close(engine, foreign, bead, "after_the_stale_write", monkeypatch)

    with pytest.raises(LandingError, match="alice"):
        land(engine, bead, why="landed", commit=sha)

    assert not stale_closes and not taken
    assert engine.beads.show(bead).status == bd.STATUS_IMPLEMENTING
    # The foreign home's own takeover and close are untouched by the refusal.
    run_id, _reverts, _bead = foreign._claim(foreign.beads.show(bead), "tdd-loop")
    assert engine.beads.show(bead).metadata.get(bd.META_RUN_ID) == run_id


def test_a_human_assignment_after_validation_fences_the_close(engine, beads_project, monkeypatch):
    """alice takes the bead after `land` validated it unassigned: delivery
    sees the foreign assignee and writes neither the stage nor the close."""
    bead, _run_id, sha = _stalled(engine, beads_project)
    start_landing = engine.store.start_landing

    def start_then_assign(**kwargs):
        op = start_landing(**kwargs)
        _assign(engine, bead, "alice")
        return op

    monkeypatch.setattr(engine.store, "start_landing", start_then_assign)
    writes = _status_writes(engine, monkeypatch)
    with pytest.raises(LandingError, match="alice"):
        land(engine, bead, why="landed", commit=sha)

    assert writes == []
    shown = engine.beads.show(bead)
    assert shown.status == bd.STATUS_IMPLEMENTING and shown.assignee == "alice"
    assert shown.metadata.get(bd.META_STAGE) != "finished"
    assert engine.store.landing_for_bead(bead)["state"] != hand_land.STATE_RECONCILED


def test_cli_manager_land_allow_assigned(engine, beads_project, alloy_home):
    bead, run_id, sha = _stalled(engine, beads_project)
    _assign(engine, bead, "alice")
    runner = CliRunner()
    args = ["manager", "land", bead, "--why", "landed by hand", "--commit", sha, "--repo", str(beads_project)]
    args += ["--root", str(alloy_home)]

    refused = runner.invoke(app, args)
    mismatch = runner.invoke(app, [*args, "--allow-assigned", "bob"])
    landed = runner.invoke(app, [*args, "--allow-assigned", "alice"])

    assert refused.exit_code != 0 and "alice" in refused.output
    assert mismatch.exit_code != 0 and "alice" in mismatch.output
    assert landed.exit_code == 0, landed.output
    _assert_landed(engine, bead, run_id, sha)


# -- review8 #2 (cluster H): an assignment after validation blocks, never strands


_RUN_FIELDS = ("status", "outcome", "outcome_reason", "ended_at", "pid", "committed_sha")


def _assign_after_validation(engine: Engine, bead: str, monkeypatch, who: str = "alice") -> None:
    """The review's interleaving: `who` takes the bead right after
    `start_landing` validated it unassigned (once; later starts are real)."""
    start_landing = engine.store.start_landing

    def start_then_assign(**kwargs):
        op = start_landing(**kwargs)
        monkeypatch.setattr(engine.store, "start_landing", start_landing)
        _assign(engine, bead, who)
        return op

    monkeypatch.setattr(engine.store, "start_landing", start_then_assign)


def _bd_writes(engine: Engine, monkeypatch) -> list[str]:
    writes: list[str] = []
    for name in ("note", "set_metadata", "unset_metadata", "set_status"):
        original = getattr(engine.beads, name)

        def recording(*args, _name=name, _original=original, **kwargs):
            writes.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(engine.beads, name, recording)
    return writes


def _run_fields(engine: Engine, run_id: str) -> dict:
    run = engine.store.get_run(run_id)
    return {key: run[key] for key in _RUN_FIELDS}


def _blocked_landing(engine: Engine, repo: Path, monkeypatch) -> tuple[str, str, str, dict]:
    bead, run_id, sha = _stalled(engine, repo)
    engine.beads.set_metadata(bead, {bd.META_STAGE: "implement"})
    before = _run_fields(engine, run_id)
    _assign_after_validation(engine, bead, monkeypatch)
    with pytest.raises(LandingError, match=r"--allow-assigned alice"):
        land(engine, bead, why="landed", commit=sha)
    return bead, run_id, sha, before


def test_an_assignment_after_validation_keeps_the_close_queued_and_blocks(engine, beads_project, monkeypatch):
    from alloy.engine import EngineError

    bead, _run_id, sha, _before = _blocked_landing(engine, beads_project, monkeypatch)

    op = engine.store.landing_for_bead(bead)
    assert op["state"] == hand_land.STATE_CLOSED and op["blocked_assignee"] == "alice"
    assert [row["kind"] for row in engine.store.pending_bd_updates(bead)] == ["note", "metadata", "status"]
    shown = engine.beads.show(bead)
    assert shown.status == bd.STATUS_IMPLEMENTING and shown.metadata.get(bd.META_STAGE) == "implement"

    # A plain retry says who blocks it and what to do, and consumes nothing.
    with pytest.raises(LandingError, match=r"alice.*--allow-assigned alice.*--abort"):
        land(engine, bead, why="landed", commit=sha)
    assert len(engine.store.pending_bd_updates(bead)) == 3
    # Claims stay excluded while the landing is unfinished.
    with pytest.raises(EngineError, match="hand-landing"):
        engine._claim(engine.beads.show(bead), "tdd-loop")
    # reconcile reports it and leaves it alone, also with --apply.
    (finding,) = reconcile(engine, [bead], apply=True)
    assert "alice" in finding.problem and finding.action is None and not finding.applied
    assert "--allow-assigned alice" in finding.fix and "--abort" in finding.fix
    assert engine.store.landing_for_bead(bead)["state"] == hand_land.STATE_CLOSED
    assert len(engine.store.pending_bd_updates(bead)) == 3


def test_a_blocked_landing_is_finished_by_the_exact_allowance(engine, beads_project, monkeypatch):
    bead, run_id, sha, _before = _blocked_landing(engine, beads_project, monkeypatch)

    with pytest.raises(LandingError, match="alice"):
        land(engine, bead, why="landed", commit=sha, allow_assigned="bob")
    assert len(engine.store.pending_bd_updates(bead)) == 3

    result = land(engine, bead, why="landed", commit=sha, allow_assigned="alice")

    assert not result.noop
    _assert_landed(engine, bead, run_id, sha)
    shown = engine.beads.show(bead)
    assert shown.assignee == "alice" and shown.metadata.get(bd.META_STAGE) == "finished"
    assert engine.store.pending_bd_updates(bead) == []


def test_a_lost_close_cas_on_a_new_assignee_stays_queued(engine, beads_project, monkeypatch):
    """alice is assigned between the status row's ownership read and its CAS:
    bd refuses the CAS, and the close is kept queued, not consumed."""
    bead, run_id, sha = _stalled(engine, beads_project)
    set_status = engine.beads.set_status

    def assign_then_cas(bead_id, status, **kwargs):
        if status == bd.STATUS_DONE and engine.beads.show(bead_id).assignee != "alice":
            _assign(engine, bead_id, "alice")
        return set_status(bead_id, status, **kwargs)

    monkeypatch.setattr(engine.beads, "set_status", assign_then_cas)
    with pytest.raises(LandingError, match=r"--allow-assigned alice"):
        land(engine, bead, why="landed", commit=sha)

    op = engine.store.landing_for_bead(bead)
    assert op["blocked_assignee"] == "alice"
    assert [row["kind"] for row in engine.store.pending_bd_updates(bead)] == ["status"]
    assert engine.beads.show(bead).status == bd.STATUS_IMPLEMENTING

    land(engine, bead, why="landed", commit=sha, allow_assigned="alice")
    _assert_landed(engine, bead, run_id, sha)


def test_a_legacy_stranded_landing_is_requeued_by_the_exact_allowance(engine, beads_project, monkeypatch):
    """The state the pre-fix delivery left: the fenced rows consumed, the
    operation `closed` and unmarked. Only the exact allowance re-queues it."""
    bead, run_id, sha, _before = _blocked_landing(engine, beads_project, monkeypatch)
    for row in engine.store.pending_bd_updates(bead):
        engine.store.mark_bd_delivered(row["id"])
    with engine.store.connect() as conn:
        conn.execute("UPDATE landing_operations SET blocked_assignee = NULL")

    with pytest.raises(LandingError, match="alice"):
        land(engine, bead, why="landed", commit=sha)
    with pytest.raises(LandingError, match="alice"):
        land(engine, bead, why="landed", commit=sha, allow_assigned="bob")
    land(engine, bead, why="landed", commit=sha, allow_assigned="alice")

    _assert_landed(engine, bead, run_id, sha)


def test_abort_gives_a_blocked_landing_back_and_the_bead_is_claimable(engine, beads_project, monkeypatch):
    bead, run_id, sha, before = _blocked_landing(engine, beads_project, monkeypatch)
    writes = _bd_writes(engine, monkeypatch)

    result = hand_land.abort(engine, bead, why="alice took it over")

    assert writes == []  # nothing was delivered, so there is nothing to undo in bd

    assert not result.noop and result.operation["state"] == hand_land.STATE_ABORTED
    assert engine.store.pending_bd_updates(bead) == []
    assert _run_fields(engine, run_id) == before
    shown = engine.beads.show(bead)
    assert shown.status == bd.STATUS_IMPLEMENTING and shown.assignee == "alice"
    assert shown.metadata.get(bd.META_STAGE) == "implement"
    assert _terminal_events(engine, bead) == []
    assert [d["action"] for d in _journal(engine).read() if d.get("bead") == bead] == ["hand-land", "hand-land-abort"]
    assert not [f for f in reconcile(engine, [bead]) if "hand-land" in f.problem]

    again = hand_land.abort(engine, bead, why="alice took it over")
    assert again.noop and again.operation["op_id"] == result.operation["op_id"]
    assert _run_fields(engine, run_id) == before
    assert len(_journal(engine).read()) == 2

    claimed, _revert, _bead = engine._claim(engine.beads.show(bead), "tdd-loop")
    assert engine.store.get_run(claimed)["bead_id"] == bead


def test_a_landing_after_an_abort_starts_afresh_on_the_same_commit(engine, beads_project, monkeypatch):
    bead, run_id, sha, _before = _blocked_landing(engine, beads_project, monkeypatch)
    hand_land.abort(engine, bead, why="give it back first")

    result = land(engine, bead, why="landed after all", commit=sha, allow_assigned="alice")

    assert not result.noop and result.operation["op_id"] == f"{bead}@{sha}"
    assert result.operation["state"] == hand_land.STATE_RECONCILED
    assert engine.beads.show(bead).status == bd.STATUS_DONE
    run = engine.store.get_run(run_id)
    assert run["status"] == RUN_DONE and run["committed_sha"] == sha
    assert [e["event"] for e in _terminal_events(engine, bead)] == [EVENT_HAND_LANDED]


def test_abort_of_a_started_landing_and_of_nothing(engine, beads_project, monkeypatch):
    bead, run_id, sha = _stalled(engine, beads_project)
    before = _run_fields(engine, run_id)
    with pytest.raises(LandingError, match="no hand-landing"):
        hand_land.abort(engine, bead, why="nothing yet")

    def failing_append(self, record):
        raise OSError("disk full")

    monkeypatch.setattr(DecisionLog, "append_once", failing_append)
    with pytest.raises(LandingError, match="decision"):
        land(engine, bead, why="landed", commit=sha)
    assert engine.store.landing_for_bead(bead)["state"] == hand_land.STATE_STARTED
    monkeypatch.undo()

    assert hand_land.abort(engine, bead, why="not now").operation["state"] == hand_land.STATE_ABORTED
    assert _run_fields(engine, run_id) == before and engine.store.pending_bd_updates(bead) == []


def test_abort_refuses_a_finished_landing(engine, beads_project):
    bead, _run_id, sha = _stalled(engine, beads_project)
    land(engine, bead, why="landed", commit=sha)

    with pytest.raises(LandingError, match="already hand-landed"):
        hand_land.abort(engine, bead, why="too late")
    assert engine.store.landing_for_bead(bead)["state"] == hand_land.STATE_RECONCILED


def test_cli_manager_land_abort(engine, beads_project, alloy_home, monkeypatch):
    bead, run_id, sha, before = _blocked_landing(engine, beads_project, monkeypatch)
    runner = CliRunner()
    base = ["manager", "land", bead, "--why", "alice has it", "--repo", str(beads_project), "--root", str(alloy_home)]

    retried = runner.invoke(app, [*base, "--commit", sha])
    conflicting = runner.invoke(app, [*base, "--abort", "--allow-assigned", "alice"])
    aborted = runner.invoke(app, [*base, "--abort"])
    repeated = runner.invoke(app, [*base, "--abort"])

    assert retried.exit_code != 0 and "--allow-assigned alice" in " ".join(retried.output.split())
    assert conflicting.exit_code != 0
    assert aborted.exit_code == 0 and "aborted" in aborted.output, aborted.output
    assert repeated.exit_code == 0 and "already aborted" in repeated.output, repeated.output
    assert _run_fields(engine, run_id) == before


def test_abort_after_a_partial_delivery_puts_the_stage_back(engine, beads_project, monkeypatch):
    """The note and the stage landed before alice's assignment lost the close
    CAS: the abort restores the stage and says so in a note."""
    bead, run_id, sha = _stalled(engine, beads_project)
    engine.beads.set_metadata(bead, {bd.META_STAGE: "implement"})
    before = _run_fields(engine, run_id)
    set_status = engine.beads.set_status

    def assign_then_cas(bead_id, status, **kwargs):
        if status == bd.STATUS_DONE and engine.beads.show(bead_id).assignee != "alice":
            _assign(engine, bead_id, "alice")
        return set_status(bead_id, status, **kwargs)

    monkeypatch.setattr(engine.beads, "set_status", assign_then_cas)
    with pytest.raises(LandingError, match="alice"):
        land(engine, bead, why="landed", commit=sha)
    assert engine.beads.show(bead).metadata.get(bd.META_STAGE) == "finished"
    notes = []
    note = engine.beads.note
    monkeypatch.setattr(
        engine.beads, "note", lambda bead_id, text, **kw: (notes.append(text), note(bead_id, text, **kw))
    )

    hand_land.abort(engine, bead, why="alice has it")

    shown = engine.beads.show(bead)
    assert shown.metadata.get(bd.META_STAGE) == "implement" and shown.status == bd.STATUS_IMPLEMENTING
    assert len(notes) == 1 and "aborted" in notes[0]
    assert engine.store.pending_bd_updates(bead) == []
    assert _run_fields(engine, run_id) == before
