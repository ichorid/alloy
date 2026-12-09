"""gated-review: fast-track plus a static `review` role before the landing
gate. The review says accept or repair against the acceptance criteria; it
never runs tests, never asks for more verification and never parks a run
(alloy.recipes.review_gate)."""

from __future__ import annotations

from dataclasses import replace

import pytest
from conftest import IMPLEMENTATION
from support import make_bead, make_harness
from test_fast_track import done_entry, run_check_entry
from test_landing_gate import gate

from alloy import recipes
from alloy.config import DEFAULT_CHEAP_ROLES, Limits, RoleSpec, load_recipe
from alloy.recipes import fast_track
from alloy.recipes.role_prompts import REVIEW_STATIC, review_prompt
from alloy.recipes.workflow_nodes import _make_node_route

PROBE = "test -f mypkg/__init__.py"
GATE_CMD = "test -d mypkg"

GREEN_GATED = [
    run_check_entry(PROBE, write=[{"path": "mypkg/__init__.py", "content": IMPLEMENTATION}]),
    done_entry(reason="verified"),
]
"""Two implement calls: propose and run a check, then done. With a landing
gate there is no final broader pass."""

REPAIRED = [
    *GREEN_GATED,
    run_check_entry(PROBE, reason="re-run after the repair"),
    done_entry(reason="repaired and verified"),
]


def review_entry(decision="accept", *, reason="", follow_ups=None, criteria_met=None):
    return {
        "structured": {
            "decision": decision,
            "reason": reason or f"review says {decision}",
            "follow_ups": follow_ups or [],
            "confidence": 0.9,
            "criteria_met": decision == "accept" if criteria_met is None else criteria_met,
        }
    }


def gated_review(*, landing=True, **limits):
    config = load_recipe("gated-review")
    roles = dict(config.roles)
    # One fake runner, no fallback: an unavailable review stays unavailable.
    roles["review"] = RoleSpec(runner="claude", model="sonnet", timeout_minutes=5)
    config = replace(config, roles=roles)
    if landing:
        config = replace(config, landing_gate=gate(["mypkg/**"], cmd=GATE_CMD))
    if limits:
        config = replace(config, limits=replace(config.limits, **limits))
    return config


class _Bugs:
    def __init__(self):
        self.created = []

    def create_bug(self, **kwargs):
        self.created.append(kwargs)
        return "bug-1"

    def note(self, *args, **kwargs):
        pass


def harness_for(project, alloy_home, config, *, recipe_name="gated-review", beads=None):
    return make_harness(
        project,
        alloy_home,
        bead=make_bead(metadata={"alloy_recipe": recipe_name}),
        config=config,
        recipe_name=recipe_name,
        beads=beads,
    )


def gate_runs(final):
    return [check for check in final["checks"] if check["command"] == GATE_CMD]


# -- the recipe ---------------------------------------------------------------


def test_gated_review_yaml_loads_and_is_registered():
    config = load_recipe("gated-review")
    assert set(config.roles) == {"implement", "review", "harvest"}
    assert config.limits.max_review_rounds == 2
    assert config.limits.max_iterations == 5
    assert config.limits.is_cheap_role("review")
    entry = recipes.get("gated-review")
    assert entry.build_graph is fast_track.build_graph
    assert entry.initial_state is fast_track.initial_state
    assert "gated-review" in recipes.names()


def test_review_is_a_cheap_role_and_max_review_rounds_parses():
    assert "review" in DEFAULT_CHEAP_ROLES
    assert Limits().max_review_rounds == 2
    assert Limits.parse({"max_review_rounds": 4}).max_review_rounds == 4
    assert Limits.parse({"max_review_rounds": -1}).max_review_rounds == 0
    assert load_recipe("fast-track").limits.max_review_rounds == 2  # parsed, unused without a review role


def _nodes(project, alloy_home, config, recipe_name):
    harness = harness_for(project, alloy_home, config, recipe_name=recipe_name)
    return set(fast_track.build_graph(harness.context(None)).get_graph().nodes)


