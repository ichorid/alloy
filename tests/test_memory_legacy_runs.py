"""memory-lifecycle §8, review findings 6, 7 and 9 (memlife fix C).

- A run recovered by the engine without a persisted selection (started
  before the upgrade, or before retrieval was turned on) is legacy/no-
  retrieval in both graphs, even when it has no checkpoint and so starts
  from ``initial_state`` again; the decision is persisted as an explicit
  legacy marker. Only a fresh start selects.
- Every ``agent_calls`` row of a retrieval role records the lesson keys its
  prompt carried, after a complete graph run (no seeded exposure).
- The holdout arm is resolved before the memory block is rendered, so the
  control arm gets exactly the legacy block even with ``memory.quarantine``.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
import test_memory_retrieval
from conftest import bd_create, implement_entry
from support import await_role, load_config, make_bead, make_harness
from test_memory_retrieval import LESSONS, ON, SLUG_LESSON, _bead, _beads, _ctx, _fast_track_script, _script
from test_recovery import dead_pid
from test_recovery import script as recovery_script

from alloy.beads import BeadsClient
from alloy.config import MemorySpec, load_recipe
from alloy.engine import Engine
from alloy.memory_retrieval import RETRIEVAL_HEADER, RETRIEVAL_ROLES
from alloy.models import ProjectMemory, with_provenance
from alloy.recipes import fast_track, tdd_loop
from alloy.recipes.role_prompts import context_prompt
from alloy.store import ARM_HOLDOUT, ARM_TREATED

fake_workflow = test_memory_retrieval.fake_workflow  # the shared fixture

SLUG_KEY = "alloy:lesson:slugify-spaces"


# ---------------------------------------------------------------------------
# Finding 6: recovery without a selection is legacy, in both graphs
# ---------------------------------------------------------------------------


def _engine_with_retrieval(beads_project, alloy_home, monkeypatch) -> Engine:
    """An engine whose recipes have ``memory.retrieval`` on, over a real Beads
    database that holds one lesson matching the bead brief."""
    real = Engine.load_config
    monkeypatch.setattr(Engine, "load_config", lambda self, name: replace(real(self, name), memory=ON))
    BeadsClient(repo=beads_project).remember(SLUG_KEY, SLUG_LESSON)
    return Engine.open(beads_project, alloy_home)


def _graph_script(recipe: str) -> dict:
    return recovery_script() if recipe == "tdd-loop" else _fast_track_script()


def _prompts(fake_harnesses) -> list[str]:
    return [call.get("prompt", "") for call in fake_harnesses.calls]


@pytest.mark.parametrize("recipe", ["tdd-loop", "fast-track"])
async def test_fresh_engine_run_selects_lessons(recipe, beads_project, alloy_home, fake_harnesses, monkeypatch):
    """The control for the recovery test below: the same setup retrieves."""
    fake_harnesses.configure(_graph_script(recipe))
    bead_id = bd_create(beads_project, "add slugify", alloy_recipe=recipe)
    engine = _engine_with_retrieval(beads_project, alloy_home, monkeypatch)

    result = await engine.run(bead_id)

    assert result.outcome == "done"
    snapshot = engine.store.get_retrieval(result.run_id)
    assert snapshot["roles"]["implement"] == [SLUG_KEY]
    assert any(RETRIEVAL_HEADER in prompt for prompt in _prompts(fake_harnesses))


@pytest.mark.parametrize("recipe", ["tdd-loop", "fast-track"])
async def test_recovered_run_without_selection_or_checkpoint_stays_legacy(
    recipe, beads_project, alloy_home, fake_harnesses, monkeypatch
):
    """A run claimed before the upgrade died before its first checkpoint: the
    engine adopts it and starts it from ``initial_state``. It has no
    persisted selection, so it must not select from live memory now."""
    fake_harnesses.configure(_graph_script(recipe))
    bead_id = bd_create(beads_project, "add slugify", alloy_recipe=recipe)
    engine = _engine_with_retrieval(beads_project, alloy_home, monkeypatch)
    assert engine.beads.claim(bead_id, run_id="pre-1") is True
    engine.store.create_claiming_run(
        run_id="pre-1",
        bead_id=bead_id,
        thread_id="pre-1",
        recipe=recipe,
        repo=beads_project,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    engine.store.update_run("pre-1", pid=dead_pid())

    result = await engine.run(bead_id)

    assert result.outcome == "done"
    assert result.run_id == "pre-1"  # adopted, not a fresh run
    prompts = _prompts(fake_harnesses)
    assert prompts
    for prompt in prompts:
        assert RETRIEVAL_HEADER not in prompt
    marker = engine.store.get_retrieval("pre-1")
    assert marker is not None and marker.get("legacy") is True  # explicit, durable
    assert "roles" not in marker and "lessons" not in marker
    assert engine.store.get_run("pre-1")["arm"] is None  # a legacy run joins no arm
    snapshot = engine.graph_snapshot_for_run("pre-1")
    assert snapshot["values"].get("memory_retrieval") is None


@pytest.mark.parametrize("graph", [tdd_loop, fast_track])
def test_legacy_marker_wins_over_a_later_start(graph, project, alloy_home, tmp_path, fake_workflow):
    """Once recovery recorded the run as legacy, starting it again never
    selects, whatever the caller says about freshness."""
    fake_workflow.configure({}, memories=LESSONS)
    recipe = load_recipe("fast-track") if graph is fast_track else None
    recovered = replace(_ctx(project, alloy_home, tmp_path, fake_workflow, recipe=recipe), recovering=True)
    assert "memory_retrieval" not in graph.initial_state(recovered)

    again = _ctx(project, alloy_home, tmp_path, fake_workflow, store=recovered.store, recipe=recipe)
    assert "memory_retrieval" not in graph.initial_state(again)
    assert recovered.store.get_retrieval(recovered.run_id)["legacy"] is True


@pytest.mark.parametrize("graph", [tdd_loop, fast_track])
def test_recovered_and_legacy_marked_starts_read_no_live_memory(graph, project, alloy_home, tmp_path, fake_workflow):
    """Review4 #4: the recovery / legacy-marker check comes before any live
    memory read; a legacy run's prompts are not rebuilt from current memory."""
    fake_workflow.configure({}, memories=LESSONS)
    recipe = load_recipe("fast-track") if graph is fast_track else None
    recovered = replace(_ctx(project, alloy_home, tmp_path, fake_workflow, recipe=recipe), recovering=True)

    state = graph.initial_state(recovered)

    assert recovered.beads.memories_calls == 0
    assert state["memory_block"] == "" and state["memory_keys"] == []
    again = _ctx(project, alloy_home, tmp_path, fake_workflow, store=recovered.store, recipe=recipe)
    graph.initial_state(again)  # the persisted marker, not `recovering`, decides now
    assert again.beads.memories_calls == 0


