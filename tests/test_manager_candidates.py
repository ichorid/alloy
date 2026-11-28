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


def _attention(event, bead, day, **fields):
    return {"ts": _stamp(day), "event": event, "bead": bead, "run": f"run-{bead}-{day}", **fields}


@pytest.fixture
def events_file(alloy_home):
    path = alloy_home / "events.jsonl"

    def write(*records):
        path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        return path

    return write


def _attention_fixture():
    return (
        _attention("needs-human", "a-1", 1, cause="max_wall_time", reason="first wall stop"),
        _attention("needs-human", "a-1", 3, cause="max_wall_time", reason="second wall stop"),
        _attention("needs-human", "a-2", 5, cause="max_wall_time", reason="newest wall stop"),
        _attention("needs-human", "a-3", 2, cause="max_wall_time", reason="older wall stop"),
        _attention("stalled", "s-1", 1, reason="no progress"),
        _attention("stalled", "s-2", 2, reason="no progress"),
        _attention("failed", "f-1", 4, stage="verify", reason="pytest exited 1"),
        # Informational and terminal events are not attention signatures.
        _attention("done", "a-1", 6),
        _attention("resumed", "a-1", 4),
        _attention("brief-lint", "a-2", 1, reason="dropped git lines"),
    )


def test_attention_candidates_group_events_by_signature(events_file, candidates_cli):
    events_file(*_attention_fixture())

    rows = json.loads(candidates_cli("--attention", "--min", "1", "--json"))

    assert rows == [
        {"signature": "needs-human:max_wall_time", "count": 4, "beads": 3, "latest_reason": "newest wall stop"},
        {"signature": "stalled:no-progress", "count": 2, "beads": 2, "latest_reason": "no progress"},
        {"signature": "failed:verify:exit-1", "count": 1, "beads": 1, "latest_reason": "pytest exited 1"},
    ]


@pytest.mark.parametrize(
    ("options", "counts"),
    [
        pytest.param((), [4], id="default-minimum"),
        pytest.param(("--min", "2"), [4, 2], id="lower-minimum"),
        pytest.param(("--min", "5"), [], id="above-every-count"),
    ],
)
def test_attention_candidates_honor_minimum(events_file, candidates_cli, options, counts):
    events_file(*_attention_fixture())

    rows = json.loads(candidates_cli("--attention", "--json", *options))

    assert [row["count"] for row in rows] == counts


def test_attention_candidates_break_ties_by_distinct_beads_then_signature(events_file, candidates_cli):
    events_file(
        _attention("stalled", "one", 1, reason="z"),
        _attention("stalled", "one", 2, reason="z"),
        _attention("failed", "x", 1, stage="b", reason="r"),
        _attention("failed", "y", 2, stage="b", reason="r"),
        _attention("failed", "x", 1, stage="a", reason="r"),
        _attention("failed", "y", 2, stage="a", reason="r"),
    )

    rows = json.loads(candidates_cli("--attention", "--min", "1", "--json"))

    assert [(row["signature"], row["beads"]) for row in rows] == [
        ("failed:a:r", 2),
        ("failed:b:r", 2),
        ("stalled:z", 1),
    ]


def test_attention_latest_reason_prefers_later_entry_on_equal_timestamps(events_file, candidates_cli):
    events_file(
        _attention("needs-human", "a", 1, cause="max_wall_time", reason="earlier line"),
        _attention("needs-human", "b", 1, cause="max_wall_time", reason="later line"),
        {"event": "needs-human", "bead": "c", "cause": "max_wall_time", "reason": "no timestamp"},
    )

    (row,) = json.loads(candidates_cli("--attention", "--min", "1", "--json"))

    assert row["latest_reason"] == "later line"


def test_text_output_prints_attention_table_after_unchanged_decision_rows(journal, events_file, candidates_cli):
    journal(
        _decision("a-1", "needs-human:max_wall_time"),
        _decision("a-2", "needs-human:max_wall_time"),
        _decision("a-3", "needs-human:max_wall_time", day=2, why="Wall time too short"),
    )
    events_file(*_attention_fixture())
    expected_decisions = (
        # a-1 and a-2 stop again later; a-3's event shares the decision's timestamp.
        "needs-human:max_wall_time  3 decisions  0/2 landed (0.0%)\n"
        "  Why: Wall time too short\n"
    )

    output = candidates_cli()

    decisions, attention = output.split("\nAttention signatures\n")
    assert decisions == expected_decisions
    assert attention == (
        "needs-human:max_wall_time  4 events  3 beads\n"
        "  Latest reason: newest wall stop\n"
    )


def test_decision_json_and_text_unchanged_by_attention_events(journal, events_file, candidates_cli):
    journal(
        _decision("a-1", "A"),
        _decision("a-2", "A"),
        _decision("a-3", "A", day=2, why="Why A"),
    )
    events_file()
    text_without = candidates_cli()
    json_without = candidates_cli("--json")

    # Attention events of other beads cannot change these decisions' outcomes.
    events_file(*({**event, "bead": f"other-{event['bead']}"} for event in _attention_fixture()))

    assert candidates_cli("--json") == json_without
    assert candidates_cli().startswith(text_without)


def test_text_output_without_attention_rows_has_no_attention_header(journal, events_file, candidates_cli):
    journal(_decision("a-1", "A"), _decision("a-2", "A"), _decision("a-3", "A"))
    events_file(_attention("stalled", "s", 1, reason="once"))

    assert "Attention signatures" not in candidates_cli()


def test_attention_only_text_prints_just_the_attention_table(journal, events_file, candidates_cli):
    journal(_decision("a-1", "A"), _decision("a-2", "A"), _decision("a-3", "A"))
    events_file(*_attention_fixture())

    output = candidates_cli("--attention")

    assert output == (
        "Attention signatures\n"
        "needs-human:max_wall_time  4 events  3 beads\n"
        "  Latest reason: newest wall stop\n"
    )
