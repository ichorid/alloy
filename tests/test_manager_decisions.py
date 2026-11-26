"""The manager journal preserves decisions and derives outcomes from the attention feed."""

from __future__ import annotations

import errno
import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from alloy import manager_memory, models
from alloy.events import (
    EVENT_BRIEF_LINT,
    EVENT_BUDGET_LANDED,
    EVENT_CANCELLED,
    EVENT_DONE,
    EVENT_ESCALATED,
    EVENT_FAILED,
    EVENT_FLAKY_CHECK,
    EVENT_NEEDS_HUMAN,
    EVENT_RESUMED,
    EVENT_STALLED,
    EventLog,
)

BEAD = "task-1"
OTHER_BEAD = "task-2"
CAPTURED = "2026-11-26T12:00:00+00:00"


def _journal(path: Path) -> manager_memory.DecisionLog:
    journal_type = getattr(manager_memory, "DecisionLog", None)
    assert journal_type is not None, "Manager decisions cannot be captured or persisted yet"
    return journal_type(path)


@pytest.mark.parametrize("attention_kind", [EVENT_FAILED, EVENT_NEEDS_HUMAN, EVENT_STALLED])
def test_journal_preserves_the_pre_action_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attention_kind: str
) -> None:
    feed = EventLog(tmp_path / "events.jsonl")
    path = tmp_path / "journal" / "manager-decisions.jsonl"
    journal = _journal(path)
    captured_at = datetime.fromisoformat(CAPTURED)
    clock = captured_at
    monkeypatch.setattr(models, "utcnow", lambda: clock)
    monkeypatch.setattr(manager_memory, "utcnow", lambda: clock, raising=False)
    feed.emit(EVENT_FAILED, bead=BEAD, run="older-run", ts=(captured_at - timedelta(minutes=4)).isoformat())
    latest = feed.emit(
        attention_kind,
        bead=BEAD,
        run="captured-run",
        reason="Required check exited 2",
        ts=(captured_at - timedelta(minutes=3)).isoformat(),
    )
    feed.emit(EVENT_FAILED, bead=OTHER_BEAD, run="unrelated-run", ts=(captured_at - timedelta(minutes=2)).isoformat())
    feed.emit(EVENT_RESUMED, bead=BEAD, run="captured-run", ts=(captured_at - timedelta(minutes=1)).isoformat())

    pending = journal.capture(BEAD, feed)
    clock += timedelta(minutes=1)
    feed.emit(
        EVENT_FAILED,
        bead=BEAD,
        run="newer-run",
        reason="Required check exited 127",
        ts=clock.isoformat(),
    )
    journal.append(
        pending,
        "resume",
        "Retry after restoring dependencies",
        "Run the focused checks.\nReport any remaining failures.",
        {"target_recipe": "tdd-loop"},
    )
    (record,) = _journal(path).read()

    expected = {
        "bead": BEAD,
        "run": "captured-run",
        "signature": manager_memory.signature(latest),
        "action": "resume",
        "why": "Retry after restoring dependencies",
        "guidance": "Run the focused checks.\nReport any remaining failures.",
    }
    assert {field: record[field] for field in expected} == expected
    assert isinstance(record["id"], str) and record["id"]
    assert datetime.fromisoformat(record["ts"]) == captured_at
    assert record.get("extra", record)["target_recipe"] == "tdd-loop"
    assert "outcome" not in record
    assert [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] == [record]


def test_journal_retains_append_order_without_attention_history(tmp_path: Path) -> None:
    path = tmp_path / "manager-decisions.jsonl"
    journal = _journal(path)
    feed = EventLog(tmp_path / "events.jsonl")
    feed.emit(EVENT_FAILED, bead=OTHER_BEAD, run="unrelated-run")
    first_capture = journal.capture(BEAD, feed)
    second_capture = journal.capture(BEAD, feed)

    journal.append(second_capture, "cancel", "Stop this attempt", "", {})
    journal.append(first_capture, "resume", "Try again", "Run the checks", {})

    records = _journal(path).read()
    assert [(r["action"], r["run"], r["signature"]) for r in records] == [
        ("cancel", None, None),
        ("resume", None, None),
    ]
    assert len({record["id"] for record in records}) == 2
    assert [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] == records


