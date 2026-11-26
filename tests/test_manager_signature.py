"""Signatures group attention events by failure rather than run details."""

from __future__ import annotations

import os
from datetime import timedelta
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace

import pytest

from alloy.events import EVENT_FAILED, EVENT_NEEDS_HUMAN, EVENT_STALLED
from alloy.metrics_command import needs_human_cause
from alloy.models import utcnow
from alloy.scheduler import Scheduler
from alloy.store import Store

COMMAND_FAILURE_REASONS = (
    "The required check `pytest` exited 127: command not found",
    "exit -1",
    "The required check `pytest` exited 2",
)


def _signature(event: dict) -> str:
    if find_spec("alloy.manager_memory") is None:
        pytest.fail("Attention events do not have a failure signature yet", pytrace=False)

    from alloy.manager_memory import signature

    result = signature(event)
    assert isinstance(result, str)
    assert 0 < len(result) <= 80
    assert not any(character.isspace() for character in result)
    return result


def test_failed_signature_groups_the_same_reason_across_runs() -> None:
    first = {
        "event": EVENT_FAILED,
        "bead": "alloy-ab1.2",
        "run": "aa0edbf0096b44ca8c64019bee96a205",
        "reason": "RESTORE alloy-ab1.2 aa0edbf0096b44ca8c64019bee96a205 /tmp/first.patch 41 snapshot",
    }
    second = {
        "event": EVENT_FAILED,
        "bead": "alloy-cd3.4",
        "run": "16c282542391427eaf640ffd115cf434",
        "reason": "RESTORE alloy-cd3.4 16c282542391427eaf640ffd115cf434 /var/tmp/second.patch 83 snapshot",
    }

    result = _signature(first)

    assert result == _signature(second)
    assert result.startswith(EVENT_FAILED)
    assert "restore" in result
    assert "RESTORE" not in result
    for raw_value in (
        first["bead"],
        first["run"],
        "/tmp/first.patch",
        "41",
        second["bead"],
        second["run"],
        "/var/tmp/second.patch",
        "83",
    ):
        assert raw_value not in result
    assert "snapshot" in result


def test_signature_replaces_quoted_text_before_limiting_the_reason_to_six_words() -> None:
    first = {"event": EVENT_FAILED, "reason": "Could not restore 'old cache files' from backup before cleanup"}
    second = {"event": EVENT_FAILED, "reason": "Could not restore 'a snapshot' from backup after restart"}

    result = _signature(first)

    assert result == _signature(second)
    assert "#" in result
    assert "backup" in result
    assert "before" not in result


@pytest.mark.parametrize(
    ("reason", "reason_class"),
    [
        (COMMAND_FAILURE_REASONS[0], "cmd-not-found"),
        (COMMAND_FAILURE_REASONS[1], "timeout"),
        (COMMAND_FAILURE_REASONS[2], "exit-2"),
        ("required check `pytest` failed (exit 2)", "exit-2"),
        ("required check `pytest` failed (command not found)", "cmd-not-found"),
        ("required check `pytest` failed (timed out)", "timeout"),
        ("required check `pytest` failed (exit 127)", "cmd-not-found"),
    ],
)
def test_failed_signature_preserves_the_class_of_a_command_failure(reason: str, reason_class: str) -> None:
    result = _signature({"event": EVENT_FAILED, "reason": reason})

    assert result.startswith(EVENT_FAILED)
    assert result.endswith(reason_class)


def test_command_not_found_timeout_and_other_exit_have_distinct_signatures() -> None:
    signatures = {_signature({"event": EVENT_FAILED, "reason": reason}) for reason in COMMAND_FAILURE_REASONS}

    assert len(signatures) == 3


def test_failed_signature_distinguishes_exit_codes_and_ignores_the_attempt_number() -> None:
    first = _signature({"event": EVENT_FAILED, "reason": "Attempt 41 exited 2"})
    same_exit = _signature({"event": EVENT_FAILED, "reason": "Attempt 83 exited 2"})
    different_exit = _signature({"event": EVENT_FAILED, "reason": "Attempt 41 exited 3"})

    assert first == same_exit
    assert first != different_exit
    assert first.endswith("exit-2")
    assert different_exit.endswith("exit-3")


