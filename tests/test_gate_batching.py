"""Gate batching (docs/plans/gate-batching.md): opt-in, off by default.

A landing whose own checks are green defers its landing gate and commits with
`Alloy-Gate: pending`; the scheduler runs the gate once per batch, on a private
checkout of the primary HEAD. A red batch gate checks older landings for the same failure. The culprit bead
is reopened, and every other bead is held until a batch gate is green.
`alloy gate pending --fail-if-pending` is the push guard.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from conftest import bd_create
from support import make_bead, make_harness
from test_fast_track import done_entry, run_check_entry
from test_landing_gate import GATE_CMD, GATE_FILE, GREEN_GATED_FAST_TRACK, PROBE, gate, harness_for
from typer.testing import CliRunner

from alloy import gate_batch, gate_plan
from alloy import gate_policy as gp
from alloy.cli import EXIT_GATE_PENDING
from alloy.cli import app as cli_app
from alloy.config import BUILTIN_RECIPE_DIR, ConfigError, GateBatchSpec, RecipeConfig, load_recipe
from alloy.engine import Engine
from alloy.scheduler import Scheduler
from alloy.store import Store

BUILTIN_TDD_LOOP = BUILTIN_RECIPE_DIR / "tdd-loop.yaml"
BATCH_CHECK = "scripts/run_tests.sh unit"
DOCS_CHECK = "scripts/run_tests.sh docs"
BROKEN_CHECK = (
    "if grep -rq BROKEN mypkg; then echo 'FAILED test_pkg.py::test_clean'; echo '1 failed'; exit 1; fi; "
    "echo 'test_pkg.py::test_clean PASSED'; echo ALLOY_GATE_CHECKS=1"
)


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _profile(repo, body):
    wrapper = repo / "scripts/run_tests.sh"
    text = f"#!/bin/sh\n{body}\n"
    if not wrapper.exists() or wrapper.read_text() != text:
        wrapper.parent.mkdir(exist_ok=True)
        wrapper.write_text(text)
        wrapper.chmod(0o755)
        _git(repo, "add", "scripts/run_tests.sh")
        _git(repo, "commit", "-qm", "configure the test profile")
    return BATCH_CHECK


# -- config -----------------------------------------------------------------------------


def test_gate_batching_is_off_by_default_and_validated():
    assert RecipeConfig.parse({"name": "x"}).gate_batching == GateBatchSpec()
    assert GateBatchSpec().enabled is False
    for recipe in ("tdd-loop", "fast-track", "tdd-loop-sol-no-context", "tdd-loop-medium-no-context"):
        assert load_recipe(recipe).gate_batching.enabled is False, f"{recipe} must not batch"
    spec = RecipeConfig.parse(
        {"name": "x", "gate_batching": {"enabled": True, "batch_size": 2, "gate_always": "migrations/**"}}
    ).gate_batching
    assert spec.enabled and spec.batch_size == 2 and spec.gate_always == ("migrations/**",)
    for bad in ({"enabled": "yes"}, {"batch_size": 0}, {"gate_always": [1]}, {"base_env": "not a name"}, {"x": 1}):
        with pytest.raises(ConfigError):
            RecipeConfig.parse({"name": "x", "gate_batching": bad})


# -- the landing gate node --------------------------------------------------------------


def _batched_fast_track(paths, *, cmd=BATCH_CHECK, **batching):
    config = load_recipe("fast-track")
    return replace(config, landing_gate=gate(paths, cmd=cmd), gate_batching=GateBatchSpec(enabled=True, **batching))


async def test_a_batched_landing_skips_its_gate_and_is_marked_pending(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    _profile(project, GATE_CMD)
    harness = harness_for(project, alloy_home, _batched_fast_track(["mypkg/**"]), "fast-track")
    final = await harness.start()

    assert final["outcome"] == "done"
    assert all(c["command"] != BATCH_CHECK for c in final["checks"]), "the gate check (red here) never ran"
    pending = final["gate_pending"]
    assert pending["deferred"] is True and pending["checks"] == [BATCH_CHECK]
    assert "mypkg/__init__.py" in pending["paths"]
    assert any("deferred to the batch gate" in line for line in final["journal"])


async def test_a_gate_always_path_runs_its_own_gate(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(
        {
            "implement": [
                *GREEN_GATED_FAST_TRACK,
                # the red gate sends it back once; then the gate file exists and the gate is green
                run_check_entry(GATE_CMD, write=[{"path": GATE_FILE, "content": "ok"}]),
                done_entry(reason="gate fixed"),
            ]
        }
    )
    config = _batched_fast_track(["mypkg/**"], cmd=GATE_CMD, gate_always=("mypkg/**",))
    config = replace(config, limits=replace(config.limits, max_iterations=20))
    harness = harness_for(project, alloy_home, config, "fast-track")
    final = await harness.start()

    assert final["outcome"] == "done"
    gate_runs = [
        c["exit_code"] for c in final["checks"] if c["command"] == GATE_CMD and c["purpose"] == "package suite"
    ]
    assert gate_runs == [1, 0], "the gate ran (red, then green) instead of being deferred"
    assert final.get("gate_pending") is None


def test_commit_message_carries_the_trailer_only_when_deferred():
    bead = type("B", (), {"id": "t-1", "title": "add slugify"})()
    assert gate_batch.commit_message(bead, None) == "t-1: add slugify"
    assert gate_batch.commit_message(bead, {"deferred": False}) == "t-1: add slugify"
    assert gate_batch.commit_message(bead, {"deferred": True}) == "t-1: add slugify\n\nAlloy-Gate: pending"


# -- the batch gate ---------------------------------------------------------------------


def _recipe(project, *, check=BROKEN_CHECK, batch_size=3, raw=False):
    import yaml

    if not raw:
        check = _profile(project, check)
    raw = yaml.safe_load(BUILTIN_TDD_LOOP.read_text(encoding="utf-8"))
    raw.update(
        {
            "name": "batchy",
            "graph": "tdd-loop",
            "landing_gate": [{"paths": ["mypkg/**"], "checks": [{"cmd": check, "purpose": "package suite"}]}],
            "gate_batching": {"enabled": True, "batch_size": batch_size},
        }
    )
    recipes = project / ".alloy" / "recipes"
    recipes.mkdir(parents=True, exist_ok=True)
    (recipes / "batchy.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    return "batchy"


@pytest.fixture
def engine(beads_project, alloy_home):
    (beads_project / ".gitignore").write_text(".alloy/\n.beads/\n", encoding="utf-8")
    _git(beads_project, "add", ".gitignore")
    _git(beads_project, "commit", "-qm", "ignore state")
    return Engine.open(beads_project, alloy_home)


def _land(engine, title, files, *, deferred=True, recipe="batchy"):
    """What a batched run leaves behind: a commit, a closed bead, a row."""
    repo = engine.repo
    bead = bd_create(repo, title, alloy_recipe=recipe)
    for path, text in files.items():
        (repo / path).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo,
        "commit",
        "-qm",
        gate_batch.commit_message(type("B", (), {"id": bead, "title": title})(), {"deferred": deferred}),
    )
    sha = _git(repo, "rev-parse", "HEAD")
    engine.beads.close(bead)
    gate_batch.record_landing(
        engine.store,
        engine.beads,
        repo=repo,
        bead_id=bead,
        run_id=f"run-{bead}",
        sha=sha,
        paths=list(files),
        recipe=recipe,
        batch_size=engine.load_config(recipe).gate_batching.batch_size,
        deferred=deferred,
    )
    return bead, sha


def test_nothing_is_created_for_a_repository_that_never_batches(engine):
    assert gate_batch.due(engine.store, engine.repo, queue_empty=True) is None
    assert gate_batch.holder(engine.store, engine.repo, "t-1") is None
    with engine.store.connect() as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert not names & {"gate_batch_landings", "gate_batch_status"}


def test_due_after_batch_size_landings_or_an_empty_queue(engine):
    _recipe(engine.repo, batch_size=2)
    _land(engine, "one", {"mypkg/a.py": "A = 1\n"})
    assert gate_batch.due(engine.store, engine.repo, queue_empty=False) is None
    assert "queue empty" in gate_batch.due(engine.store, engine.repo, queue_empty=True)
    _land(engine, "two", {"mypkg/b.py": "B = 1\n"})
    assert "group cap 2" in gate_batch.due(engine.store, engine.repo, queue_empty=False)


async def test_a_green_batch_gate_clears_every_landing_and_moves_the_green_ref(engine):
    _recipe(engine.repo)
    beads = [_land(engine, f"b{i}", {f"mypkg/m{i}.py": f"X = {i}\n"})[0] for i in range(3)]
    head = _git(engine.repo, "rev-parse", "HEAD")

    summary = await gate_batch.run_batch_gate(engine, reason="test")

    assert summary["result"] == "green" and summary["landings"] == beads
    assert gate_batch.open_rows(engine.store, engine.repo) == []
    assert _git(engine.repo, "rev-parse", gate_batch.GREEN_REF) == head
    assert engine.beads.show(beads[0]).metadata[gate_batch.META_GATE_STATE] == "green"
    with engine.store.connect() as conn:
        rows = conn.execute("SELECT stage, outcome FROM check_runs WHERE stage = 'batch-gate'").fetchall()
    assert [tuple(r) for r in rows] == [("batch-gate", "pass")], "the batch gate ran once, for three landings"


async def test_a_red_batch_bisects_to_the_culprit_reopens_it_and_holds_the_rest(engine, beads_project):
    _recipe(engine.repo)
    first, _ = _land(engine, "fine", {"mypkg/a.py": "A = 1\n"})
    culprit, _ = _land(engine, "breaks it", {"mypkg/b.py": "BROKEN = 1\n"})
    third, _ = _land(engine, "fine too", {"mypkg/c.py": "C = 1\n"})
    head = _git(engine.repo, "rev-parse", "HEAD")
    later = bd_create(beads_project, "next in queue", alloy_recipe="batchy")

    summary = await gate_batch.run_batch_gate(engine, reason="test")

    assert summary["result"] == "red" and summary["culprit"] == culprit
    assert _git(engine.repo, "rev-parse", "HEAD") == head
    assert _git(engine.repo, "symbolic-ref", "--short", "HEAD") == "main"
    reopened = engine.beads.show(culprit)
    assert reopened.status == "open" and reopened.metadata[gate_batch.META_GATE_STATE] == "red"
    assert [r["bead_id"] for r in gate_batch.open_rows(engine.store, engine.repo)] == [first, culprit, third]
    assert gate_batch.holder(engine.store, engine.repo, culprit) is None
    held = gate_batch.holder(engine.store, engine.repo, later)
    assert held is not None and held[0] == culprit
    events = [json.loads(line) for line in (engine.paths.root / "events.jsonl").read_text().splitlines()]
    assert any(e["event"] == "stalled" and e.get("stage") == "gate-batch" and e["bead"] == culprit for e in events)

    # The scheduler holds everything but the culprit.
    scheduler = Scheduler(engine=engine, poll_seconds=0.01, once=True)
    picked = scheduler.next_task()
    assert picked is not None and picked.id == culprit

    # While red no gate is deferred; the culprit's fix lands as a member, the batch gate reruns and goes green.
    defer, why = gate_batch.defer_reason(
        engine.load_config("batchy"),
        ["mypkg/b.py"],
        list(engine.load_config("batchy").landing_gate[0].checks),
        store=engine.store,
        repo=engine.repo,
        budget_landed=False,
    )
    assert defer is False and "red" in why
    assert gate_batch.due(engine.store, engine.repo, queue_empty=False) is None, "not before the culprit lands again"
    (engine.repo / "mypkg" / "b.py").write_text("FIXED = 1\n", encoding="utf-8")
    _git(engine.repo, "commit", "-qam", f"{culprit}: breaks it")
    gate_batch.record_landing(
        engine.store,
        engine.beads,
        repo=engine.repo,
        bead_id=culprit,
        run_id="fix",
        sha=_git(engine.repo, "rev-parse", "HEAD"),
        paths=["mypkg/b.py"],
        recipe="batchy",
        batch_size=3,
        deferred=False,
    )
    assert "landed again" in gate_batch.due(engine.store, engine.repo, queue_empty=False)
    summary = await gate_batch.run_batch_gate(engine, reason="test")
    assert summary["result"] == "green"
    assert gate_batch.holder(engine.store, engine.repo, later) is None
    assert gate_batch.status(engine.store, engine.repo)["state"] == "idle"


async def test_a_red_that_the_base_shares_is_unattributed_and_cleared_by_hand(engine, beads_project):
    _recipe(engine.repo, check="false")
    landed = [_land(engine, f"b{i}", {f"mypkg/m{i}.py": f"X = {i}\n"})[0] for i in range(2)]
    later = bd_create(beads_project, "next", alloy_recipe="batchy")

    summary = await gate_batch.run_batch_gate(engine, reason="test")

    assert summary["result"] == "red-unattributed"
    assert all(engine.beads.show(b).status == "closed" for b in landed), "nobody is blamed"
    assert gate_batch.holder(engine.store, engine.repo, later) is not None
    assert gate_batch.due(engine.store, engine.repo, queue_empty=True) is None, "a human decides"
    assert gate_batch.clear(engine.store, engine.beads, engine.repo, "flaky runner") == landed
    assert gate_batch.holder(engine.store, engine.repo, later) is None


def test_an_interrupted_bisect_is_restored_on_recovery(engine):
    _recipe(engine.repo)
    _land(engine, "one", {"mypkg/a.py": "A = 1\n"})
    head = _git(engine.repo, "rev-parse", "HEAD")
    gate_batch._set_status(engine.store, engine.repo, gate_batch.BISECTING, branch="main", head=head)
    _git(engine.repo, "checkout", "-q", "--detach", "HEAD~1")

    assert "checked out main" in gate_batch.restore_checkout(engine.store, engine.repo)
    assert _git(engine.repo, "symbolic-ref", "--short", "HEAD") == "main"
    assert gate_batch.status(engine.store, engine.repo)["state"] == "idle"
    assert gate_batch.restore_checkout(engine.store, engine.repo) is None


async def test_the_scheduler_runs_a_due_batch_gate_when_the_queue_is_empty(engine):
    _recipe(engine.repo)
    _land(engine, "one", {"mypkg/a.py": "A = 1\n"})
    scheduler = Scheduler(engine=engine, poll_seconds=0.01, once=True)

    assert await scheduler.tick() is True
    assert gate_batch.open_rows(engine.store, engine.repo) == []
    assert await scheduler.tick() is False


@pytest.mark.parametrize("request_gate", [False, True])
async def test_scheduler_rechecks_a_repaired_red_batch_without_a_new_landing(engine, monkeypatch, request_gate):
    repo, store = engine.repo, engine.store
    _recipe(repo)
    culprit, broken = _land(engine, "broken", {"mypkg/b.py": "BROKEN = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "red"
    assert engine.beads.show(culprit).status == "open"

    (repo / "mypkg/b.py").write_text("FIXED = 1\n")
    _git(repo, "commit", "-qam", "repair by hand")
    head = _git(repo, "rev-parse", "HEAD")
    if request_gate:
        assert _gate_cli(engine, "request", "--why", "verify the hand repair").exit_code == 0
    else:
        recipe = repo / ".alloy/recipes/verify-repair.yaml"
        recipe.write_text(
            "name: verify-repair\ngraph: script\nchecks:\n"
            "  - cmd: scripts/run_tests.sh unit\n    purpose: confirm the repair\n"
        )
        _bd(repo, "update", culprit, "--set-metadata", "alloy_recipe=verify-repair")
        assert (await engine.run(culprit)).outcome == "done"
        assert engine.beads.show(culprit).status == "closed"
        assert _git(repo, "rev-parse", "HEAD") == head
    assert [row["sha"] for row in gate_batch.open_rows(store, repo)] == [broken]

    async def dispatch(*args, **kwargs):
        pytest.fail("the scheduler must recheck the batch before dispatching a bead")

    scheduler = Scheduler(engine=engine, once=True)
    monkeypatch.setattr(scheduler, "_run_picked", dispatch)
    assert await scheduler.tick() is True
    assert not gate_batch.open_rows(store, repo)
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == head


async def test_scheduler_tries_a_red_batch_request_once_and_reopens_a_still_broken_culprit(engine, monkeypatch):
    repo, store = engine.repo, engine.store
    _recipe(repo)
    culprit, _ = _land(engine, "broken", {"mypkg/b.py": "BROKEN = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "red"
    engine.beads.close(culprit)
    assert _gate_cli(engine, "request", "--why", "recheck").exit_code == 0

    async def dispatch(*args, **kwargs):
        pytest.fail("the scheduler must recheck the requested batch first")

    scheduler = Scheduler(engine=engine, once=True)
    monkeypatch.setattr(scheduler, "_run_picked", dispatch)
    assert await scheduler.tick() is True
    assert gate_batch.status(store, repo)["state"] == "red"
    assert gate_batch.due(store, repo, queue_empty=False, beads=engine.beads) is None
    assert engine.beads.show(culprit).status == "open"


# -- the push guard ---------------------------------------------------------------------


def test_the_push_guard_refuses_unverified_landings(engine):
    _recipe(engine.repo)
    before = _git(engine.repo, "rev-parse", "HEAD")
    bead, sha = _land(engine, "one", {"mypkg/a.py": "A = 1\n"})
    root = str(engine.paths.root)

    assert [r["bead_id"] for r in gate_batch.pending_reachable(engine.store, engine.repo, "HEAD")] == [bead]
    assert gate_batch.pending_reachable(engine.store, engine.repo, before) == []

    refused = CliRunner().invoke(
        cli_app, ["gate", "pending", "--fail-if-pending", "--repo", str(engine.repo), "--root", root]
    )
    assert refused.exit_code == EXIT_GATE_PENDING and bead in refused.stdout
    older = CliRunner().invoke(
        cli_app, ["gate", "pending", "--fail-if-pending", "--ref", before, "--repo", str(engine.repo), "--root", root]
    )
    assert older.exit_code == 0
    as_json = CliRunner().invoke(cli_app, ["gate", "pending", "--json", "--repo", str(engine.repo), "--root", root])
    assert json.loads(as_json.stdout)["pending"][0]["sha"] == sha


@pytest.mark.parametrize("detached", [False, True])
async def test_batch_gate_requires_the_branch_that_landed_the_batch(engine, detached):
    repo = engine.repo
    _recipe(repo)
    _land(engine, "first batch", {"mypkg/a.py": "A = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    previous_green = _git(repo, "rev-parse", gate_batch.GREEN_REF)
    bead, broken = _land(engine, "breaks the gate", {"mypkg/b.py": "BROKEN = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "red"
    checkout = ("--detach",) if detached else ("-b", "topic")
    _git(repo, "checkout", "-q", *checkout)
    (repo / "mypkg/b.py").write_text("FIXED = 1\n")
    _git(repo, "commit", "-qam", "fix the gate")
    repair = _git(repo, "rev-parse", "HEAD")

    verdict = await gate_batch.run_batch_gate(Engine.open(repo, engine.paths.root))

    assert verdict["result"] == "skipped"
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == previous_green
    assert [row["sha"] for row in gate_batch.open_rows(engine.store, repo)] == [broken]
    assert engine.beads.show(bead).status == "open"
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--ff-only", repair)
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == repair


async def test_push_guard_rejects_a_green_ref_outside_its_lane_branch(engine):
    repo = engine.repo
    _recipe(repo)
    _land(engine, "green", {"mypkg/a.py": "A = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    _git(repo, "checkout", "-qb", "topic")
    _git(repo, "commit", "--allow-empty", "-qm", "topic-only change")
    topic = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", gate_batch.GREEN_REF, topic)
    _git(repo, "checkout", "-q", "main")

    assert gate_batch.pending_reachable(engine.store, repo, topic) == []
    for ref in (gate_batch.GREEN_REF, topic):  # the hook passes the SHA
        assert _gate_cli(engine, "pending", "--ref", ref, "--fail-if-pending").exit_code == EXIT_GATE_PENDING


# -- the engine -------------------------------------------------------------------------


async def test_a_batched_run_commits_with_the_trailer_and_records_its_landing(
    beads_project, alloy_home, fake_harnesses, monkeypatch
):
    engine = Engine.open(beads_project, alloy_home)
    _profile(beads_project, BROKEN_CHECK)
    config = _batched_fast_track(["mypkg/**"])
    monkeypatch.setattr(engine, "load_config", lambda name: config)
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    bead_id = bd_create(beads_project, "add slugify", alloy_recipe="fast-track")

    result = await engine.run(bead_id)

    assert result.outcome == "done"
    message = _git(beads_project, "log", "-1", "--format=%B")
    assert message.startswith(f"{bead_id}: add slugify") and "Alloy-Gate: pending" in message
    [row] = gate_batch.open_rows(engine.store, engine.repo)
    assert row["bead_id"] == bead_id and row["sha"] == _git(beads_project, "rev-parse", "HEAD")
    assert row["state"] == "pending" and "mypkg/__init__.py" in row["paths"]
    bead = engine.beads.show(bead_id)
    assert bead.status == "closed" and bead.metadata[gate_batch.META_GATE_STATE] == "pending"


async def test_without_batching_a_run_records_nothing(beads_project, alloy_home, fake_harnesses, monkeypatch):
    engine = Engine.open(beads_project, alloy_home)
    config = replace(load_recipe("fast-track"), landing_gate=gate(["packages/server/**"]))
    monkeypatch.setattr(engine, "load_config", lambda name: config)
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    bead_id = bd_create(beads_project, "add slugify", alloy_recipe="fast-track")

    assert (await engine.run(bead_id)).outcome == "done"
    assert "Alloy-Gate" not in _git(beads_project, "log", "-1", "--format=%B")
    assert gate_batch.open_rows(engine.store, engine.repo) == []


def test_a_reopened_culprit_that_is_an_epic_child_dispatches_again(engine, beads_project):
    from test_scheduler import _create_epic, _create_epic_child

    from alloy.store import RUN_DONE

    epic = _create_epic(beads_project, "epic")
    child = _create_epic_child(beads_project, "landed child", epic, alloy_recipe="tdd-loop")
    store = engine.store
    store.create_run(
        run_id="landed",
        bead_id=child,
        thread_id="landed",
        recipe="tdd-loop",
        repo=beads_project,
        worktree=str(beads_project),
        branch="",
        log_dir=None,
    )
    store.update_run("landed", status=RUN_DONE, stage="finished")
    scheduler = Scheduler(engine=engine, poll_seconds=0.01, once=True)
    assert scheduler._epic_dispatch_blocked(child), "a landed epic child never runs again by default"

    gate_batch._set_status(store, engine.repo, gate_batch.RED, culprit=child, detail="red")
    assert not scheduler._epic_dispatch_blocked(child), "except as the red gate batch's culprit"


# == marked mode: landing groups by judgement ===========================================

MARKED = GateBatchSpec(enabled=True, mode="marked")


def _bd(repo, *args):
    return subprocess.run(["bd", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def test_marked_mode_parses_off_by_default_and_every_threshold_is_configurable():
    assert GateBatchSpec().marked is False
    spec = GateBatchSpec.parse(
        {
            "mode": "marked",
            "max_group": 5,
            "chain_cap": 3,
            "max_packages": 2,
            "max_files": 9,
            "small_files": 2,
            "p_fail_high": 0.5,
            "foundation_paths": ["design_system/**"],
            "wire_paths": "api/**",
            "defer_complexity": ["simple"],
            "package_roots": ["packages"],
            "neutral_paths": [],
        }
    )
    assert spec.enabled and spec.marked and spec.group_cap == 5 and spec.chain_cap == 3
    assert (spec.max_packages, spec.max_files, spec.small_files, spec.p_fail_high) == (2, 9, 2, 0.5)
    assert spec.foundation_paths == ("design_system/**",) and spec.wire_paths == ("api/**",)
    assert GateBatchSpec.parse({"enabled": True}).mode == "count", "the N-count mode stays the default mode"
    for bad in (
        {"mode": "smart"},
        {"mode": "marked", "enabled": False},
        {"mode": "marked", "max_group": 0},
        {"p_fail_high": 2},
    ):
        with pytest.raises(ConfigError):
            GateBatchSpec.parse(bad)


def _decide(
    *,
    mark="auto",
    paths=("mypkg/a.py",),
    complexity="simple",
    p_fail=None,
    pending=0,
    chain_pending=0,
    place=gp.Place(),
    spec=MARKED,
):
    return gp.decide(
        spec,
        mark=mark,
        diff=gp.shape(spec, paths),
        complexity=complexity,
        p_fail=p_fail,
        pending=pending,
        chain_pending=chain_pending,
        place=place,
    )


@pytest.mark.parametrize(
    ("kwargs", "action", "rule"),
    [
        ({}, "defer", "small"),
        ({"complexity": "complex"}, "gate-now", "default"),
        ({"complexity": None}, "gate-now", "default"),
        ({"paths": [f"mypkg/m{i}.py" for i in range(5)]}, "gate-now", "default"),
        ({"paths": ["packages/a/x.py", "packages/b/y.py"]}, "gate-now", "default"),
        ({"paths": ["mypkg/a.py", "docs/plan.md", "README.md"]}, "defer", "small"),
        ({"paths": ["db/migrations/0001.sql"]}, "gate-now", "foundation"),
        ({"paths": ["packages/client/pubspec.yaml"]}, "gate-now", "foundation"),
        ({"paths": ["api/schema.graphql"]}, "gate-now", "wire"),
        ({"paths": [f"p{i}/x.py" for i in range(4)]}, "gate-now", "wide"),
        ({"paths": [f"mypkg/m{i}.py" for i in range(16)]}, "gate-now", "wide"),
        ({"p_fail": 0.4}, "gate-now", "p-fail"),
        ({"p_fail": 0.1}, "defer", "small"),
        ({"mark": "here"}, "gate-now", "marked-here"),
        ({"mark": "defer", "paths": ["db/migrations/1.sql"]}, "defer", "marked-defer"),
        ({"mark": "defer", "pending": 6}, "gate-now", "cap"),
        ({"pending": 6}, "gate-now", "cap"),
        ({"mark": "defer", "place": gp.Place(epic="e", epic_completing=True)}, "gate-now", "epic-complete"),
        ({"complexity": "complex", "place": gp.Place(epic="e", has_next=True)}, "defer", "chain"),
        ({"place": gp.Place(epic="e", has_next=True), "chain_pending": 4}, "gate-now", "chain-cap"),
        ({"complexity": "complex", "place": gp.Place(epic="e", after_pending=True)}, "gate-now", "chain-end"),
        ({"paths": ["db/migrations/1.sql"], "place": gp.Place(epic="e", has_next=True)}, "gate-now", "foundation"),
    ],
)
def test_the_auto_policy_rules(kwargs, action, rule):
    decision = _decide(**kwargs)
    assert (decision.action, decision.rule) == (action, rule), decision.reason


def test_unknown_marks_are_auto_and_packages_group_by_root():
    assert gp.mark_of({"alloy_gate": "HERE"}) == "here"
    assert gp.mark_of({"alloy_gate": "later"}) == gp.mark_of(None) == "auto"
    roots = MARKED.package_roots
    assert gp.package_of("packages/client/lib/a.dart", roots) == "packages/client"
    assert gp.package_of("scripts/run_tests.sh", roots) == "scripts"
    assert gp.package_of("pubspec.yaml", roots) == "."


def _epic_with_chain(repo):
    from test_scheduler import _create_epic, _create_epic_child

    epic = _create_epic(repo, "epic")
    first = _create_epic_child(repo, "first", epic, alloy_recipe="tdd-loop", alloy_complexity="simple")
    second = _create_epic_child(repo, "second", epic, alloy_recipe="tdd-loop", alloy_complexity="simple")
    third = _create_epic_child(repo, "third", epic, alloy_recipe="tdd-loop", alloy_complexity="simple")
    _bd(repo, "dep", "add", second, first)
    _bd(repo, "dep", "add", third, second)
    return epic, first, second, third


def test_the_bead_graph_places_a_bead_in_its_epic_chain(beads_project):
    epic, first, second, third = _epic_with_chain(beads_project)
    other_lane = bd_create(beads_project, "unrelated", alloy_recipe="tdd-loop")
    graph = gp.BeadGraph.load(engine_beads := Engine.open(beads_project, beads_project / ".alloy-home").beads)

    assert graph.epic(second) == epic and graph.blockers(second) == [first] and graph.dependents(first) == [second]
    head = gp.place_of(graph, first, [])
    assert head.has_next and not head.after_pending and not head.epic_completing
    middle = gp.place_of(graph, second, [first])
    assert middle.has_next and middle.after_pending
    assert gp.place_of(graph, other_lane, []) == gp.Place(), "no epic, no chain"
    assert "unreadable" in gp.place_of(None, first, []).note

    engine_beads.close(first)
    engine_beads.close(second)
    end = gp.place_of(gp.BeadGraph.load(engine_beads), third, [first, second])
    assert end.after_pending and not end.has_next and end.epic_completing, "the last open bead of its epic"

    _bd(beads_project, "label", "add", third, "lane:client")
    assert not gp.place_of(gp.BeadGraph.load(engine_beads), third, [second]).after_pending, "another lane"


# -- marked mode in the landing gate node ---------------------------------------------


def _marked_fast_track(gate_cmd=GATE_CMD, **batching):
    config = load_recipe("fast-track")
    spec = replace(MARKED, **batching)
    return replace(config, landing_gate=gate(["mypkg/**"], cmd=gate_cmd), gate_batching=spec)


def _marked_harness(project, alloy_home, store, *, gate_cmd=GATE_CMD, **metadata):
    bead = make_bead(metadata={"alloy_recipe": "fast-track", **metadata})
    return make_harness(
        project, alloy_home, bead=bead, config=_marked_fast_track(_profile(project, gate_cmd)),
        recipe_name="fast-track", store=store,
    )


def _decisions(store):
    with store.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM gate_decisions ORDER BY id").fetchall()]


async def test_marked_a_small_simple_landing_defers_and_records_its_decision(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    store = Store(alloy_home / "alloy.db")
    final = await _marked_harness(project, alloy_home, store, alloy_complexity="simple").start()

    assert final["outcome"] == "done"
    assert all(c["command"] != BATCH_CHECK for c in final["checks"]), "deferred: the (red) gate never ran"
    pending = final["gate_pending"]
    assert pending["deferred"] and not pending["gate_request"] and pending["rule"] == "small"
    assert any("gate decision defer (small)" in line for line in final["journal"])
    [row] = _decisions(store)
    assert (row["mode"], row["mark"], row["action"], row["rule"], row["group_size"]) == (
        "marked",
        "auto",
        "defer",
        "small",
        1,
    )
    assert row["files"] == 1 and row["packages"] == 1


async def test_marked_gate_now_with_nothing_pending_runs_its_own_gate(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    store = Store(alloy_home / "alloy.db")
    final = await _marked_harness(project, alloy_home, store, gate_cmd=PROBE, alloy_complexity="complex").start()

    assert final["outcome"] == "done"
    assert any(c["command"] == BATCH_CHECK and c["purpose"] == "package suite" for c in final["checks"]), "own gate ran"
    assert final.get("gate_pending") is None, "a group of one: no landing row"
    [row] = _decisions(store)
    assert (row["action"], row["rule"]) == ("own-gate", "default")


async def test_marked_here_with_pending_landings_lands_and_requests_the_group_gate(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    store = Store(alloy_home / "alloy.db")
    gate_batch.record_landing(
        store,
        None,
        repo=project,
        bead_id="t-0",
        run_id="r0",
        sha="0" * 40,
        paths=["mypkg/z.py"],
        recipe="fast-track",
        batch_size=7,
        deferred=True,
        rule="small",
    )
    final = await _marked_harness(project, alloy_home, store, alloy_gate="here").start()

    pending = final["gate_pending"]
    assert pending["deferred"] and pending["gate_request"] and pending["rule"] == "marked-here"
    assert all(c["command"] != BATCH_CHECK for c in final["checks"]), "the group's gate runs after the landing"
    [row] = _decisions(store)
    assert (row["mark"], row["action"], row["group_size"]) == ("here", "gate-now", 2)


async def test_marked_cap_overrides_a_defer_mark(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    store = Store(alloy_home / "alloy.db")
    for i in range(6):
        gate_batch.record_landing(
            store,
            None,
            repo=project,
            bead_id=f"t-p{i}",
            run_id=f"r{i}",
            sha="0" * 40,
            paths=["mypkg/z.py"],
            recipe="fast-track",
            batch_size=7,
            deferred=True,
        )
    final = await _marked_harness(project, alloy_home, store, alloy_gate="defer").start()

    assert final["gate_pending"]["gate_request"] and final["gate_pending"]["rule"] == "cap"


async def test_marked_a_gate_always_path_wins_over_a_defer_mark(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    store = Store(alloy_home / "alloy.db")
    config = replace(_marked_fast_track(PROBE), gate_batching=replace(MARKED, gate_always=("mypkg/**",)))
    bead = make_bead(metadata={"alloy_recipe": "fast-track", "alloy_gate": "defer"})
    harness = make_harness(project, alloy_home, bead=bead, config=config, recipe_name="fast-track", store=store)
    final = await harness.start()

    assert any(c["command"] == PROBE and c["purpose"] == "package suite" for c in final["checks"]), "own gate ran"
    assert final.get("gate_pending") is None


# -- the group lifecycle: requests, the cap and the queue -------------------------------


def _marked_recipe(project, check=BROKEN_CHECK):
    import yaml

    raw = yaml.safe_load(BUILTIN_TDD_LOOP.read_text(encoding="utf-8"))
    raw.update(
        {
            "name": "marky",
            "graph": "tdd-loop",
            "landing_gate": [{"paths": ["mypkg/**"], "checks": [
                {"cmd": _profile(project, check), "purpose": "package suite"},
            ]}],
            "gate_batching": {"mode": "marked", "max_group": 7},
        }
    )
    recipes = project / ".alloy" / "recipes"
    recipes.mkdir(parents=True, exist_ok=True)
    (recipes / "marky.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    return "marky"


def _land_marked(engine, title, files, **fields):
    repo = engine.repo
    bead = bd_create(repo, title, alloy_recipe="marky")
    for path, text in files.items():
        (repo / path).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"{bead}: {title}\n\nAlloy-Gate: pending")
    engine.beads.close(bead)
    gate_batch.record_landing(
        engine.store,
        engine.beads,
        repo=repo,
        bead_id=bead,
        run_id=f"run-{bead}",
        sha=_git(repo, "rev-parse", "HEAD"),
        paths=list(files),
        recipe="marky",
        batch_size=7,
        deferred=True,
        **fields,
    )
    return bead


async def test_a_gate_request_runs_the_group_gate_at_once_and_covers_every_pending_landing(engine):
    _marked_recipe(engine.repo, check="test -f mypkg/a.py && echo ALLOY_GATE_CHECKS=1")
    first = _land_marked(engine, "small one", {"mypkg/a.py": "A = 1\n"}, rule="small", est_gate_s=120.0)
    assert gate_batch.due(engine.store, engine.repo, queue_empty=False) is None, "deferred: the group stays open"
    here = _land_marked(
        engine, "the here bead", {"mypkg/b.py": "B = 1\n"}, gate_request=True, rule="marked-here", est_gate_s=100.0
    )
    assert f"gate requested by {here}" in gate_batch.due(engine.store, engine.repo, queue_empty=False)

    scheduler = Scheduler(engine=engine, poll_seconds=0.01, once=True)
    assert await scheduler.tick() is True
    assert gate_batch.open_rows(engine.store, engine.repo) == []
    assert engine.beads.show(first).metadata[gate_batch.META_GATE_STATE] == "green"
    with engine.store.connect() as conn:
        [run] = [dict(r) for r in conn.execute("SELECT * FROM gate_batch_runs").fetchall()]
    assert run["landings"] == 2 and run["result"] == "green" and "gate requested" in run["reason"]


def test_the_group_cap_and_an_empty_queue_are_safety_nets_in_marked_mode(engine):
    _marked_recipe(engine.repo)
    for i in range(6):
        _land_marked(engine, f"d{i}", {f"mypkg/m{i}.py": f"X = {i}\n"})
    assert gate_batch.due(engine.store, engine.repo, queue_empty=False) is None
    assert "queue empty" in gate_batch.due(engine.store, engine.repo, queue_empty=True)
    _land_marked(engine, "d6", {"mypkg/m6.py": "X = 6\n"})
    assert "group cap 7" in gate_batch.due(engine.store, engine.repo, queue_empty=False)


def test_an_explicit_request_before_a_push_and_its_cli(engine):
    _marked_recipe(engine.repo)
    root = str(engine.paths.root)
    result = CliRunner().invoke(cli_app, ["gate", "request", "--repo", str(engine.repo), "--root", root])
    assert result.exit_code != 0, "--why is required"
    result = CliRunner().invoke(
        cli_app, ["gate", "request", "--why", "push: release", "--repo", str(engine.repo), "--root", root]
    )
    assert result.exit_code == 0 and "0 open landing" in result.stdout
    assert gate_batch.due(engine.store, engine.repo, queue_empty=False) is None
    assert gate_batch.status(engine.store, engine.repo).get("request") is None, "nothing pending: the request is done"

    _land_marked(engine, "d0", {"mypkg/a.py": "A = 1\n"})
    assert gate_batch.request(engine.store, engine.repo, "lane merge: client") == 1
    assert "requested (lane merge: client)" in gate_batch.due(engine.store, engine.repo, queue_empty=False)
    gate_batch.clear(engine.store, engine.beads, engine.repo, "test")
    assert gate_batch.status(engine.store, engine.repo).get("request") is None


async def test_a_red_group_still_bisects_and_reopens_in_marked_mode(engine):
    _marked_recipe(engine.repo)
    _land_marked(engine, "fine", {"mypkg/a.py": "A = 1\n"})
    culprit = _land_marked(engine, "breaks", {"mypkg/b.py": "BROKEN = 1\n"}, gate_request=True)
    summary = await gate_batch.run_batch_gate(engine, reason="test")
    assert summary["result"] == "red" and summary["culprit"] == culprit
    assert engine.beads.show(culprit).status == "open"
    with engine.store.connect() as conn:
        [run] = [dict(r) for r in conn.execute("SELECT * FROM gate_batch_runs").fetchall()]
    assert run["result"] == "red" and run["culprit"] == culprit


async def test_marked_engine_landing_row_carries_the_decision(engine, beads_project, fake_harnesses, monkeypatch):
    config = _marked_fast_track(_profile(beads_project, GATE_CMD))
    monkeypatch.setattr(engine, "load_config", lambda name: config)
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    bead_id = bd_create(beads_project, "add slugify", alloy_recipe="fast-track", alloy_complexity="simple")

    assert (await engine.run(bead_id)).outcome == "done", [d["reason"] for d in _decisions(engine.store)]
    [row] = gate_batch.open_rows(engine.store, engine.repo)
    assert (row["bead_id"], row["rule"], row["gate_request"], row["batch_size"]) == (bead_id, "small", 0, 7)
    assert "Alloy-Gate: pending" in _git(beads_project, "log", "-1", "--format=%B")
    assert engine.beads.show(bead_id).metadata.get(gp.META_GATE_MARK) is None, "the mark is never overwritten"


# -- the planner ------------------------------------------------------------------------


def test_named_paths_reads_repository_paths_from_bead_text(tmp_path):
    (tmp_path / "packages" / "client").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    text = (
        "Fix `packages/client/lib/a.dart` and scripts/run_tests.sh (see docs/plans/x.md, https://x.org/a/b.py). "
        "Use and/or lib/rel.dart."
    )
    assert gate_plan.named_paths(text, tmp_path) == ["packages/client/lib/a.dart", "scripts/run_tests.sh"]


def test_gate_plan_proposes_chains_small_runs_and_singletons_and_apply_writes_marks(beads_project):
    (beads_project / "mypkg").mkdir(exist_ok=True)
    (beads_project / "db").mkdir(exist_ok=True)
    epic, first, second, third = _epic_with_chain(beads_project)
    small_a = bd_create(
        beads_project, "typo in mypkg/a.py", priority=1, alloy_recipe="tdd-loop", alloy_complexity="simple"
    )
    small_b = bd_create(
        beads_project, "rename in mypkg/b.py", priority=2, alloy_recipe="tdd-loop", alloy_complexity="medium"
    )
    found = bd_create(beads_project, "add db/migrations/0002.sql", alloy_recipe="tdd-loop")
    unknown = bd_create(beads_project, "something vague", alloy_recipe="tdd-loop")
    manual = bd_create(beads_project, "a human step", alloy_recipe="tdd-loop", alloy_manual="true")
    beads = Engine.open(beads_project, beads_project / ".alloy-home").beads

    result = gate_plan.plan(gp.BeadGraph.load(beads), GateBatchSpec(), repo=beads_project)
    marks = {b["id"]: b["mark"] for g in result["groups"] for b in g["beads"]}
    kinds = {g["kind"]: g for g in result["groups"]}
    assert marks[first] == marks[second] == "defer" and marks[third] == "here", "a chain gates at its end"
    assert kinds["chain"]["key"] == epic
    assert (marks[small_a], marks[small_b]) == ("defer", "here"), "the last small fix in queue order gates"
    assert marks[found] == "here" and "foundation" in kinds["here"]["reason"]
    assert unknown in {b["id"] for b in result["auto"]} and manual not in marks
    assert "no code paths named" in next(b["reason"] for b in result["auto"] if b["id"] == unknown)
    assert all(b.metadata.get("alloy_gate") is None for b in [beads.show(first)]), "planning writes nothing"

    capped = gate_plan.plan(gp.BeadGraph.load(beads), GateBatchSpec(chain_cap=2), repo=beads_project)
    chain = [g for g in capped["groups"] if g["kind"] == "chain"]
    assert [[b["mark"] for b in g["beads"]] for g in chain] == [["defer", "here"]], (
        "chain_cap splits; a lone tail is auto"
    )

    written = gate_plan.apply(beads, result)
    assert (first, "defer") in written and (third, "here") in written and (found, "here") in written
    assert beads.show(first).metadata["alloy_gate"] == "defer"
    assert gate_plan.apply(beads, gate_plan.plan(gp.BeadGraph.load(beads), GateBatchSpec(), repo=beads_project)) == []


def test_gate_plan_cli_is_read_only_and_filters_by_lane(beads_project):
    epic, first, second, third = _epic_with_chain(beads_project)
    result = CliRunner().invoke(cli_app, ["gate", "plan", "--repo", str(beads_project)])
    assert result.exit_code == 0, result.stdout
    assert "ESTIMATED" in result.stdout and first in result.stdout
    as_json = json.loads(CliRunner().invoke(cli_app, ["gate", "plan", "--json", "--repo", str(beads_project)]).stdout)
    assert as_json["applied"] == [] and as_json["groups"][0]["kind"] == "chain"
    other = json.loads(
        CliRunner().invoke(cli_app, ["gate", "plan", "--json", "--lane", "client", "--repo", str(beads_project)]).stdout
    )
    assert other["beads"] == 0
    assert (
        Engine.open(beads_project, beads_project / ".alloy-home").beads.show(first).metadata.get("alloy_gate") is None
    )


# -- stats ------------------------------------------------------------------------------


async def test_stats_gate_reports_group_sizes_decision_reasons_and_time_saved(engine):
    from alloy.stats_command import build, load, resolve_since

    _marked_recipe(engine.repo, check="test -f mypkg/a.py && echo ALLOY_GATE_CHECKS=1")
    _land_marked(engine, "a", {"mypkg/a.py": "A = 1\n"}, rule="small", est_gate_s=1800.0)
    _land_marked(engine, "b", {"mypkg/b.py": "B = 1\n"}, gate_request=True, rule="marked-here", est_gate_s=1800.0)
    for rule, action in (("small", "defer"), ("marked-here", "gate-now"), ("default", "own-gate")):
        gate_batch.record_decision(
            engine.store,
            repo=engine.repo,
            run_id="r",
            bead_id="t-x",
            mode="marked",
            mark="auto",
            action=action,
            rule=rule,
            reason=rule,
            files=1,
            packages=1,
            p_fail=None,
            est_gate_s=None,
            group_size=1,
        )
    await gate_batch.run_batch_gate(engine, reason="test")

    data = load(engine.store.path, None, since=resolve_since("1d"))
    report = build("gate", data)["batching"]
    assert report["groups"] == 1 and report["group_size_max"] == 2 and report["results"] == {"green": 1}
    assert {r["rule"]: r["decisions"] for r in report["rules"]} == {"small": 1, "marked-here": 1, "default": 1}
    assert report["own_gates_skipped_h"] == 1.0 and report["saved_h"] <= 1.0 and report["saved_h"] > 0.9
    result = CliRunner().invoke(
        cli_app, ["stats", "gate", "--repo", str(engine.repo), "--root", str(engine.paths.root), "--since", "1d"]
    )
    assert result.exit_code == 0 and "gate batching: 1 group gate" in result.stdout


# -- gate-batching review regressions ----------------------------------------------------


def _gate_cli(engine, *args):
    return CliRunner().invoke(cli_app, ["gate", *args, "--repo", str(engine.repo), "--root", str(engine.paths.root)])


def test_push_rejects_a_deferred_commit_without_a_landing_row(engine):
    _git(engine.repo, "commit", "--allow-empty", "-qm", "t-crash: interrupted landing\n\nAlloy-Gate: pending")
    result = _gate_cli(engine, "pending", "--fail-if-pending")
    assert result.exit_code == EXIT_GATE_PENDING and "t-crash" in result.stdout


async def test_batch_does_not_verify_a_branch_missing_its_pending_landing(engine):
    _recipe(engine.repo, check="test -d mypkg")
    _, sha = _land(engine, "one", {"mypkg/a.py": "A = 1\n"})
    _git(engine.repo, "checkout", "-qb", "unrelated", "HEAD^")
    summary = await gate_batch.run_batch_gate(engine)
    assert summary["result"] == "skipped"
    assert [row["sha"] for row in gate_batch.open_rows(engine.store, engine.repo)] == [sha]


@pytest.mark.parametrize("want", [1, 2])
async def test_batch_reads_pinned_tree_even_if_primary_head_changes_and_returns(engine, monkeypatch, want):
    from alloy import verify

    _recipe(engine.repo, check=f"grep -qx 'A = {want}' mypkg/a.py && echo ALLOY_GATE_CHECKS=1")
    _, pinned = _land(engine, "one", {"mypkg/a.py": "A = 1\n"})
    _git(engine.repo, "checkout", "-qb", "other")
    (engine.repo / "mypkg/a.py").write_text("A = 2\n")
    _git(engine.repo, "commit", "-qam", "wrong tree")
    _git(engine.repo, "checkout", "-q", "main")
    original = verify.run_check

    async def concurrent_checkout(request, worktree, **kwargs):
        _git(engine.repo, "checkout", "-q", "other")
        try:
            return await original(request, worktree, **kwargs)
        finally:
            _git(engine.repo, "checkout", "-q", "main")

    monkeypatch.setattr(verify, "run_check", concurrent_checkout)
    result = await gate_batch.run_batch_gate(engine)
    if want == 1:
        assert result["result"] == "green"
        assert _git(engine.repo, "rev-parse", gate_batch.GREEN_REF) == pinned
    else:
        assert result["result"] == "red-unattributed"
        assert _git(engine.repo, "for-each-ref", gate_batch.GREEN_REF) == ""


async def test_batch_cannot_certify_a_commit_created_during_verification(engine):
    _recipe(
        engine.repo,
        check='test "$ALLOY_GATE_HEAD" = "$(git rev-parse HEAD)" && '
        "git -c user.name=Tester -c user.email=test@example.test commit --allow-empty -qm moved && "
        "echo ALLOY_GATE_CHECKS=1",
    )
    _, pinned = _land(engine, "one", {"mypkg/a.py": "A = 1\n"})
    summary = await gate_batch.run_batch_gate(engine)
    assert _git(engine.repo, "rev-parse", "HEAD") == pinned
    assert summary["result"] == "skipped"
    assert [row["sha"] for row in gate_batch.open_rows(engine.store, engine.repo)] == [pinned]
    assert _git(engine.repo, "for-each-ref", gate_batch.GREEN_REF) == ""


async def test_batch_refuses_head_that_moves_and_returns_inside_the_check(engine):
    repo = engine.repo
    script = repo / "scripts/run_tests.sh"
    script.parent.mkdir()
    script.write_text(
        "#!/bin/sh\nset -eu\n"
        "pinned=$(git rev-parse HEAD)\n"
        "git checkout -q --detach HEAD^\n"
        "trap 'git checkout -q --detach \"$pinned\"' EXIT\n"
        "pytest -q tests/test_pinned.py\n"
    )
    script.chmod(0o755)
    test = repo / "tests/test_pinned.py"
    test.write_text("from pathlib import Path\n\ndef test_pinned():\n    assert not Path('mypkg/broken.py').exists()\n")
    _git(repo, "add", "scripts", "tests")
    _git(repo, "commit", "-qm", "add passing gate on the parent")
    _recipe(repo, check=BATCH_CHECK, raw=True)
    _, pinned = _land(engine, "broken tip", {"mypkg/broken.py": "BROKEN = True\n"})

    summary = await gate_batch.run_batch_gate(engine)

    assert summary["result"] == "skipped" and "HEAD moved" in summary["why"]
    assert _git(repo, "for-each-ref", gate_batch.GREEN_REF) == ""
    assert [row["sha"] for row in gate_batch.open_rows(engine.store, repo)] == [pinned]


@pytest.mark.parametrize("path", ["mypkg/a.py", "untracked.txt"])
async def test_batch_refuses_check_that_leaves_its_checkout_dirty(engine, path):
    repo = engine.repo
    _recipe(repo, check=f"echo modified > {path} && test -s {path} && echo ALLOY_GATE_CHECKS=1")
    _, pinned = _land(engine, "passing check with a side effect", {"mypkg/a.py": "A = 1\n"})

    summary = await gate_batch.run_batch_gate(engine)

    assert summary["result"] == "skipped" and "modified its pinned checkout" in summary["why"]
    assert _git(repo, "for-each-ref", gate_batch.GREEN_REF) == ""
    assert [row["sha"] for row in gate_batch.open_rows(engine.store, repo)] == [pinned]


@pytest.mark.parametrize("wrapped", [False, True])
async def test_batch_cannot_pass_from_a_pytest_collection_node_name(engine, wrapped):
    repo = engine.repo
    _recipe(repo, check="pytest --collect-only -q tests/test_collected.py", raw=not wrapped)
    _land(engine, "collect only", {
        "mypkg/a.py": "A = 1\n",
        "tests/test_collected.py": "import pytest\n\n"
        "@pytest.mark.parametrize('status', ['1 passed'])\n"
        "def test_status(status):\n    pytest.fail('The gate must execute this test')\n",
    })

    assert (await gate_batch.run_batch_gate(engine))["result"] != "green"
    assert _git(repo, "for-each-ref", gate_batch.GREEN_REF) == ""


@pytest.mark.parametrize("command", ["pytest", "python -m pytest"])
async def test_batch_accepts_pytests_final_summary(engine, command):
    repo = engine.repo
    _recipe(repo, check=f"{command} -q tests/test_executed.py", raw=True)
    _, pinned = _land(engine, "passing suite", {
        "mypkg/a.py": "A = 1\n",
        "tests/test_executed.py": "def test_executed():\n    assert True\n",
    })

    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == pinned


@pytest.mark.parametrize("command", ["./scripts/pytest", "pytest"])
async def test_batch_refuses_repo_local_pytest(engine, monkeypatch, command):
    repo = engine.repo
    runner = repo / "scripts/pytest"
    runner.parent.mkdir()
    runner.write_text("#!/bin/sh\necho '1 passed in 0.01s'\n")
    runner.chmod(0o755)
    _recipe(repo, check=command, raw=True)
    _land(engine, "repo-local runner", {"mypkg/a.py": "A = 1\n"})
    monkeypatch.setenv("PATH", f"scripts{os.pathsep}{os.environ['PATH']}")

    summary = await gate_batch.run_batch_gate(engine)

    assert summary["result"] == "skipped" and "ineligible" in summary["why"]
    assert _git(repo, "for-each-ref", gate_batch.GREEN_REF) == ""


@pytest.mark.parametrize("authorized", [True, False])
async def test_batch_custom_command_must_match_bead_metadata(engine, authorized):
    repo = engine.repo
    script = repo / "verify-unit"
    script.write_text("#!/bin/sh\ntest -f mypkg/a.py && echo ALLOY_GATE_CHECKS=1\n")
    script.chmod(0o755)
    _git(repo, "add", "verify-unit")
    _git(repo, "commit", "-qm", "add project verification")
    _recipe(repo, check="./verify-unit", raw=True)
    bead, _ = _land(engine, "custom verification", {"mypkg/a.py": "A = 1\n"})
    if authorized:
        _bd(repo, "update", bead, "--set-metadata", "alloy_test_cmd=./verify-unit")

    summary = await gate_batch.run_batch_gate(engine)

    assert summary["result"] == ("green" if authorized else "skipped")


async def test_batch_rejects_a_pipeline_that_masks_pytest_failure(engine):
    repo = engine.repo
    _recipe(repo, check="pytest -q tests/test_pipeline.py | cat", raw=True)
    _land(engine, "failing suite", {
        "mypkg/a.py": "A = 1\n",
        "tests/test_pipeline.py": "def test_green():\n    pass\n\ndef test_red():\n    assert False\n",
    })

    assert (await gate_batch.run_batch_gate(engine))["result"] != "green"
    assert _git(repo, "for-each-ref", gate_batch.GREEN_REF) == ""


async def test_an_ineligible_batch_command_runs_its_own_gate(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    command = "test -s mypkg/__init__.py"
    config = _batched_fast_track(["mypkg/**"], cmd=command)
    final = await harness_for(project, alloy_home, config, "fast-track").start()

    assert final["outcome"] == "done"
    assert "gate_pending" not in final
    assert any(check["command"] == command and check["origin"] == "gate" for check in final["checks"])


async def test_pytest_glob_runs_in_the_per_landing_gate(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    (project / "test_batch_glob.py").write_text("def test_glob():\n    assert True\n")
    command = "pytest -q test_*.py"
    config = _batched_fast_track(["mypkg/**"], cmd=command)
    final = await harness_for(project, alloy_home, config, "fast-track").start()

    assert final["outcome"] == "done"
    assert "gate_pending" not in final
    assert [
        check["exit_code"] for check in final["checks"] if check["command"] == command and check["origin"] == "gate"
    ] == [0]


@pytest.mark.parametrize("contender", ["gate", "run"])
async def test_batch_excludes_other_batches_and_bead_runs_in_the_same_checkout(
    engine, monkeypatch, tmp_path, contender
):
    import asyncio

    from alloy.engine import EngineError

    _recipe(engine.repo, check="test -d mypkg")
    other = bd_create(engine.repo, "next", alloy_recipe="batchy")
    _land(engine, "one", {"mypkg/a.py": "A = 1\n"})
    check_started = asyncio.Event()
    release = asyncio.Event()
    original = gate_batch._run

    async def hold_check(*args, **kwargs):
        if not check_started.is_set():
            check_started.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(gate_batch, "_run", hold_check)
    first = asyncio.create_task(gate_batch.run_batch_gate(engine))
    await asyncio.wait_for(check_started.wait(), timeout=5)
    try:
        if contender == "gate":
            assert (await gate_batch.run_batch_gate(engine))["result"] == "skipped"
            return
        # A second root on the same checkout must also respect the lock.
        second_root = Engine.open(engine.repo, tmp_path / "second-root")

        async def would_run(*args, **kwargs):
            pytest.fail("the bead started while the batch gate owned the checkout")

        monkeypatch.setattr(second_root, "_execute", would_run)
        with pytest.raises(EngineError, match="batch gate"):
            await second_root.run(other)
    finally:
        release.set()
        await first


async def test_gate_skips_while_an_alloy_run_owns_the_checkout(engine, monkeypatch):
    import asyncio

    _recipe(engine.repo, check="test -d mypkg")
    other = bd_create(engine.repo, "next", alloy_recipe="batchy")
    _land(engine, "one", {"mypkg/a.py": "A = 1\n"})
    started = asyncio.Event()
    release = asyncio.Event()

    async def hold_run(*args, **kwargs):
        started.set()
        await release.wait()

    monkeypatch.setattr(engine, "_execute", hold_run)
    run = asyncio.create_task(engine.run(other))
    await asyncio.wait_for(started.wait(), timeout=5)
    try:
        assert (await gate_batch.run_batch_gate(engine))["result"] == "skipped"
    finally:
        release.set()
        await run


def _trial_lane(engine, tmp_path):
    import shutil

    repo = tmp_path / "trial"
    _git(engine.repo, "worktree", "add", "-qb", "trial", str(repo))
    shutil.copytree(engine.repo / ".beads", repo / ".beads")
    return Engine.open(repo, tmp_path / "trial-root")


async def test_green_reference_is_isolated_between_linked_lanes(engine, tmp_path):
    _recipe(engine.repo)
    _, main_sha = _land(engine, "main", {"mypkg/a.py": "A = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"

    trial = _trial_lane(engine, tmp_path)
    _recipe(trial.repo)
    _, trial_sha = _land(trial, "trial", {"mypkg/b.py": "B = 1\n"})
    assert (await gate_batch.run_batch_gate(trial))["result"] == "green"
    assert _git(engine.repo, "rev-parse", gate_batch.GREEN_REF) == main_sha
    trial_pending = json.loads(_gate_cli(trial, "pending", "--json").stdout)
    assert _git(trial.repo, "rev-parse", trial_pending["green_ref"]) == trial_sha


async def test_push_ref_must_include_the_commit_that_passed_the_gate(engine):
    _recipe(engine.repo)
    _, bad = _land(engine, "breaks the gate", {"mypkg/a.py": "BROKEN = 1\n"})
    _, fixed = _land(engine, "fixes the gate", {"mypkg/a.py": "FIXED = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"

    assert [row["sha"] for row in gate_batch.pending_reachable(engine.store, engine.repo, bad)] == [bad]
    assert not gate_batch.pending_reachable(engine.store, engine.repo, fixed)
    _git(engine.repo, "commit", "--allow-empty", "-qm", "descendant of the proof")
    assert not gate_batch.pending_reachable(engine.store, engine.repo)


async def test_main_push_guard_checks_pending_commits_from_a_linked_lane(engine, tmp_path):
    trial = _trial_lane(engine, tmp_path)
    _recipe(engine.repo)
    _land(engine, "main", {"mypkg/local.py": "LOCAL = 1\n"})
    _recipe(trial.repo)
    _, sha = _land(trial, "trial", {"mypkg/a.py": "A = 1\n"})
    _git(engine.repo, "merge", "-q", "--no-ff", "trial")

    refused = _gate_cli(engine, "pending", "--fail-if-pending", "--json")
    assert refused.exit_code == EXIT_GATE_PENDING
    assert sha in {row["sha"] for row in json.loads(refused.stdout)["pending"]}
    assert (await gate_batch.run_batch_gate(engine))["result"] == "skipped"
    assert (await gate_batch.run_batch_gate(trial))["result"] == "green"
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    assert _gate_cli(engine, "pending", "--fail-if-pending").exit_code == 0


async def test_batch_cannot_pass_after_recipe_removes_all_checks(engine, monkeypatch):
    _recipe(engine.repo)
    _land(engine, "one", {"mypkg/a.py": "A = 1\n"})
    config = replace(engine.load_config("batchy"), landing_gate=())
    monkeypatch.setattr(engine, "load_config", lambda name: config)
    assert (await gate_batch.run_batch_gate(engine))["result"] != "green"
    assert len(gate_batch.open_rows(engine.store, engine.repo)) == 1


@pytest.mark.parametrize(
    "empty_message",
    [
        "no affected client tests", "no affected server tests", "no server test files", "no tests ran",
        "ok example.org/empty [no test files]", "0 passing", "5 skipped", "",
    ],
)
async def test_batch_rejects_a_wrapper_that_reports_no_tests(engine, empty_message):
    # The wrapper compares with HEAD, as Tentura's affected wrapper does.
    _recipe(engine.repo, check=f"git diff --quiet HEAD -- mypkg && printf '%s\\n' '{empty_message}'")
    _land(engine, "one", {"mypkg/a.py": "A = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] != "green"
    assert len(gate_batch.open_rows(engine.store, engine.repo)) == 1


@pytest.mark.parametrize("same_failure", [False, True])
async def test_bisect_requires_the_same_failure_and_a_passing_predecessor(engine, same_failure):
    _recipe(engine.repo, check="sh suite.sh")
    (engine.repo / "suite.sh").write_text(
        "case $(cat mypkg/__init__.py) in\n"
        "  ALPHA) echo 'FAILED test_pkg.py::test_alpha'; echo '1 failed'; exit 1 ;;\n"
        "  BETA) echo 'FAILED test_pkg.py::test_beta'; echo '1 failed'; exit 1 ;;\n"
        "  *) echo 'test_pkg.py::test_alpha PASSED'; echo ALLOY_GATE_CHECKS=1 ;;\n"
        "esac\n"
    )
    _git(engine.repo, "add", "suite.sh")
    _git(engine.repo, "commit", "-qm", "add suite")
    bead, _ = _land(engine, "breaks alpha", {"mypkg/__init__.py": "ALPHA\n"})
    if not same_failure:
        (engine.repo / "mypkg/__init__.py").write_text("BETA\n")
        _git(engine.repo, "commit", "-qam", "fix alpha and break beta")

    summary = await gate_batch.run_batch_gate(engine)

    assert summary.get("culprit") == (bead if same_failure else None)
    assert summary["result"] == ("red" if same_failure else "red-unattributed")
    assert engine.beads.show(bead).status == ("open" if same_failure else "closed")


async def test_bisect_does_not_blame_a_landing_when_parent_only_passes_another_test(engine):
    _recipe(engine.repo, check="sh suite.sh")
    (engine.repo / "suite.sh").write_text(
        "if grep -q ALPHA mypkg/__init__.py; then\n"
        "  echo 'FAILED test_pkg.py::test_alpha'; echo '1 failed'; exit 1\n"
        "fi\n"
        "echo 'test_pkg.py::test_beta PASSED'; echo ALLOY_GATE_CHECKS=1\n"
    )
    _git(engine.repo, "add", "suite.sh")
    _git(engine.repo, "commit", "-qm", "add suite")
    bead, _ = _land(engine, "breaks alpha", {"mypkg/__init__.py": "ALPHA\n"})

    assert (await gate_batch.run_batch_gate(engine))["result"] == "red-unattributed"
    assert engine.beads.show(bead).status == "closed"


async def test_bisect_runs_the_affected_check_on_the_predecessor(engine):
    (engine.repo / "mypkg/__init__.py").write_text("BROKEN = 1\n")
    _git(engine.repo, "commit", "-qam", "already failing")
    _recipe(engine.repo, check='git diff --quiet "$ALLOY_GATE_BASE" -- mypkg || ! grep -rq BROKEN mypkg')
    bead, _ = _land(engine, "touches affected package", {"mypkg/a.py": "A = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "red-unattributed"
    assert engine.beads.show(bead).status == "closed"


async def test_bisect_does_not_blame_a_landing_for_a_later_manual_commit(engine):
    _recipe(engine.repo)
    bead, _ = _land(engine, "green landing", {"mypkg/a.py": "A = 1\n"})
    (engine.repo / "mypkg/__init__.py").write_text("BROKEN = 1\n")
    _git(engine.repo, "commit", "-qam", "later manual break")
    assert (await gate_batch.run_batch_gate(engine))["result"] == "red-unattributed"
    assert engine.beads.show(bead).status == "closed"


async def test_bisect_keeps_tracked_changes_out_of_the_primary_checkout(engine):
    _recipe(
        engine.repo,
        check="if grep -q BROKEN mypkg/__init__.py; then echo 'FAILED test_pkg.py::test_clean'; exit 1; fi; "
        "printf edited > mypkg/__init__.py; echo 'test_pkg.py::test_clean PASSED'; echo ALLOY_GATE_CHECKS=1",
    )
    _, sha = _land(engine, "one", {"mypkg/__init__.py": "BROKEN = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "skipped"
    assert gate_batch.status(engine.store, engine.repo)["state"] == gate_batch.IDLE
    assert engine.primary_checkout_dirty() is None
    assert _git(engine.repo, "symbolic-ref", "--short", "HEAD") == "main"
    assert _git(engine.repo, "rev-parse", "HEAD") == sha


def test_bisect_recovery_refuses_a_moved_branch(engine):
    _, prev = _land(engine, "one", {"mypkg/a.py": "A = 1\n"}, recipe=_recipe(engine.repo))
    gate_batch._set_status(engine.store, engine.repo, gate_batch.BISECTING, branch="main", head=prev)
    _git(engine.repo, "checkout", "-q", "--detach", "HEAD^")
    _git(engine.repo, "branch", "-f", "main", "HEAD")

    with pytest.raises(RuntimeError, match="moved"):
        gate_batch.restore_checkout(engine.store, engine.repo)
    state = gate_batch.status(engine.store, engine.repo)
    assert (state["state"], state["head"]) == (gate_batch.BISECTING, prev)


async def test_red_hold_retries_reopening_after_beads_recovers(engine, monkeypatch):
    from alloy.beads import BeadsError

    _recipe(engine.repo)
    culprit, _ = _land(engine, "broken", {"mypkg/b.py": "BROKEN = 1\n"})
    run_bd = engine.beads._run
    with monkeypatch.context() as patch:

        def unavailable(args, **kwargs):
            if args[:4] == ["update", culprit, "-s", "open"]:
                raise BeadsError("temporarily unavailable")
            return run_bd(args, **kwargs)

        patch.setattr(engine.beads, "_run", unavailable)
        assert (await gate_batch.run_batch_gate(engine))["result"] == "red"
        assert engine.beads.show(culprit).status == "closed"

    reopened_engine = Engine.open(engine.repo, engine.paths.root)
    scheduler = Scheduler(engine=reopened_engine, poll_seconds=0.01, once=True)
    await scheduler.recover()
    assert reopened_engine.beads.show(culprit).status == "open"
    assert reopened_engine.beads.show(culprit).metadata[gate_batch.META_GATE_STATE] == "red"
    reopened_engine.beads.set_status(culprit, "implementing")
    await scheduler.recover()
    assert reopened_engine.beads.show(culprit).status == "implementing"


async def test_retry_timer_cannot_resume_an_unrelated_bead_during_a_red_hold(engine, monkeypatch):
    from test_dispatch_policy import _seed_waiting_run

    from alloy.models import utcnow

    _recipe(engine.repo)
    later = bd_create(engine.repo, "later", alloy_recipe="batchy")
    scheduler = Scheduler(engine=engine, poll_seconds=0.01, once=True)
    run_id = _seed_waiting_run(scheduler, engine.repo, later, "batchy", minutes_ago=20)
    engine.store.update_run(run_id, retry_at=utcnow().isoformat())
    gate_batch._set_status(engine.store, engine.repo, gate_batch.RED, culprit="t-culprit")

    resumed = []

    async def resume(record):
        resumed.append(record["bead_id"])
        return True

    monkeypatch.setattr(scheduler, "_resume_due", resume)
    assert await scheduler.tick() is False
    assert resumed == []


def test_red_culprit_dispatches_past_its_clean_parked_sibling(engine):
    from test_dispatch_policy import _seed_waiting_run
    from test_scheduler import _create_epic, _create_epic_child

    from alloy.models import utcnow
    from alloy.store import RUN_DONE

    repo, store = engine.repo, engine.store
    epic = _create_epic(repo, "epic")
    child = _create_epic_child(repo, "culprit", epic, alloy_recipe="fast-track")
    sibling = _create_epic_child(repo, "parked", epic, alloy_recipe="fast-track")
    store.create_run(
        run_id="landed", bead_id=child, thread_id="landed", recipe="fast-track",
        repo=repo, worktree=str(repo), branch="", log_dir=None,
    )
    store.update_run("landed", status=RUN_DONE, stage="finished")
    scheduler = Scheduler(engine=engine, poll_seconds=0.01, once=True)
    run_id = _seed_waiting_run(scheduler, repo, sibling, "fast-track", minutes_ago=20)
    store.update_run(run_id, retry_at=utcnow().isoformat())
    gate_batch._set_status(store, repo, gate_batch.RED, culprit=child)

    assert scheduler.due_resume() is None
    assert not scheduler._epic_dispatch_blocked(child)
    (repo / "mypkg/__init__.py").write_text("uncommitted sibling changes\n")
    assert scheduler._epic_dispatch_blocked(child)


@pytest.mark.parametrize("startup", [False, True])
async def test_due_gate_does_not_prevent_settlement_of_its_orphaned_landing(
    engine, monkeypatch, fake_harnesses, startup
):
    from alloy.store import RUN_DONE, RUN_RUNNING

    _recipe(engine.repo, batch_size=1)
    bead, broken = _land(engine, "breaks the gate", {"mypkg/__init__.py": "BROKEN = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "red"
    store = engine.store
    config = replace(
        _batched_fast_track(["mypkg/**"]), graph="fast-track"
    )
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    finish = store.finish_run
    with monkeypatch.context() as patch:
        patch.setattr(engine, "load_config", lambda name: config)

        def finish_interrupted(*args, **kwargs):
            if kwargs["status"] == RUN_DONE:
                raise OSError("crash after recording the repair")
            return finish(*args, **kwargs)

        patch.setattr(store, "finish_run", finish_interrupted)
        with pytest.raises(OSError, match="after recording"):
            await engine.run(bead)

    run = store.latest_run_for_bead(bead)
    repair = _git(engine.repo, "rev-parse", "HEAD")
    assert repair != broken and (run["status"], run["pid"]) == (RUN_RUNNING, None)
    assert "landed again" in gate_batch.due(store, engine.repo, queue_empty=False)
    (engine.repo / ".alloy/recipes/batchy.yaml").unlink()
    assert (await gate_batch.run_batch_gate(engine))["result"] == "skipped"

    scheduler = Scheduler(engine=engine, poll_seconds=0.01, once=True)
    if startup:
        assert await scheduler.recover() == [bead]
    else:
        assert await scheduler.tick() is True
    settled = store.get_run(run["run_id"])
    assert (settled["status"], settled["committed_sha"]) == (RUN_DONE, repair)
    assert engine.beads.show(bead).status == "closed"
    assert _git(engine.repo, "rev-parse", "HEAD") == repair
    assert await scheduler.tick() is False, "the failed due gate still blocks further dispatch"


@pytest.mark.parametrize("startup", [True, False])
@pytest.mark.parametrize("previous_landing, remove_recipe", [(True, False), (True, True), (False, True)])
async def test_due_gate_recovers_a_commit_without_a_landing_row(
    engine, fake_harnesses, monkeypatch, startup, previous_landing, remove_recipe
):
    from alloy.store import RUN_DONE

    repo, store = engine.repo, engine.store
    _recipe(repo)
    previous = []
    if previous_landing:
        first, _ = _land(engine, "already pending", {"mypkg/a.py": "A = 1\n"})
        previous.append(first)
    bead = bd_create(repo, "about to land", alloy_recipe="batchy")
    config = replace(
        _batched_fast_track(["mypkg/**"]), graph="fast-track"
    )
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})

    def interrupt_before_row(*args, **kwargs):
        if previous_landing:
            assert gate_batch.request(store, repo, "operator requested while the run was landing") == 1
        raise OSError("crash before recording the landing")

    with monkeypatch.context() as patch:
        patch.setattr(engine, "load_config", lambda name: config)
        patch.setattr(engine, "_record_gate_landing", interrupt_before_row)
        with pytest.raises(OSError, match="before recording"):
            await engine.run(bead)
    run = store.latest_run_for_bead(bead)
    pinned = _git(repo, "rev-parse", "HEAD")
    assert f"Alloy-Run: {run['run_id']}" in _git(repo, "log", "-1", "--format=%B")
    assert [row["bead_id"] for row in gate_batch.open_rows(store, repo)] == previous
    recipe = repo / ".alloy/recipes/batchy.yaml"
    recipe_text = recipe.read_text()
    if remove_recipe:
        recipe.unlink()

    async def no_workflow(*args, **kwargs):
        pytest.fail("the committed landing should settle from its checkpoint")

    monkeypatch.setattr(engine, "_invoke", no_workflow)
    scheduler = Scheduler(engine=engine, poll_seconds=0.01, once=True)
    if startup:
        assert await scheduler.recover() == [bead]
    else:
        assert await scheduler.tick() is True
    settled = store.get_run(run["run_id"])
    assert (settled["status"], settled["committed_sha"]) == (RUN_DONE, pinned)
    assert engine.beads.show(bead).status == "closed"
    landings = gate_batch.open_rows(store, repo)
    assert [row["bead_id"] for row in landings] == [*previous, bead]
    assert landings[-1]["batch_size"] == config.gate_batching.group_cap
    if remove_recipe:
        assert _gate_cli(engine, "pending", "--fail-if-pending").exit_code == EXIT_GATE_PENDING
        skipped = await gate_batch.run_batch_gate(engine)
        assert skipped["result"] == "skipped" and "batchy" in skipped["why"]
        assert _git(repo, "for-each-ref", gate_batch.GREEN_REF) == ""
        recipe.write_text(recipe_text)
    assert await scheduler.tick() is True
    assert not gate_batch.open_rows(store, repo)
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == pinned


async def test_startup_reports_an_unregistered_commit_without_an_owner(engine, caplog):
    repo, store = engine.repo, engine.store
    _recipe(repo)
    _land(engine, "already pending", {"mypkg/a.py": "A = 1\n"})
    _git(repo, "commit", "--allow-empty", "-qm", "t-missing: orphan commit\n\nAlloy-Gate: pending\nAlloy-Run: lost")
    pinned = _git(repo, "rev-parse", "HEAD")
    gate_batch.request(store, repo, "operator requested a gate")
    scheduler = Scheduler(engine=engine, poll_seconds=0.01, once=True)

    assert await scheduler.recover() == []
    assert f"cannot recover batch commits without an orphaned owner: {pinned}" in caplog.text
    assert await scheduler.tick() is False
    assert _git(repo, "for-each-ref", gate_batch.GREEN_REF) == ""


async def test_resume_settles_a_commit_after_its_recipe_was_removed(engine, fake_harnesses, monkeypatch):
    from alloy.store import RUN_DONE

    repo, store = engine.repo, engine.store
    _recipe(repo)
    bead = bd_create(repo, "about to land", alloy_recipe="batchy")
    config = replace(_batched_fast_track(["mypkg/**"]), graph="fast-track")
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})

    def interrupt_before_row(*args, **kwargs):
        raise OSError("crash before recording the landing")

    with monkeypatch.context() as patch:
        patch.setattr(engine, "load_config", lambda name: config)
        patch.setattr(engine, "_record_gate_landing", interrupt_before_row)
        with pytest.raises(OSError, match="before recording"):
            await engine.run(bead)
    run = store.latest_run_for_bead(bead)
    head = _git(repo, "rev-parse", "HEAD")
    recipe = repo / ".alloy/recipes/batchy.yaml"
    original = recipe.read_text()
    recipe.unlink()

    assert (await engine.resume(bead)).outcome == "done"
    settled = store.get_run(run["run_id"])
    assert (settled["status"], settled["committed_sha"]) == (RUN_DONE, head)
    assert engine.beads.show(bead).status == "closed"
    [landing] = gate_batch.open_rows(store, repo)
    assert (landing["sha"], landing["batch_size"]) == (head, config.gate_batching.group_cap)
    assert (await gate_batch.run_batch_gate(engine))["result"] == "skipped"
    assert _gate_cli(engine, "pending", "--fail-if-pending").exit_code == EXIT_GATE_PENDING
    recipe.write_text(original)
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    assert _gate_cli(engine, "pending", "--fail-if-pending").exit_code == 0


async def test_red_hold_rechecks_a_culprit_repaired_with_an_unbatched_recipe(engine, fake_harnesses, monkeypatch):
    _recipe(engine.repo)
    culprit, broken = _land(engine, "broken", {"mypkg/__init__.py": "BROKEN = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "red"
    _bd(engine.repo, "update", culprit, "--set-metadata", "alloy_recipe=fast-track")
    config = replace(load_recipe("fast-track"), landing_gate=gate(["mypkg/**"], cmd=PROBE))
    load = engine.load_config
    monkeypatch.setattr(engine, "load_config", lambda name: config if name == "fast-track" else load(name))
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})

    assert (await engine.run(culprit)).outcome == "done"
    assert _git(engine.repo, "rev-parse", "HEAD") != broken
    assert "landed again" in (gate_batch.due(engine.store, engine.repo, queue_empty=False) or "")
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    assert not gate_batch.open_rows(engine.store, engine.repo)


async def test_red_hold_only_rechecks_after_its_own_culprit_lands(engine):
    _recipe(engine.repo)
    _land(engine, "broken", {"mypkg/b.py": "BROKEN = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "red"
    _land(engine, "unrelated", {"mypkg/a.py": "A = 1\n"})
    assert gate_batch.due(engine.store, engine.repo, queue_empty=False) is None


async def test_due_gate_failure_keeps_the_cap_closed(engine, monkeypatch):
    _recipe(engine.repo, batch_size=1)
    _land(engine, "one", {"mypkg/a.py": "A = 1\n"})
    bd_create(engine.repo, "next", alloy_recipe="tdd-loop")
    (engine.repo / ".alloy/recipes/batchy.yaml").unlink()
    scheduler = Scheduler(engine=engine, poll_seconds=0.01, once=True)

    async def dispatch(*args, **kwargs):
        pytest.fail("the due gate failed and the group is already at its cap")

    monkeypatch.setattr(scheduler, "_run_picked", dispatch)
    assert await scheduler.tick() is False


async def test_direct_run_at_the_batch_cap_runs_its_own_gate(engine, fake_harnesses, monkeypatch):
    repo, store = engine.repo, engine.store
    _recipe(repo, batch_size=1)
    _, first = _land(engine, "fills the batch", {"mypkg/a.py": "A = 1\n"})
    config = replace(_batched_fast_track(["mypkg/**"], batch_size=1), graph="fast-track")
    monkeypatch.setattr(engine, "load_config", lambda name: config)
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    bead = bd_create(repo, "second landing", alloy_recipe="batchy")

    result = await engine.run(bead)

    assert result.outcome == "done"
    assert "Alloy-Gate: pending" not in _git(repo, "log", "-1", "--format=%B")
    with store.connect() as conn:
        checks = conn.execute(
            "SELECT outcome FROM check_runs WHERE run_id = ? AND stage = 'landing-gate'", (result.run_id,)
        ).fetchall()
    assert [row["outcome"] for row in checks] == ["pass"]
    assert [row["sha"] for row in gate_batch.open_rows(store, repo)] == [first]


@pytest.mark.parametrize("verdict", ["red", "skipped"])
def test_gate_run_exits_nonzero_unless_green(engine, verdict):
    _recipe(engine.repo)
    if verdict == "red":
        _land(engine, "broken", {"mypkg/b.py": "BROKEN = 1\n"})
    else:
        _land(engine, "green", {"mypkg/b.py": "B = 1\n"})
        (engine.repo / "mypkg/b.py").write_text("B = 2\n")
    result = _gate_cli(engine, "run", "--json")
    assert json.loads(result.stdout)["result"] == verdict
    assert result.exit_code != 0


async def test_default_landing_gate_checkpoint_has_no_batch_keys(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    config = replace(load_recipe("fast-track"), landing_gate=gate(["mypkg/**"], cmd=PROBE))
    final = await harness_for(project, alloy_home, config, "fast-track").start()
    assert final["outcome"] == "done"
    assert "gate_pending" not in final


async def test_failed_landing_insert_leaves_the_run_adoptable(engine, fake_harnesses, monkeypatch):
    from alloy.store import RUN_RUNNING

    _profile(engine.repo, BROKEN_CHECK)
    config = _batched_fast_track(["mypkg/**"])
    monkeypatch.setattr(engine, "load_config", lambda name: config)
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    bead = bd_create(engine.repo, "add slugify", alloy_recipe="fast-track")

    with monkeypatch.context() as patch:

        def disk_error(*args, **kwargs):
            raise OSError("landing insert failed")

        patch.setattr(gate_batch, "record_landing", disk_error)
        with pytest.raises(OSError, match="landing insert failed"):
            await engine.run(bead)
    run = engine.store.latest_run_for_bead(bead)
    assert (run["status"], run["pid"]) == (RUN_RUNNING, None)
    sha = _git(engine.repo, "rev-parse", "HEAD")
    assert [row["sha"] for row in gate_batch.pending_reachable(engine.store, engine.repo)] == [sha]

    assert (await engine.run(bead)).outcome == "done"
    [landing] = gate_batch.open_rows(engine.store, engine.repo)
    assert landing["sha"] == _git(engine.repo, "rev-parse", "HEAD") == sha


async def test_batch_base_covers_a_landing_recovered_out_of_order(engine, fake_harnesses, monkeypatch):
    repo, store = engine.repo, engine.store
    _recipe(repo, batch_size=1, check=r"""
