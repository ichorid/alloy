"""Regressions for the defects recorded in docs/journal.md."""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import (
    bd_create,
    context_entry,
    critic_entry,
    implement_entry,
    judge_entry,
    synthesize_entry,
    write_tests_entry,
)
from support import load_config, make_harness

import alloy
from alloy import beads as bd
from alloy.config import RoleSpec
from alloy.engine import Engine, EngineError
from alloy.models import CheckRequest
from alloy.procs import pid_alive
from alloy.runners import RunnerRegistry
from alloy.verify import command_env, parse_counts, run_check


def script(**overrides):
    base = {
        "context": context_entry(),
        "tests": write_tests_entry(),
        "implement": [implement_entry(succeed=True)],
        "judge": [judge_entry("done")],
        "critic": critic_entry(),
        "synthesize": synthesize_entry(),
    }
    base.update(overrides)
    return base


# -- journal 13: pytest summary parsing ---------------------------------------


def test_collection_errors_are_not_double_counted():
    output = (
        "ERROR tests/test_usage.py\n!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!\n1 error in 0.24s\n"
    )
    assert parse_counts(output) == (None, 1)


def test_only_the_final_summary_line_counts():
    output = "3 passed in 0.10s\n...\n5 passed, 2 failed in 0.90s\n"
    assert parse_counts(output) == (5, 2)


def test_verbose_pytest_summary_is_parsed():
    assert parse_counts("====== 4 passed, 1 error in 1.00s ======\n") == (4, 1)


# -- journal 11: the worktree's own code is what gets tested ------------------


def test_worktree_src_is_first_on_pythonpath(tmp_path: Path, monkeypatch):
    (tmp_path / "src").mkdir()
    monkeypatch.setenv("PYTHONPATH", "/elsewhere")
    env = command_env(tmp_path)
    entries = env["PYTHONPATH"].split(os.pathsep)
    assert entries[:2] == [str(tmp_path / "src"), str(tmp_path)]
    assert entries[-1] == "/elsewhere"


async def test_a_check_sees_the_worktree_pythonpath(tmp_path: Path):
    (tmp_path / "src").mkdir()
    report = await run_check(CheckRequest(command="echo $PYTHONPATH"), tmp_path, timeout_s=10)
    assert report.ok
    assert report.output_tail.startswith(str(tmp_path / "src"))


@pytest.mark.parametrize("inherited", ["manager", None], ids=["from-manager", "unset"])
def test_check_env_never_carries_the_manager_marker(tmp_path: Path, monkeypatch, inherited):
    if inherited is None:
        monkeypatch.delenv("ALLOY_AGENT", raising=False)
    else:
        monkeypatch.setenv("ALLOY_AGENT", inherited)

    assert command_env(tmp_path)["ALLOY_AGENT"] == "check"


