"""Call outcome links, the model_quality view, the `alloy stats` reports and
the migration: on an empty database, on a synthetic old-shape one, and on a
copy of a real Alloy database when one is available locally."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from alloy import cli
from alloy.call_outcomes import derive_outcomes, refresh_beads
from alloy.paths import AlloyPaths
from alloy.stats_command import RANK_SCHEMA, REPORTS, StatsData, build, load, quantile, report_rank
from alloy.store import VIEWS, Store

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)


def at(minutes: float) -> str:
    return (T0 + timedelta(minutes=minutes)).isoformat()


def call(id, run, role, start, end=None, structured=None, **extra):
    return {
        "id": id,
        "run_id": run,
        "bead_id": "b-1",
        "role": role,
        "runner": "codex",
        "model": "m",
        "started_at": at(start),
        "ended_at": at(end if end is not None else start + 1),
        "duration_s": 60.0 * ((end if end is not None else start + 1) - start),
        "ok": 1,
        "exit_code": 0,
        "usage_json": "{}",
        "structured_json": json.dumps(structured) if structured is not None else None,
        "iteration": 1,
        **extra,
    }


def run(run_id, status, start, end, bead="b-1", **extra):
    return {
        "run_id": run_id,
        "bead_id": bead,
        "status": status,
        "recipe": "tdd-loop",
        "started_at": at(start),
        "ended_at": at(end) if end is not None else None,
        "updated_at": at(end if end is not None else start),
        "paused_s": 0,
        "iteration": 1,
        **extra,
    }


# -- outcome links ----------------------------------------------------------------


def test_outcomes_link_each_call_to_what_followed():
    runs = [run("r1", "done", 0, 100), run("r2", "done", 200, 300)]
    calls = [
        call(1, "r1", "tests", 1),
        call(2, "r1", "tests_review", 3, structured={"verdict": "revise"}),
        call(3, "r1", "tests", 5),
        call(4, "r1", "tests_review", 7, structured={"verdict": "approve"}),
        call(5, "r1", "implement", 10, 20),
        call(6, "r1", "verifier", 21, structured={"action": "run"}),
        call(7, "r1", "verifier", 25, structured={"action": "stop"}),
        call(8, "r1", "acceptance", 26, structured={"decision": "verify_more"}),
        call(9, "r1", "implement", 30, 40),
        call(10, "r1", "verifier", 41, structured={"action": "stop"}),
        call(11, "r1", "acceptance", 42, structured={"decision": "accept"}),
        call(12, "r1", "judge", 43, structured={"decision": "done"}),
        call(13, "r2", "judge", 250, structured={"decision": "done"}),
    ]
    checks = [
        {"run_id": "r1", "started_at": at(22), "outcome": "fail"},
        {"run_id": "r1", "started_at": at(41.5), "outcome": "pass"},
    ]
    out = derive_outcomes(runs, calls, checks, [])
    assert out[1] == ("revise", 1, None)
    assert out[3] == ("approve", 0, None)
    assert out[5][:2] == ("check-failed", 1)
    assert out[9][:2] == ("checks-passed", 0)
    assert out[6] == ("ran-check", None, None)
    assert out[7] == ("verify_more", 1, None)
    assert out[10] == ("accept", 0, None)
    assert out[12] == ("done", None, 1), "the bead got another run afterwards: rework"
    assert out[13] == ("done", None, 0)
    assert out[5][2] == 1 and out[9][2] == 1, "the implementer's run was redone"


def test_a_hand_landing_or_cancel_after_done_is_rework_and_history_without_checks_falls_back():
    runs = [run("r1", "done", 0, 100), run("r2", "cancelled", 200, 300, bead="b-2")]
    calls = [
        call(1, "r1", "implement", 1, 5),
        call(2, "r1", "implement", 10, 15),
        call(3, "r1", "judge", 20, structured={"decision": "done"}),
        {**call(4, "r2", "judge", 250, structured={"decision": "done"}), "bead_id": "b-2"},
    ]
    out = derive_outcomes(runs, calls, [], [{"bead_id": "b-1", "created_at": at(150)}])
    assert out[1] == ("next-implement", 1, 1)
    assert out[2] == ("run-done", 0, 1)
    assert out[3] == ("done", None, 1)
    assert out[4] == ("done", None, 1)


def _seed(store: Store, *, now: datetime | None = None) -> None:
    """Two runs of one bead, calls and checks, as the live code writes them."""
    base = (now or datetime.now(timezone.utc)) - timedelta(hours=3)
    with store.connect() as conn:
        for run_id, status, offset, end in (("r1", "cancelled", 0, 30), ("r2", "done", 40, 100)):
            conn.execute(
                "INSERT INTO runs (run_id, bead_id, thread_id, recipe, repo, status, started_at, updated_at,"
                " ended_at, iteration, paused_s) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    "b-1",
                    run_id,
                    "tdd-loop",
                    "/r",
                    status,
                    (base + timedelta(minutes=offset)).isoformat(),
                    (base + timedelta(minutes=end)).isoformat(),
                    (base + timedelta(minutes=end)).isoformat(),
                    2 if run_id == "r2" else 1,
                    0,
                ),
            )
        rows = [
            ("r2", "implement", 41, 50, None, "high"),
            ("r2", "judge", 90, 91, {"decision": "done"}, None),
            ("r1", "implement", 1, 10, None, "high"),
        ]
        for run_id, role, start, end, structured, effort in rows:
            conn.execute(
                "INSERT INTO agent_calls (run_id, bead_id, role, runner, model, prompt_hash, started_at, ended_at,"
                " duration_s, exit_code, ok, usage_json, structured_json, iteration, effort)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    "b-1",
                    role,
                    "codex",
                    "gpt",
                    "h",
                    (base + timedelta(minutes=start)).isoformat(),
                    (base + timedelta(minutes=end)).isoformat(),
                    60.0 * (end - start),
                    0,
                    1,
                    json.dumps({"input_tokens": 100, "output_tokens": 10, "total_cost_usd": 0.5}),
                    json.dumps(structured) if structured else None,
                    1,
                    effort,
                ),
            )
        checks = [
            ("r2", "verifier", "./scripts/run_tests.sh server-unit", 51, 60, "fail", "fp1", "server", "live"),
            ("r2", "verifier", "./scripts/run_tests.sh server-unit", 61, 70, "pass", "fp1", "server", "live"),
            ("r2", "landing-gate", "./scripts/run_tests.sh server-gates", 92, 93, "pass", "fp2", "server", "live"),
            (
                "r2",
                "landing-gate",
                "./scripts/run_tests.sh server-gates",
                94,
                95,
                "skipped-cached",
                "fp2",
                "server",
                "live",
            ),
            ("r1", "landing-gate", "./scripts/run_tests.sh server-gates", 20, 22, "fail", "fp0", "both", "backfill"),
        ]
        for run_id, stage, command, start, end, outcome, fp, area, source in checks:
            conn.execute(
                "INSERT INTO check_runs (run_id, bead_id, stage, command, kind, area, started_at, ended_at,"
                " duration_ms, outcome, fingerprint, source, estimated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    "b-1",
                    stage,
                    command,
                    "unit-suite",
                    area,
                    (base + timedelta(minutes=start)).isoformat(),
                    (base + timedelta(minutes=end)).isoformat(),
                    0 if outcome == "skipped-cached" else 60000 * (end - start),
                    outcome,
                    fp,
                    source,
                    int(source == "backfill"),
                ),
            )


def test_refresh_persists_outcomes_and_the_model_quality_view_aggregates_them(tmp_path):
    store = Store(tmp_path / "alloy.db")
    _seed(store)
    assert refresh_beads(store, ["b-1"]) == 3
    assert refresh_beads(store, ["b-1"]) == 0, "nothing changed: nothing written"
    with store.connect() as conn:
        rows = {(r["role"], r["model"], r["effort"]): dict(r) for r in conn.execute("SELECT * FROM model_quality")}
    implement = rows[("implement", "gpt", "high")]
    assert implement["calls"] == 2
    assert implement["bounce_known"] == 2 and implement["bounce_rate"] == 1.0  # a failing check followed each
    assert implement["median_s"] == 540.0 and implement["p90_s"] == 540.0
    assert implement["input_tokens"] == 200 and implement["cost_usd"] == 1.0
    judge = rows[("judge", "gpt", "")]
    assert judge["rework_known"] == 1 and judge["rework_rate"] == 0.0


def test_finishing_a_run_refreshes_its_beads_outcomes(tmp_path):
    store = Store(tmp_path / "alloy.db")
    _seed(store)
    with store.connect() as conn:
        conn.execute("UPDATE runs SET status = 'running', ended_at = NULL WHERE run_id = 'r2'")
    store.finish_run("r2", status="done", outcome="done")
    with store.connect() as conn:
        judge = conn.execute("SELECT outcome, rework FROM agent_calls WHERE role = 'judge'").fetchone()
    assert tuple(judge) == ("done", 0)


# -- reports ----------------------------------------------------------------------


def test_quantile_is_nearest_rank():
    assert quantile([], 0.9) is None
    assert quantile([5], 0.9) == 5
    assert quantile(list(range(1, 11)), 0.9) == 9
    assert quantile(list(range(1, 11)), 0.5) == 5


def test_reports_on_seeded_rows(tmp_path):
    store = Store(tmp_path / "alloy.db")
    _seed(store)
    data = load(store.path, None, since=datetime.now(timezone.utc) - timedelta(days=1))
    checks = build("checks", data)
    assert checks["executed"] == 4 and checks["cached"] == 1 and checks["backfilled_rows"] == 1
    [flaky] = checks["flaky"]
    assert flaky["command"] == "./scripts/run_tests.sh server-unit" and flaky["outcomes"] == ["fail", "pass"]
    assert checks["reruns"]["count"] == 1 and checks["reruns"]["wasted_h"] == round(540 / 3600, 2)
    gate = build("gate", data)
    assert gate["executions"] == 2 and gate["runs"] == 2
    time_report = build("time", data)
    assert time_report["landed"]["beads"] == 1
    assert {s["stage"] for s in time_report["stages"]} >= {"agent:implement", "check:verifier", "check:landing-gate"}
    models = build("models", data)
    assert {(r["role"], r["effort"]) for r in models["rows"]} == {("implement", "high"), ("judge", None)}
    waste = build("waste", data)
    assert waste["cancelled_runs"] == 1 and waste["redone_beads"] == 1 and waste["runs_beyond_first_iteration"] == 1
    bead = build("time", load(store.path, None, since=datetime.now(timezone.utc) - timedelta(days=1), bead="b-2"))
    assert bead["runs"] == 0


def test_rank_smooths_failure_rates_and_weights_backfill(tmp_path):
    store = Store(tmp_path / "alloy.db")
    _seed(store)
    rank = report_rank(load(store.path, None, since=datetime.now(timezone.utc) - timedelta(days=1)))
    assert rank["schema"] == RANK_SCHEMA
    # weighted: 3 live (1 fail) + 1 backfill fail at 0.5 -> 1.5 / 3.5
    assert rank["prior"]["p_fail_global"] == round(1.5 / 3.5, 4)
    rows = {(r["command"], r["area"]): r for r in rank["rows"]}
    gates_both = rows[("./scripts/run_tests.sh server-gates", "both")]
    assert gates_both["runs"] == 1 and gates_both["fails"] == 1 and gates_both["estimated"] is True
    p0 = 1.5 / 3.5
    assert gates_both["p_fail_smoothed"] == round((0.5 + 2 * p0) / (0.5 + 2), 4)
    unit = rows[("./scripts/run_tests.sh server-unit", "server")]
    assert unit["median_ms"] == 540000 and unit["expected_cost_ms"] == 540000
    assert unit["ratio"] == pytest.approx(unit["p_fail_smoothed"] / 540000 * 60000, abs=1e-5)
    assert ("./scripts/run_tests.sh server-unit", "*") in rows
    keys = {
        "command",
        "area",
        "runs",
        "fails",
        "p_fail_smoothed",
        "median_ms",
        "p90_ms",
        "expected_cost_ms",
        "ratio",
        "estimated",
        "live_runs",
        "backfill_runs",
    }
    assert all(set(r) == keys for r in rank["rows"])


@pytest.mark.parametrize("report", REPORTS)
def test_every_report_runs_on_a_missing_and_an_empty_database(tmp_path, report):
    since = datetime.now(timezone.utc) - timedelta(days=14)
    missing = build(report, load(tmp_path / "nope.db", tmp_path / "events.jsonl", since=since))
    Store(tmp_path / "alloy.db")
    empty = build(report, load(tmp_path / "alloy.db", None, since=since))
    assert missing["report"] == empty["report"] == report


@pytest.mark.parametrize(
    "args",
    [
        ["time"],
        ["checks"],
        ["checks", "--rank"],
        ["gate"],
        ["stops"],
        ["models"],
        ["waste"],
        ["checks", "--bead", "b-1"],
    ],
)
def test_stats_cli_prints_tables_and_json(tmp_path, args):
    root = tmp_path / ".alloy"
    root.mkdir()
    _seed(Store(root / "alloy.db"))
    runner = CliRunner()
    table = runner.invoke(cli.app, ["stats", *args, "--root", str(root)])
    assert table.exit_code == 0, table.output
    as_json = runner.invoke(cli.app, ["stats", *args, "--root", str(root), "--json"])
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.stdout)
    assert ("schema" in payload) if "--rank" in args else (payload["report"] == args[0])


def test_stats_never_writes_the_database(tmp_path):
    root = tmp_path / ".alloy"
    root.mkdir()
    Store(root / "alloy.db")
    before = (root / "alloy.db").read_bytes()
    os.chmod(root / "alloy.db", 0o444)
    try:
        for report in REPORTS:
            result = CliRunner().invoke(cli.app, ["stats", report, "--root", str(root), "--json"])
            assert result.exit_code == 0, result.output
    finally:
        os.chmod(root / "alloy.db", 0o644)
    assert (root / "alloy.db").read_bytes() == before


def test_stops_report_attributes_downtime_and_idle(tmp_path):
    data = StatsData(since=T0 - timedelta(days=1), now=T0 + timedelta(hours=10))
    data.has_lifecycle = True
    data.scheduler_events = [
        {"id": 1, "at": at(0), "event": "start", "reason": "unknown"},
        {
            "id": 2,
            "at": at(60),
            "event": "stop",
            "reason": "deploy",
            "detail_json": json.dumps({"trigger": "alloy stop"}),
        },
        {"id": 3, "at": at(90), "event": "start", "reason": "unknown"},
        {"id": 4, "at": at(120), "event": "crash-detected", "reason": "x"},
        {"id": 5, "at": at(240), "event": "start", "reason": "unknown"},
        {"id": 6, "at": at(300), "event": "stop", "reason": "unknown"},
    ]
    data.idle = [
        {"kind": "hold", "hold_kind": "waiting-human", "holder": "b-1", "started_at": at(1), "ended_at": at(31)},
        {"kind": "idle", "hold_kind": "no-ready-work", "holder": None, "started_at": at(91), "ended_at": at(101)},
    ]
    report = build("stops", data)
    reasons = {r["reason"]: r for r in report["downtime_by_reason"]}
    assert reasons["deploy"]["hours"] == 0.5
    assert reasons["crash"]["hours"] == 2.0
    assert report["ongoing"]["reason"] == "unknown" and report["ongoing"]["hours"] == 5.0
    kinds = {(r["kind"], r["hold_kind"]): r["hours"] for r in report["idle_by_kind"]}
    assert kinds == {("hold", "waiting-human"): 0.5, ("idle", "no-ready-work"): 0.17}
    assert report["top_holders"] == [{"holder": "b-1", "hold_kind": "waiting-human", "hours": 0.5}]


def test_waste_counts_parked_time_by_cause_and_false_alarms(tmp_path):
    data = StatsData(since=T0 - timedelta(days=1), now=T0 + timedelta(hours=10))
    data.runs = data.bead_runs = [run("r1", "done", 0, 300, committed_sha="abc"), run("r2", "done", 0, 300, bead="b-2")]
    data.events = [
        {
            "ts": at(10),
            "event": "needs-human",
            "bead": "b-1",
            "run": "r1",
            "reason": "Alloy stopped the loop: max_iterations reached (5/5)",
        },
        {"ts": at(40), "event": "resumed", "bead": "b-1", "run": "r1"},
        {"ts": at(100), "event": "done", "bead": "b-1", "run": "r1"},
        {"ts": at(10), "event": "needs-human", "bead": "b-2", "run": "r2", "reason": "the judge wants a human"},
        {"ts": at(70), "event": "hand-landed", "bead": "b-2", "run": "r2", "commit": "zzz"},
    ]
    nh = build("waste", data)["needs_human"]
    causes = {c["cause"]: c for c in nh["by_cause"]}
    assert causes["max_iterations"]["parked_h"] == 0.5 and causes["judge-human"]["parked_h"] == 1.0
    assert nh["resolved"] == 2 and nh["false_alarms"] == 2 and nh["false_alarm_rate"] == 1.0


# -- migration ---------------------------------------------------------------------

OLD_SHAPE = """
CREATE TABLE runs (run_id TEXT PRIMARY KEY, bead_id TEXT NOT NULL, thread_id TEXT NOT NULL, recipe TEXT NOT NULL,
    repo TEXT NOT NULL, worktree TEXT, branch TEXT, status TEXT NOT NULL, stage TEXT,
    iteration INTEGER NOT NULL DEFAULT 0, consiliums INTEGER NOT NULL DEFAULT 0,
    agent_calls INTEGER NOT NULL DEFAULT 0, tests_summary TEXT, started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, ended_at TEXT, outcome TEXT, outcome_reason TEXT, log_dir TEXT, pid INTEGER);
