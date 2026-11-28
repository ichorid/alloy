"""Memory holdout arm (memory-lifecycle P2.4, alloy-cgf.13).

`memory.holdout_percent` puts a fixed share of beads in the control arm. The
arm is a fixed, versioned, seeded hash of the bead id, assigned once when a
run starts with `memory.retrieval` on, persisted on the run row and kept by a
resume (same row), a reroute (a new row for the same bead) and a remediation
child. The control arm gets exactly the legacy memory block and no retrieved
block.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_memory_retrieval
from conftest import (
    acceptance_entry,
    context_entry,
    critic_entry,
    implement_entry,
    judge_entry,
    synthesize_entry,
    write_tests_entry,
)
from support import load_config, make_bead, make_harness

from alloy.beads import BeadsClient
from alloy.config import MemorySpec, RetrievalSpec, load_recipe
from alloy.memory_holdout import HOLDOUT_HASH_VERSION, holdout_arm, holdout_bucket
from alloy.memory_retrieval import RETRIEVAL_HEADER
from alloy.models import ProjectMemory, with_provenance
from alloy.recipes import fast_track, tdd_loop
from alloy.recipes.role_prompts import context_prompt
from alloy.runners import RunnerRegistry
from alloy.runtime import RunContext
from alloy.store import ARM_HOLDOUT, ARM_TREATED, RUN_CANCELLED, Store

fake_workflow = test_memory_retrieval.fake_workflow  # the shared fixture

ON = replace(MemorySpec(), retrieval=RetrievalSpec(enabled=True))
LESSONS = {
    "conv": "use pathlib",
    "alloy:lesson:slugify-spaces": with_provenance(
        "slugify must lowercase and collapse runs of spaces into one hyphen", "run-old", "t-0", date(2026, 11, 20)
    ),
}
T1_BUCKET = 29
"""`holdout_bucket("t-1")`: held out at a percent of 30 or more, treated below."""


def _spec(percent: int, *, retrieval: bool = True) -> MemorySpec:
    return replace(MemorySpec(), retrieval=RetrievalSpec(enabled=retrieval), holdout_percent=percent)


# ---------------------------------------------------------------------------
# The hash
# ---------------------------------------------------------------------------


def test_bucket_is_a_fixed_versioned_hash_of_the_bead_id():
    assert HOLDOUT_HASH_VERSION == 1
    # pinned: changing the seed or the algorithm must bump the version
    assert holdout_bucket("t-1") == T1_BUCKET
    assert holdout_bucket("alloy-cgf.13") == 42
    assert holdout_bucket("tentura-abc.2") == 9
    assert holdout_bucket("x") == 36
    assert holdout_bucket("t-1", version=1) == T1_BUCKET


def test_unknown_hash_version_is_refused():
    with pytest.raises(ValueError, match="holdout hash version"):
        holdout_bucket("t-1", version=2)


def test_arm_follows_the_percent():
    assert holdout_arm("t-1", 0) is None  # no holdout: nothing assigned (unknown)
    assert holdout_arm("t-1", 100) == ARM_HOLDOUT
    assert holdout_arm("t-1", T1_BUCKET + 1) == ARM_HOLDOUT
    assert holdout_arm("t-1", T1_BUCKET) == ARM_TREATED


def test_arm_share_is_about_the_percent_and_monotonic():
    ids = [f"bead-{n}" for n in range(4000)]
    held = [bead for bead in ids if holdout_arm(bead, 20) == ARM_HOLDOUT]
    assert 0.17 < len(held) / len(ids) < 0.23
    # raising the percent only moves beads into the holdout, never out
    assert all(holdout_arm(bead, 21) == ARM_HOLDOUT for bead in held)


# ---------------------------------------------------------------------------
# Assignment at run start
# ---------------------------------------------------------------------------


def _beads(project: Path, fake_workflow):
    return BeadsClient(repo=project, binary=str(fake_workflow.bindir / "bd"))


def _ctx(project, alloy_home, tmp_path, fake_workflow, *, memory, run_id="r-1", store=None, parent=None, recipe=None):
    config = replace(recipe or load_config(), memory=memory)
    store = store or Store(alloy_home / "alloy.db")
    if store.get_run(run_id) is None:
        store.create_run(
            run_id=run_id,
            bead_id="t-1",
            thread_id=run_id,
            recipe=config.name,
            repo=project,
            worktree=None,
            branch=None,
            log_dir=alloy_home / "logs" / run_id,
            parent_run_id=parent,
        )
    return RunContext(
        bead=make_bead(description="Add a slugify() helper to mypkg/__init__.py."),
        recipe=config,
        run_id=run_id,
        worktree=SimpleNamespace(path=project),
        worktrees=None,
        registry=RunnerRegistry(config.runners, log_dir=tmp_path),
        store=store,
        checkpointer=None,
        log_dir=tmp_path,
        beads=_beads(project, fake_workflow),
    )


def _legacy_block() -> str:
    return ProjectMemory.from_raw(LESSONS, MemorySpec()).render()


def test_control_arm_is_persisted_and_gets_the_legacy_block_only(project, alloy_home, tmp_path, fake_workflow):
    fake_workflow.configure({}, memories=LESSONS)
    store = Store(alloy_home / "alloy.db")
    state = tdd_loop.initial_state(
        _ctx(project, alloy_home, tmp_path, fake_workflow, memory=_spec(T1_BUCKET + 1), store=store)
    )

    assert store.get_run("r-1")["arm"] == ARM_HOLDOUT
    assert "memory_retrieval" not in state
    assert store.get_retrieval("r-1") is None
    assert state["memory_block"] == _legacy_block()


def test_treated_arm_is_persisted_and_retrieves(project, alloy_home, tmp_path, fake_workflow):
    fake_workflow.configure({}, memories=LESSONS)
    store = Store(alloy_home / "alloy.db")
    state = tdd_loop.initial_state(
        _ctx(project, alloy_home, tmp_path, fake_workflow, memory=_spec(T1_BUCKET), store=store)
    )

    assert store.get_run("r-1")["arm"] == ARM_TREATED
    assert "alloy:lesson:slugify-spaces" in state["memory_retrieval"]["lessons"]
    assert state["memory_block"] == _legacy_block()


def test_fast_track_graph_assigns_the_arm_too(project, alloy_home, tmp_path, fake_workflow):
    fake_workflow.configure({}, memories=LESSONS)
    store = Store(alloy_home / "alloy.db")
    ctx = _ctx(
        project, alloy_home, tmp_path, fake_workflow, memory=_spec(100), store=store, recipe=load_recipe("fast-track")
    )
    state = fast_track.initial_state(ctx)

    assert store.get_run("r-1")["arm"] == ARM_HOLDOUT
    assert "memory_retrieval" not in state


@pytest.mark.parametrize(
    "memory",
    [
        _spec(0),  # retrieval on, no holdout: everyone retrieves, arm unknown
        _spec(100, retrieval=False),  # holdout without retrieval: nothing to hold out
        replace(_spec(100), enabled=False),
    ],
)
def test_no_arm_is_assigned_without_a_holdout_of_retrieval(memory, project, alloy_home, tmp_path, fake_workflow):
    fake_workflow.configure({}, memories=LESSONS)
    store = Store(alloy_home / "alloy.db")
    state = tdd_loop.initial_state(_ctx(project, alloy_home, tmp_path, fake_workflow, memory=memory, store=store))

    assert store.get_run("r-1")["arm"] is None
    assert ("memory_retrieval" in state) == (memory.enabled and memory.retrieval.enabled)


def test_resume_keeps_the_arm_when_the_percent_changes(project, alloy_home, tmp_path, fake_workflow):
    fake_workflow.configure({}, memories=LESSONS)
    store = Store(alloy_home / "alloy.db")
    tdd_loop.initial_state(_ctx(project, alloy_home, tmp_path, fake_workflow, memory=_spec(100), store=store))
    # the same run started again (no checkpoint yet) under a recipe that would treat it
    state = tdd_loop.initial_state(_ctx(project, alloy_home, tmp_path, fake_workflow, memory=_spec(1), store=store))

    assert store.get_run("r-1")["arm"] == ARM_HOLDOUT
    assert "memory_retrieval" not in state


@pytest.mark.parametrize("later_percent", [0, 1, T1_BUCKET])
def test_reroute_inherits_the_arm(later_percent, project, alloy_home, tmp_path, fake_workflow):
    fake_workflow.configure({}, memories=LESSONS)
    store = Store(alloy_home / "alloy.db")
    tdd_loop.initial_state(_ctx(project, alloy_home, tmp_path, fake_workflow, memory=_spec(100), store=store))
    store.finish_run("r-1", status=RUN_CANCELLED, outcome="cancelled", reason="rerouted")

    # a reroute claims the bead afresh: a new run row for the same bead
    state = tdd_loop.initial_state(
        _ctx(project, alloy_home, tmp_path, fake_workflow, memory=_spec(later_percent), run_id="r-2", store=store)
    )

    assert store.get_run("r-2")["arm"] == ARM_HOLDOUT
    assert "memory_retrieval" not in state
    assert store.get_retrieval("r-2") is None


def test_treated_arm_survives_a_reroute_into_a_larger_holdout(project, alloy_home, tmp_path, fake_workflow):
    fake_workflow.configure({}, memories=LESSONS)
    store = Store(alloy_home / "alloy.db")
    tdd_loop.initial_state(_ctx(project, alloy_home, tmp_path, fake_workflow, memory=_spec(T1_BUCKET), store=store))
    store.finish_run("r-1", status=RUN_CANCELLED, outcome="cancelled", reason="rerouted")
    state = tdd_loop.initial_state(
        _ctx(project, alloy_home, tmp_path, fake_workflow, memory=_spec(100), run_id="r-2", store=store)
    )

    assert store.get_run("r-2")["arm"] == ARM_TREATED
    assert "memory_retrieval" in state


def test_remediation_child_inherits_the_parent_arm(project, alloy_home, tmp_path, fake_workflow):
    fake_workflow.configure({}, memories=LESSONS)
    store = Store(alloy_home / "alloy.db")
    tdd_loop.initial_state(_ctx(project, alloy_home, tmp_path, fake_workflow, memory=_spec(100), store=store))
    state = tdd_loop.initial_state(
        _ctx(project, alloy_home, tmp_path, fake_workflow, memory=_spec(1), run_id="child", parent="r-1", store=store)
    )

    assert store.get_run("child")["arm"] == ARM_HOLDOUT
    assert "memory_retrieval" not in state


# ---------------------------------------------------------------------------
# Whole run: the control arm's prompts are the legacy prompts
# ---------------------------------------------------------------------------


def _script():
    return {
        "context": context_entry(),
        "tests": write_tests_entry(),
        "implement": [implement_entry(succeed=True)],
        "acceptance": [acceptance_entry("escalate", "let the judge decide")],
        "judge": [judge_entry("done")],
        "critic": critic_entry(),
        "synthesize": synthesize_entry(),
    }


async def test_control_arm_run_has_legacy_prompts_and_no_retrieved_block(project, alloy_home, fake_workflow):
    fake_workflow.configure(_script(), memories=LESSONS)
    bead = make_bead(description="Add a slugify() helper to mypkg/__init__.py.")
    config = replace(load_config(), memory=replace(ON, holdout_percent=100))
    harness = make_harness(project, alloy_home, bead=bead, beads=_beads(project, fake_workflow), config=config)
    final = await harness.start()

    assert final["outcome"] == "done"
    assert harness.store.get_run(harness.run_id)["arm"] == ARM_HOLDOUT
    assert "memory_retrieval" not in final
    legacy = context_prompt(bead.task_brief(), bead.acceptance_criteria, memory=_legacy_block())
    assert legacy in fake_workflow.calls_for("context")[0]["prompt"]
    assert fake_workflow.calls
    for call in fake_workflow.calls:
        assert RETRIEVAL_HEADER not in call.get("prompt", "")


def test_run_that_already_retrieved_stays_treated_when_a_holdout_is_turned_on(
    project, alloy_home, tmp_path, fake_workflow
):
    fake_workflow.configure({}, memories=LESSONS)
    store = Store(alloy_home / "alloy.db")
    first = tdd_loop.initial_state(_ctx(project, alloy_home, tmp_path, fake_workflow, memory=_spec(0), store=store))
    # restarted before its first checkpoint under a recipe that would hold it out
    again = tdd_loop.initial_state(_ctx(project, alloy_home, tmp_path, fake_workflow, memory=_spec(100), store=store))

    assert store.get_run("r-1")["arm"] == ARM_TREATED
    assert again["memory_retrieval"] == first["memory_retrieval"]