def test_plain_fast_track_has_no_review_node(project, alloy_home):
    plain = _nodes(project, alloy_home, load_recipe("fast-track"), "fast-track")
    assert "review" not in plain
    assert {"implement", "run_check", "guard", "start_final_pass", "finish", "harvest"} <= plain
    with_gate = replace(load_recipe("fast-track"), landing_gate=gate(["mypkg/**"]))
    gated = _nodes(project, alloy_home, with_gate, "fast-track")
    assert "review" not in gated and "landing_gate" in gated


def test_gated_review_graph_has_the_review_node(project, alloy_home):
    assert "review" in _nodes(project, alloy_home, gated_review(), "gated-review")


# -- route ----------------------------------------------------------------------


def _route(**kwargs):
    return _make_node_route(lambda state: "implement", **kwargs)


@pytest.mark.parametrize(
    ("kwargs", "state", "expected"),
    [
        ({"review": True, "gated": True}, {"decision": {"decision": "done"}}, "review"),
        ({"review": True, "gated": False}, {"decision": {"decision": "done"}}, "review"),
        ({"review": True, "gated": True}, {"decision": {"decision": "done"}, "review_passed": True}, "landing_gate"),
        ({"review": True}, {"decision": {"decision": "done"}, "review_passed": True}, "start_final_pass"),
        ({"review": True}, {"decision": {"decision": "done"}, "review_passed": True, "final_pass": True}, "finish"),
        ({"review": True}, {"decision": {"decision": "retry"}}, "implement"),
        ({"review": True}, {"decision": {"decision": "human"}}, "human_gate"),
        ({"review": True}, {"decision": {"decision": "abort"}}, "finish"),
        ({"gated": True}, {"decision": {"decision": "done"}}, "landing_gate"),
        ({}, {"decision": {"decision": "done"}}, "start_final_pass"),
        ({}, {"decision": {"decision": "done"}, "final_pass": True}, "finish"),
    ],
)
def test_route_sends_an_unreviewed_done_to_review(kwargs, state, expected):
    assert _route(**kwargs)(state) == expected


# -- prompt ---------------------------------------------------------------------


def test_review_prompt_shows_check_headlines_not_logs():
    check = {
        "command": "pytest -q tests/test_a.py",
        "exit_code": 0,
        "output_tail": "SECRET LOG TAIL",
        "passed": 3,
        "failed": 0,
        "required": True,
        "iteration": 1,
    }
    prompt = review_prompt("slugify works", "diff --git a/x b/x\n+x\n", ["tests/test_a.py"], [check])
    assert prompt.startswith(REVIEW_STATIC.splitlines()[0])
    assert "pytest -q tests/test_a.py" in prompt and "tests/test_a.py" in prompt
    assert "SECRET LOG TAIL" not in prompt
    assert "slugify works" in prompt
    assert "never\nask for more verification" in REVIEW_STATIC
    assert "follow_ups" in REVIEW_STATIC and "visual" in REVIEW_STATIC


# -- runs -----------------------------------------------------------------------


async def test_review_accept_goes_on_to_the_landing_gate(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_GATED, "review": [review_entry("accept")]})
    final = await harness_for(project, alloy_home, gated_review()).start()

    assert final["outcome"] == "done"
    assert final["review_passed"] is True and final["review_rounds"] == 0
    assert len(fake_harnesses.calls_for("review")) == 1
    assert len(fake_harnesses.calls_for("implement")) == 2
    assert [check["exit_code"] for check in gate_runs(final)] == [0]
    prompt = fake_harnesses.calls_for("review")[0]["prompt"]
    assert PROBE in prompt and "slugify('Hello World')" in prompt


