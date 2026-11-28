"""alloy-cgf.14: ``alloy memory stats`` and ``alloy memory promote-candidates``
(memory-lifecycle P2.3 reports and P2.5).

``stats`` prints per-lesson call and distinct-bead exposure (from the call
ledger) and, per holdout arm (treated, holdout, unknown), the first-pass
rate, mean iterations and check minutes of finished top-level runs.
``promote-candidates`` lists enforceable lessons exposed in at least three
distinct beads with a suggested mechanism; it is a report and files nothing.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.sqlite import SqliteSaver
from typer.testing import CliRunner

from alloy.beads import BeadsClient, BeadsError
from alloy.cli import app
from alloy.memory_meta import LESSON_META_KEY, make_lesson_meta, render_lesson_sidecar
from alloy.memory_stats import (
    PROMOTE_MIN_BEADS,
    arm_outcomes,
    lesson_stats,
    promote_candidates,
    run_check_minutes,
)
from alloy.models import AgentResult, utcnow, with_provenance
from alloy.paths import AlloyPaths
from alloy.store import Store

DAY = date(2026, 11, 28)


# -- pure helpers ------------------------------------------------------------


def _run(run_id, *, bead=None, arm=None, status="done", iteration=1, parent=None):
    return {
        "run_id": run_id,
        "bead_id": bead or f"bead-{run_id}",
        "arm": arm,
        "status": status,
        "iteration": iteration,
        "parent_run_id": parent,
    }


def test_run_check_minutes_sums_checks_that_ran():
    state = {
        "checks": [
            {"command": "a", "exit_code": 1, "duration_s": 60.0},
            {"command": "a", "exit_code": 0, "duration_s": 30.0},
            {"command": "a", "exit_code": 0, "duration_s": 999.0, "cached": True},
        ]
    }
    assert run_check_minutes(state) == pytest.approx(1.5)
    assert run_check_minutes({"checks": []}) == 0.0
    assert run_check_minutes({}) == 0.0
    assert run_check_minutes(None) is None


def test_arm_outcomes_reports_every_arm_from_finished_top_level_runs():
    runs = [
        _run("h1", arm="holdout", iteration=1),
        _run("t1", arm="treated", iteration=1),
        _run("t2", arm="treated", iteration=3),
        _run("t3", arm="treated", status="failed", iteration=4),
        _run("u1", arm=None, iteration=2),
        _run("u2", arm=None, status="running", iteration=1),  # not finished
        _run("c1", arm="treated", iteration=1, parent="t2"),  # remediation child
    ]
    minutes = {"h1": 2.0, "t1": 1.0, "t2": 3.0, "t3": None, "u1": 0.5}

    arms = arm_outcomes(runs, minutes)

    assert list(arms) == ["treated", "holdout", "unknown"]
    treated = arms["treated"]
    assert treated["runs"] == 3
    assert treated["beads"] == 3
    assert treated["done"] == 2
    assert treated["first_pass"] == 1
    assert treated["first_pass_rate"] == pytest.approx(0.33)
    assert treated["iterations_mean"] == pytest.approx(2.67)
    assert treated["check_minutes_mean"] == pytest.approx(2.0)  # t3 has no checkpoint
    assert treated["check_minutes_runs"] == 2
    assert arms["holdout"]["first_pass_rate"] == 1.0
    assert arms["unknown"]["runs"] == 1
    assert arms["unknown"]["first_pass"] == 0


def test_arm_outcomes_without_runs_has_empty_arms():
    arms = arm_outcomes([], {})
    assert set(arms) == {"treated", "holdout", "unknown"}
    assert arms["holdout"] == {
        "runs": 0,
        "beads": 0,
        "done": 0,
        "first_pass": 0,
        "first_pass_rate": None,
        "iterations_mean": None,
        "check_minutes_mean": None,
        "check_minutes_runs": 0,
    }


def _meta(kind="pitfall", enforceable=True, body="body", paths=()):
    return make_lesson_meta(kind=kind, paths=list(paths), roles=[], enforceable=enforceable, body=body, at=DAY)


def test_lesson_stats_lists_current_and_exposed_lessons():
    exposure = {"alloy:lesson:a": {"calls": 5, "beads": 3}, "alloy:lesson:gone": {"calls": 1, "beads": 1}}
    meta = {"alloy:lesson:a": _meta(kind="check"), "alloy:lesson:b": _meta(enforceable=False)}

    rows = {row["key"]: row for row in lesson_stats(exposure, meta)}

    assert rows["alloy:lesson:a"] == {
        "key": "alloy:lesson:a",
        "calls": 5,
        "beads": 3,
        "kind": "check",
        "enforceable": True,
        "present": True,
    }
    assert rows["alloy:lesson:b"]["calls"] == 0 and rows["alloy:lesson:b"]["beads"] == 0
    assert rows["alloy:lesson:gone"]["present"] is False
    assert rows["alloy:lesson:gone"]["kind"] == "unknown"
    assert [row["key"] for row in lesson_stats(exposure, meta)][0] == "alloy:lesson:a"  # most beads first


def test_promote_candidates_needs_three_beads_and_enforceable():
    assert PROMOTE_MIN_BEADS == 3
    exposure = {
        "alloy:lesson:check": {"calls": 9, "beads": 4},
        "alloy:lesson:conv": {"calls": 3, "beads": 3},
        "alloy:lesson:two": {"calls": 8, "beads": 2},
        "alloy:lesson:soft": {"calls": 9, "beads": 5},
        "alloy:lesson:gone": {"calls": 9, "beads": 9},
    }
    meta = {
        "alloy:lesson:check": _meta(kind="check", paths=["src/*.py"]),
        "alloy:lesson:conv": _meta(kind="convention"),
        "alloy:lesson:two": _meta(),
        "alloy:lesson:soft": _meta(enforceable=False),
    }

    rows = promote_candidates(exposure, meta)

    assert [row["key"] for row in rows] == ["alloy:lesson:check", "alloy:lesson:conv"]
    assert rows[0]["beads"] == 4 and rows[0]["calls"] == 9
    assert rows[0]["paths"] == ["src/*.py"]
    assert "check" in rows[0]["mechanism"]
    assert "lint" in rows[1]["mechanism"]


# -- the CLI -----------------------------------------------------------------


def _paths(alloy_home: Path) -> AlloyPaths:
    return AlloyPaths.resolve(alloy_home)


def _seed_run(store: Store, project: Path, run_id: str, bead: str, *, arm, iteration, status="done"):
    store.create_run(
        run_id=run_id,
        bead_id=bead,
        thread_id=run_id,
        recipe="tdd-loop",
        repo=project.resolve(),
        worktree=None,
        branch=None,
        log_dir=None,
        arm=arm,
    )
    store.update_run(run_id, status=status, iteration=iteration, ended_at=utcnow().isoformat())


def _seed_call(store: Store, run_id: str, bead: str, attempt: str, keys):
    now = utcnow()
    store.finish_call(
        f"call-{attempt}",
        run_id=run_id,
        bead_id=bead,
        role="implement",
        iteration=1,
        result=AgentResult(
            runner="claude",
            model="opus",
            ok=True,
            exit_code=0,
            started_at=now,
            ended_at=now,
            duration_s=1.0,
            prompt_hash="p",
        ),
        retrieved_keys=keys,
        attempt_id=attempt,
    )


def _seed_checkpoint(paths: AlloyPaths, thread_id: str, checks: list[dict]) -> None:
    conn = sqlite3.connect(str(paths.workflows_db), check_same_thread=False)
    try:
        saver = SqliteSaver(conn)
        saver.setup()
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"] = {"checks": checks}
        checkpoint["channel_versions"] = {"checks": 1}
        saver.put({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}, checkpoint, {}, {"checks": 1})
        conn.commit()
    finally:
        conn.close()


LESSON_HOT = "alloy:lesson:hot"
LESSON_COLD = "alloy:lesson:cold"
HOT_BODY = "run ruff before pytest"
COLD_BODY = "dataclasses stay frozen"


def _memories() -> dict[str, str]:
    sidecar = {
        LESSON_HOT: make_lesson_meta(kind="check", paths=[], roles=[], enforceable=True, body=HOT_BODY, at=DAY),
        LESSON_COLD: make_lesson_meta(kind="convention", paths=[], roles=[], enforceable=True, body=COLD_BODY, at=DAY),
    }
    return {
        LESSON_HOT: with_provenance(HOT_BODY, "run-x", "bead-x", DAY),
        LESSON_COLD: with_provenance(COLD_BODY, "run-x", "bead-x", DAY),
        LESSON_META_KEY: render_lesson_sidecar(sidecar),
    }


@pytest.fixture
def seeded(project, alloy_home, fake_bd):
    fake_bd.configure({"memories": _memories()})
    paths = _paths(alloy_home).ensure()
    store = Store(paths.alloy_db)
    _seed_run(store, project, "r1", "b1", arm="treated", iteration=1)
    _seed_run(store, project, "r2", "b2", arm="treated", iteration=2)
    _seed_run(store, project, "r3", "b3", arm="holdout", iteration=1)
    _seed_run(store, project, "r4", "b4", arm=None, iteration=3, status="failed")
    _seed_call(store, "r1", "b1", "a1", [LESSON_HOT, LESSON_COLD])
    _seed_call(store, "r1", "b1", "a2", [LESSON_HOT])
    _seed_call(store, "r2", "b2", "a3", [LESSON_HOT])
    _seed_call(store, "r3", "b3", "a4", [])  # holdout: no retrieved block
    _seed_call(store, "r4", "b4", "a5", None)  # legacy: unknown
    _seed_call(store, "r2", "b2b", "a6", [LESSON_HOT])  # third distinct bead
    _seed_checkpoint(paths, "r1", [{"command": "pytest", "exit_code": 0, "duration_s": 120.0}])
    _seed_checkpoint(paths, "r3", [{"command": "pytest", "exit_code": 0, "duration_s": 30.0}])
    return fake_bd


def _invoke(*args: str, project, alloy_home):
    return CliRunner().invoke(app, [*args, "--repo", str(project), "--root", str(alloy_home)])


def test_memory_stats_json_reports_exposure_and_arms(seeded, project, alloy_home):
    result = _invoke("memory", "stats", "--json", project=project, alloy_home=alloy_home)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    lessons = {row["key"]: row for row in payload["lessons"]}
    assert lessons[LESSON_HOT]["calls"] == 4
    assert lessons[LESSON_HOT]["beads"] == 3
    assert lessons[LESSON_COLD]["calls"] == 1
    assert lessons[LESSON_COLD]["beads"] == 1
    arms = payload["arms"]
    assert arms["treated"]["runs"] == 2
    assert arms["treated"]["first_pass_rate"] == 0.5
    assert arms["treated"]["iterations_mean"] == 1.5
    assert arms["treated"]["check_minutes_mean"] == 2.0
    assert arms["treated"]["check_minutes_runs"] == 1
    assert arms["holdout"]["first_pass_rate"] == 1.0
    assert arms["holdout"]["check_minutes_mean"] == 0.5
    assert arms["unknown"]["runs"] == 1
    assert arms["unknown"]["first_pass"] == 0


def test_memory_stats_text_prints_both_tables(seeded, project, alloy_home):
    result = _invoke("memory", "stats", project=project, alloy_home=alloy_home)

    assert result.exit_code == 0, result.output
    for word in ("calls", "beads", "first-pass", "iterations", "check min", "treated", "holdout", "unknown"):
        assert word in result.stdout
    assert LESSON_HOT in result.stdout


def test_memory_stats_since_limits_runs_and_exposure(seeded, project, alloy_home):
    result = _invoke("memory", "stats", "--json", "--since", "2999-01-01", project=project, alloy_home=alloy_home)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert all(row["calls"] == 0 for row in payload["lessons"])
    assert payload["arms"]["treated"]["runs"] == 0


def test_memory_stats_survives_a_bd_failure(seeded, project, alloy_home, monkeypatch):
    def boom(self):
        raise BeadsError("bd memories --json failed (exit 1): boom")

    monkeypatch.setattr(BeadsClient, "memories", boom)
    result = _invoke("memory", "stats", "--json", project=project, alloy_home=alloy_home)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    # Exposure still comes from the ledger; metadata is unknown.
    hot = {row["key"]: row for row in payload["lessons"]}[LESSON_HOT]
    assert hot["beads"] == 3 and hot["kind"] == "unknown" and hot["present"] is False
    assert payload["arms"]["treated"]["runs"] == 2


def test_promote_candidates_fails_on_a_bd_failure(seeded, project, alloy_home, monkeypatch):
    def boom(self):
        raise BeadsError("bd memories --json failed (exit 1): boom")

    monkeypatch.setattr(BeadsClient, "memories", boom)
    result = _invoke("memory", "promote-candidates", project=project, alloy_home=alloy_home)
    assert result.exit_code != 0


def test_promote_candidates_lists_hot_enforceable_lesson_and_files_nothing(seeded, project, alloy_home):
    result = _invoke("memory", "promote-candidates", "--json", project=project, alloy_home=alloy_home)

    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert [row["key"] for row in rows] == [LESSON_HOT]
    assert rows[0]["beads"] == 3
    assert rows[0]["mechanism"]
    # The fake bd records every mutating command (remember, forget, create,
    # update, close, note, ...); a report makes none.
    assert seeded.calls == []


def test_promote_candidates_text_with_none(project, alloy_home, fake_bd):
    fake_bd.configure({"memories": _memories()})
    result = _invoke("memory", "promote-candidates", project=project, alloy_home=alloy_home)
    assert result.exit_code == 0, result.output
    assert "no promotion candidates" in result.stdout


def test_store_memory_exposure_since_filter(tmp_path):
    store = Store(tmp_path / "alloy.db")
    store.create_run(
        run_id="r1",
        bead_id="b1",
        thread_id="r1",
        recipe="tdd-loop",
        repo=Path("/repo"),
        worktree=None,
        branch=None,
        log_dir=None,
    )
    _seed_call(store, "r1", "b1", "a1", ["k"])
    assert store.memory_exposure(since="2000-01-01") == {"k": {"calls": 1, "beads": 1}}
    assert store.memory_exposure(since="2999-01-01") == {}