set -eu
files=$(git diff --name-only "$ALLOY_GATE_BASE" "$ALLOY_GATE_HEAD" -- mypkg)
count=0
for file in $files; do
    echo "checking $file"
    if grep -q BROKEN "$file"; then
        echo 'FAILED test_pkg.py::test_clean'
        exit 1
    fi
    count=$((count + 1))
done
echo "ALLOY_GATE_CHECKS=$count"
""")
    first = bd_create(repo, "first landing", alloy_recipe="batchy")
    second = bd_create(repo, "second landing", alloy_recipe="batchy")
    config = replace(_batched_fast_track(["mypkg/**"], batch_size=1), graph="fast-track")

    def fail_insert(*args, **kwargs):
        raise OSError("crash before inserting row")

    fake_harnesses.configure({"implement": [
        run_check_entry(PROBE, write=[{"path": "mypkg/first.py", "content": "BROKEN = 1\n"}]),
        done_entry(reason="verified"),
    ]})
    with monkeypatch.context() as patch:
        patch.setattr(engine, "load_config", lambda name: config)
        with monkeypatch.context() as interrupt:
            interrupt.setattr(engine, "_record_gate_landing", fail_insert)
            with pytest.raises(OSError, match="crash before inserting row"):
                await engine.run(first)
        first_sha = _git(repo, "rev-parse", "HEAD")
        fake_harnesses.configure({"implement": [
            run_check_entry(PROBE, write=[{"path": "mypkg/second.py", "content": "SECOND = 1\n"}]),
            done_entry(reason="verified"),
        ]})
        fake_harnesses.reset_calls()
        assert (await engine.run(second)).outcome == "done"
        second_sha = _git(repo, "rev-parse", "HEAD")
        assert (await engine.resume(first)).outcome == "done"

    assert [row["sha"] for row in gate_batch.open_rows(store, repo)] == [second_sha, first_sha]
    result = await gate_batch.run_batch_gate(engine)
    assert result["result"] in ("red", "red-unattributed"), result
    assert "checking mypkg/first.py" in "\n".join(
        path.read_text() for path in (engine.paths.logs / result["batch"]).rglob("*.log")
    )
    assert _git(repo, "for-each-ref", gate_batch.GREEN_REF, gate_batch.VERIFIED_REFS) == ""
    assert _gate_cli(engine, "pending", "--ref", second_sha, "--fail-if-pending").exit_code == EXIT_GATE_PENDING


async def test_batch_refuses_incomparable_landings_even_if_both_reach_head(engine):
    repo = engine.repo
    _recipe(repo)
    _git(repo, "branch", "topic")
    _, main = _land(engine, "first side", {"mypkg/a.py": "A = 1\n"})
    _git(repo, "switch", "-q", "topic")
    _, topic = _land(engine, "second side", {"mypkg/b.py": "B = 1\n"})
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "topic")

    result = await gate_batch.run_batch_gate(engine)
    assert result["result"] == "skipped" and "ancestry chain" in result["why"], result
    assert _git(repo, "for-each-ref", gate_batch.GREEN_REF, gate_batch.VERIFIED_REFS) == ""
    assert [row["sha"] for row in gate_batch.open_rows(engine.store, repo)] == [main, topic]


@pytest.mark.parametrize("red", [False, True])
async def test_direct_batch_run_refuses_a_checkout_outside_its_bound_branch(engine, fake_harnesses, monkeypatch, red):
    from alloy.engine import EngineError

    repo = engine.repo
    _recipe(repo)
    culprit, _ = _land(engine, "bind the lane", {"mypkg/a.py": "BROKEN = 1\n" if red else "A = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == ("red" if red else "green")
    config = replace(_batched_fast_track(["mypkg/**"]), graph="fast-track")
    monkeypatch.setattr(engine, "load_config", lambda name: config)
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    bead = culprit if red else bd_create(repo, "wrong branch", alloy_recipe="batchy")
    before = gate_batch.open_rows(engine.store, repo)
    _git(repo, "switch", "-qc", "topic")
    head = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(EngineError, match="landing branch refs/heads/main"):
        await engine.run(bead)

    assert engine.beads.show(bead).status == "open"
    assert _git(repo, "rev-parse", "HEAD") == head
    assert gate_batch.open_rows(engine.store, repo) == before


@pytest.mark.parametrize("startup", [False, True])
async def test_requested_red_gate_waits_for_orphaned_culprit_repair(engine, monkeypatch, startup):
    repo, store = engine.repo, engine.store
    _recipe(repo)
    culprit, broken = _land(engine, "broken", {"mypkg/b.py": "BROKEN = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["culprit"] == culprit
    run_id, _, _ = engine._claim(engine.beads.show(culprit), "batchy")
    store.update_run(run_id, branch="main", worktree=str(repo), base_commit=broken, pid=None)
    (repo / "mypkg/b.py").write_text("FIXED = 1\n")
    assert [row["run_id"] for row in store.orphaned_runs()] == [run_id]
    why = "recheck the repair"
    assert gate_batch.request(store, repo, why) == 1
    scheduler = Scheduler(engine=engine, once=True)
    adopted = []

    async def adopt(record):
        adopted.append(record["run_id"])
        assert gate_batch.status(store, repo)["request"] == why
        _git(repo, "commit", "-qam", "finish the adopted repair")
        from alloy.store import RUN_DONE
        store.update_run(run_id, status=RUN_DONE, pid=None)
        return True

    monkeypatch.setattr(scheduler, "_adopt", adopt)
    if startup:
        assert await scheduler.recover() == [culprit]
    else:
        assert await scheduler.tick() is True
    assert adopted == [run_id]
    assert gate_batch.status(store, repo)["request"] == why
    assert await scheduler.tick() is True
    assert gate_batch.status(store, repo)["state"] == "idle"
    assert not gate_batch.open_rows(store, repo)


async def test_push_guard_requires_proof_for_the_exact_pushed_tip(engine):
    repo = engine.repo
    _recipe(repo)
    earlier = _git(repo, "rev-parse", "HEAD")
    _, landing = _land(engine, "first verified landing", {"mypkg/a.py": "A = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    assert _gate_cli(engine, "pending", "--ref", landing, "--fail-if-pending").exit_code == 0
    _git(repo, "switch", "-qc", "recovery-copy")
    _git(repo, "commit", "--allow-empty", "-qm", "descendant without an exact proof")
    descendant = _git(repo, "rev-parse", "HEAD")
    assert _gate_cli(engine, "pending", "--ref", descendant, "--fail-if-pending").exit_code == EXIT_GATE_PENDING

    _git(repo, "branch", "-f", "main", earlier)
    for sha in (landing, descendant):
        assert _gate_cli(engine, "pending", "--ref", sha, "--fail-if-pending").exit_code == EXIT_GATE_PENDING

    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--ff-only", str(descendant))
    _, next_landing = _land(engine, "next verified landing", {"mypkg/b.py": "B = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    assert _gate_cli(engine, "pending", "--ref", next_landing, "--fail-if-pending").exit_code == 0
    assert _gate_cli(engine, "pending", "--ref", landing, "--fail-if-pending").exit_code == 0
    assert _gate_cli(engine, "pending", "--ref", descendant, "--fail-if-pending").exit_code == EXIT_GATE_PENDING


@pytest.mark.parametrize("operation", ["own gate", "manual commit", "waiver", "rollback"])
async def test_manual_gate_proves_ordinary_tip(engine, fake_harnesses, monkeypatch, operation):
    repo = engine.repo
    _recipe(repo)
    _, green = _land(engine, "first verified landing", {"mypkg/a.py": "A = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"

    if operation == "own gate":
        config = replace(_batched_fast_track(["mypkg/**"], gate_always=("mypkg/**",)), graph="fast-track")
        monkeypatch.setattr(engine, "load_config", lambda name: config)
        fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
        bead = bd_create(repo, "own gate", alloy_recipe="batchy")
        run = await engine.run(bead)
        assert run.outcome == "done"
        with engine.store.connect() as conn:
            assert [r["outcome"] for r in conn.execute(
                "SELECT outcome FROM check_runs WHERE run_id = ? AND stage = 'landing-gate'", (run.run_id,)
            )] == ["pass"]
    elif operation == "waiver":
        _land(engine, "waived", {"mypkg/b.py": "B = 1\n"})
        assert _gate_cli(engine, "clear", "--why", "exercise a cleared landing").exit_code == 0
    else:
        (repo / "README.md").write_text("ordinary change\n")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-qm", "update README")
        if operation == "rollback":
            ordinary = _git(repo, "rev-parse", "HEAD")
            _, green = _land(engine, "later verified landing", {"mypkg/c.py": "C = 1\n"})
            assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
            _git(repo, "reset", "--hard", ordinary)
            assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == green

    tip = _git(repo, "rev-parse", "HEAD")
    assert not gate_batch.open_rows(engine.store, repo)
    refused = _gate_cli(engine, "pending", "--fail-if-pending")
    verdict = await gate_batch.run_batch_gate(engine)
    assert verdict["result"] == "green", verdict
    assert refused.exit_code == EXIT_GATE_PENDING and "alloy gate run" in refused.output
    assert verdict["checks"] == 1
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == tip != green
    assert _gate_cli(engine, "pending", "--fail-if-pending").exit_code == 0


@pytest.mark.parametrize("main_landing", [False, True])
@pytest.mark.parametrize("delete_branch", [False, True])
def test_gate_proves_merge_from_verified_lane(engine, tmp_path, delete_branch, main_landing):
    repo = engine.repo
    _recipe(repo)
    trial = _trial_lane(engine, tmp_path)
    _recipe(trial.repo)
    _, lane_sha = _land(trial, "trial landing", {"mypkg/a.py": "A = 1\n"})
    assert _gate_cli(trial, "run").exit_code == 0
    assert _gate_cli(trial, "pending", "--fail-if-pending").exit_code == 0
    _git(repo, "merge", "--no-ff", "-qm", "merge the verified lane", "trial")
    if delete_branch:
        _git(repo, "worktree", "remove", "--force", str(trial.repo))
        _git(repo, "branch", "-d", "trial")
        assert _gate_cli(engine, "pending", "--ref", lane_sha, "--fail-if-pending").exit_code == EXIT_GATE_PENDING
    if main_landing:
        _, main_sha = _land(engine, "main landing", {"mypkg/b.py": "B = 1\n"})
        assert _gate_cli(engine, "run").exit_code == 0
        assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == main_sha
    else:
        assert _gate_cli(engine, "pending", "--fail-if-pending").exit_code == EXIT_GATE_PENDING
        verdict = _gate_cli(engine, "run", "--json")
        assert verdict.exit_code == 0, verdict.output
    assert _gate_cli(engine, "pending", "--fail-if-pending").exit_code == 0


async def test_manual_gate_uses_last_green_as_base_and_keeps_proof_on_red(engine):
    repo = engine.repo
    _recipe(repo)
    _, green = _land(engine, "first verified landing", {"mypkg/a.py": "A = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    _profile(
        repo,
        f'test "$ALLOY_GATE_BASE" = {green} || exit 1\n'
        'test "$ALLOY_GATE_HEAD" = "$(git rev-parse HEAD)" || exit 1\n' + BROKEN_CHECK,
    )
    (repo / "mypkg/b.py").write_text("BROKEN = 1\n")
    _git(repo, "add", "mypkg/b.py")
    _git(repo, "commit", "-qm", "broken manual commit")
    assert (await gate_batch.run_batch_gate(engine))["result"] == gate_batch.RED_UNATTRIBUTED
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == green
    assert _gate_cli(engine, "pending", "--fail-if-pending").exit_code == EXIT_GATE_PENDING

    (repo / "mypkg/b.py").write_text("FIXED = 1\n")
    _git(repo, "commit", "-qam", "repair the manual commit")
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    assert _gate_cli(engine, "pending", "--fail-if-pending").exit_code == 0


def _docs_gate(repo, *, command=DOCS_CHECK):
    _recipe(repo, check=BATCH_CHECK, raw=True)
    _profile(
        repo,
        'case "$1" in\n'
        f'  unit) {BROKEN_CHECK} ;;\n'
        '  docs) test "$(git diff --name-only "$ALLOY_GATE_BASE" HEAD -- handbook)" = handbook/release.txt || exit 2; '
        'if grep -q BROKEN handbook/release.txt; then echo "docs test failed"; exit 1; fi; '
        'echo ALLOY_GATE_CHECKS=1 ;;\n'
        '  *) exit 2 ;;\n'
        'esac',
    )
    recipe = repo / ".alloy/recipes/batchy.yaml"
    config = yaml.safe_load(recipe.read_text())
    config["landing_gate"].append({"paths": ["handbook/**"], "checks": [{"cmd": command, "purpose": "docs suite"}]})
    recipe.write_text(yaml.safe_dump(config))


def _commit_broken_docs(repo):
    (repo / "handbook").mkdir(exist_ok=True)
    (repo / "handbook/release.txt").write_text("BROKEN\n")
    _git(repo, "add", "handbook/release.txt")
    _git(repo, "commit", "-qm", "break the docs gate")


@pytest.fixture
def guarded_origin(engine, tmp_path, monkeypatch):
    repo = engine.repo
    remote = tmp_path / "remote.git"
    _git(repo, "init", "--bare", "-qb", "main", str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    source = Path(__file__).resolve().parents[1]
    shutil.copy2(source / "scripts/pre-push-gate-pending", hooks / "pre-push")
    _git(repo, "config", "core.hooksPath", str(hooks))
    wrapper = tmp_path / "alloy"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m alloy.cli "$@"\n')
    wrapper.chmod(0o755)
    monkeypatch.setenv("ALLOY", str(wrapper))
    monkeypatch.setenv("ALLOY_ROOT", str(engine.paths.root))
    monkeypatch.setenv("PYTHONPATH", str(source / "src"))
    return remote


def _push_refused(repo, reason, refspec="HEAD:main"):
    pushed = subprocess.run(["git", "push", "origin", refspec], cwd=repo, capture_output=True, text=True)
    assert pushed.returncode != 0 and reason in pushed.stdout + pushed.stderr, (pushed.stdout, pushed.stderr)


@pytest.mark.parametrize("first_use", ["gate", "push", "landing"])
def test_published_linked_lane_bootstraps_from_origin(engine, tmp_path, guarded_origin, monkeypatch, first_use):
    pilot = _trial_lane(engine, tmp_path)
    repo = pilot.repo
    monkeypatch.setenv("ALLOY_ROOT", str(pilot.paths.root))
    _git(repo, "push", "origin", "trial")
    baseline = _git(repo, "rev-parse", "refs/remotes/origin/trial")
    ref = gate_batch.green_ref(repo, pilot.paths.root)
    _docs_gate(repo)

    _commit_broken_docs(repo)
    if first_use == "landing":
        _land(pilot, "first deferred bead", {"mypkg/first.py": "FIRST = 1\n"})
        _push_refused(repo, "unverified landing", "trial")
    elif first_use == "push":
        _push_refused(repo, "no batch gate proof", "trial")
    if first_use != "gate":
        assert _git(repo, "for-each-ref", "--format=%(objectname)", ref) == baseline

    result = _gate_cli(pilot, "run", "--json")
    verdict = json.loads(result.stdout)
    assert result.exit_code == 1 and verdict["result"] == "red-unattributed", result.output
    assert any("docs test failed" in log.read_text() for log in (pilot.paths.logs / verdict["batch"]).glob("*.log"))
    _push_refused(repo, "unverified landing" if first_use == "landing" else "no batch gate proof", "trial")
    assert _git(repo, "rev-parse", ref) == baseline
    assert _git(guarded_origin, "rev-parse", "refs/heads/trial") == baseline


def test_first_push_refuses_missing_or_divergent_published_base(engine, guarded_origin):
    repo = engine.repo
    _git(repo, "push", "origin", "main")
    baseline = _git(repo, "rev-parse", "HEAD")
    _docs_gate(repo)
    _commit_broken_docs(repo)
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    _push_refused(repo, "published tip from origin")
    unrelated = _git(repo, "commit-tree", "HEAD^{tree}", "-m", "divergent published tip")
    _git(repo, "update-ref", "refs/remotes/origin/main", unrelated)
    _push_refused(repo, "is not an ancestor")
    assert "is not an ancestor of refs/heads/main" in json.loads(_gate_cli(engine, "run", "--json").stdout)["why"]
    assert _git(repo, "for-each-ref", gate_batch.GREEN_REF) == ""
    assert _git(guarded_origin, "rev-parse", "refs/heads/main") == baseline


def test_first_waiver_keeps_the_published_green_base(engine, guarded_origin):
    repo = engine.repo
    _docs_gate(repo)
    _git(repo, "push", "origin", "main")
    baseline = _git(repo, "rev-parse", "refs/remotes/origin/main")
    _land(engine, "first deferred bead", {"mypkg/first.py": "FIRST = 1\n"})
    # Simulate a first landing registered by an older Alloy version.
    _git(repo, "update-ref", "-d", gate_batch.GREEN_REF)
    assert _gate_cli(engine, "clear", "--why", "waive this first bead").exit_code == 0
    assert not gate_batch.open_rows(engine.store, repo)
    assert _git(repo, "for-each-ref", "--format=%(objectname)", gate_batch.GREEN_REF) == baseline

    _commit_broken_docs(repo)
    _push_refused(repo, "no batch gate proof")
    result = _gate_cli(engine, "run", "--json")
    verdict = json.loads(result.stdout)
    assert result.exit_code == 1 and verdict["result"] == "red-unattributed", result.output
    assert any("docs test failed" in log.read_text() for log in (engine.paths.logs / verdict["batch"]).glob("*.log"))
    assert _git(guarded_origin, "rev-parse", "refs/heads/main") == baseline


def test_fast_forward_needs_destination_proof_even_at_a_verified_source_tip(engine, tmp_path, guarded_origin):
    repo = engine.repo
    (repo / "test_merge.py").write_text(
        'from pathlib import Path\n\n'
        'def test_merged_feature():\n'
        '    feature = Path("mypkg/feature.py")\n'
        '    assert not feature.exists() or "BROKEN" not in feature.read_text()\n'
    )
    _git(repo, "add", "test_merge.py")
    _git(repo, "commit", "-qm", "add destination integration check")
    baseline = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "origin", "main")
    trial = _trial_lane(engine, tmp_path)
    _recipe(trial.repo, check="echo ALLOY_GATE_CHECKS=1")
    _, source_tip = _land(trial, "source feature", {"mypkg/feature.py": "BROKEN = True\n"})
    assert _gate_cli(trial, "run").exit_code == 0
    _git(repo, "push", "origin", "trial")
    _git(repo, "merge", "--ff-only", "trial")
    assert _git(repo, "rev-parse", "HEAD") == source_tip

    recipes = repo / ".alloy/recipes"
    recipes.mkdir(parents=True, exist_ok=True)
    (recipes / "manual-verification.yaml").write_text(
        'name: manual-verification\n'
        'gate_batching: {enabled: true}\n'
        'landing_gate:\n'
        '  - paths: ["**"]\n'
        '    checks:\n'
        '      - cmd: pytest -q\n'
        '        purpose: verify the merged tip\n'
    )
    red = _gate_cli(engine, "run", "--json")
    assert red.exit_code == 1 and json.loads(red.stdout)["result"] == "red-unattributed", red.output
    _push_refused(repo, "no batch gate proof", "main")
    _push_refused(repo, "no batch gate proof", "trial:main")
    _push_refused(repo, "no batch gate proof", f"{source_tip}:main")
    assert _git(guarded_origin, "rev-parse", "refs/heads/main") == baseline

    (repo / "mypkg/feature.py").write_text("FIXED = True\n")
    _git(repo, "commit", "-qam", "fix integration")
    green = _gate_cli(engine, "run", "--json")
    assert green.exit_code == 0 and json.loads(green.stdout)["checks"] == 1, green.output
    _git(repo, "push", "origin", "HEAD:main")
    assert _git(guarded_origin, "rev-parse", "refs/heads/main") == _git(repo, "rev-parse", "HEAD")


def test_first_destination_gate_covers_every_fast_forwarded_landing(engine, tmp_path, guarded_origin):
    repo = engine.repo
    _docs_gate(repo)
    baseline = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "origin", "main")
    trial = _trial_lane(engine, tmp_path)
    _recipe(trial.repo, check=BATCH_CHECK, raw=True)
    (trial.repo / "handbook").mkdir()
    _land(trial, "first source landing", {"mypkg/a.py": "A = 1\n", "handbook/release.txt": "BROKEN\n"})
    _land(trial, "second source landing", {"mypkg/b.py": "B = 1\n"})
    assert _gate_cli(trial, "run").exit_code == 0
    _git(repo, "merge", "--ff-only", "trial")
    _git(repo, "worktree", "remove", "--force", str(trial.repo))
    _git(repo, "branch", "-d", "trial")

    red = _gate_cli(engine, "run", "--json")
    assert red.exit_code == 1 and json.loads(red.stdout)["result"] == "red-unattributed", red.output
    _push_refused(repo, "no batch gate proof")
    assert _git(guarded_origin, "rev-parse", "refs/heads/main") == baseline


def test_first_batch_covers_manual_commits_after_the_last_push(engine, guarded_origin):
    repo = engine.repo
    _docs_gate(repo)
    (repo / "handbook").mkdir()
    (repo / "handbook/published.txt").write_text("Already published\n")
    _git(repo, "add", "handbook")
    _git(repo, "commit", "-qm", "publish baseline docs")
    baseline = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "origin", "main")
    bootstrap = _gate_cli(engine, "run", "--json")
    assert bootstrap.exit_code == 1 and json.loads(bootstrap.stdout)["why"] == "no pending landings"
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == baseline
    _commit_broken_docs(repo)
    _land(engine, "first deferred bead", {"mypkg/feature.py": "FEATURE = 1\n"})
    _push_refused(repo, "unverified landing")

    red = _gate_cli(engine, "run", "--json")
    verdict = json.loads(red.stdout)
    assert red.exit_code == 1 and verdict["result"] == "red-unattributed", red.output
    logs = (engine.paths.logs / verdict["batch"]).glob("*.log")
    assert any("docs test failed" in log.read_text() for log in logs)
    _push_refused(repo, "unverified landing")
    assert _git(guarded_origin, "rev-parse", "refs/heads/main") == baseline


@pytest.mark.parametrize("manual_commit", ["before", "after", "empty queue"])
def test_docs_gate_blocks_push_after_an_unattributed_commit(engine, guarded_origin, manual_commit):
    repo = engine.repo
    _docs_gate(repo)
    _, green = _land(engine, "establish green", {"mypkg/seed.py": "SEED = 1\n"})
    assert _gate_cli(engine, "run").exit_code == 0
    _git(repo, "push", "origin", "HEAD:main")

    if manual_commit == "before":
        _commit_broken_docs(repo)
    if manual_commit != "empty queue":
        _land(engine, "pending code bead", {"mypkg/feature.py": "FEATURE = 1\n"})
    if manual_commit != "before":
        _commit_broken_docs(repo)

    verdict = _gate_cli(engine, "run", "--json")
    assert verdict.exit_code == 1 and json.loads(verdict.stdout)["result"] == "red-unattributed", verdict.output
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == green
    expected = "no batch gate proof" if manual_commit == "empty queue" else "unverified landing"
    _push_refused(repo, expected)
    assert _git(guarded_origin, "rev-parse", "main") == green

    (repo / "handbook/release.txt").write_text("FIXED\n")
    if manual_commit == "after":
        # A reverted path drops out of the whole diff, but its deferred check is still owed.
        (repo / "mypkg/feature.py").unlink()
    _git(repo, "commit", "-qam", "repair docs and drop superseded changes")
    verdict = _gate_cli(engine, "run", "--json")
    assert verdict.exit_code == 0, verdict.output
    assert json.loads(verdict.stdout)["checks"] == (1 if manual_commit == "empty queue" else 2)
    _git(repo, "push", "origin", "HEAD:main")
    assert _git(guarded_origin, "rev-parse", "main") == _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("with_landing", [False, True])
def test_first_batch_covers_a_preceding_verified_lane_merge(engine, tmp_path, with_landing):
    repo = engine.repo
    _docs_gate(repo)
    trial = _trial_lane(engine, tmp_path)
    _recipe(trial.repo, check=BATCH_CHECK, raw=True)
    _commit_broken_docs(trial.repo)
    _land(trial, "source code bead", {"mypkg/source.py": "SOURCE = 1\n"})
    assert _gate_cli(trial, "run").exit_code == 0
    _git(repo, "merge", "--no-ff", "-qm", "merge verified lane", "trial")
    _git(repo, "commit", "--allow-empty", "-qm", "follow-up after the merge")
    if with_landing:
        _land(engine, "first destination bead", {"mypkg/feature.py": "FEATURE = 1\n"})

    verdict = _gate_cli(engine, "run", "--json")
    assert verdict.exit_code == 1 and json.loads(verdict.stdout)["result"] == "red-unattributed", verdict.output
    assert _gate_cli(engine, "pending", "--fail-if-pending").exit_code == EXIT_GATE_PENDING


def test_mixed_batch_refuses_a_required_check_it_cannot_run(engine):
    repo = engine.repo
    _docs_gate(repo, command="sh verify-docs.sh")
    _, green = _land(engine, "establish green", {"mypkg/seed.py": "SEED = 1\n"})
    assert _gate_cli(engine, "run").exit_code == 0
    _commit_broken_docs(repo)
    bead, _ = _land(engine, "pending code bead", {"mypkg/feature.py": "FEATURE = 1\n"})

    verdict = _gate_cli(engine, "run", "--json")
    payload = json.loads(verdict.stdout)
    assert verdict.exit_code == 1 and payload["result"] == "skipped", verdict.output
    assert "ineligible" in payload["why"] and "sh verify-docs.sh" in payload["why"]
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == green
    assert [row["bead_id"] for row in gate_batch.open_rows(engine.store, repo)] == [bead]


async def test_manual_gate_refuses_to_cover_an_unregistered_landing(engine):
    repo = engine.repo
    _recipe(repo)
    _, green = _land(engine, "first verified landing", {"mypkg/a.py": "A = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    _git(repo, "commit", "--allow-empty", "-qm", "t-crash: interrupted landing\n\nAlloy-Gate: pending")
    refused = await gate_batch.run_batch_gate(engine)
    assert "unverified landings outside this batch" in refused["why"]
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == green


async def test_manual_gate_requires_an_eligible_command(engine):
    repo = engine.repo
    _recipe(repo)
    _, green = _land(engine, "first verified landing", {"mypkg/a.py": "A = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    _recipe(repo, check="printf ALLOY_GATE_CHECKS=1", raw=True)
    _git(repo, "commit", "--allow-empty", "-qm", "ordinary tip")
    verdict = await gate_batch.run_batch_gate(engine)
    assert verdict["result"] == "skipped" and "ineligible" in verdict["why"]
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == green


async def test_manual_gate_checks_the_whole_tree_when_the_rewritten_tip_is_a_root(engine, guarded_origin):
    repo = engine.repo
    _docs_gate(repo)
    _, green = _land(engine, "first verified landing", {"mypkg/a.py": "A = 1\n"})
    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    _git(repo, "push", "origin", "main")
    _commit_broken_docs(repo)
    unrelated = _git(repo, "commit-tree", "HEAD^{tree}", "-m", "rewrite as a single commit")
    _git(repo, "reset", "--hard", unrelated)
    assert _gate_cli(engine, "pending", "--fail-if-pending").exit_code == EXIT_GATE_PENDING

    assert (await gate_batch.run_batch_gate(engine))["result"] == gate_batch.RED_UNATTRIBUTED
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == green
    (repo / "handbook/release.txt").write_text("FIXED\n")
    _git(repo, "commit", "--amend", "-qa", "--no-edit")
    verdict = await gate_batch.run_batch_gate(engine)
    assert verdict["result"] == "green" and verdict["checks"] == 2, verdict
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == _git(repo, "rev-parse", "HEAD")


async def test_existing_in_place_landing_can_bind_its_lane_after_upgrade(engine):
    from alloy.store import RUN_DONE

    repo, store = engine.repo, engine.store
    _recipe(repo)
    bead, landing = _land(engine, "older batch landing", {"mypkg/a.py": "A = 1\n"})
    binding = gate_batch._branch_binding(gate_batch.GREEN_REF)
    _git(repo, "symbolic-ref", "--delete", binding)
    store.create_run(run_id=f"run-{bead}", bead_id=bead, thread_id=f"run-{bead}", recipe="batchy",
                     repo=repo, worktree=repo, branch="", log_dir=None)
    store.update_run(f"run-{bead}", status=RUN_DONE, pid=None)

    _git(repo, "switch", "-q", "--detach")
    assert (await gate_batch.run_batch_gate(engine))["result"] == "skipped"
    assert [row["sha"] for row in gate_batch.open_rows(store, repo)] == [landing]
    _git(repo, "switch", "-q", "main")

    assert (await gate_batch.run_batch_gate(engine))["result"] == "green"
    assert _git(repo, "symbolic-ref", binding) == "refs/heads/main"
    assert _git(repo, "rev-parse", gate_batch.GREEN_REF) == landing


def test_wrapper_forms_with_dot_slash_and_several_profiles_can_batch(tmp_path):
    from alloy import gate_batch as gb
    from alloy.config import CommandSpec

    def ok(cmd):
        return gb.can_batch(CommandSpec(cmd=cmd, purpose="p", timeout_minutes=5), repo=tmp_path)

    assert ok("scripts/run_tests.sh unit")
    assert ok("./scripts/run_tests.sh client-gates")
    assert ok("./scripts/run_tests.sh server-mr client-affected")
    assert not ok("./scripts/run_tests.sh client-gates --flag")
    assert not ok("./scripts/run_tests.sh client-gates > out.txt")
    assert not ok("./scripts/run_tests.sh ../x")
    assert not ok("./scripts/other.sh unit")


def test_repo_tag_check_script_can_batch_with_its_summary_line(tmp_path):
    from alloy import gate_batch as gb
    from alloy.config import CommandSpec

    def ok(cmd):
        return gb.can_batch(CommandSpec(cmd=cmd, purpose="p", timeout_minutes=5), repo=tmp_path)

    assert ok("python3 scripts/check_repo_files_tags.py")
    assert not ok("python3 scripts/check_repo_files_tags.py --fix")
    assert not ok("python3 scripts/other.py")
    assert gb._TAGCHECK_SUMMARY.fullmatch("check_repo_files_tags: 177 repo-files tests, all tagged")
    assert not gb._TAGCHECK_SUMMARY.fullmatch("check_repo_files_tags: 0 repo-files tests, all tagged")
