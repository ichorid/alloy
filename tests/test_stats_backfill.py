"""`alloy stats backfill`: estimated history from check logs and
scheduler.log, always marked source='backfill', estimated=1, idempotent."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from alloy import cli
from alloy.paths import AlloyPaths
from alloy.stats_backfill import backfill, lifecycle_from_log, parse_log
from alloy.store import Store

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)


def _log(
    path: Path, command: str, *, exit_code: int = 0, cached: bool = False, purpose: str = "p", kind: str = "targeted"
):
    extra = "cached=true\n" if cached else ""
    path.write_text(f"$ {command}\npurpose={purpose}\nkind={kind}\nexit={exit_code}\n{extra}\nout\n", encoding="utf-8")


def _ms(stamp: datetime) -> int:
    return int(stamp.timestamp() * 1000)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / ".alloy"
    logs = root / "logs" / "r1"
    logs.mkdir(parents=True)
    store = Store(root / "alloy.db")
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO runs (run_id, bead_id, thread_id, recipe, repo, status, started_at, updated_at, ended_at,"
            " log_dir) VALUES ('r1', 'b-1', 'r1', 'tdd-loop', ?, 'done', ?, ?, ?, ?)",
            (
                str(tmp_path),
                T0.isoformat(),
                (T0 + timedelta(hours=1)).isoformat(),
                (T0 + timedelta(hours=1)).isoformat(),
                str(logs),
            ),
        )
        for i, (role, start, end, structured) in enumerate(
            [
                ("tests", 0, 2, None),
                ("verifier", 10, 11, {"action": "run"}),
                ("judge", 30, 31, {"decision": "done"}),
            ]
        ):
            conn.execute(
                "INSERT INTO agent_calls (run_id, bead_id, role, runner, prompt_hash, started_at, ended_at, duration_s,"
                " exit_code, ok, structured_json, iteration) VALUES ('r1','b-1',?,'codex','h',?,?,?,0,1,?,1)",
                (
                    role,
                    (T0 + timedelta(minutes=start)).isoformat(),
                    (T0 + timedelta(minutes=end)).isoformat(),
                    60.0 * (end - start),
                    json.dumps(structured) if structured else None,
                ),
            )
    # baseline, new format: named at the start, mtime at the end (4 min later)
    started = T0 + timedelta(minutes=3)
    path = logs / f"check-0-targeted-{_ms(started)}.log"
    _log(path, "pytest tests/test_a.py", exit_code=1)
    os.utime(path, (started.timestamp() + 240, started.timestamp() + 240))
    # verifier check, old format: named when it ended (mtime ~ name)
    ended = T0 + timedelta(minutes=15)
    path = logs / f"check-1-targeted-{_ms(ended)}.log"
    _log(path, "pytest tests/test_a.py")
    os.utime(path, (ended.timestamp() + 0.2, ended.timestamp() + 0.2))
    # the same command again, answered from the cache
    cached = T0 + timedelta(minutes=16)
    path = logs / f"check-2-targeted-{_ms(cached)}.log"
    _log(path, "pytest tests/test_a.py", cached=True)
    os.utime(path, (cached.timestamp(), cached.timestamp()))
    # landing gate after the judge, timed out
    gate = T0 + timedelta(minutes=32)
    path = logs / f"check-3-regression-{_ms(gate)}.log"
    _log(path, "./scripts/run_tests.sh server-unit", exit_code=-1, purpose="landing gate", kind="regression")
    os.utime(path, (gate.timestamp() + 600, gate.timestamp() + 600))
    (logs / f"check-4-targeted-{_ms(gate)}.log.partial").write_text("$ partial\n", encoding="utf-8")
    return root


def _rows(root: Path) -> list[dict]:
    conn = sqlite3.connect(root / "alloy.db")
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM check_runs ORDER BY started_at, id")]
    finally:
        conn.close()


def test_check_logs_become_estimated_check_runs(root, tmp_path):
    summary = backfill(AlloyPaths(root), repo=tmp_path)
    assert summary["check_runs_written"] == 4

    baseline, verifier, cached, gate = _rows(root)
    assert all(r["source"] == "backfill" and r["estimated"] == 1 for r in (baseline, verifier, cached, gate))
    assert baseline["stage"] == "baseline" and baseline["outcome"] == "fail" and baseline["duration_ms"] == 240000
    # old format: start = end of the verifier call before it (minute 11), end = name time (minute 15)
    assert verifier["stage"] == "verifier" and verifier["outcome"] == "pass"
    assert verifier["started_at"] == (T0 + timedelta(minutes=11)).isoformat()
    assert verifier["duration_ms"] == 240000
    assert cached["outcome"] == "skipped-cached" and cached["duration_ms"] == 0
    assert cached["fingerprint"] == verifier["fingerprint"] == baseline["fingerprint"], "no writer call in between"
    assert gate["stage"] == "landing-gate" and gate["outcome"] == "timeout" and gate["timed_out"] == 1
    assert gate["duration_ms"] == 600000 and gate["kind"] == "unit-suite"
    assert gate["fingerprint"] == baseline["fingerprint"]


def test_backfill_is_idempotent_and_never_touches_live_rows(root, tmp_path):
    backfill(AlloyPaths(root), repo=tmp_path)
    first = _rows(root)
    backfill(AlloyPaths(root), repo=tmp_path)
    assert [{k: v for k, v in r.items() if k != "id"} for r in _rows(root)] == [
        {k: v for k, v in r.items() if k != "id"} for r in first
    ]
    with Store(root / "alloy.db").connect() as conn:
        conn.execute("DELETE FROM check_runs")
        conn.execute(
            "INSERT INTO check_runs (run_id, stage, command, kind, started_at, outcome) VALUES"
            " ('r1', 'loop', 'x', 'other', '2026-12-01T10:00:00+00:00', 'pass')"
        )
    summary = backfill(AlloyPaths(root), repo=tmp_path)
    assert summary["runs_skipped_live"] == 1 and summary["check_runs_written"] == 0
    assert [(r["command"], r["source"]) for r in _rows(root)] == [("x", "live")]


def test_dry_run_writes_nothing(root, tmp_path):
    summary = backfill(AlloyPaths(root), repo=tmp_path, dry_run=True)
    assert summary["check_runs_written"] == 4 and _rows(root) == []


def test_the_cli_reports_the_summary(root, tmp_path):
    result = CliRunner().invoke(cli.app, ["stats", "backfill", "--root", str(root), "--repo", str(tmp_path), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["check_runs_written"] == 4


# -- scheduler.log ---------------------------------------------------------------------


def _local(stamp: datetime) -> str:
    return stamp.astimezone().strftime("%H:%M:%S")


def test_log_dates_are_anchored_on_run_starts_across_midnight_and_long_gaps():
    day1 = datetime(2026, 11, 20, 21, 0, tzinfo=timezone.utc).astimezone()
    day1_late = day1.replace(hour=23, minute=50)
    day2 = day1_late + timedelta(minutes=20)  # past midnight
    day5 = day2 + timedelta(days=3, hours=2)  # a three-day gap with no midnight line
    lines = [
        f"{_local(day1)} INFO    alloy.scheduler: scheduler up (pid 11, poll 15s, repo /r)",
        f"{_local(day1)} INFO    alloy.engine: b-1: run {'a' * 32} started (tdd-loop) in /r",
        f"{_local(day1_late)} INFO    alloy.scheduler: dispatch held by b-1: run x waits for a human; `alloy resume`",
        f"{_local(day2)} INFO    alloy.scheduler: stop requested; finishing the current run first",
        f"{_local(day2)} INFO    alloy.scheduler: scheduler down",
        f"{_local(day5)} INFO    alloy.scheduler: scheduler up (pid 12, poll 15s, repo /r)",
        f"{_local(day5)} INFO    alloy.engine: b-2: run {'b' * 32} started (tdd-loop) in /r",
        f"{_local(day5 + timedelta(minutes=5))} INFO    alloy.scheduler: scheduler up (pid 13, poll 15s, repo /r)",
    ]
    starts = {"a" * 32: day1.astimezone(timezone.utc), "b" * 32: day5.astimezone(timezone.utc)}
    parsed = parse_log("\n".join(lines) + "\nnot a log line\n", starts, fallback_end=day5)
    assert [p.at.replace(microsecond=0) for p in parsed] == [
        t.astimezone(timezone.utc).replace(microsecond=0)
        for t in (day1, day1, day1_late, day2, day2, day5, day5, day5 + timedelta(minutes=5))
    ]

    events, idle = lifecycle_from_log(parsed)
    assert [e["event"] for e in events] == ["start", "stop-requested", "stop", "start", "crash-detected", "start"]
    assert events[2]["pid"] == 11 and json.loads(events[2]["detail_json"])["trigger"] == "stop requested"
    assert events[4]["pid"] == 12
    [hold] = idle
    assert hold["holder"] == "b-1" and hold["hold_kind"] == "waiting-human"
    assert hold["ended_at"] == day2.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def test_lifecycle_backfill_stops_at_the_first_live_start(root, tmp_path):
    first = T0.astimezone()
    log = "\n".join(
        [
            f"{_local(first)} INFO    alloy.scheduler: scheduler up (pid 21, poll 15s, repo /r)",
            f"{_local(first + timedelta(minutes=1))} INFO    alloy.scheduler: scheduler down",
            f"{_local(first + timedelta(minutes=5))} INFO    alloy.scheduler: scheduler up (pid 22, poll 15s, repo /r)",
        ]
    )
    (root / "scheduler.log").write_text(log + "\n", encoding="utf-8")
    os.utime(root / "scheduler.log", (T0.timestamp() + 600, T0.timestamp() + 600))
    store = Store(root / "alloy.db")
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO scheduler_events (at, event, pid, reason) VALUES (?, 'start', 22, 'deploy')",
            ((T0 + timedelta(minutes=5)).isoformat(),),
        )
    backfill(AlloyPaths(root), repo=tmp_path)
    backfill(AlloyPaths(root), repo=tmp_path)
    with store.connect() as conn:
        rows = [
            tuple(r) for r in conn.execute("SELECT event, pid, source, estimated FROM scheduler_events ORDER BY at, id")
        ]
    assert rows == [("start", 21, "backfill", 1), ("stop", 21, "backfill", 1), ("start", 22, "live", 0)]


def test_the_log_line_of_the_first_live_start_is_not_backfilled_again(root, tmp_path):
    """The live row has a fraction of a second and the log line has whole
    seconds; as strings, '...:05+00:00' sorts before '...:05.84+00:00', which
    let the live start's own log line through as a second, backfilled start
    (seen on the Tentura copy, 2026-12-06)."""
    first = T0.astimezone()
    live = T0.replace(microsecond=0) + timedelta(minutes=5, microseconds=839884)
    log = "\n".join(
        [
            f"{_local(first)} INFO    alloy.scheduler: scheduler up (pid 21, poll 15s, repo /r)",
            f"{_local(first + timedelta(minutes=1))} INFO    alloy.scheduler: scheduler down",
            f"{_local(live)} INFO    alloy.scheduler: scheduler up (pid 22, poll 15s, repo /r)",
        ]
    )
    (root / "scheduler.log").write_text(log + "\n", encoding="utf-8")
    os.utime(root / "scheduler.log", (T0.timestamp() + 600, T0.timestamp() + 600))
    store = Store(root / "alloy.db")
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO scheduler_events (at, event, pid, reason) VALUES (?, 'start', 22, 'deploy')",
            (live.isoformat(),),
        )
    backfill(AlloyPaths(root), repo=tmp_path)
    with store.connect() as conn:
        rows = [tuple(r) for r in conn.execute("SELECT event, pid, source FROM scheduler_events ORDER BY at, id")]
    assert rows == [("start", 21, "backfill"), ("stop", 21, "backfill"), ("start", 22, "live")]


LIVE_ROOT = Path("/home/vader/MY_SRC/tentura/.alloy")


def test_backfill_on_a_copy_of_a_real_database(tmp_path):
    if not (LIVE_ROOT / "alloy.db").exists():
        pytest.skip("no real Alloy database on this machine")
    root = tmp_path / ".alloy"
    root.mkdir()
    source = sqlite3.connect(f"file:{LIVE_ROOT / 'alloy.db'}?mode=ro", uri=True)
    target = sqlite3.connect(root / "alloy.db")
    source.backup(target)
    source.close()
    target.close()
    if (LIVE_ROOT / "scheduler.log").exists():
        (root / "scheduler.log").write_bytes((LIVE_ROOT / "scheduler.log").read_bytes())
    since = datetime.now(timezone.utc) - timedelta(days=3)
    first = backfill(AlloyPaths(root), repo=LIVE_ROOT.parent, since=since)
    second = backfill(AlloyPaths(root), repo=LIVE_ROOT.parent, since=since)
    assert first["check_runs_written"] == second["check_runs_written"]
    assert second["agent_call_outcomes_written"] == 0
    conn = sqlite3.connect(root / "alloy.db")
    sources = dict(conn.execute("SELECT source, COUNT(*) FROM check_runs GROUP BY source").fetchall())
    conn.close()
    assert set(sources) <= {"backfill"} and sources.get("backfill", 0) == first["check_runs_written"]
