"""Decision recall in the history and live views of the attention feed."""

import json

import pytest
from typer.testing import CliRunner

from alloy.cli import app
from alloy.events import EventLog, format_line
from alloy.manager_memory import DecisionLog, Pending, signature


def _stamp(day: int) -> str:
    return f"2026-01-{day:02d}T12:00:00+00:00"


def _decision(journal, event, bead, day, *, why=None, guidance=None, run=None):
    journal.append(
        Pending(ts=_stamp(day), bead=bead, run=run or f"run-{bead}", signature=signature(event)),
        "resume",
        why,
        guidance,
        {},
    )


@pytest.fixture
def feed(tmp_path):
    return EventLog(tmp_path / "events.jsonl")


@pytest.fixture
def journal(tmp_path):
    return DecisionLog(tmp_path / "manager-decisions.jsonl")


@pytest.fixture
def events_cli(tmp_path):
    runner = CliRunner()

    def invoke(*args):
        result = runner.invoke(app, ["events", "--root", str(tmp_path), *args])
        assert result.exit_code == 0, result.output
        return result.stdout

    return invoke


@pytest.mark.parametrize(
    ("decision_count", "expected_lines"),
    [
        pytest.param(
            3,
            [
                "    2026-01-03 task-b: Retry the check → cancelled",
                "    2026-01-02 task-c: Restore the lockfile → pending",
                "    2026-01-02 task-a: Install the dependency → landed",
            ],
            id="all-three-matches",
        ),
        pytest.param(
            5,
            [
                "    2026-01-04 task-e: Correct the tool path → landed",
                "    2026-01-03 task-b: Retry the check → cancelled",
                "    2026-01-02 task-c: Restore the lockfile → pending",
            ],
            id="three-newest-of-five",
        ),
    ],
)
def test_recall_text_lists_newest_decisions_with_outcomes(feed, journal, events_cli, decision_count, expected_lines):
    event = feed.emit("failed", bead="current", run="current-run", reason="Check exited 127", ts=_stamp(10))
    _decision(journal, event, "task-a", 2, why="Install the dependency", guidance="Retry after installing")
    _decision(journal, event, "task-b", 3, guidance="Retry the check")
    _decision(journal, event, "task-c", 2, why="Restore the lockfile")
    feed.emit("done", bead="task-a", ts=_stamp(5))
    feed.emit("cancelled", bead="task-b", ts=_stamp(5))
    if decision_count == 5:
        _decision(journal, event, "task-d", 1, why="Check the tool version")
        _decision(journal, event, "task-e", 4, why="Correct the tool path")
        feed.emit("done", bead="task-e", ts=_stamp(6))

    assert events_cli("--only", "failed") == format_line(event) + "\n"
    assert events_cli("--only", "failed", "--recall").splitlines() == [
        format_line(event),
        f"  ↳ seen {decision_count}× before (sig={signature(event)})",
        *expected_lines,
    ]


def test_history_json_recalls_only_earlier_matches_from_other_beads_and_runs(feed, journal, events_cli):
    feed.emit("done", bead="before-window", ts=_stamp(1))
    event = feed.emit("needs-human", bead="current", run="current-run", reason="Choose a schema", ts=_stamp(10))
    _decision(journal, event, "earlier", 2, why="Use the existing schema")
    _decision(journal, event, "same-time", 10, why="Decided at the event time")
    _decision(journal, event, "later", 11, why="Decided after the event")
    _decision(journal, event, "current", 3, run="current-run", why="Decision for this bead and run")
    _decision(journal, event, "current", 5, run="previous-run", why="Decision for this bead in an earlier run")
    _decision(journal, event, "other-bead", 6, run="current-run", why="Decision for another bead in this run")
    _decision(journal, {"event": "failed"}, "different-signature", 4, why="Unrelated failure")

    (line,) = events_cli("--since", _stamp(9), "--recall", "--json").splitlines()
    record = json.loads(line)
    recall = record.pop("recall")
    assert record == event
    assert recall["signature"] == signature(event)
    assert recall["count"] == 1
    assert [decision["bead"] for decision in recall["decisions"]] == ["earlier"]


@pytest.mark.parametrize("kind", ["failed", "done"], ids=["unmatched-failure", "informational-done"])
def test_recall_leaves_unmatched_and_informational_events_unchanged(feed, journal, events_cli, kind):
    event = feed.emit(kind, bead="current", run="current-run", reason="Check exited 2", ts=_stamp(10))
    previous = event if kind == "done" else {"event": "failed", "reason": "Check exited 127"}
    _decision(journal, previous, "other", 2, why="An earlier decision")

    assert events_cli("--recall") == format_line(event) + "\n"
    json_output = events_cli("--recall", "--json")
    assert json.loads(json_output) == event
    assert json_output == events_cli("--json")


def test_follow_recalls_decisions_appended_after_the_stream_starts(feed, journal, events_cli, monkeypatch):
    first = feed.emit("stalled", bead="first", run="first-run", reason="Check timed out", ts=_stamp(5))
    _decision(journal, first, "old-decision", 2, guidance="Retry the check")
    live = None
    journal_reads_before_append = []
    follow = EventLog.follow
    read = DecisionLog.read

    def observe_journal_read(log):
        decisions = read(log)
        if log.path == journal.path and live is None:
            journal_reads_before_append.append([decision["bead"] for decision in decisions])
        return decisions

    def append_on_idle(_seconds):
        nonlocal live
        if live is not None:
            raise KeyboardInterrupt
        assert ["old-decision"] in journal_reads_before_append, "The stream must read the journal before it grows"
        _decision(journal, first, "live-decision", 6, why="Increase the timeout")
        live = feed.emit("stalled", bead="second", run="second-run", reason="Check timed out", ts=_stamp(7))

    def follow_with_live_append(log, **kwargs):
        return follow(log, **kwargs, sleep=append_on_idle)

    monkeypatch.setattr(DecisionLog, "read", observe_journal_read)
    monkeypatch.setattr(EventLog, "follow", follow_with_live_append)
    before, after = map(json.loads, events_cli("--follow", "--since", _stamp(4), "--recall", "--json").splitlines())

    assert before["bead"] == first["bead"]
    assert before["recall"]["count"] == 1
    assert [decision["bead"] for decision in before["recall"]["decisions"]] == ["old-decision"]
    assert live is not None
    assert after["bead"] == live["bead"]
    assert after["recall"]["count"] == 2
    assert [decision["bead"] for decision in after["recall"]["decisions"]] == ["live-decision", "old-decision"]
