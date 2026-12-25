"""Recipes, ledgers and runs written while the `jev` runner existed stay usable.

Alloy keeps no recipe snapshot: a resumed run reloads its recipe by name from
disk, so a user or project recipe that still names the removed runner must load
and hand each call to the role's fallback.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
import yaml
from conftest import acceptance_entry, bd_create, estimate_entry, triage_entry
from support import BASE_RECIPE, make_bead, make_harness
from test_triage import RecordingBeadsClient, bug_block, implement_with_bugs, script
from typer.testing import CliRunner

from alloy.cli import app
from alloy.config import RecipeConfig
from alloy.engine import Engine
from alloy.limits import harness_for_runner
from alloy.models import AgentResult, utcnow
from alloy.monitor.snapshot import build_snapshot
from alloy.runners import RunnerRegistry

OLD_PRIMARY = {"runner": "jev", "model": "jev-latest", "timeout_minutes": 5}
OLD_RUNNERS = {"jev": {"api_key_file": "~/MY_SRC/jev.key"}}
COMPOSER = {"runner": "cursor", "model": "composer-2.5", "timeout_minutes": 5}
SONNET = {"runner": "claude", "model": "sonnet", "timeout_minutes": 5}


def old_recipe(**changes) -> RecipeConfig:
    raw = yaml.safe_load(BASE_RECIPE.read_text(encoding="utf-8"))
    for role in ("estimate", "triage", "scope"):
        raw["roles"][role] = {**OLD_PRIMARY, "fallback": COMPOSER}
    raw["roles"]["acceptance"] = {**OLD_PRIMARY, "fallback": SONNET}
    raw["runners"] = OLD_RUNNERS
    return replace(RecipeConfig.parse(raw, source=BASE_RECIPE), **changes)


def test_removed_runner_reads_as_unavailable():
    assert not RunnerRegistry(OLD_RUNNERS).available("jev")
    assert harness_for_runner("jev") is None


async def test_old_recipe_runs_every_classifier_on_its_fallback(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(
        script(
            estimate=estimate_entry("simple"),
            implement=[implement_with_bugs(bug_block("Unrelated legacy typo"))],
            triage=[triage_entry("non-blocking", "pre-existing defect")],
            acceptance=[acceptance_entry("accept")],
        )
    )
    beads = RecordingBeadsClient()
    harness = make_harness(project, alloy_home, config=old_recipe(), bead=make_bead(), beads=beads)
    try:
        final = await harness.start()
    finally:
        harness.close()

    assert final["outcome"] == "done"
    assert final["complexity_source"] == "estimate"
    assert len(beads.create_bug_calls) == 1
    answered = {c["role"]: c["runner"] for c in harness.store.agent_calls(harness.run_id) if c["ok"]}
    assert answered["estimate"] == "cursor"
    assert answered["triage"] == "cursor"
    assert answered["acceptance"] == "claude"


@pytest.mark.parametrize("status", ["running", "failed"])
def test_reports_read_runs_and_calls_of_the_removed_recipe(beads_project, alloy_home, status):
    """`alloy status`, `alloy metrics` and `alloy monitor` over a ledger whose
    recipe and runner no longer exist."""
    engine = Engine.open(beads_project, alloy_home)
    bead_id = bd_create(beads_project, "old run", alloy_recipe="tdd-loop-jev")
    engine.store.create_run(
        run_id="old-1",
        bead_id=bead_id,
        thread_id="old-1",
        recipe="tdd-loop-jev",
        repo=beads_project,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    engine.store.update_run("old-1", status=status, stage="triage", complexity="medium")
    now = utcnow()
    call = {"run_id": "old-1", "bead_id": bead_id, "role": "triage"}
    engine.store.start_call("c1", **call, runner="jev", model="jev-latest")
    result = AgentResult(
        runner="jev",
        model="jev-latest",
        ok=True,
        exit_code=0,
        structured={"severity": "blocking", "confidence": 0.5, "reason": "jev p: blocking 0.50"},
        started_at=now,
        ended_at=now,
        duration_s=0.3,
    )
    engine.store.finish_call("c1", **call, iteration=1, result=result)
    engine.store.start_call("c2", **call, runner="jev", model="jev-latest")

    where = ["--repo", str(beads_project), "--root", str(alloy_home)]
    for command in (["status"], ["status", bead_id], ["metrics"]):
        shown = CliRunner().invoke(app, [*command, *where, "--json"])
        assert shown.exit_code == 0, shown.output
    shown_runs = [run["recipe"] for run in build_snapshot(engine)["runs"]]
    assert shown_runs == (["tdd-loop-jev"] if status == "running" else [])
