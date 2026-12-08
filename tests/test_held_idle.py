"""Held-idle signal and the opt-in `dispatch.hold_policy` (docs/downtime-analysis-2026-12.md).

- held-idle: once a hold that is not a live run has kept ready beads idle for
  `held_idle_minutes`, the scheduler emits one `stalled` event (stage
  `held-idle`, with `ready_idle`, `idle_minutes`, `hold_kind`) and writes
  `held_idle` into scheduler.json, which `alloy status --json` reports. It
  changes no scheduling decision.
- `hold_policy: {skip_after_minutes: N}`: off by default; moves past a run at
  the human gate (parked) unless it is a repair blocker of the ready beads.
"""

from __future__ import annotations

import json
import os
from datetime import timedelta

import pytest
from conftest import bd_create
from test_dispatch_policy import _dirty, _policy_recipe, _seed_waiting_run
from typer.testing import CliRunner

from alloy import beads as bd
from alloy.cli import app as cli_app
from alloy.config import ConfigError, RecipeConfig
from alloy.engine import Engine
from alloy.models import utcnow
from alloy.scheduler import Scheduler
from alloy.store import RUN_CANCELLED, RUN_RUNNING, RUN_WAITING_HUMAN


class Clock:
    def __init__(self) -> None:
        self.now = utcnow()

    def __call__(self):
        return self.now

    def advance(self, minutes: float) -> None:
        self.now += timedelta(minutes=minutes)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def scheduler(beads_project, alloy_home, clock):
    sched = Scheduler(
        engine=Engine.open(beads_project, alloy_home), poll_seconds=0.01, once=True, clock=clock, held_idle_minutes=15
    )
    sched._write_session()  # scheduler.json as a live scheduler has it
    return sched


def _events(scheduler, stage):
    path = scheduler.engine.paths.root / "events.jsonl"
    if not path.exists():
        return []
    records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [r for r in records if r.get("event") == "stalled" and r.get("stage") == stage]


def _session(scheduler):
    return json.loads(scheduler.engine.paths.scheduler_session.read_text())


# -- held-idle ---------------------------------------------------------------------


def test_held_idle_is_announced_once_with_the_ready_count(scheduler, beads_project, clock):
    stuck = bd_create(beads_project, "stuck", priority=0, alloy_recipe="tdd-loop")
    bd_create(beads_project, "next", priority=1, alloy_recipe="tdd-loop")
    bd_create(beads_project, "later", priority=2, alloy_recipe="tdd-loop")
    _seed_waiting_run(scheduler, beads_project, stuck, "tdd-loop", minutes_ago=1)

    assert scheduler.next_task() is None
    clock.advance(10)
    assert scheduler.next_task() is None
    assert _events(scheduler, "held-idle") == [], "not before held_idle_minutes"
    assert "held_idle" not in _session(scheduler)

    clock.advance(6)
    assert scheduler.next_task() is None
    clock.advance(5)
    assert scheduler.next_task() is None

    [event] = _events(scheduler, "held-idle")
    assert event["bead"] == stuck
    assert event["ready_idle"] == 2 and event["hold_kind"] == "waiting-human"
    assert event["idle_minutes"] == 16
    assert "2 ready bead(s) idle for 16 min" in event["reason"]
    held = _session(scheduler)["held_idle"]
    assert held["holder"] == stuck and held["ready_idle"] == 2 and held["hold_kind"] == "waiting-human"
    assert scheduler.engine.beads.show(stuck).status == bd.STATUS_WAITING_HUMAN, "a signal only"

    result = CliRunner().invoke(
        cli_app,
        ["status", "--json", "--repo", str(beads_project), "--root", str(scheduler.engine.paths.root)],
        catch_exceptions=False,
    )
    # status reports held_idle only for a running scheduler: point the pid file at this process.
    assert json.loads(result.stdout)["scheduler"] == {"running": False, "pid": None, "lane": "main"}
    scheduler.pidfile.write_text(str(os.getpid()))
    result = CliRunner().invoke(
        cli_app, ["status", "--json", "--repo", str(beads_project), "--root", str(scheduler.engine.paths.root)]
    )
    assert json.loads(result.stdout)["scheduler"]["held_idle"]["holder"] == stuck
    plain = CliRunner().invoke(
        cli_app, ["status", "--repo", str(beads_project), "--root", str(scheduler.engine.paths.root)]
    )
    assert "held-idle" in plain.stdout and "2 ready bead(s)" in plain.stdout


