"""Promise reminders in the history and live views of the event feed."""

import json
from datetime import datetime

import pytest
from typer.testing import CliRunner

from alloy.cli import app
from alloy.events import EventLog

BEAD = "release-7"
PROMISE = "Notify the release owner"


def _stamp(day):
    return f"2026-01-{day:02d}T12:00:00+00:00"


def _due(trigger, promise_id):
    return {
        "ts": trigger["ts"],
        "event": "promise-due",
        "bead": trigger["bead"],
        "run": trigger["run"],
        "promise_id": promise_id,
        "reason": PROMISE,
    }


@pytest.fixture
def feed(tmp_path):
    return EventLog(tmp_path / "events.jsonl")


@pytest.fixture
def cli(tmp_path):
    def invoke(*args):
        result = CliRunner().invoke(app, [*args, "--root", str(tmp_path)])
        assert result.exit_code == 0, result.output
        return result.stdout

    return invoke


@pytest.fixture
def promise(cli, monkeypatch):
    monkeypatch.setattr("alloy.manager_memory.utcnow", lambda: datetime.fromisoformat(_stamp(2)))

    def create(text=PROMISE):
        return cli("manager", "promise", text, "--after", BEAD).strip()

    return create


@pytest.fixture
def events_cli(cli, monkeypatch):
    follow = EventLog.follow

    def read(*flags, live_batches=()):
        batches = iter(live_batches)

        # Use the real tail reader, advancing one batch per idle cycle.
        def append_on_idle(_seconds):
            append = next(batches, None)
            if append is None:
                raise KeyboardInterrupt
            append()

        def follow_until_idle(log, **kwargs):
            return follow(log, **kwargs, sleep=append_on_idle)

        monkeypatch.setattr(EventLog, "follow", follow_until_idle)
        return [json.loads(line) for line in cli("events", "--json", *flags).splitlines()]

    return read


@pytest.fixture(params=[(), ("--follow",)], ids=["read", "follow"])
def feed_mode(request):
    return request.param


@pytest.mark.parametrize("kind", ["done", "budget-landed", "cancelled"])
def test_first_terminal_event_yields_one_reminder_without_writing_to_log(feed, events_cli, feed_mode, promise, kind):
    promise_id = promise()
    other_bead = feed.emit("done", bead="other-release", run="other-run", ts=_stamp(3))
    failure = feed.emit("failed", bead=BEAD, run="failed-run", ts=_stamp(4))
    trigger = feed.emit(kind, bead=BEAD, run="release-run", ts=_stamp(5))
    later_kind = "budget-landed" if kind == "done" else "done"
    later = feed.emit(later_kind, bead=BEAD, run="release-run", ts=_stamp(6))
    original_log = feed.path.read_bytes()

    records = events_cli(*feed_mode, "--since", _stamp(1))

    assert feed.path.read_bytes() == original_log
    assert records == [other_bead, failure, trigger, _due(trigger, promise_id), later]


@pytest.mark.parametrize(
    "filters",
    [("--attention",), ("--only", "promise-due")],
    ids=["attention", "promise-due-only"],
)
def test_event_filters_keep_the_reminder_when_the_trigger_is_hidden(feed, events_cli, feed_mode, promise, filters):
    promise_id = promise()
    trigger = feed.emit("done", bead=BEAD, run="release-run", ts=_stamp(3))

    assert events_cli(*feed_mode, "--since", _stamp(1), *filters) == [_due(trigger, promise_id)]


def test_replay_skips_completions_before_creation_and_promises_closed_before_completion(
    feed, cli, events_cli, feed_mode, promise
):
    earlier = feed.emit("done", bead=BEAD, run="earlier-run", ts=_stamp(1))
    open_id = promise()
    closed_id = promise("Draft the release email")
    cli("manager", "done", closed_id)
    trigger = feed.emit("done", bead=BEAD, run="release-run", ts=_stamp(3))

    assert events_cli(*feed_mode, "--since", _stamp(1)) == [earlier, trigger, _due(trigger, open_id)]


def test_live_feed_reminds_about_a_promise_created_while_following(feed, cli, events_cli, promise):
    cli("manager", "focus", "Review the release plan")
    published = []
    promise_id = None

    def append_unrelated_completion():
        published.append(feed.emit("done", bead="other-release", run="other-run", ts=_stamp(1)))

    def create_promise_and_complete_release():
        nonlocal promise_id
        promise_id = promise()
        published.append(feed.emit("done", bead=BEAD, run="release-run", ts=_stamp(4)))

    def append_budget_landing():
        published.append(feed.emit("budget-landed", bead=BEAD, run="release-run", ts=_stamp(5)))

    records = events_cli(
        "--follow",
        live_batches=(append_unrelated_completion, create_promise_and_complete_release, append_budget_landing),
    )

    unrelated, trigger, budget_landing = published
    assert records == [unrelated, trigger, _due(trigger, promise_id), budget_landing]