@pytest.mark.parametrize(
    "details",
    [
        # src/alloy/recipes/workflow_nodes.py, _make_node_prove_red: an OK check adds
        # "`{command}`: passed" to "baseline unexpectedly green: ". Engine._settle
        # (src/alloy/engine.py) forwards the interrupt reason to the needs-human event.
        {"reason": "baseline unexpectedly green: `pytest`: passed"},
        {"reason": "baseline unexpectedly green: `pytest`: passed", "cause": "operator-review"},
    ],
)
def test_needs_human_signature_uses_the_metrics_cause(details: dict) -> None:
    event = {"event": EVENT_NEEDS_HUMAN, **details}

    assert _signature(event) == f"{EVENT_NEEDS_HUMAN}:{needs_human_cause(event)}"


@pytest.mark.parametrize("field", ["stage", "cause"])
def test_stalled_signature_groups_failures_by_the_reported_stage_or_cause(field: str) -> None:
    # src/alloy/scheduler.py, Scheduler.check_stalls: exact reason for a dead run PID.
    event = {"event": EVENT_STALLED, "reason": "run process is gone"}

    result = _signature({**event, field: "implement"})
    other = _signature({**event, field: "verify"})

    assert result.startswith(EVENT_STALLED)
    assert "implement" in result
    assert "verify" in other
    assert result != other


def test_failed_signature_is_nonempty_without_stage_cause_or_reason() -> None:
    assert _signature({"event": EVENT_FAILED}).startswith(EVENT_FAILED)


def test_signature_stays_compact_with_long_event_details() -> None:
    event = {
        "event": EVENT_STALLED,
        "stage": "implementation-" + "preflight-" * 12,
        # src/alloy/scheduler.py, Scheduler.check_stalls: idle minutes plus the active agent role.
        "reason": "no activity for 45 min (agent call implement still running)",
    }

    assert _signature(event).startswith(EVENT_STALLED)


def test_stalled_signature_retains_the_parked_stage() -> None:
    event = {
        "event": EVENT_STALLED,
        "stage": "parked",
        # src/alloy/scheduler.py, Scheduler._maybe_park: parking with a patch and no stash.
        "reason": "parked after 30 min waiting for a human; work saved to /tmp/alloy-ab1.patch; bead deferred",
    }

    result = _signature(event)

    assert result.startswith(EVENT_STALLED)
    assert "parked" in result
    assert result != _signature({**event, "stage": "verify"})


@pytest.mark.parametrize(
    ("live_pid", "active_call", "reason"),
    [
        (False, False, "run process is gone"),
        (True, False, "no activity for 45 min (stage verify)"),
        (True, True, "no activity for 45 min (agent call implement still running)"),
    ],
    ids=["dead-process", "idle-stage", "idle-agent-call"],
)
def test_signature_accepts_stall_reasons_from_the_attention_feed(
    tmp_path: Path, live_pid: bool, active_call: bool, reason: str
) -> None:
    store = Store(tmp_path / "alloy.db")
    store.create_run(
        run_id="r1",
        bead_id="alloy-ab1",
        thread_id="r1",
        recipe="tdd-loop",
        repo=tmp_path,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    store.update_run("r1", pid=os.getpid() if live_pid else None, stage="verify")
    if active_call:
        store.start_call("c1", run_id="r1", bead_id="alloy-ab1", role="implement", runner="codex", model=None)
    now = utcnow() + timedelta(minutes=45)
    engine = SimpleNamespace(store=store, repo=tmp_path)
    scheduler = Scheduler(engine=engine, stall_minutes=30, clock=lambda: now)  # type: ignore[arg-type]

    assert scheduler.check_stalls() == ["r1"]
    (event,) = store.events.read()
    assert event["event"] == EVENT_STALLED
    assert event["reason"] == reason

    result = _signature(event)
    assert result.startswith(EVENT_STALLED)
    assert "verify" in result