def test_held_idle_counts_as_the_periods_dispatch_hold_announcement(scheduler, beads_project, clock):
    stuck = bd_create(beads_project, "stuck", priority=0, alloy_recipe="tdd-loop")
    bd_create(beads_project, "next", priority=1, alloy_recipe="tdd-loop")
    _seed_waiting_run(scheduler, beads_project, stuck, "tdd-loop", minutes_ago=1)
    scheduler.stall_minutes = 30

    def stalled():
        return _events(scheduler, "held-idle") + _events(scheduler, "dispatch-hold")

    assert scheduler.next_task() is None
    clock.advance(16)
    assert scheduler.next_task() is None
    assert len(stalled()) == 1, "held-idle at 16 min"
    clock.advance(20)
    assert scheduler.next_task() is None
    assert len(stalled()) == 1, "no second event at 36 min: held-idle was this period's announcement"
    clock.advance(15)
    assert scheduler.next_task() is None
    assert [e["stage"] for e in stalled()] == ["held-idle", "dispatch-hold"], "re-announced a period later"


def test_held_idle_clears_when_the_hold_ends(scheduler, beads_project, clock):
    stuck = bd_create(beads_project, "stuck", priority=0, alloy_recipe="tdd-loop")
    other = bd_create(beads_project, "next", priority=1, alloy_recipe="tdd-loop")
    run_id = _seed_waiting_run(scheduler, beads_project, stuck, "tdd-loop", minutes_ago=1)
    scheduler.next_task()
    clock.advance(20)
    scheduler.next_task()
    assert _session(scheduler)["held_idle"]["holder"] == stuck

    scheduler.engine.store.update_run(run_id, status=RUN_CANCELLED, stage="cancelled")
    scheduler.engine.beads.set_status(stuck, "deferred")
    picked = scheduler.next_task()
    assert picked is not None and picked.id == other
    assert _session(scheduler)["held_idle"] is None


def test_held_idle_off_and_live_runs_never_announce(beads_project, alloy_home, clock):
    off = Scheduler(
        engine=Engine.open(beads_project, alloy_home), poll_seconds=0.01, once=True, clock=clock, held_idle_minutes=0
    )
    off._write_session()
    stuck = bd_create(beads_project, "stuck", priority=0, alloy_recipe="tdd-loop")
    bd_create(beads_project, "next", priority=1, alloy_recipe="tdd-loop")
    run_id = _seed_waiting_run(off, beads_project, stuck, "tdd-loop", minutes_ago=1)
    off.next_task()
    clock.advance(60)
    off.next_task()
    assert _events(off, "held-idle") == []

    live = Scheduler(
        engine=Engine.open(beads_project, alloy_home), poll_seconds=0.01, once=True, clock=clock, held_idle_minutes=1
    )
    live._write_session()
    live.engine.store.update_run(run_id, status=RUN_RUNNING, stage="implement", pid=os.getpid())
    live.next_task()
    clock.advance(60)
    live.next_task()
    assert live._hold is not None and live._hold[1].startswith("run is live")
    assert _events(live, "held-idle") == [], "a live run is working: check_stalls watches it"


# -- hold_policy ---------------------------------------------------------------------


def test_hold_policy_parses_and_is_exclusive_with_park():
    spec = RecipeConfig.parse({"name": "x", "dispatch": {"hold_policy": {"skip_after_minutes": 30}}}).dispatch
    assert spec.hold_skip_after_minutes == 30 and spec.park_after_human_minutes is None
    assert RecipeConfig.parse({"name": "x"}).dispatch.hold_skip_after_minutes is None
    with pytest.raises(ConfigError, match="not both"):
        RecipeConfig.parse(
            {
                "name": "x",
                "dispatch": {"hold_policy": {"skip_after_minutes": 30}, "park_after_human_minutes": 45},
            }
        )
    with pytest.raises(ConfigError, match="hold_policy"):
        RecipeConfig.parse({"name": "x", "dispatch": {"hold_policy": "skip_after_minutes"}})
    with pytest.raises(ConfigError, match="positive"):
        RecipeConfig.parse({"name": "x", "dispatch": {"hold_policy": {"skip_after_minutes": 0}}})


