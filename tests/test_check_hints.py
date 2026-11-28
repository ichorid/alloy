"""Learned alloy:check-hints come from loop checks only (alloy-cgf.3, plan P0.2).

Every `CheckResult` records where it was executed (`origin`: `loop`, `gate`
or `unknown`). A landing-gate check is never learned as a loop hint -- also
when its passing result is later served from the per-run check cache to a
loop request -- and an old record without the field reads as `unknown` and
is not learned either. The filter is the recorded origin, not command text."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import context_entry, implement_entry, verifier_run_entry, verifier_stop_entry
from support import load_config, make_bead, make_harness
from test_workflow_memory import (  # noqa: F401 -- fake_workflow is a fixture
    _check_hints_remember_calls,
    _remember_key_and_body,
    _workflow_beads,
    fake_workflow,
)
from workflow_support import REGRESSION_PYTEST, TARGETED_PYTEST, verification_script

from alloy.config import RecipeConfig
from alloy.models import CheckRequest, CheckResult, format_check_hints, parse_provenance
from alloy.runtime import RunContext
from alloy.store import Store


def _result(command: str, origin: str | None, kind: str = "regression") -> CheckResult:
    record = {"command": command, "kind": kind, "exit_code": 0}
    if origin is not None:
        record["origin"] = origin
    return CheckResult.model_validate(record)


# -- the model ----------------------------------------------------------------


def test_origin_defaults_to_unknown_and_unknown_values_read_as_unknown():
    assert CheckResult(command="x", exit_code=0).origin == "unknown"
    assert _result("x", None).origin == "unknown"
    assert _result("x", "somewhere-else").origin == "unknown"
    assert _result("x", "gate").origin == "gate"
    assert _result("x", "loop").origin == "loop"


def test_origin_survives_checkpoint_serialization():
    for origin in ("loop", "gate", "unknown"):
        dumped = _result("x", origin).model_dump(mode="json")
        assert dumped["origin"] == origin
        assert CheckResult.model_validate(dumped).origin == origin


# -- format_check_hints -------------------------------------------------------


def test_only_loop_origin_checks_become_hints():
    checks = [
        _result("uv run pytest -q tests/a.py", "loop", "targeted"),
        _result("uv run pytest -q", "gate"),
        _result("uv run ruff check src", "unknown", "lint"),
    ]
    assert format_check_hints(checks) == "targeted: uv run pytest -q tests/a.py"


def test_old_records_without_origin_are_not_learned():
    """A checkpoint written before `origin` existed carries no key."""
    assert format_check_hints([_result("uv run pytest -q", None)]) == ""


@pytest.mark.parametrize(
    "gate_command",
    [
        "uv run pytest -q",
        "  uv run pytest -q  ",
        "uv  run   pytest -q",
        "env -u ALLOY_FULL_SUITE_ACTIVE uv run pytest -q",
        "systemd-run --user --scope nice -n 19 uv run pytest -q",
        "bash -lc 'uv run pytest -q'",
    ],
)
def test_gate_checks_are_excluded_whatever_their_wrapper_or_whitespace(gate_command):
    assert format_check_hints([_result(gate_command, "gate")]) == ""
    # The same text run as a loop check is learned: the filter is the origin.
    loop = format_check_hints([_result(gate_command, "loop")])
    assert loop == f"regression: {gate_command.strip()}"


def test_a_gate_run_does_not_shadow_an_earlier_loop_run_of_the_same_command():
    checks = [_result("uv run pytest -q", "loop"), _result("uv run pytest -q", "gate")]
    assert format_check_hints(checks) == "regression: uv run pytest -q"


# -- the per-run check cache --------------------------------------------------


@pytest.fixture
def ctx(project: Path, tmp_path: Path) -> RunContext:
    store = Store(tmp_path / "alloy.db")
    store.create_run(
        run_id="run-1",
        bead_id="t-1",
        thread_id="run-1",
        recipe="tdd-loop",
        repo=project,
        worktree=project,
        branch="",
        log_dir=tmp_path / "logs",
    )
    return RunContext(
        bead=make_bead(),
        recipe=load_config(),
        run_id="run-1",
        worktree=SimpleNamespace(path=project),
        worktrees=None,
        registry=None,
        store=store,
        checkpointer=None,
        log_dir=tmp_path / "logs",
    )


async def test_run_check_records_the_callers_origin(ctx):
    assert (await ctx.run_check(CheckRequest(command="test -d ."), origin="gate")).origin == "gate"
    assert (await ctx.run_check(CheckRequest(command="test -e ."), origin="loop")).origin == "loop"
    assert (await ctx.run_check(CheckRequest(command="test -r ."))).origin == "unknown"


async def test_gate_then_loop_cache_hit_keeps_the_gate_origin(ctx, tmp_path):
    counter = tmp_path / "executions.txt"
    request = CheckRequest(command=f"echo ran >> {counter}", kind="regression")
    first = await ctx.run_check(request, origin="gate")
    second = await ctx.run_check(request, origin="loop")
    assert len(counter.read_text().splitlines()) == 1
    assert (first.cached, second.cached) == (False, True)
    assert (first.origin, second.origin) == ("gate", "gate")
    assert format_check_hints([first, second]) == ""


async def test_loop_then_gate_cache_hit_keeps_the_loop_origin(ctx, tmp_path):
    counter = tmp_path / "executions.txt"
    request = CheckRequest(command=f"echo ran >> {counter}", kind="regression")
    first = await ctx.run_check(request, origin="loop")
    second = await ctx.run_check(request, origin="gate")
    assert len(counter.read_text().splitlines()) == 1
    assert second.cached and second.origin == "loop"
    assert format_check_hints([first, second]) == f"regression: {request.command}"


async def test_a_cached_record_from_before_origin_reads_as_unknown(ctx, tmp_path):
    """A cache row written by an older Alloy has no `origin` key."""
    request = CheckRequest(command="test -d .")
    fingerprint = await ctx_fingerprint(ctx)
    ctx.store.cache_check(ctx.run_id, request.command, fingerprint, {"command": request.command, "exit_code": 0})
    served = await ctx.run_check(request, origin="loop")
    assert served.cached and served.origin == "unknown"
    assert format_check_hints([served]) == ""


async def ctx_fingerprint(ctx: RunContext) -> str:
    from alloy.worktree import tree_fingerprint

    return tree_fingerprint(ctx.worktree.path)


# -- end to end: tdd-loop with a landing gate ---------------------------------

GATE_ONLY = "test -d mypkg"


def _gate(*commands: str):
    return RecipeConfig.parse(
        {
            "name": "x",
            "landing_gate": [
                {"paths": ["mypkg/**"], "checks": [{"cmd": cmd, "purpose": "package suite"} for cmd in commands]}
            ],
        }
    ).landing_gate


def _gated_done_script():
    return verification_script(
        context=context_entry(check_hints=[]),
        implement=[implement_entry(succeed=True)],
        verifier=[
            verifier_run_entry(TARGETED_PYTEST, kind="targeted"),
            verifier_stop_entry("green"),
        ],
    )


async def test_landing_gate_runs_but_is_not_learned(project, alloy_home, fake_workflow):  # noqa: F811
    fake_workflow.configure(_gated_done_script())
    config = replace(load_config(), landing_gate=_gate(GATE_ONLY, REGRESSION_PYTEST))
    harness = make_harness(project, alloy_home, beads=_workflow_beads(project, fake_workflow), config=config)
    try:
        final = await harness.start()
    finally:
        harness.close()

    assert final["outcome"] == "done"
    gate_runs = [c for c in final["checks"] if c["purpose"] == "package suite"]
    assert [c["command"] for c in gate_runs] == [GATE_ONLY, REGRESSION_PYTEST], "the landing gate still runs"
    assert {c["origin"] for c in gate_runs} == {"gate"}
    assert {c["origin"] for c in final["checks"] if c["purpose"] != "package suite"} == {"loop"}

    remembers = _check_hints_remember_calls(fake_workflow)
    assert len(remembers) == 1
    body, *_ = parse_provenance(_remember_key_and_body(remembers[0])[1])
    assert body == f"targeted: {TARGETED_PYTEST}"
