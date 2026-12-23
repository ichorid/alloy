"""A writer's note reaches the next agent exactly when that agent does not
continue the writer's session."""

from __future__ import annotations

from dataclasses import replace

from conftest import context_entry, implement_entry, judge_entry, write_tests_entry
from support import load_config, make_bead, make_harness

from alloy.config import RoleSpec
from alloy.handover import HANDOVER_MAX_CHARS, clip_handover, extract_handover

SECTION = "## Handover from the previous agent on this task"
STOP = {
    "action": "stop",
    "command": "",
    "purpose": "",
    "kind": "custom",
    "required": True,
    "reason": "covered",
    "remaining_risks": [],
}
NOTE = "helpers live in tests/support.py; run one file with pytest -n 0"


def tests_entry(note: str = NOTE) -> dict:
    entry = write_tests_entry()
    return {**entry, "structured": {**entry["structured"], "handover": note}}


def script(**overrides):
    base = {
        "context": context_entry(),
        "tests": tests_entry(),
        "implement": [implement_entry(succeed=True)],
        "judge": [judge_entry("done")],
        "verifier": {"structured": STOP},
    }
    base.update(overrides)
    return base


async def run(project, alloy_home, *, tests, implement, verifier=None, run_id=None):
    config = load_config()
    roles = dict(config.roles)
    roles["tests"] = tests
    roles["implement"] = implement
    if verifier is not None:
        roles["verifier"] = verifier
    harness = make_harness(
        project,
        alloy_home,
        config=replace(config, roles=roles),
        bead=make_bead(metadata={"alloy_recipe": "tdd-loop"}),
        run_id=run_id,
    )
    try:
        final = await harness.start()
    finally:
        harness.close()
    return harness, final


def prompts(fake_harnesses, role: str) -> list[str]:
    return [c["prompt"] for c in fake_harnesses.calls if c["role"] == role]


def claude(runner: str = "claude-write", **kwargs) -> RoleSpec:
    return RoleSpec(runner=runner, timeout_minutes=10, **kwargs)


CURSOR = RoleSpec(runner="cursor", timeout_minutes=10)


async def test_a_forked_session_is_not_sent_the_note(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(script())
    harness, final = await run(project, alloy_home, tests=claude(), implement=claude(), verifier=claude("claude"))

    assert final["outcome"] == "done"
    assert harness.store.handover(harness.bead.id) == NOTE
    for role in ("implement", "verifier"):
        assert prompts(fake_harnesses, role)
        assert not any(SECTION in p for p in prompts(fake_harnesses, role))


async def test_another_harness_is_sent_the_note(project, alloy_home, fake_harnesses):
    """The tests writer's harness cannot fork, so the others start cold."""
    fake_harnesses.configure(script())
    _, final = await run(project, alloy_home, tests=CURSOR, implement=claude(), verifier=claude("claude"))

    assert final["outcome"] == "done"
    for role in ("implement", "verifier"):
        first = prompts(fake_harnesses, role)[0]
        assert SECTION in first and NOTE in first


async def test_a_fallback_after_a_failed_fork_is_sent_the_note(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(script(**{"implement@claude": {"exit": 1, "text": "boom"}}))
    _, final = await run(project, alloy_home, tests=claude(), implement=claude(fallback=CURSOR))

    assert final["outcome"] == "done"
    calls = [c for c in fake_harnesses.calls if c["role"] == "implement"]
    assert [c["runner"] for c in calls] == ["claude", "claude", "cursor-agent"]
    forked, *cold = calls
    assert SECTION not in forked["prompt"]
    assert all(NOTE in c["prompt"] for c in cold)


async def test_the_note_outlives_the_run(project, alloy_home, fake_harnesses):
    """A reroute or an escalation starts a new run on the same bead."""
    fake_harnesses.configure(script())
    await run(project, alloy_home, tests=claude(), implement=claude())
    fake_harnesses.reset_calls()
    fake_harnesses.configure(script(tests=tests_entry(note="")))
    harness, _ = await run(project, alloy_home, tests=CURSOR, implement=CURSOR, run_id="second-run")

    assert NOTE in prompts(fake_harnesses, "tests")[0]
    # The empty note of the second tests pass did not erase it.
    assert harness.store.handover(harness.bead.id) == NOTE


def test_a_long_note_is_bounded():
    note = clip_handover("line of pointers\n" * 500)
    assert len(note) <= HANDOVER_MAX_CHARS
    assert note.endswith("[cut]")
    assert len(clip_handover("x" * 10_000)) <= HANDOVER_MAX_CHARS


def test_the_last_handover_block_wins():
    assert extract_handover("<handover>a</handover> then <handover>\nb\n</handover>") == "b"
    assert extract_handover("no note") == ""
