"""alloy-cgf.4: `hand-landed` is a terminal outcome for the manager memory consumers."""

from __future__ import annotations

from datetime import date, timedelta

from alloy.events import EVENT_HAND_LANDED, EventLog
from alloy.manager_memory import ManagerLedger, candidates, outcome
from alloy.models import utcnow


def _decision(ts, bead="task-1", id="d1", sig="needs-human:max-wall-time"):
    return {"id": id, "ts": ts.isoformat(), "bead": bead, "signature": sig, "action": "hand-land", "why": "w"}


def test_hand_landed_counts_as_landed():
    now = utcnow()
    decision = _decision(now)
    events = [{"ts": (now + timedelta(seconds=1)).isoformat(), "event": EVENT_HAND_LANDED, "bead": "task-1"}]

    assert outcome(decision, events, [decision]) == "landed"
    (row,) = candidates([decision], events, min_count=1)
    assert (row["landed"], row["resolved"]) == (1, 1)


def test_a_promise_after_a_bead_is_due_when_it_is_hand_landed(tmp_path):
    ledger = ManagerLedger(tmp_path / "manager-state.json")
    promise = ledger.add("promise", "check the landing", after="task-1")
    record = EventLog(tmp_path / "events.jsonl").emit(EVENT_HAND_LANDED, bead="task-1", run=None)
    stamp = utcnow() + timedelta(seconds=1)

    due = list(ledger.promise_due(record, stamp, announced=set()))

    assert [event["promise_id"] for event in due] == [promise]


# -- E2 (alloy-cgf.15): the manager's own memory ------------------------------


def _manager_memories():
    from alloy.memory_meta import LESSON_META_KEY, make_lesson_meta, render_lesson_sidecar
    from alloy.models import with_provenance

    day = date(2026, 11, 20)
    process = "reroute after two judge retries instead of resuming"
    return {
        "conv": "use pathlib",
        "alloy:lesson:reroute-early": with_provenance(process, "r-1", "t-1", day),
        "alloy:lesson:slug-pitfall": with_provenance("slugify needs NFKD first", "r-2", "t-2", day),
        "alloy:operator:tentura-window": "restart the scheduler only\nbetween beads",
        "alloy:meta:embed": "[]",
        LESSON_META_KEY: render_lesson_sidecar(
            {
                "alloy:lesson:reroute-early": make_lesson_meta(
                    kind="process", paths=[], roles=[], enforceable=False, body=process, at=day
                ),
                "alloy:lesson:slug-pitfall": make_lesson_meta(
                    kind="pitfall", paths=[], roles=[], enforceable=False, body="slugify needs NFKD first", at=day
                ),
            }
        ),
    }


def test_manager_memory_rows_are_process_lessons_and_operator_keys():
    from alloy.manager_brief import manager_memory_rows

    rows = manager_memory_rows(_manager_memories())

    assert rows == EXPECTED_ROWS
    assert manager_memory_rows({"conv": "x", "alloy:lesson:a": "y"}) == []


def test_brief_shows_manager_memory_read_from_beads(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import alloy.cli as cli_module
    from alloy.cli import app

    seen = []

    def memories(repo):
        seen.append(repo)
        return _manager_memories()

    monkeypatch.setattr(cli_module, "_brief_memories", memories)
    ledger = ManagerLedger(tmp_path / "manager-state.json")
    ledger.add("promise", "check the landing")

    stdout = (
        CliRunner()
        .invoke(app, ["manager", "brief", "--memory", "--root", str(tmp_path)], catch_exceptions=False)
        .stdout
    )

    lines = stdout.splitlines()
    heading = lines.index("Manager memory")
    assert lines[heading + 1 : heading + 3] == EXPECTED_ROWS
    assert "slug-pitfall" not in stdout and "use pathlib" not in stdout
    assert lines[-1] == "Memory informs; the guard decides."
    assert len(seen) == 1


EXPECTED_ROWS = [
    "  alloy:lesson:reroute-early (process): reroute after two judge retries instead of resuming",
    "  alloy:operator:tentura-window: restart the scheduler only between beads",
]


def test_brief_reports_unreadable_beads_memory_and_still_renders(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import alloy.cli as cli_module
    from alloy.beads import BeadsError
    from alloy.cli import app

    def broken(repo):
        raise BeadsError("bd memories --json failed (exit 1): locked")

    monkeypatch.setattr(cli_module, "_brief_memories", broken)
    ManagerLedger(tmp_path / "manager-state.json").add("promise", "check the landing")

    stdout = (
        CliRunner()
        .invoke(app, ["manager", "brief", "--memory", "--root", str(tmp_path)], catch_exceptions=False)
        .stdout
    )

    lines = stdout.splitlines()
    heading = lines.index("Manager memory")
    assert lines[heading + 1].startswith("  Error: bd memories")
    assert "check the landing" in stdout


def test_default_brief_reads_no_beads_memory(tmp_path, monkeypatch):
    """All switches off (no ``--memory``): the SessionStart brief is the legacy
    one -- no ``bd memories`` read, no wait on bd, no new section."""
    from typer.testing import CliRunner

    import alloy.cli as cli_module
    from alloy.cli import app

    def unexpected(repo):
        raise AssertionError("the default brief must not read Beads memory")

    monkeypatch.setattr(cli_module, "_brief_memories", unexpected)
    monkeypatch.setenv("ALLOY_AGENT", "manager")
    ManagerLedger(tmp_path / "manager-state.json").add("promise", "check the landing")

    for args in (["manager", "brief"], ["manager", "brief", "--hook"]):
        stdout = CliRunner().invoke(app, [*args, "--root", str(tmp_path)], catch_exceptions=False).stdout
        assert "check the landing" in stdout
        assert "Manager memory" not in stdout