async def test_review_accept_without_a_gate_takes_the_final_pass_once(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(
        {
            "implement": [*GREEN_GATED, run_check_entry(PROBE, reason="final pass"), done_entry(reason="final")],
            "review": [review_entry("accept")],
        }
    )
    final = await harness_for(project, alloy_home, gated_review(landing=False)).start()

    assert final["outcome"] == "done"
    assert final["final_pass"] is True
    assert len(fake_harnesses.calls_for("review")) == 1, "the final pass keeps the review's accept"


async def test_review_repair_is_a_new_implement_iteration(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(
        {
            "implement": REPAIRED,
            "review": [review_entry("repair", reason="the empty-string criterion has no test"), review_entry()],
        }
    )
    final = await harness_for(project, alloy_home, gated_review()).start()

    assert final["outcome"] == "done"
    assert final["review_rounds"] == 1
    assert len(fake_harnesses.calls_for("review")) == 2, "the repaired change is reviewed again"
    after_repair = fake_harnesses.calls_for("implement")[2]["prompt"]
    assert "the empty-string criterion has no test" in after_repair
    repairs = [row for row in final["attempts"] if row["decision"] == "repair"]
    assert len(repairs) == 1 and "the review asked for a repair" in repairs[0]["reason"]
    assert final["iteration"] == 4
    assert [check["exit_code"] for check in gate_runs(final)] == [0]


async def test_a_repair_past_max_review_rounds_is_accepted_as_a_follow_up(project, alloy_home, fake_harnesses):
    beads = _Bugs()
    fake_harnesses.configure(
        {
            "implement": REPAIRED,
            "review": [review_entry("repair", reason="first gap"), review_entry("repair", reason="second gap")],
        }
    )
    final = await harness_for(project, alloy_home, gated_review(max_review_rounds=1), beads=beads).start()

    assert "__interrupt__" not in final, "a spent review budget never parks"
    assert final["outcome"] == "done"
    assert final["review_rounds"] == 1
    assert len(fake_harnesses.calls_for("review")) == 2
    assert "unresolved review repair" in final["outcome_reason"] and "second gap" in final["outcome_reason"]
    assert any("max_review_rounds (1) is spent" in entry for entry in final["journal"])
    (bug,) = beads.created
    assert bug["priority"] == 3 and "second gap" in bug["description"]
    assert [check["exit_code"] for check in gate_runs(final)] == [0]


async def test_a_repair_the_next_iteration_cannot_afford_is_accepted(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_GATED, "review": [review_entry("repair", reason="late gap")]})
    final = await harness_for(project, alloy_home, gated_review(max_iterations=2)).start()

    assert "__interrupt__" not in final
    assert final["outcome"] == "done"
    assert final["review_rounds"] == 0
    assert "max_iterations reached" in final["outcome_reason"] and "late gap" in final["outcome_reason"]


async def test_an_unverifiable_criterion_is_a_follow_up_not_a_block(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(
        {
            "implement": GREEN_GATED,
            "review": [review_entry("accept", follow_ups=["check the layout on a real phone"])],
        }
    )
    final = await harness_for(project, alloy_home, gated_review()).start()

    assert final["outcome"] == "done"
    assert final["review_follow_ups"] == ["check the layout on a real phone"]
    assert "review follow-ups: check the layout on a real phone" in final["outcome_reason"]
    assert any("check the layout on a real phone" in entry for entry in final["journal"])


async def test_a_repair_beyond_the_criteria_is_a_follow_up(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(
        {
            "implement": GREEN_GATED,
            "review": [review_entry("repair", reason="also handle unicode", criteria_met=True)],
        }
    )
    final = await harness_for(project, alloy_home, gated_review()).start()

    assert final["outcome"] == "done"
    assert final["review_rounds"] == 0
    assert len(fake_harnesses.calls_for("implement")) == 2
    assert "also handle unicode" in final["outcome_reason"]


async def test_an_unavailable_review_is_accepted_and_journaled(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_GATED})
    fake_harnesses.remove("claude")
    final = await harness_for(project, alloy_home, gated_review()).start()

    assert "__interrupt__" not in final
    assert final["outcome"] == "done"
    assert final["review_passed"] is True and final["review"] is None
    assert any("the review could not run" in entry for entry in final["journal"])
    assert [check["exit_code"] for check in gate_runs(final)] == [0]


async def test_a_malformed_review_answer_is_accepted(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(
        {"implement": GREEN_GATED, "review": [{"structured": {"decision": "verify_more", "reason": "run more"}}]}
    )
    final = await harness_for(project, alloy_home, gated_review()).start()

    assert final["outcome"] == "done"
    assert len(fake_harnesses.calls_for("implement")) == 2, "the review cannot ask for more verification"
    assert any("the review could not run" in entry for entry in final["journal"])