def test_journal_ignores_a_read_only_filesystem_when_appending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "manager-decisions.jsonl"
    journal = _journal(path)
    feed = EventLog(tmp_path / "events.jsonl")
    journal.append(journal.capture(BEAD, feed), "resume", "First attempt", "", {})
    (original,) = journal.read()
    pending = journal.capture(BEAD, feed)
    real_open = os.open

    def read_only_open(name: str | bytes | os.PathLike, flags: int, *args, **kwargs) -> int:
        if not isinstance(name, bytes) and Path(name) == path and flags & (os.O_WRONLY | os.O_RDWR):
            raise OSError(errno.EROFS, os.strerror(errno.EROFS), name)
        return real_open(name, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", read_only_open)
        journal.append(pending, "cancel", "Stop this attempt", "", {})

    assert original["why"] == "First attempt"
    assert _journal(path).read() == [original]


def test_journal_ignores_failure_to_create_its_parent_directory(tmp_path: Path) -> None:
    feed = EventLog(tmp_path / "events.jsonl")
    writable = _journal(tmp_path / "manager-decisions.jsonl")
    pending = writable.capture(BEAD, feed)
    writable.append(pending, "resume", "First attempt", "", {})
    (original,) = writable.read()

    root = tmp_path / "unavailable-root"
    root.write_text("Existing file", encoding="utf-8")
    blocked_path = root / "journal" / "manager-decisions.jsonl"
    _journal(blocked_path).append(pending, "cancel", "Stop this attempt", "", {})

    assert root.read_text(encoding="utf-8") == "Existing file"
    assert not blocked_path.exists()
    assert original["why"] == "First attempt"
    assert writable.read() == [original]


def _event(kind: str, ts: str, bead: str = BEAD, run: str = "next-run") -> dict[str, str]:
    return {"event": kind, "ts": ts, "bead": bead, "run": run}


def _decision(decision_id: str, ts: str, bead: str = BEAD) -> dict[str, str]:
    return {
        "id": decision_id,
        "ts": ts,
        "bead": bead,
        "run": "captured-run",
        "signature": "failed:exit-2",
        "action": "resume",
        "why": "Retry after restoring dependencies",
        "guidance": "Run the focused checks.",
    }


def _outcome(events: list[dict[str, str]], later_decisions: tuple[dict[str, str], ...] = ()) -> str:
    classify = getattr(manager_memory, "outcome", None)
    assert callable(classify), "Manager decision outcomes are not derived from the attention feed yet"
    record = _decision("first", CAPTURED)
    return classify(record, events, [record, *later_decisions])


@pytest.mark.parametrize(
    ("sequence", "expected"),
    [
        pytest.param((EVENT_RESUMED, EVENT_DONE), "landed", id="resumed-then-done"),
        pytest.param((EVENT_DONE, EVENT_BUDGET_LANDED), "landed", id="done-and-budget-landed"),
        pytest.param((EVENT_BUDGET_LANDED,), "landed", id="budget-landed-alone"),
        pytest.param((EVENT_CANCELLED, EVENT_DONE), "cancelled", id="first-cancellation-wins"),
        pytest.param((EVENT_FAILED, EVENT_DONE), "failed-again", id="first-failure-wins"),
        pytest.param((EVENT_NEEDS_HUMAN,), "failed-again", id="needs-human"),
        pytest.param((EVENT_STALLED,), "failed-again", id="stalled"),
        pytest.param((), "pending", id="no-later-events"),
        pytest.param(
            (EVENT_BRIEF_LINT, EVENT_FLAKY_CHECK, EVENT_ESCALATED, EVENT_RESUMED),
            "pending",
            id="informational-events-only",
        ),
    ],
)
def test_outcome_uses_the_first_later_terminal_event(sequence: tuple[str, ...], expected: str) -> None:
    captured = datetime.fromisoformat(CAPTURED)
    events = [
        _event(kind, (captured + timedelta(minutes=offset)).isoformat())
        for offset, kind in enumerate(sequence, start=1)
    ]

    assert _outcome(events) == expected


def test_outcome_uses_the_earliest_terminal_timestamp_when_events_arrive_out_of_order() -> None:
    events = [
        _event(EVENT_DONE, "2026-11-26T12:02:00+00:00"),
        _event(EVENT_CANCELLED, "2026-11-26T12:01:00+00:00"),
        _event(EVENT_FAILED, "2026-11-26T12:03:00+00:00"),
    ]

    assert _outcome(events) == "cancelled"


def test_outcome_ignores_unrelated_events_and_requires_a_strictly_later_timestamp() -> None:
    events = [
        _event(EVENT_FAILED, "2026-11-26T15:59:00+04:00"),
        _event(EVENT_CANCELLED, CAPTURED),
        _event(EVENT_FAILED, "2026-11-26T12:01:00+00:00", bead=OTHER_BEAD),
        _event(EVENT_FAILED, "invalid timestamp"),
        _event(EVENT_DONE, "2026-11-26T08:02:00-04:00"),
    ]

    assert _outcome(events) == "landed"


@pytest.mark.parametrize(
    ("terminal_ts", "expected"),
    [
        pytest.param(None, "superseded", id="no-terminal-event"),
        pytest.param("2026-11-26T12:03:00+00:00", "superseded", id="decision-before-terminal"),
        pytest.param("2026-11-26T12:01:00+00:00", "landed", id="terminal-before-decision"),
    ],
)
def test_outcome_resolves_whichever_comes_first_between_a_terminal_event_and_a_new_decision(
    terminal_ts: str | None, expected: str
) -> None:
    events = [_event(EVENT_RESUMED, "2026-11-26T12:00:30+00:00")]
    if terminal_ts is not None:
        events.append(_event(EVENT_DONE, terminal_ts))
    decisions = (
        _decision("unrelated", "2026-11-26T12:00:15+00:00", bead=OTHER_BEAD),
        _decision("second", "2026-11-26T12:02:00+00:00"),
    )

    assert _outcome(events, decisions) == expected