async def test_a_check_started_from_the_manager_session_sees_the_check_marker(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ALLOY_AGENT", "manager")
    report = await run_check(CheckRequest(command="echo marker=$ALLOY_AGENT"), tmp_path, timeout_s=10)
    assert report.ok
    assert "marker=check" in report.output_tail


# -- journal 8: harness process trees die with the caller ---------------------


async def test_cancelling_a_call_kills_the_harness(fake_harnesses, project, tmp_path):
    pidfile = tmp_path / "harness.pid"
    fake_harnesses.configure({"implement": {"sleep": 30, "pidfile": str(pidfile)}})
    registry = RunnerRegistry(log_dir=tmp_path / "logs")

    task = asyncio.ensure_future(registry.get("codex").run("Implement the smallest change.", project))
    deadline = time.monotonic() + 10
    while not pidfile.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    pid = int(pidfile.read_text())
    assert pid_alive(pid)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not pid_alive(pid)


async def test_a_timed_out_harness_is_gone_afterwards(fake_harnesses, project, tmp_path):
    pidfile = tmp_path / "harness.pid"
    fake_harnesses.configure({"implement": {"sleep": 30, "pidfile": str(pidfile)}})
    registry = RunnerRegistry(log_dir=tmp_path / "logs")

    result = await registry.get("codex").run("Implement the smallest change.", project, timeout=timedelta(seconds=1))

    assert not result.ok and "timed out" in result.error
    assert not pid_alive(int(pidfile.read_text()))


# -- alloy-c5v.2: RunContext.call reports the harness pid to the ledger ------


async def test_run_context_call_records_the_harness_pid_on_the_inflight_row(fake_harnesses, project, tmp_path):
    """journal 9: while a harness is running, `inflight_calls.pid` must carry
    its actual pid -- not just at spawn time, but observably for the whole
    duration the call is in flight -- so reconcile/cancel can find it later
    even if `alloy run` itself is killed."""
    from types import SimpleNamespace

    from support import make_bead

    from alloy.config import RoleSpec
    from alloy.runners import RunnerRegistry
    from alloy.runtime import RunContext
    from alloy.store import Store

    pidfile = tmp_path / "harness.pid"
    fake_harnesses.configure({"implement": {"sleep": 30, "pidfile": str(pidfile)}})

    store = Store(tmp_path / "alloy.db")
    bead = make_bead()
    run_id = "run-1"
    store.create_run(
        run_id=run_id,
        bead_id=bead.id,
        thread_id=run_id,
        recipe="tdd-loop",
        repo=project,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    ctx = RunContext(
        bead=bead,
        recipe=None,
        run_id=run_id,
        worktree=SimpleNamespace(path=project),
        worktrees=None,
        registry=RunnerRegistry(log_dir=tmp_path / "logs"),
        store=store,
        checkpointer=None,
        log_dir=tmp_path,
        beads=None,
    )

    task = asyncio.ensure_future(ctx.call("implement", RoleSpec(runner="codex"), "Implement the smallest change."))
    try:
        deadline = time.monotonic() + 10
        while not pidfile.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        pid = int(pidfile.read_text())
        assert pid_alive(pid)

        active = store.active_calls(run_id)
        assert len(active) == 1
        assert active[0]["pid"] == pid
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_grandchildren_in_their_own_process_group_die_too(fake_harnesses, project, tmp_path):
    """codex's sandbox helpers setpgid themselves; a bare killpg misses them."""
    grandchild = tmp_path / "grandchild.pid"
    fake_harnesses.configure({"implement": {"sleep": 30, "detached_child_pidfile": str(grandchild)}})
    registry = RunnerRegistry(log_dir=tmp_path / "logs")

    result = await registry.get("codex").run("Implement the smallest change.", project, timeout=timedelta(seconds=1))

    assert not result.ok
    pid = int(grandchild.read_text())
    deadline = time.monotonic() + 3
    while pid_alive(pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert not pid_alive(pid)


# -- journal 18: per-role fallback --------------------------------------------


def _shadow_config():
    config = load_config()
    return replace(config, complexity=replace(config.complexity, routing="shadow"))


def test_fallback_is_parsed_recursively():
    spec = RoleSpec.parse(
        {
            "runner": "astra",
            "fallback": {
                "runner": "claude-write",
                "model": "fable",
                "fallback": {"runner": "pi"},
            },
        }
    )
    assert spec.fallback.runner == "claude-write"
    assert spec.fallback.model == "fable"
    assert spec.fallback.fallback.runner == "pi"
    assert RoleSpec.parse({"runner": "claude"}).fallback is None


async def test_fallback_runner_takes_over_when_the_primary_fails(project, alloy_home, fake_harnesses):
    config = _shadow_config()
    roles = dict(config.roles)
    roles["implement"] = replace(roles["implement"], fallback=RoleSpec(runner="claude-write", model="fable"))
    config = replace(config, roles=roles)
    fake_harnesses.configure(
        script(
            **{
                "implement@codex": [{"exit": 2, "stderr": "codex: rate limited", "text": ""}],
                "implement@claude": [implement_entry(succeed=True)],
            }
        )
    )
    harness = make_harness(project, alloy_home, config=config)
    final = await harness.start()

    assert final["outcome"] == "done"
    implementers = [c["runner"] for c in fake_harnesses.calls_for("implement")]
    assert implementers == ["codex", "claude"]
    assert "--model" in fake_harnesses.calls_for("implement")[1]["argv"]
    assert final["attempts"][0]["implementer"] == "claude-write"
    # Both attempts are in the ledger; neither is hidden.
    calls = harness.store.agent_calls(harness.run_id)
    assert [(c["role"], c["runner"], c["ok"]) for c in calls if c["role"] == "implement"] == [
        ("implement", "codex", 0),
        ("implement", "claude-write", 1),
    ]


async def test_fallback_fires_when_primary_reports_is_error_on_exit_zero(project, alloy_home, fake_harnesses):
    config = load_config()
    roles = dict(config.roles)
    roles["tests"] = replace(
        roles["tests"],
        runner="cursor",
        fallback=RoleSpec(runner="claude-write", model="fable"),
    )
    config = replace(config, roles=roles)
    fake_harnesses.configure(
        script(
            **{
                "tests@cursor-agent": [
                    {"exit": 0, "is_error": True, "text": "rate limited"},
                ],
                "tests@claude": [write_tests_entry()],
            }
        )
    )
    harness = make_harness(project, alloy_home, config=config)
    final = await harness.start()

    assert final["outcome"] == "done"
    assert [c["runner"] for c in fake_harnesses.calls_for("tests")] == [
        "cursor-agent",
        "claude",
    ]
    calls = harness.store.agent_calls(harness.run_id)
    assert [(c["role"], c["runner"], c["ok"]) for c in calls if c["role"] == "tests"] == [
        ("tests", "cursor", 0),
        ("tests", "claude-write", 1),
    ]


async def test_no_fallback_means_the_failure_stands(project, alloy_home, fake_harnesses):
    config = _shadow_config()
    roles = dict(config.roles)
    roles["implement"] = replace(roles["implement"], fallback=None)
    fake_harnesses.configure(
        script(
            **{
                "implement@codex": [{"exit": 2, "stderr": "codex: down", "text": ""}],
                "implement@claude": [implement_entry(succeed=True)],
            },
            judge=[judge_entry("abort", "give up")],
        )
    )
    harness = make_harness(project, alloy_home, config=replace(config, roles=roles))
    await harness.start()

    assert [c["runner"] for c in fake_harnesses.calls_for("implement")] == ["codex"]


# -- journal 5 / 17: claiming and double runs ---------------------------------


@pytest.fixture
def engine(beads_project, alloy_home):
    return Engine.open(beads_project, alloy_home)


async def test_an_unknown_recipe_is_refused_before_the_bead_is_claimed(engine, beads_project):
    bead_id = bd_create(beads_project, "task", alloy_recipe="does-not-exist")

    with pytest.raises(EngineError, match="does-not-exist"):
        await engine.run(bead_id)

    assert engine.beads.show(bead_id).status == bd.STATUS_READY
    assert engine.store.latest_run_for_bead(bead_id) is None


def _project_recipe(beads_project, name, extra=""):
    builtin = (Path(alloy.__file__).parent / "recipes" / "tdd-loop.yaml").read_text(encoding="utf-8")
    body = "\n".join(line for line in builtin.splitlines() if not line.startswith("name:"))
    directory = beads_project / ".alloy" / "recipes"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.yaml").write_text(f"name: {name}\n{extra}{body}\n", encoding="utf-8")


def test_a_project_recipe_under_a_new_name_runs_the_graph_it_names(engine, beads_project):
    _project_recipe(beads_project, "my-loop", extra="graph: tdd-loop\n")

    config = engine.validate_recipe("my-loop")

    assert config.name == "my-loop"
    assert config.graph == "tdd-loop"


def test_a_project_recipe_under_a_new_name_without_graph_is_refused(engine, beads_project):
    _project_recipe(beads_project, "my-loop")

    with pytest.raises(EngineError, match="unknown recipe graph 'my-loop'"):
        engine.validate_recipe("my-loop")


async def test_a_bead_with_a_live_run_cannot_be_started_twice(engine, beads_project):
    bead_id = bd_create(beads_project, "task", alloy_recipe="tdd-loop")
    engine.beads.claim(bead_id)
    engine.store.create_run(
        run_id="live",
        bead_id=bead_id,
        thread_id="live",
        recipe="tdd-loop",
        repo=beads_project,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    import subprocess
    import sys

    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        engine.store.update_run("live", pid=holder.pid)
        with pytest.raises(EngineError, match="already being run"):
            await engine.run(bead_id)
        with pytest.raises(EngineError, match="already being run"):
            await engine.resume(bead_id)
    finally:
        holder.kill()
        holder.wait(timeout=10)


# -- journal 7: cancel stops the process --------------------------------------


async def test_cancel_terminates_the_owning_process(engine, beads_project):
    import subprocess
    import sys

    bead_id = bd_create(beads_project, "task", alloy_recipe="tdd-loop")
    engine.beads.claim(bead_id)
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    engine.store.create_run(
        run_id="owned",
        bead_id=bead_id,
        thread_id="owned",
        recipe="tdd-loop",
        repo=beads_project,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    engine.store.update_run("owned", pid=holder.pid)
    try:
        assert engine.cancel(bead_id) is True
        assert not pid_alive(holder.pid)
        assert engine.store.get_run("owned")["status"] == "cancelled"
        assert engine.beads.show(bead_id).status == bd.STATUS_READY
    finally:
        if pid_alive(holder.pid):
            holder.kill()
        holder.wait(timeout=10)


_SCHEDULER_STAND_IN = """
import signal, sqlite3, sys, time
db, run_id = sys.argv[1], sys.argv[2]
def cancel(*_):
    con = sqlite3.connect(db)
    con.execute("UPDATE runs SET status='cancelled' WHERE run_id=?", (run_id,))
    con.commit()
signal.signal(signal.SIGUSR1, cancel)
print("ready", flush=True)
time.sleep(60)
"""


def _scheduler_owned_run(engine, beads_project, bead_id, run_id, script, **run_fields):
    """A stand-in scheduler process (pidfile included) that owns `run_id`."""
    import subprocess
    import sys

    engine.store.create_run(
        run_id=run_id,
        bead_id=bead_id,
        thread_id=run_id,
        recipe="tdd-loop",
        repo=beads_project,
        worktree=None,
        branch=None,
        log_dir=None,
        **run_fields,
    )
    stand_in = subprocess.Popen(
        [sys.executable, "-c", script, str(engine.paths.alloy_db), run_id],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert stand_in.stdout.readline().strip() == "ready"
    engine.store.update_run(run_id, pid=stand_in.pid)
    engine.paths.scheduler_pid.parent.mkdir(parents=True, exist_ok=True)
    engine.paths.scheduler_pid.write_text(str(stand_in.pid), encoding="utf-8")
    return stand_in


async def test_cancel_asks_the_live_scheduler_to_stop_only_that_run(engine, beads_project):
    """A bead the scheduler runs in-process records the scheduler's own pid.
    `cancel` must not SIGTERM that pid (it would stop the whole scheduler);
    it names the bead in scheduler_cancel and sends SIGUSR1, and the
    scheduler books the run cancelled while it keeps running
    (journal-operating-tentura 3)."""
    bead_id = bd_create(beads_project, "task", alloy_recipe="tdd-loop")
    engine.beads.claim(bead_id)
    stand_in = _scheduler_owned_run(engine, beads_project, bead_id, "scheduler-owned", _SCHEDULER_STAND_IN)
    try:
        assert engine.cancel(bead_id, scheduler_timeout_s=10) is True
        assert pid_alive(stand_in.pid)
        assert engine.store.get_run("scheduler-owned")["status"] == "cancelled"
        assert not engine.paths.scheduler_cancel.exists()
    finally:
        stand_in.kill()
        stand_in.wait(timeout=10)


async def test_cancel_times_out_when_the_scheduler_does_not_answer(engine, beads_project):
    ignoring = _SCHEDULER_STAND_IN.replace("con.commit()", "pass")
    bead_id = bd_create(beads_project, "task", alloy_recipe="tdd-loop")
    engine.beads.claim(bead_id)
    stand_in = _scheduler_owned_run(engine, beads_project, bead_id, "deaf", ignoring)
    try:
        with pytest.raises(EngineError, match="did not cancel"):
            engine.cancel(bead_id, scheduler_timeout_s=1)
        assert pid_alive(stand_in.pid)
        assert engine.store.get_run("deaf")["status"] == "running"
    finally:
        stand_in.kill()
        stand_in.wait(timeout=10)


async def test_cancel_refuses_a_remediation_child_the_scheduler_runs(engine, beads_project):
    parent_id = bd_create(beads_project, "parent", alloy_recipe="tdd-loop")
    child_id = bd_create(beads_project, "child bug", alloy_recipe="tdd-loop")
    engine.store.create_run(
        run_id="parent-run",
        bead_id=parent_id,
        thread_id="parent-run",
        recipe="tdd-loop",
        repo=beads_project,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    stand_in = _scheduler_owned_run(
        engine, beads_project, child_id, "child-run", _SCHEDULER_STAND_IN, parent_run_id="parent-run"
    )
    try:
        with pytest.raises(EngineError, match=f"cancel that bead instead|{parent_id}"):
            engine.cancel(child_id, scheduler_timeout_s=1)
        assert pid_alive(stand_in.pid)
        assert engine.store.get_run("child-run")["status"] == "running"
    finally:
        stand_in.kill()
        stand_in.wait(timeout=10)


async def test_cancel_keeps_a_closed_bead_closed(engine, beads_project):
    """A human closed the bead out of band; cancelling its leftover run must
    not reopen it (journal-operating-tentura 13)."""
    bead_id = bd_create(beads_project, "task", alloy_recipe="tdd-loop")
    engine.store.create_run(
        run_id="leftover",
        bead_id=bead_id,
        thread_id="leftover",
        recipe="tdd-loop",
        repo=beads_project,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    engine.beads.close(bead_id)
    assert engine.cancel(bead_id) is True
    assert engine.store.get_run("leftover")["status"] == "cancelled"
    assert engine.beads.show(bead_id).status == bd.STATUS_DONE


# -- alloy-c5v.2: cancel kills orphaned harness process groups ---------------


async def test_cancel_kills_a_recorded_harness_pid_even_when_the_runs_own_pid_is_dead(engine, beads_project):
    """journal 9: `alloy run` can die (SIGKILL, OOM) without cleaning up the
    harness process group it spawned. cancel() must still reach that group
    via the pid recorded on the inflight_calls row, even though the run's own
    pid -- the `alloy run` process itself -- is already gone."""
    import subprocess
    import sys

    from test_store import dead_pid

    bead_id = bd_create(beads_project, "task", alloy_recipe="tdd-loop")
    engine.beads.claim(bead_id)
    engine.store.create_run(
        run_id="orphaned",
        bead_id=bead_id,
        thread_id="orphaned",
        recipe="tdd-loop",
        repo=beads_project,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    engine.store.update_run("orphaned", pid=dead_pid())

    harness = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    engine.store.start_call(
        "call-orphaned",
        run_id="orphaned",
        bead_id=bead_id,
        role="implement",
        runner="codex",
        model=None,
    )
    engine.store.set_call_pid("call-orphaned", harness.pid)
    try:
        assert engine.cancel(bead_id) is True

        deadline = time.monotonic() + 5
        while pid_alive(harness.pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not pid_alive(harness.pid)
        assert engine.store.get_run("orphaned")["status"] == "cancelled"
    finally:
        if pid_alive(harness.pid):
            harness.kill()
        harness.wait(timeout=10)


# -- journal 14: paused time does not count against the wall clock ------------


def test_time_waiting_for_a_human_is_not_wall_time(alloy_home):
    from datetime import datetime, timezone

    from alloy.store import Store

    store = Store(alloy_home / "alloy.db")
    store.create_run(
        run_id="r",
        bead_id="b",
        thread_id="r",
        recipe="tdd-loop",
        repo=Path("/repo"),
        worktree=None,
        branch=None,
        log_dir=None,
    )
    long_ago = (datetime.now(timezone.utc) - timedelta(hours=10)).isoformat()
    store.update_run("r", started_at=long_ago, paused_at=long_ago)

    store.mark_resumed("r")

    record = store.get_run("r")
    assert record["paused_at"] is None
    assert record["paused_s"] == pytest.approx(10 * 3600, abs=5)


async def test_a_resumed_run_does_not_immediately_hit_max_wall_time(project, alloy_home, fake_harnesses):
    """Parked overnight at a human gate, then resumed: the loop must continue."""
    from datetime import datetime, timezone

    from langgraph.types import Command

    from alloy.config import Limits

    config = replace(
        load_config(),
        limits=Limits(
            max_iterations=5,
            max_consiliums=0,
            max_agent_calls=100,
            max_wall_time_minutes=30,
        ),
    )
    fake_harnesses.configure(
        script(
            implement=[implement_entry(succeed=False), implement_entry(succeed=True)],
            judge=[judge_entry("human", "which form?"), judge_entry("done")],
        )
    )
    harness = make_harness(project, alloy_home, config=config)
    first = await harness.start()
    assert "__interrupt__" in first

    # Simulate the engine's bookkeeping around a long pause.
    night = datetime.now(timezone.utc) - timedelta(hours=8)
    harness.store.update_run(
        harness.run_id,
        started_at=(night - timedelta(minutes=5)).isoformat(),
        paused_at=night.isoformat(),
    )
    harness.store.mark_resumed(harness.run_id)

    final = await harness.resume(Command(resume={"instructions": "carry on"}))

    assert final["outcome"] == "done"
    assert final.get("limit_hit") is None


async def test_time_a_run_spent_dead_is_not_wall_time(engine, beads_project, fake_harnesses):
    """An orphaned run adopted an hour after its process died has not been
    working for that hour."""
    from datetime import datetime, timezone

    fake_harnesses.configure(script())
    bead_id = bd_create(beads_project, "add slugify", alloy_recipe="tdd-loop")
    engine.beads.claim(bead_id)
    engine.store.create_run(
        run_id="dead",
        bead_id=bead_id,
        thread_id="dead",
        recipe="tdd-loop",
        repo=beads_project,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    engine.store.update_run("dead", pid=999999, started_at=hour_ago)
    engine.store.update_run("dead", stage="implement")
    with engine.store.connect() as conn:  # updated_at is the owner's last write
        conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = 'dead'", (hour_ago,))

    result = await engine.run(bead_id)

    assert result.run_id == "dead"
    assert engine.store.get_run("dead")["paused_s"] == pytest.approx(3600, abs=60)


# -- journal 16: the persisted stage reflects the end -------------------------


async def test_a_finished_run_records_its_final_stage(engine, beads_project, fake_harnesses):
    fake_harnesses.configure(script())
    bead_id = bd_create(beads_project, "add slugify", alloy_recipe="tdd-loop")

    result = await engine.run(bead_id)

    assert engine.store.get_run(result.run_id)["stage"] == "finished"
