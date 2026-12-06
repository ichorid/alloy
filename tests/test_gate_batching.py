"""Gate batching (docs/plans/gate-batching.md): opt-in, off by default.

A landing whose own checks are green defers its landing gate and commits with
`Alloy-Gate: pending`; the scheduler runs the gate once per batch, on HEAD of
the primary checkout. A red batch gate is bisected newest first on each
older landing's tree (detached checkout, branch restored), the culprit bead
is reopened, and every other bead is held until a batch gate is green.
`alloy gate pending --fail-if-pending` is the push guard.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace

import pytest
from conftest import bd_create
from test_fast_track import done_entry, run_check_entry
from test_landing_gate import GATE_CMD, GATE_FILE, GREEN_GATED_FAST_TRACK, gate, harness_for
from typer.testing import CliRunner

from alloy import gate_batch
from alloy.cli import EXIT_GATE_PENDING
from alloy.cli import app as cli_app
from alloy.config import BUILTIN_RECIPE_DIR, ConfigError, GateBatchSpec, RecipeConfig, load_recipe
from alloy.engine import Engine
from alloy.scheduler import Scheduler

BUILTIN_TDD_LOOP = BUILTIN_RECIPE_DIR / "tdd-loop.yaml"
BROKEN_CHECK = "! grep -rq BROKEN mypkg"


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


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


def _batched_fast_track(paths, **batching):
    config = load_recipe("fast-track")
    return replace(config, landing_gate=gate(paths), gate_batching=GateBatchSpec(enabled=True, **batching))


async def test_a_batched_landing_skips_its_gate_and_is_marked_pending(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_GATED_FAST_TRACK})
    harness = harness_for(project, alloy_home, _batched_fast_track(["mypkg/**"]), "fast-track")
    final = await harness.start()

    assert final["outcome"] == "done"
    assert all(c["command"] != GATE_CMD for c in final["checks"]), "the gate check (red here) never ran"
    pending = final["gate_pending"]
    assert pending["deferred"] is True and pending["checks"] == [GATE_CMD]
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
    config = _batched_fast_track(["mypkg/**"], gate_always=("mypkg/**",))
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


def _recipe(project, *, check=BROKEN_CHECK, batch_size=3):
    import yaml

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
    assert "batch_size 2" in gate_batch.due(engine.store, engine.repo, queue_empty=False)


async def test_a_green_batch_gate_clears_every_landing_and_moves_the_green_ref(engine):
    _recipe(engine.repo)
    beads = [_land(engine, f"b{i}", {f"mypkg/m{i}.py": f"X = {i}\n"})[0] for i in range(3)]
    head = _git(engine.repo, "rev-parse", "HEAD")

    summary = await gate_batch.run_batch_gate(engine, reason="test")

    assert summary["result"] == "green" and summary["landings"] == beads
    assert gate_batch.open_rows(engine.store, engine.repo) == []
    assert _git(engine.repo, "rev-parse", gate_batch.GREEN_REF) == head
    assert engine.beads.show(beads[0]).metadata[gate_batch.META_GATE] == "green"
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
    assert _git(engine.repo, "symbolic-ref", "--short", "HEAD") == "main", "the bisect checked the branch out again"
    reopened = engine.beads.show(culprit)
    assert reopened.status == "open" and reopened.metadata[gate_batch.META_GATE] == "red"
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


# -- the engine -------------------------------------------------------------------------


async def test_a_batched_run_commits_with_the_trailer_and_records_its_landing(
    beads_project, alloy_home, fake_harnesses, monkeypatch
):
    engine = Engine.open(beads_project, alloy_home)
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
    assert bead.status == "closed" and bead.metadata[gate_batch.META_GATE] == "pending"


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