CREATE TABLE agent_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, bead_id TEXT NOT NULL,
    role TEXT NOT NULL, runner TEXT NOT NULL, model TEXT, prompt_hash TEXT NOT NULL, started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL, duration_s REAL NOT NULL, exit_code INTEGER NOT NULL, ok INTEGER NOT NULL,
    usage_json TEXT NOT NULL DEFAULT '{}', log_path TEXT, iteration INTEGER NOT NULL DEFAULT 0);
INSERT INTO runs (run_id, bead_id, thread_id, recipe, repo, status, started_at, updated_at)
    VALUES ('r', 'b', 'r', 'tdd-loop', '/r', 'done', '2026-01-01T00:00:00+00:00', '2026-01-01T01:00:00+00:00');
INSERT INTO agent_calls (run_id, bead_id, role, runner, prompt_hash, started_at, ended_at, duration_s, exit_code, ok)
    VALUES ('r', 'b', 'judge', 'claude', 'h', '2026-01-01T00:00:00+00:00', '2026-01-01T00:01:00+00:00', 60, 0, 1);
"""

STATS_COLUMNS = {"effort", "model_alias", "harness", "tier", "outcome", "bounced", "rework", "outcome_at"}


def _schema(path: Path) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return sorted(conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall(), key=str)
    finally:
        conn.close()


def test_migration_of_an_old_shape_database_is_additive_and_idempotent(tmp_path):
    path = tmp_path / "alloy.db"
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SHAPE)
    conn.close()

    Store(path)
    first = _schema(path)
    Store(path)
    assert _schema(path) == first, "a second open changes nothing"
    conn = sqlite3.connect(path)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_calls)")}
    assert STATS_COLUMNS <= columns
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    assert conn.execute("SELECT role, effort FROM agent_calls").fetchall() == [("judge", None)]
    assert conn.execute("SELECT role, calls FROM model_quality").fetchall() == [("judge", 1)]
    stored = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'model_quality'").fetchone()[0]
    assert stored == VIEWS["model_quality"], "the stored view matches: later opens never drop and recreate it"
    for table in ("check_runs", "scheduler_events", "scheduler_idle"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    conn.close()


LIVE_DB = Path("/home/vader/MY_SRC/tentura/.alloy/alloy.db")


@pytest.fixture(scope="module")
def real_copy(tmp_path_factory):
    """A copy of a real Alloy database (sqlite backup API, read-only source)."""
    if not LIVE_DB.exists():
        pytest.skip("no real Alloy database on this machine")
    root = tmp_path_factory.mktemp("realcopy") / ".alloy"
    root.mkdir()
    source = sqlite3.connect(f"file:{LIVE_DB}?mode=ro", uri=True)
    target = sqlite3.connect(root / "alloy.db")
    try:
        source.backup(target)
    finally:
        source.close()
        target.close()
    events = LIVE_DB.parent / "events.jsonl"
    if events.exists():
        shutil.copy(events, root / "events.jsonl")
    return root


def test_migration_on_a_copy_of_a_real_database(real_copy):
    path = real_copy / "alloy.db"
    conn = sqlite3.connect(path)
    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("runs", "agent_calls")}
    conn.close()
    Store(path)
    first = _schema(path)
    Store(path)
    assert _schema(path) == first
    conn = sqlite3.connect(path)
    assert {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in counts} == counts
    assert STATS_COLUMNS <= {row[1] for row in conn.execute("PRAGMA table_info(agent_calls)")}
    assert conn.execute("SELECT COUNT(*) FROM model_quality").fetchone()[0] > 0
    conn.close()


@pytest.mark.parametrize("report", REPORTS)
def test_every_report_runs_on_the_real_copy(real_copy, report):
    Store(real_copy / "alloy.db")
    paths = AlloyPaths.resolve(real_copy)
    payload = build(
        report, load(paths.alloy_db, paths.root / "events.jsonl", since=datetime.now(timezone.utc) - timedelta(days=14))
    )
    assert payload["report"] == report
    json.dumps(payload, default=str)


def _gate_check(run_id, command, outcome, start):
    return {
        "id": hash((run_id, command, start)) % 100000,
        "run_id": run_id,
        "bead_id": "b-1",
        "stage": "landing-gate",
        "origin": "gate",
        "command": command,
        "kind": "test",
        "started_at": at(start),
        "duration_ms": 600000,
        "outcome": outcome,
        "iteration": 1,
    }


def test_gate_report_separates_excused_failures_from_returned_ones():
    """`fails` counts every red command; only `returned` sent a bead back to implement
    (gate analysis, 2026-12-11: 134 of 184 failed commands on main were excused)."""
    cmd = "./scripts/run_tests.sh server-affected"
    data = StatsData(since=T0 - timedelta(days=1), now=T0 + timedelta(hours=10))
    data.has_check_runs = True
    data.checks = [
        _gate_check("r1", cmd, "fail", 0),
        _gate_check("r2", cmd, "fail", 20),
        _gate_check("r3", cmd, "pass", 40),
    ]
    data.dispositions = [
        {"run_id": "r1", "iteration": 1, "command": cmd, "disposition": "excused"},
        {"run_id": "r2", "iteration": 1, "command": cmd, "disposition": "returned"},
    ]
    report = build("gate", data)
    [row] = report["commands"]
    assert (row["fails"], row["excused"], row["returned"]) == (2, 1, 1)
    assert report["dispositions"] == {"excused": 1, "returned": 1}


def test_a_recorded_gate_disposition_reaches_the_report(tmp_path):
    from alloy.check_stats import record_disposition

    store = Store(tmp_path / "alloy.db")
    record_disposition(
        store,
        run_id="r1",
        bead_id="b-1",
        iteration=2,
        command="./scripts/run_tests.sh server-unit",
        disposition="excused",
        detail="fail the same way on the base commit",
    )
    with store.connect() as conn:
        [row] = conn.execute("SELECT run_id, iteration, command, disposition FROM gate_dispositions").fetchall()
    assert tuple(row) == ("r1", 2, "./scripts/run_tests.sh server-unit", "excused")
