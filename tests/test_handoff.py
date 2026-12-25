"""`handoff:` -- quick checks between implement and the verifier (2026-12-25).

Tentura found missing test tags, registry rows and lint findings at the landing
gate, after a verifier / acceptance round and the long suites, and paid a new
iteration for each. A red quick check now goes straight back to the
implementer's session, inside the same iteration."""

from __future__ import annotations

import subprocess
from dataclasses import replace

import pytest
from conftest import implement_entry
from support import load_config, make_harness
from test_session_branches import _codex_config, _scenario
from workflow_support import verification_script

from alloy.config import ConfigError, RecipeConfig

TAG = "mypkg/tag.txt"
TAG_CHECK = f"test -f {TAG}"
FORGOT = implement_entry(succeed=True)
TAGGED = {"text": "<summary>Added the tag.</summary>", "write": [{"path": TAG, "content": "ok"}]}
NOT_MINE = {"text": "<summary>That file is not this task's.</summary>"}


def handoff(cmd=TAG_CHECK, paths=("mypkg/**",), max_repairs=2, **check):
    return RecipeConfig.parse(
        {
            "name": "x",
            "handoff": {
                "max_repairs": max_repairs,
                "checks": [{"paths": list(paths), "checks": [{"cmd": cmd, "purpose": "tags", **check}]}],
            },
        }
    ).handoff


def landing(cmd=TAG_CHECK):
    return RecipeConfig.parse(
        {"name": "x", "landing_gate": [{"paths": ["mypkg/**"], "checks": [{"cmd": cmd, "purpose": "tags"}]}]}
    ).landing_gate


def order_of(fake_harnesses, *roles):
    return [call["role"] for call in fake_harnesses.calls if call["role"] in roles]


async def test_a_red_quick_check_is_repaired_before_the_verifier_in_the_same_iteration(
    project, alloy_home, fake_harnesses
):
    fake_harnesses.configure(verification_script(implement=[FORGOT, TAGGED]))
    config = load_config(handoff=handoff(), landing_gate=landing())
    final = await make_harness(project, alloy_home, config=config).start()

    assert final["outcome"] == "done"
    assert final["iteration"] == 1, "a hand-off repair is not a new iteration"
    assert order_of(fake_harnesses, "implement", "verifier")[:3] == ["implement", "implement", "verifier"]
    repair = fake_harnesses.calls_for("implement")[1]["prompt"]
    assert TAG_CHECK in repair and "quick checks" in repair
    assert any("hand-off checks red" in line for line in final["journal"])
    assert "Added the tag." in final["change_summary"]
    assert not [c for c in final["checks"] if c["origin"] == "handoff" and not c["cached"]], (
        "quick checks spend none of the verifier's budget"
    )
    [gate] = [c for c in final["checks"] if c["command"] == TAG_CHECK]
    assert gate["cached"], "the landing gate reuses the pass on the unchanged tree"


async def test_the_repair_continues_the_implementers_own_session(project, alloy_home, fake_harnesses):
    entry = {**implement_entry(succeed=True), "session_id": "impl-thread"}
    fake_harnesses.configure(_scenario(**{"implement@codex": [entry, {**TAGGED, "session_id": "impl-thread"}, entry]}))
    final = await make_harness(project, alloy_home, config=_codex_config(handoff=handoff())).start()

    assert final["outcome"] == "done"
    first, repair, second_iteration = fake_harnesses.calls_for("implement")
    assert first.get("fork") == "tests-thread"
    assert repair.get("resume") == "impl-thread" and "## Repository context" not in repair["prompt"]
    assert second_iteration.get("resume") == "impl-thread"
    assert final["implement_session"]["forked_from_revision"] == 1, "still this role's branch of the tests session"


