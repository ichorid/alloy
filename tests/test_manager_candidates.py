"""The manager CLI surfaces recurring decisions and their observed outcomes."""

import json

import pytest
from typer.testing import CliRunner

from alloy.cli import app
from alloy.events import EventLog
from alloy.manager_memory import DecisionLog, outcome


def _stamp(day):
    return f"2026-01-{day:02d}T12:00:00+00:00"


def _decision(bead, signature, *, day=1, why=None, guidance=None):
    return {
        "id": f"{bead}-{day}",
        "ts": _stamp(day),
        "bead": bead,
        "run": f"run-{bead}",
        "signature": signature,
        "action": "resume",
        "why": why,
        "guidance": guidance,
        "extra": {},
    }


@pytest.fixture
def journal(alloy_home):
    path = alloy_home / "manager-decisions.jsonl"

    def write(*decisions):
        path.write_text("".join(json.dumps(decision) + "\n" for decision in decisions), encoding="utf-8")
        return path

    return write


@pytest.fixture
def events(alloy_home):
    return EventLog(alloy_home / "events.jsonl")


@pytest.fixture
def candidates_cli(tmp_path, alloy_home):
    runner = CliRunner()

    def invoke(*args, repo=tmp_path):
        result = runner.invoke(
            app, ["manager", "candidates", "--repo", str(repo), "--root", str(alloy_home), *args]
        )
        assert result.exit_code == 0, result.output
        return result.stdout

    return invoke


@pytest.mark.parametrize(
    ("options", "signatures"),
    [
        pytest.param((), ["A"], id="default-minimum"),
        pytest.param(("--min", "2"), ["A", "B"], id="lower-minimum"),
    ],
)
def test_candidates_filter_by_minimum_and_rank_by_frequency(journal, events, candidates_cli, options, signatures):
    journal(
        _decision("a-4", "A", day=3, why="The lockfile is current", guidance="Retry the tests"),
        _decision("a-1", "A"),
        _decision("a-2", "A"),
        _decision("a-3", "A", day=2, why="The dependency is missing", guidance="Update the lockfile"),
        _decision("b-1", "B"),
        _decision("b-2", "B"),
    )
    for bead in ("a-1", "a-2", "a-3", "b-1", "b-2"):
        events.emit("done", bead=bead, ts=_stamp(4))
    events.emit("failed", bead="a-4", ts=_stamp(4))

    rows = json.loads(candidates_cli("--json", *options))

    assert [row["signature"] for row in rows] == signatures
    assert (rows[0]["count"], rows[0]["landed"], rows[0]["resolved"], rows[0]["landed_ratio"]) == (4, 3, 4, 0.75)
    assert rows[0]["latest_why"] == "The lockfile is current"
    assert rows[0]["latest_guidance"] == "Retry the tests"


def test_candidates_exclude_unsigned_records_and_unresolved_decisions_from_ratio(journal, events, candidates_cli):
    missing_signature = _decision("unsigned", None)
    del missing_signature["signature"]
    first_retry = _decision("retried", "A")
    later_retry = _decision("retried", "A", day=2)
    journal_path = journal(
        _decision("landed", "A"),
        _decision("failed", "A"),
        _decision("pending", "A"),
        first_retry,
        later_retry,
        _decision("null-signature", None),
        _decision("blank-signature", ""),
        missing_signature,
    )
    events.emit("done", bead="landed", ts=_stamp(3))
    events.emit("failed", bead="failed", ts=_stamp(3))
    events.emit("done", bead="retried", ts=_stamp(3))

    # A newer decision supersedes the first retry before the terminal event.
    decisions = DecisionLog(journal_path).read()
    history = events.read()
    assert outcome(first_retry, history, decisions) == "superseded"
    assert outcome(later_retry, history, decisions) == "landed"

    (row,) = json.loads(candidates_cli("--min", "1", "--json"))

    assert row["signature"] == "A"
    # Both retry decisions count toward frequency, but only the newer one landed.
    assert row["count"] == 5
    assert row["landed"] == 2
    assert row["resolved"] == 3
    assert row["landed_ratio"] == pytest.approx(2 / 3)


def test_candidates_break_count_ties_by_ratio_then_signature_with_pending_last(journal, events, candidates_cli):
    journal(*(_decision(name, name) for name in ("all-pending", "low-ratio", "z-landed", "m-landed")))
    events.emit("failed", bead="low-ratio", ts=_stamp(2))
    events.emit("done", bead="z-landed", ts=_stamp(2))
    events.emit("done", bead="m-landed", ts=_stamp(2))

    rows = json.loads(candidates_cli("--min", "1", "--json"))

    assert [(row["signature"], row["landed_ratio"]) for row in rows] == [
        ("m-landed", 1.0),
        ("z-landed", 1.0),
        ("low-ratio", 0.0),
        ("all-pending", None),
    ]
    assert (rows[-1]["count"], rows[-1]["landed"], rows[-1]["resolved"]) == (1, 0, 0)


@pytest.mark.parametrize("options", [pytest.param((), id="text"), pytest.param(("--json",), id="json")])
def test_listing_candidates_preserves_the_journal_and_project_memories(
    journal, events, candidates_cli, alloy_home, fake_bd, options
):
    journal(
        _decision("a-1", "dependency-missing"),
        _decision("a-2", "dependency-missing"),
        _decision("a-3", "dependency-missing", day=2, why="Missing dependency", guidance="Install the dependency"),
    )
    events.emit("done", bead="a-1", ts=_stamp(2))
    fake_bd.configure({"memories": {"project:lesson": "Keep the lockfile current"}})
    files_before = {path: path.read_bytes() for path in alloy_home.rglob("*") if path.is_file()}
    memories_before = json.loads(fake_bd.config_path.read_text(encoding="utf-8"))["memories"]

    output = candidates_cli(*options, repo=fake_bd.repo)

    assert "dependency-missing" in output
    assert "Missing dependency" in output
    assert "Install the dependency" in output
    assert {path: path.read_bytes() for path in alloy_home.rglob("*") if path.is_file()} == files_before
    assert json.loads(fake_bd.config_path.read_text(encoding="utf-8"))["memories"] == memories_before
    assert not fake_bd.calls