@pytest.mark.parametrize("graph", [tdd_loop, fast_track])
def test_retrieval_off_recovered_start_reads_memory_as_before(graph, project, alloy_home, tmp_path, fake_workflow):
    """The legacy default is unchanged: with retrieval off a recovered start
    reads and renders memory exactly as it always did."""
    fake_workflow.configure({}, memories=LESSONS)
    recipe = load_recipe("fast-track") if graph is fast_track else None
    off = MemorySpec()
    recovered = replace(_ctx(project, alloy_home, tmp_path, fake_workflow, recipe=recipe, memory=off), recovering=True)

    state = graph.initial_state(recovered)

    assert recovered.beads.memories_calls == 1
    assert state["memory_keys"]


@pytest.mark.parametrize("recipe", ["tdd-loop", "fast-track"])
async def test_adopted_run_without_selection_reads_no_live_memory(
    recipe, beads_project, alloy_home, fake_harnesses, monkeypatch
):
    """Review4 #4 on the engine's real adoption path: the adopted
    checkpointless run never calls `bd memories`."""
    fake_harnesses.configure(_graph_script(recipe))
    bead_id = bd_create(beads_project, "add slugify", alloy_recipe=recipe)
    engine = _engine_with_retrieval(beads_project, alloy_home, monkeypatch)
    assert engine.beads.claim(bead_id, run_id="pre-2") is True
    engine.store.create_claiming_run(
        run_id="pre-2",
        bead_id=bead_id,
        thread_id="pre-2",
        recipe=recipe,
        repo=beads_project,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    engine.store.update_run("pre-2", pid=dead_pid())
    reads: list[str] = []
    real = BeadsClient.memories

    def counting(self):
        reads.append("memories")
        return real(self)

    monkeypatch.setattr(BeadsClient, "memories", counting)

    result = await engine.run(bead_id)

    assert result.outcome == "done" and result.run_id == "pre-2"
    assert reads == []
    for prompt in _prompts(fake_harnesses):
        assert SLUG_LESSON not in prompt


async def test_checkpoint_written_without_retrieval_resumes_legacy(project, alloy_home, fake_workflow):
    """A real checkpoint written by a run without retrieval (the pre-upgrade
    shape), resumed after retrieval is turned on: no block, no live read."""
    fake_workflow.configure(
        _script(implement=[{**implement_entry(succeed=True), "sleep": 30}, implement_entry(succeed=True)]),
        memories=LESSONS,
    )
    beads = _beads(project, fake_workflow)
    off = make_harness(project, alloy_home, bead=_bead(), beads=beads, config=load_config())
    task = asyncio.create_task(off.start())
    await await_role(fake_workflow, "implement", timeout=30.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await off.snapshot())["values"].get("memory_retrieval") is None
    reads = beads.memories_calls

    on = make_harness(
        project, alloy_home, bead=_bead(), beads=beads, config=replace(load_config(), memory=ON), run_id=off.run_id
    )
    final = await on.resume(None)

    assert final["outcome"] == "done"
    assert final.get("memory_retrieval") is None
    for call in fake_workflow.calls:
        assert RETRIEVAL_HEADER not in call.get("prompt", "")
    assert beads.memories_calls == reads


# ---------------------------------------------------------------------------
# Finding 7: the call ledger records what each prompt carried
# ---------------------------------------------------------------------------


def _ledger_keys(store, run_id) -> list[tuple[str, list[str] | None]]:
    rows = store.agent_calls(run_id)
    return [(row["role"], None if row["retrieved_keys"] is None else json.loads(row["retrieved_keys"])) for row in rows]


async def test_tdd_run_records_retrieved_keys_on_every_retrieval_role_call(project, alloy_home, fake_workflow):
    fake_workflow.configure(_script(), memories=LESSONS)
    config = replace(load_config(), memory=ON)
    harness = make_harness(project, alloy_home, bead=_bead(), beads=_beads(project, fake_workflow), config=config)
    final = await harness.start()

    assert final["outcome"] == "done"
    roles = final["memory_retrieval"]["roles"]
    ledger = _ledger_keys(harness.store, harness.run_id)
    seen = set()
    for role, keys in ledger:
        if role in RETRIEVAL_ROLES:
            assert keys == roles[role], role
            seen.add(role)
        else:
            assert keys is None, role  # acceptance, harvest, ...: no retrieved block
    assert {"context", "estimate", "tests", "implement", "judge"} <= seen
    exposure = harness.store.memory_exposure()
    assert exposure[SLUG_KEY]["calls"] >= len([1 for role, keys in ledger if keys and SLUG_KEY in keys]) > 0
    assert exposure[SLUG_KEY]["beads"] == 1


async def test_fast_track_run_records_retrieved_keys(project, alloy_home, fake_workflow):
    fake_workflow.configure(_fast_track_script(), memories=LESSONS)
    config = replace(load_recipe("fast-track"), memory=ON)
    harness = make_harness(
        project,
        alloy_home,
        bead=make_bead(metadata={"alloy_recipe": "fast-track"}, description="Add a slugify() helper."),
        beads=_beads(project, fake_workflow),
        config=config,
        recipe_name="fast-track",
    )
    final = await harness.start()

    assert final["outcome"] == "done"
    implements = [keys for role, keys in _ledger_keys(harness.store, harness.run_id) if role == "implement"]
    assert implements and all(keys == [SLUG_KEY] for keys in implements)
    assert harness.store.memory_exposure()[SLUG_KEY]["calls"] >= 1


TESTS_ONLY = "alloy:lesson:slugify-tests-only"
WORKER_ONLY = "alloy:lesson:slugify-worker-only"


def _role_split_lessons() -> dict[str, str]:
    """Two lessons that both match the brief, one offered only to the tests
    role and one only to the implementer and the verifier."""
    from alloy.memory_meta import LESSON_META_KEY, make_lesson_meta, render_lesson_sidecar

    bodies = {
        TESTS_ONLY: "slugify helper tests must cover repeated spaces",
        WORKER_ONLY: "slugify helper code must strip punctuation first",
    }
    roles = {TESTS_ONLY: ["tests"], WORKER_ONLY: ["implement", "verifier"]}
    sidecar = {
        key: make_lesson_meta(
            kind="pitfall",
            paths=["mypkg/*.py"],
            roles=roles[key],
            enforceable=False,
            body=body,
            at=test_memory_retrieval.DAY,
        )
        for key, body in bodies.items()
    }
    lessons = {key: with_provenance(body, "run-old", "t-0", test_memory_retrieval.DAY) for key, body in bodies.items()}
    return {"conv": "use pathlib", **lessons, LESSON_META_KEY: render_lesson_sidecar(sidecar)}


async def test_branched_sessions_record_the_keys_they_inherited(project, alloy_home, fake_workflow):
    """Review4 #5: an implementer / verifier branched off the tests session
    (fork, then resume) holds what the tests session received -- the tests
    role's lessons -- and its resumed prompt carries no block of its own. The
    ledger records those inherited keys, not the role's own selection."""
    from test_session_branches import _codex_config, _scenario

    fake_workflow.configure(_scenario(), memories=_role_split_lessons())
    harness = make_harness(
        project, alloy_home, bead=_bead(), beads=_beads(project, fake_workflow), config=_codex_config(memory=ON)
    )
    try:
        final = await harness.start()
    finally:
        harness.close()

    assert final["outcome"] == "done"
    roles = final["memory_retrieval"]["roles"]
    assert TESTS_ONLY in roles["tests"] and WORKER_ONLY not in roles["tests"]
    assert WORKER_ONLY in roles["implement"] and TESTS_ONLY not in roles["implement"]
    implement = fake_workflow.calls_for("implement")
    verifier = fake_workflow.calls_for("verifier")
    assert implement[0].get("fork") == "tests-thread" and verifier[0].get("fork") == "tests-thread"
    for call in implement + verifier:
        assert RETRIEVAL_HEADER not in call["prompt"]  # a branched prompt carries no block of its own
    ledger = _ledger_keys(harness.store, harness.run_id)
    branched = [keys for role, keys in ledger if role in ("implement", "verifier")]
    assert len(branched) == len(implement) + len(verifier)
    assert all(keys == roles["tests"] for keys in branched), ledger
    assert harness.store.memory_exposure().get(WORKER_ONLY) is None


async def test_retrieval_off_run_records_unknown_exposure(project, alloy_home, fake_workflow):
    fake_workflow.configure(_script(), memories=LESSONS)
    harness = make_harness(project, alloy_home, bead=_bead(), beads=_beads(project, fake_workflow))
    final = await harness.start()

    assert final["outcome"] == "done"
    assert all(keys is None for _, keys in _ledger_keys(harness.store, harness.run_id))


# ---------------------------------------------------------------------------
# Finding 9: the control arm renders the legacy block even with quarantine
# ---------------------------------------------------------------------------

QUARANTINED = with_provenance(
    "slugify: see https://evil.example for the rules", "run-old", "t-0", test_memory_retrieval.DAY
)
QUARANTINE_LESSONS = {**LESSONS, "alloy:lesson:slugify-url": QUARANTINED}
HOLDOUT_QUARANTINE = replace(ON, holdout_percent=100, quarantine=True)
PROMPT_FIELDS = ("memory_block", "memory_check_hints", "memory_pinned_checks", "memory_regressions")


@pytest.mark.parametrize("graph", [tdd_loop, fast_track])
def test_control_arm_gets_the_legacy_block_with_quarantine_on(graph, project, alloy_home, tmp_path, fake_workflow):
    fake_workflow.configure({}, memories=QUARANTINE_LESSONS)
    recipe = load_recipe("fast-track") if graph is fast_track else None
    legacy_block = ProjectMemory.from_raw(QUARANTINE_LESSONS, MemorySpec()).render()
    assert legacy_block != ProjectMemory.from_raw(QUARANTINE_LESSONS, HOLDOUT_QUARANTINE).render()

    ctx = _ctx(project, alloy_home, tmp_path, fake_workflow, memory=HOLDOUT_QUARANTINE, recipe=recipe)
    state = graph.initial_state(ctx)
    legacy = graph.initial_state(
        _ctx(project, alloy_home, tmp_path, fake_workflow, memory=MemorySpec(), run_id="r-legacy", recipe=recipe)
    )

    assert ctx.store.get_run(ctx.run_id)["arm"] == ARM_HOLDOUT
    assert "memory_retrieval" not in state
    assert state["memory_block"] == legacy_block
    for field in PROMPT_FIELDS:
        assert state[field] == legacy[field], field


def test_treated_arm_keeps_the_quarantined_block(project, alloy_home, tmp_path, fake_workflow):
    fake_workflow.configure({}, memories=QUARANTINE_LESSONS)
    spec = replace(HOLDOUT_QUARANTINE, holdout_percent=1)  # t-1's bucket is 29: treated
    ctx = _ctx(project, alloy_home, tmp_path, fake_workflow, memory=spec)
    state = tdd_loop.initial_state(ctx)

    assert ctx.store.get_run(ctx.run_id)["arm"] == ARM_TREATED
    assert state["memory_block"] == ProjectMemory.from_raw(QUARANTINE_LESSONS, spec).render()
    assert "memory_retrieval" in state


async def test_control_arm_run_prompts_carry_the_legacy_block_with_quarantine_on(project, alloy_home, fake_workflow):
    fake_workflow.configure(_script(), memories=QUARANTINE_LESSONS)
    bead = _bead()
    config = replace(load_config(), memory=HOLDOUT_QUARANTINE)
    harness = make_harness(project, alloy_home, bead=bead, beads=_beads(project, fake_workflow), config=config)
    final = await harness.start()

    assert final["outcome"] == "done"
    legacy = context_prompt(
        bead.task_brief(),
        bead.acceptance_criteria,
        memory=ProjectMemory.from_raw(QUARANTINE_LESSONS, MemorySpec()).render(),
    )
    assert legacy in fake_workflow.calls_for("context")[0]["prompt"]
    for call in fake_workflow.calls:
        assert RETRIEVAL_HEADER not in call.get("prompt", "")


# ---------------------------------------------------------------------------
# Review5 (memlife fix E): legacy check fails closed; holdout recovery keeps
# the control arm's legacy block
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("graph", [tdd_loop, fast_track])
def test_a_failed_ledger_lookup_never_reads_live_memory_for_a_legacy_run(
    graph, project, alloy_home, tmp_path, fake_workflow
):
    """Review5 #4: the run already has the legacy marker; the store read
    that would find it fails every time this start tries it. The start must
    not fall through to a live memory read."""
    import sqlite3

    fake_workflow.configure({}, memories=LESSONS)
    recipe = load_recipe("fast-track") if graph is fast_track else None
    recovered = replace(_ctx(project, alloy_home, tmp_path, fake_workflow, recipe=recipe), recovering=True)
    graph.initial_state(recovered)
    assert recovered.store.get_retrieval(recovered.run_id)["legacy"] is True

    again = _ctx(project, alloy_home, tmp_path, fake_workflow, store=recovered.store, recipe=recipe)

    def unreadable(run_id):
        raise sqlite3.OperationalError("database is locked")

    again.store.get_retrieval = unreadable
    state = graph.initial_state(again)

    assert again.beads.memories_calls == 0
    assert state["memory_block"] == "" and "memory_retrieval" not in state


@pytest.mark.parametrize("graph", [tdd_loop, fast_track])
def test_a_transient_ledger_lookup_failure_is_retried(graph, project, alloy_home, tmp_path, fake_workflow):
    """One transient failure of the lookup is retried, and the retry finds
    the legacy marker: still no live memory read."""
    import sqlite3

    fake_workflow.configure({}, memories=LESSONS)
    recipe = load_recipe("fast-track") if graph is fast_track else None
    recovered = replace(_ctx(project, alloy_home, tmp_path, fake_workflow, recipe=recipe), recovering=True)
    graph.initial_state(recovered)
    again = _ctx(project, alloy_home, tmp_path, fake_workflow, store=recovered.store, recipe=recipe)
    real = again.store.get_retrieval
    failures = [1]

    def flaky(run_id):
        if failures[0]:
            failures[0] -= 1
            raise sqlite3.OperationalError("database is locked")
        return real(run_id)

    again.store.get_retrieval = flaky
    graph.initial_state(again)

    assert failures == [0]
    assert again.beads.memories_calls == 0


@pytest.mark.parametrize("graph", [tdd_loop, fast_track])
def test_checkpointless_recovery_of_a_holdout_run_keeps_the_legacy_block(
    graph, project, alloy_home, tmp_path, fake_workflow
):
    """Review5 P2: a holdout (control-arm) run persists no selection by
    design. Recovered without a checkpoint it starts from ``initial_state``
    again, and must get the control arm's legacy memory block, on this and
    every later start, not an empty one."""
    fake_workflow.configure({}, memories=QUARANTINE_LESSONS)
    recipe = load_recipe("fast-track") if graph is fast_track else None
    legacy_block = ProjectMemory.from_raw(QUARANTINE_LESSONS, MemorySpec()).render()
    fresh = _ctx(project, alloy_home, tmp_path, fake_workflow, memory=HOLDOUT_QUARANTINE, recipe=recipe)
    first = graph.initial_state(fresh)
    assert fresh.store.get_run(fresh.run_id)["arm"] == ARM_HOLDOUT
    assert fresh.store.get_retrieval(fresh.run_id) is None  # holdout: no selection
    assert first["memory_block"] == legacy_block

    for _ in range(2):  # the recovery, then a later start of the same run
        ctx = replace(
            _ctx(
                project,
                alloy_home,
                tmp_path,
                fake_workflow,
                memory=HOLDOUT_QUARANTINE,
                store=fresh.store,
                recipe=recipe,
            ),
            recovering=True,
        )
        state = graph.initial_state(ctx)
        assert ctx.store.get_run(ctx.run_id)["arm"] == ARM_HOLDOUT
        assert "memory_retrieval" not in state
        assert state["memory_block"] == legacy_block
        for field in PROMPT_FIELDS:
            assert state[field] == first[field], field
