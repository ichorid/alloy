"""The operator commands record decisions alongside their usual CLI results."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from alloy.beads import META_RECIPE, STATUS_READY, Bead, BeadsClient, BeadsError
from alloy.cli import app
from alloy.config import ConfigError
from alloy.engine import Engine, EngineError, RunResult
from alloy.events import EVENT_FAILED, EventLog
from alloy.manager_memory import DecisionLog, signature

BEAD = "task-1"
RECIPE = "fast-track"
GUIDANCE = "Retry the focused checks"
WHY = "The missing dependency is installed"
RESUME_JSON = {"bead": BEAD, "run_id": "continued-run", "outcome": "done", "reason": "Checks passed"}


@pytest.fixture
def operator(tmp_path, alloy_home):
    runner = CliRunner()

    def invoke(*args: str):
        return runner.invoke(app, [*args, "--repo", str(tmp_path), "--root", str(alloy_home), "--json"])

    return invoke


@pytest.fixture
def journal(alloy_home):
    return alloy_home / "manager-decisions.jsonl"


@pytest.fixture
def routed_bead(monkeypatch):
    bead = Bead(id=BEAD, status=STATUS_READY)

    def show(self, bead_id):
        assert bead_id == bead.id
        return bead

    def set_metadata(self, bead_id, updates):
        assert bead_id == bead.id
        bead.metadata.update(updates)

    monkeypatch.setattr(BeadsClient, "show", show)
    monkeypatch.setattr(BeadsClient, "set_metadata", set_metadata)
    return bead


def _single_decision(path: Path) -> dict:
    assert path.is_file(), "The command did not create the manager decision journal"
    (line,) = path.read_text(encoding="utf-8").splitlines()
    return json.loads(line)


def _assert_json(result, expected):
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == expected


def test_resume_journals_reason_and_guidance_with_the_pre_resume_failure(operator, journal, alloy_home, monkeypatch):
    events = EventLog(alloy_home / "events.jsonl")
    previous = events.emit(EVENT_FAILED, bead=BEAD, run="parked-run", stage="verify", reason="Check exited 127")

    async def resume(self, bead_id, message):
        assert (bead_id, message) == (BEAD, GUIDANCE)
        assert not DecisionLog(journal).read()
        events.emit(EVENT_FAILED, bead=bead_id, run="continued-run", stage="implement", reason="Check exited 2")
        return RunResult(bead_id=bead_id, run_id="continued-run", outcome="failed", reason="Check exited 2")

    monkeypatch.setattr(Engine, "resume", resume)

    result = operator("resume", BEAD, "-m", GUIDANCE, "--why", WHY)

    _assert_json(result, {**RESUME_JSON, "outcome": "failed", "reason": "Check exited 2"})
    record = _single_decision(journal)
    assert record["bead"] == BEAD
    assert record["action"] == "resume"
    assert record["guidance"] == GUIDANCE
    assert record["why"] == WHY
    assert record["run"] == "parked-run"
    assert record["signature"] == signature(previous)


@pytest.mark.parametrize(
    ("error_type", "error_message"),
    [
        pytest.param(EngineError, "No suspended run", id="missing-run"),
        pytest.param(ConfigError, "Invalid recipe configuration", id="invalid-recipe"),
        pytest.param(BeadsError, "Could not read the bead", id="bead-lookup-failed"),
    ],
)
def test_resume_journals_an_interruption_but_skips_a_run_that_could_not_start(
    operator, journal, monkeypatch, error_type, error_message
):
    async def cannot_start(self, bead_id, message):
        raise error_type(error_message)

    async def interrupted(self, bead_id, message):
        raise asyncio.CancelledError

    monkeypatch.setattr(Engine, "resume", cannot_start)
    rejected = operator("resume", BEAD, "-m", GUIDANCE)
    assert rejected.exit_code == 1, rejected.output
    assert error_message in rejected.stderr
    assert not journal.exists() or not journal.read_text(encoding="utf-8").strip()

    monkeypatch.setattr(Engine, "resume", interrupted)
    stopped = operator("resume", BEAD, "-m", GUIDANCE)
    assert stopped.exit_code == 130, stopped.output
    assert "stays resumable" in stopped.stderr
    record = _single_decision(journal)
    assert (record["bead"], record["action"], record["guidance"], record["why"]) == (BEAD, "resume", GUIDANCE, None)


def test_cancel_journals_only_when_it_stops_a_run(operator, journal, alloy_home, monkeypatch):
    events = EventLog(alloy_home / "events.jsonl")
    previous = events.emit(EVENT_FAILED, bead=BEAD, run="parked-run", stage="verify", reason="Check exited 127")
    outcomes = iter([False, True, False])

    def cancel(self, bead_id):
        assert bead_id == BEAD
        cancelled = next(outcomes)
        if cancelled:
            events.emit(EVENT_FAILED, bead=bead_id, run="racing-run", stage="implement", reason="Check exited 2")
        return cancelled

    monkeypatch.setattr(Engine, "cancel", cancel)

    for cancelled in (False, True, False):
        _assert_json(operator("cancel", BEAD), {"bead": BEAD, "cancelled": cancelled})

    record = _single_decision(journal)
    assert (record["bead"], record["action"], record["why"], record["guidance"]) == (BEAD, "cancel", None, None)
    assert (record["run"], record["signature"]) == (previous["run"], signature(previous))


def test_cancel_accepts_a_reason_for_stopping_the_run(operator, journal, monkeypatch):
    monkeypatch.setattr(Engine, "cancel", lambda self, bead_id: True)

    _assert_json(operator("cancel", BEAD, "--why", WHY), {"bead": BEAD, "cancelled": True})
    record = _single_decision(journal)
    assert (record["bead"], record["action"], record["why"]) == (BEAD, "cancel", WHY)


def test_reroute_journals_the_target_recipe_and_cancellation_without_changing_json(
    operator, journal, routed_bead, monkeypatch
):
    monkeypatch.setattr(Engine, "cancel", lambda self, bead_id: True)

    result = operator("reroute", BEAD, RECIPE, "--why", WHY)

    _assert_json(result, {"bead": BEAD, "recipe": RECIPE, "cancelled": True, "status": STATUS_READY})
    assert routed_bead.recipe == RECIPE
    record = _single_decision(journal)
    assert (record["bead"], record["action"], record["why"], record["guidance"]) == (BEAD, "reroute", WHY, None)
    assert record["extra"] == {"to": RECIPE, "cancelled": True}


def test_reroute_journals_the_failure_from_before_the_recipe_change(
    operator, journal, alloy_home, routed_bead, monkeypatch
):
    events = EventLog(alloy_home / "events.jsonl")
    previous = events.emit(EVENT_FAILED, bead=BEAD, run="parked-run", stage="verify", reason="Check exited 127")
    set_metadata = BeadsClient.set_metadata

    def set_recipe_during_failure(self, bead_id, updates):
        set_metadata(self, bead_id, updates)
        events.emit(EVENT_FAILED, bead=bead_id, run="racing-run", stage="implement", reason="Check exited 2")

    monkeypatch.setattr(BeadsClient, "set_metadata", set_recipe_during_failure)
    monkeypatch.setattr(Engine, "cancel", lambda self, bead_id: True)

    result = operator("reroute", BEAD, RECIPE)

    _assert_json(result, {"bead": BEAD, "recipe": RECIPE, "cancelled": True, "status": STATUS_READY})
    assert routed_bead.recipe == RECIPE
    record = _single_decision(journal)
    assert record["action"] == "reroute"
    assert (record["run"], record["signature"]) == (previous["run"], signature(previous))


@pytest.mark.parametrize(("failure_at", "cancelled"), [("cancel", False), ("status", True)])
def test_reroute_journals_the_saved_recipe_even_when_a_follow_up_step_fails(
    operator, journal, routed_bead, monkeypatch, failure_at, cancelled
):
    def cancel(self, bead_id):
        assert bead_id == BEAD
        assert routed_bead.metadata[META_RECIPE] == RECIPE
        if failure_at == "cancel":
            raise EngineError("Could not stop the run")
        return True

    def show(self, bead_id):
        if failure_at == "status" and routed_bead.recipe == RECIPE:
            raise BeadsError("Could not read the new status")
        return routed_bead

    monkeypatch.setattr(Engine, "cancel", cancel)
    monkeypatch.setattr(BeadsClient, "show", show)

    result = operator("reroute", BEAD, RECIPE)

    expected_error = "Could not stop the run" if failure_at == "cancel" else "Could not read the new status"
    assert result.exit_code == 1, result.output
    assert expected_error in result.stderr
    assert result.stdout == ""
    record = _single_decision(journal)
    assert (record["bead"], record["action"], record["why"], record["guidance"]) == (BEAD, "reroute", None, None)
    assert record["extra"] == {"to": RECIPE, "cancelled": cancelled}


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        pytest.param(("resume", BEAD), RESUME_JSON, id="resume"),
        pytest.param(("cancel", BEAD), {"bead": BEAD, "cancelled": True}, id="cancel"),
        pytest.param(
            ("reroute", BEAD, RECIPE),
            {"bead": BEAD, "recipe": RECIPE, "cancelled": True, "status": STATUS_READY},
            id="reroute",
        ),
    ],
)
@pytest.mark.parametrize("journal_step", ["capture", "append"])
@pytest.mark.parametrize("error_type", [OSError, RuntimeError])
def test_operator_keeps_its_json_result_when_the_journal_is_unavailable(
    operator, journal, routed_bead, monkeypatch, args, expected, journal_step, error_type
):
    async def resume(self, bead_id, message):
        return RunResult(bead_id=bead_id, run_id="continued-run", outcome="done", reason="Checks passed")

    def fail_journal(*args, **kwargs):
        raise error_type("Journal unavailable")

    monkeypatch.setattr(Engine, "resume", resume)
    monkeypatch.setattr(Engine, "cancel", lambda self, bead_id: True)
    with monkeypatch.context() as patch:
        patch.setattr(DecisionLog, journal_step, fail_journal)
        unavailable = operator(*args)
    _assert_json(unavailable, expected)
    assert not DecisionLog(journal).read()

    healthy = operator(*args)

    _assert_json(healthy, expected)
    assert (unavailable.stdout, unavailable.stderr) == (healthy.stdout, healthy.stderr)
    assert _single_decision(journal)["action"] == args[0]