async def test_a_repair_that_changes_nothing_hands_over_and_is_not_asked_again(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(verification_script(implement=[FORGOT, NOT_MINE]))
    final = await make_harness(project, alloy_home, config=load_config(handoff=handoff())).start()

    assert final["outcome"] == "done", "a red quick check alone never holds a run"
    assert len(fake_harnesses.calls_for("implement")) == 2
    assert final["handoff_waived"] == [TAG_CHECK]


async def test_repairs_are_bounded_per_iteration(project, alloy_home, fake_harnesses):
    def wrong(n):
        return {"text": "tried", "write": [{"path": f"mypkg/try{n}.txt", "content": "x"}]}

    fake_harnesses.configure(verification_script(implement=[FORGOT, wrong(1), wrong(2), wrong(3)]))
    final = await make_harness(project, alloy_home, config=load_config(handoff=handoff())).start()

    assert final["outcome"] == "done"
    assert len(fake_harnesses.calls_for("implement")) == 3, "one implement call and max_repairs repairs"
    assert final["handoff_waived"] == [TAG_CHECK]


async def test_a_spent_call_budget_hands_over_without_a_repair(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(verification_script(implement=[FORGOT, TAGGED]))
    config = load_config(handoff=handoff())
    # The context, tests and implement calls spend it all; the other roles have a budget of their own.
    config = replace(config, limits=replace(config.limits, max_agent_calls=3, max_agent_calls_by_tier={}))
    final = await make_harness(project, alloy_home, config=config).start()

    assert len(fake_harnesses.calls_for("implement")) == 1
    assert "max_agent_calls" in final["__interrupt__"][0].value["reason"], "stopped by the usual limit gate"


@pytest.mark.parametrize("command", ["exit 75", "no-such-program-anywhere", "echo hi"])
async def test_a_check_that_cannot_run_is_left_to_the_landing_gate(project, alloy_home, fake_harnesses, command):
    fake_harnesses.configure(verification_script(implement=[FORGOT, TAGGED]))
    final = await make_harness(project, alloy_home, config=load_config(handoff=handoff(cmd=command))).start()

    assert final["outcome"] == "done"
    assert len(fake_harnesses.calls_for("implement")) == 1
    assert any("did not run" in line for line in final["journal"])


async def test_a_failure_already_red_on_the_base_is_not_sent_to_the_implementer(project, alloy_home, fake_harnesses):
    (project / "check.sh").write_text("cat red.txt\nexit 1\n")
    (project / "red.txt").write_text("00:01 +0 -1: test/old_test.dart: old broken [E]\n")
    subprocess.run(["git", "add", "-A"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "red base"], cwd=project, check=True)
    fake_harnesses.configure(verification_script(implement=[FORGOT, TAGGED]))
    spec = handoff(cmd="sh check.sh", rerun_on_base="sh check.sh {files}")
    final = await make_harness(project, alloy_home, config=load_config(handoff=spec)).start()

    assert final["outcome"] == "done"
    assert len(fake_harnesses.calls_for("implement")) == 1
    assert any("hand-off check" in line and "pre-existing" in line for line in final["journal"])


async def test_paths_the_diff_does_not_touch_select_nothing(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(verification_script(implement=[FORGOT, TAGGED]))
    config = load_config(handoff=handoff(paths=("packages/server/**",)))
    final = await make_harness(project, alloy_home, config=config).start()

    assert final["outcome"] == "done"
    assert len(fake_harnesses.calls_for("implement")) == 1


async def test_a_run_stopped_at_a_hand_off_resumes_after_the_recipe_dropped_it(project, alloy_home, fake_harnesses):
    """Rolling the recipe back must not strand a run checkpointed at the hand-off."""
    import asyncio

    from support import await_role

    marker = project.parent / "started"
    slow = f"touch {marker}; sleep 30"
    fake_harnesses.configure(verification_script(implement=[FORGOT, TAGGED]))
    harness = make_harness(project, alloy_home, config=load_config(handoff=handoff(cmd=slow)))
    task = asyncio.create_task(harness.start())
    await await_role(fake_harnesses, "implement", 60)
    for _ in range(600):
        if marker.exists():
            break
        await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    harness.recipe_config = load_config()
    final = await harness.resume(None)
    assert final["outcome"] == "done"
    assert len(fake_harnesses.calls_for("implement")) == 1, "the finished implement call is not repeated"


def test_handoff_config():
    assert load_config().handoff.checks == ()
    assert handoff().max_repairs == 2
    with pytest.raises(ConfigError, match="handoff"):
        RecipeConfig.parse({"name": "x", "handoff": [{"paths": ["a"], "checks": ["b"]}]})
    with pytest.raises(ConfigError, match="unknown handoff keys"):
        RecipeConfig.parse({"name": "x", "handoff": {"checks": [], "retries": 1}})
    with pytest.raises(ConfigError, match="handoff entry needs a non-empty 'paths'"):
        RecipeConfig.parse({"name": "x", "handoff": {"checks": [{"checks": ["b"]}]}})