def test_hold_policy_moves_past_a_held_bead_and_the_queue_continues(scheduler, beads_project):
    recipe = _policy_recipe(beads_project, "skippy", {"hold_policy": {"skip_after_minutes": 30}})
    stuck = bd_create(beads_project, "stuck", priority=0, alloy_recipe=recipe)
    other = bd_create(beads_project, "next", priority=1, alloy_recipe=recipe)
    run_id = _seed_waiting_run(scheduler, beads_project, stuck, recipe, minutes_ago=35)
    _dirty(beads_project)

    assert scheduler.next_task() is None, "the skipping tick dispatches nothing itself"
    assert scheduler.engine.beads.show(stuck).status == "deferred"
    assert scheduler.engine.store.get_run(run_id)["status"] == RUN_CANCELLED
    assert scheduler.engine.primary_checkout_dirty() is None
    [event] = _events(scheduler, "hold-skipped")
    assert event["bead"] == stuck and event["ready_idle"] == 1

    picked = scheduler.next_task()
    assert picked is not None and picked.id == other


def test_hold_policy_waits_for_its_threshold(scheduler, beads_project):
    recipe = _policy_recipe(beads_project, "skippy", {"hold_policy": {"skip_after_minutes": 30}})
    stuck = bd_create(beads_project, "stuck", priority=0, alloy_recipe=recipe)
    bd_create(beads_project, "next", priority=1, alloy_recipe=recipe)
    _seed_waiting_run(scheduler, beads_project, stuck, recipe, minutes_ago=20)
    assert scheduler.next_task() is None
    assert scheduler.engine.beads.show(stuck).status == bd.STATUS_WAITING_HUMAN


def test_hold_policy_never_skips_a_known_red_repair_blocker(scheduler, beads_project):
    recipe = _policy_recipe(beads_project, "skippy", {"hold_policy": {"skip_after_minutes": 30}})
    stuck = bd_create(beads_project, "red main fix", priority=0, alloy_recipe=recipe, alloy_known_red="tests/a.py::t")
    bd_create(beads_project, "next", priority=1, alloy_recipe=recipe)
    run_id = _seed_waiting_run(scheduler, beads_project, stuck, recipe, minutes_ago=90)
    assert scheduler.next_task() is None
    assert scheduler.engine.beads.show(stuck).status == bd.STATUS_WAITING_HUMAN
    assert scheduler.engine.store.get_run(run_id)["status"] == RUN_WAITING_HUMAN
    assert _events(scheduler, "hold-skipped") == []


def test_hold_policy_never_skips_a_bead_a_review_ready_bead_waits_on(scheduler, beads_project):
    recipe = _policy_recipe(beads_project, "skippy", {"hold_policy": {"skip_after_minutes": 30}})
    stuck = bd_create(beads_project, "land repair", priority=0, alloy_recipe=recipe)
    waiting = bd_create(beads_project, "waits", priority=3, alloy_land_repair=stuck)
    scheduler.engine.beads.set_status(waiting, bd.STATUS_REVIEW_READY)
    assert scheduler._repair_blocker(stuck) == f"review-ready {waiting} waits on it to land"


def test_without_hold_policy_nothing_is_skipped(scheduler, beads_project):
    stuck = bd_create(beads_project, "stuck", priority=0, alloy_recipe="tdd-loop")
    bd_create(beads_project, "next", priority=1, alloy_recipe="tdd-loop")
    run_id = _seed_waiting_run(scheduler, beads_project, stuck, "tdd-loop", minutes_ago=600)
    assert scheduler.next_task() is None
    assert scheduler.engine.store.get_run(run_id)["status"] == RUN_WAITING_HUMAN


async def test_dirty_checkout_hold_survives_normal_polling(scheduler, beads_project, clock):
    bead = bd_create(beads_project, "next", alloy_recipe="tdd-loop")
    _dirty(beads_project)
    assert scheduler.next_task().id == bead
    for _ in range(4):
        assert await scheduler.tick() is False
        clock.advance(5)

    [event] = _events(scheduler, "held-idle")
    assert event["ready_idle"] == 1
    assert event["idle_minutes"] == 15
