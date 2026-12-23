"""The tests writer's session and its forks share one StructuredOutput tool, and
each step's own required fields are still enforced."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from conftest import context_entry, implement_entry, judge_entry, write_tests_entry
from support import load_config, make_bead, make_harness

from alloy.config import RoleSpec
from alloy.models import TestsOutput, VerifierAction
from alloy.runners.claude import ClaudeRunner, ClaudeWriteRunner
from alloy.step_schema import SHARED_SCHEMA, SessionStep, violations

STEPS = {
    "tests": SessionStep("tests", TestsOutput.schema_for_agents()),
    "implement": SessionStep("implement"),
    "verifier": SessionStep("verifier", VerifierAction.schema_for_agents()),
}
VERIFIER_ANSWER = {
    "action": "stop",
    "command": "",
    "purpose": "",
    "kind": "custom",
    "required": True,
    "reason": "covered",
    "remaining_risks": [],
}


def sent_schema(command: list[str]) -> str:
    return command[command.index("--json-schema") + 1]


def test_every_step_sends_the_byte_identical_tool():
    sent = {
        sent_schema(runner().build_command("p", model="sonnet", structured_schema=schema))
        for runner in (ClaudeRunner, ClaudeWriteRunner)
        for schema in STEPS.values()
    }
    assert sent == {json.dumps(SHARED_SCHEMA)}


def test_an_ordinary_schema_is_sent_as_it_is():
    schema = {"type": "object"}
    command = ClaudeRunner().build_command("p", model="sonnet", structured_schema=schema)
    assert sent_schema(command) == json.dumps(schema)


@pytest.mark.parametrize("step", ["tests", "verifier"])
def test_the_shared_tool_keeps_each_steps_own_schema(step):
    assert SHARED_SCHEMA["properties"][step] == dict(STEPS[step])


@pytest.mark.parametrize(
    "structured",
    [
        {},
        {"tests": {"summary": "s", "baseline_checks": []}},
        {"verifier": {k: v for k, v in VERIFIER_ANSWER.items() if k != "action"}},
        {"verifier": {**VERIFIER_ANSWER, "action": "maybe"}},
        {"verifier": {**VERIFIER_ANSWER, "required": "yes"}},
        {"verifier": {**VERIFIER_ANSWER, "extra": 1}},
        {"verifier": {**VERIFIER_ANSWER, "checks": [{"command": "true"}]}},
    ],
)
def test_a_missing_or_incomplete_step_answer_is_refused(structured):
    _, answer, problem = ClaudeRunner().step_answer(STEPS["verifier"], "", structured)
    assert answer is None
    assert problem


def test_an_answer_with_nothing_structured_is_left_to_the_recipe():
    assert ClaudeRunner().step_answer(STEPS["verifier"], "text", None) == ("text", None, None)


def test_a_complete_step_answer_is_unwrapped():
    text, answer, problem = ClaudeRunner().step_answer(STEPS["verifier"], "", {"verifier": VERIFIER_ANSWER})
    assert (answer, json.loads(text), problem) == (VERIFIER_ANSWER, VERIFIER_ANSWER, None)


def test_the_implement_report_becomes_the_calls_text():
    report = "<summary>did it</summary>\n<bug>x</bug>"
    text, answer, problem = ClaudeRunner().step_answer(STEPS["implement"], "{}", {"implement": {"report": report}})
    assert (text, answer, problem) == (report, None, None)


def test_a_stray_implement_answer_does_not_fail_the_call():
    assert ClaudeRunner().step_answer(STEPS["implement"], "done", None) == ("done", None, None)


def test_booleans_are_not_numbers():
    assert violations(True, {"type": "number"})


async def _run(project, alloy_home):
    config = load_config()
    roles = dict(config.roles)
    roles["tests"] = RoleSpec(runner="claude-write", timeout_minutes=10)
    roles["implement"] = RoleSpec(runner="claude-write", timeout_minutes=10)
    roles["verifier"] = RoleSpec(runner="claude", timeout_minutes=10)
    harness = make_harness(
        project,
        alloy_home,
        config=replace(config, roles=roles),
        bead=make_bead(metadata={"alloy_recipe": "tdd-loop"}),
    )
    try:
        final = await harness.start()
    finally:
        harness.close()
    return harness, final


def _script(**overrides):
    base = {
        "context": context_entry(),
        "tests": write_tests_entry(),
        "implement": [implement_entry(succeed=True)],
        "judge": [judge_entry("done")],
        "verifier": {"structured": VERIFIER_ANSWER},
    }
    base.update(overrides)
    return base


async def test_the_writer_and_its_forks_run_under_one_tool(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(_script())
    _, final = await _run(project, alloy_home)

    calls = [c for c in fake_harnesses.calls if c["role"] in STEPS]
    assert final["outcome"] == "done"
    assert {c["role"] for c in calls} == set(STEPS)
    assert {sent_schema(c["argv"]) for c in calls} == {json.dumps(SHARED_SCHEMA)}


async def test_a_wrong_key_is_asked_for_again_in_the_same_session(project, alloy_home, fake_harnesses):
    good = write_tests_entry()
    bad = {**good, "raw_structured": {"verifier": VERIFIER_ANSWER}}
    fake_harnesses.configure(_script(tests=[bad, good]))
    harness, final = await _run(project, alloy_home)

    rows = [c for c in harness.store.agent_calls(harness.run_id) if c["role"] == "tests"]
    assert final["outcome"] == "done"
    assert [bool(r["ok"]) for r in rows] == [False, True]
    retry = [c for c in fake_harnesses.calls if "Your answer was rejected" in c["prompt"]]
    assert len(retry) == 1 and "--resume" in retry[0]["argv"]
