"""Quick checks between implement and the verifier.

    implement -> handoff_check -> verifier (or triage)
                     |    ^
                     v    |
                  handoff_fix     same implementer session, same iteration

A recipe's `handoff:` names cheap checks by changed path, in the form of
`landing_gate:` entries: tag and registry rules, analyzer and lints, the tests
next to the change. Without them such a slip was found at the landing gate,
after a whole verifier / acceptance round and the long suites, and cost a new
iteration (Tentura, December 2026: 209 rounds in two weeks).

The step only ever helps the change along; the landing gate stays the last
word. So it never parks or fails a run, and it hands over as soon as it cannot
help: when every check is green, excused (`rerun_on_base`) or could not run,
when a repair changed nothing (the implementer says the failure is not its
own), after `max_repairs` repairs, or when a run limit is spent. A command it
hands over red is not run at later hand-offs of the run.

A repair is an implement call: it counts towards the agent-call and wall-time
limits, but it starts no iteration. The checks spend none of the verifier's
check budget, and one that passed answers the landing gate from the run's check
cache when the tree has not changed since.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

from alloy.config import RoleSpec
from alloy.handover import extract_handover
from alloy.memory_retrieval import retrieved_keys as lesson_keys
from alloy.memory_retrieval import with_retrieved
from alloy.models import AgentResult, CheckResult, clip
from alloy.recipes.bug_triage import untriaged
from alloy.recipes.known_red import excused_note
from alloy.recipes.landing_gate import excuse_known_red, gate_checks, run_gate_check
from alloy.recipes.role_prompts import extract_summary, implement_prompt, log
from alloy.recipes.shared_verification import limit_gate, limit_refused, session_record
from alloy.recipes.state import TddState
from alloy.step_schema import SessionStep
from alloy.worktree import tree_fingerprint

HANDOFF_OUTPUT_CHARS = 2000


def repair_instructions(red: list[CheckResult], repair: int, max_repairs: int) -> str:
    failures = "\n\n".join(
        f"`{check.command}` ({check.purpose}): {check.headline()}; full log: {check.log_path or '(none)'}\n"
        f"{clip(check.output_tail, HANDOFF_OUTPUT_CHARS)}"
        for check in red
    )
    return (
        f"Alloy ran the repository's quick checks on your change before verification, and these are red "
        f"(repair {repair} of {max_repairs}):\n\n{failures}\n\n"
        "Fix the cause in your change without weakening, skipping or narrowing a check, and keep the rest of the "
        "change as it is. When a check asserts behaviour this task changes on purpose, update that check to the new "
        "behaviour. When a failure is not caused by your change, edit nothing for it and say so in the summary. "
        "Alloy runs these checks again; do not run whole suites."
    )


def _session_spec(ctx, spec: RoleSpec, call: dict[str, Any] | None) -> RoleSpec | None:
    """The chain entry that can continue the session of the last implement
    call, or None when there is no such session or its harness cannot."""
    if not call:
        return None
    entry: RoleSpec | None = spec
    while entry is not None and entry.runner != call["runner"]:
        entry = entry.fallback
    resumed = replace(entry or spec, runner=call["runner"], model=call.get("model"), fallback=None)
    return resumed if ctx.can_branch(resumed, fork=False) else None


async def _repair_call(ctx, state: TddState, instructions: str) -> AgentResult:
    """The implementer's own session with the failures, else a fresh
    implement call through the role's normal chain."""
    iteration = state.get("iteration", 0)
    spec = ctx.role_spec("implement", state)
    call = state.get("implement_call")
    kwargs = dict(schema=SessionStep("implement"), iteration=iteration, retrieved_keys=lesson_keys(state, "implement"))
    prompt_args = (
        with_retrieved(ctx.task_brief(), state, "implement"),
        ctx.bead.acceptance_criteria,
        state.get("context", {}),
        instructions,
        [],
    )
    prompt_kwargs = dict(not_ours=excused_note(state.get("known_red") or {}, ctx.worktree.base_commit))
    resumed_spec = _session_spec(ctx, spec, call)
    if resumed_spec is not None:
        result = await ctx.call(
            "implement",
            resumed_spec,
            implement_prompt(*prompt_args, **prompt_kwargs, resumed=True),
            resume_session=call["session_id"],
            **kwargs,
        )
        if result.ok or limit_refused(result):
            return result
        log.warning("%s: could not resume the implementer's session; repairing in a fresh one", ctx.bead.id)
    fresh = implement_prompt(
        *prompt_args,
        **prompt_kwargs,
        baseline_checks=state.get("baseline_checks", []),
        diff=ctx.diff(),
        memory=state.get("memory_block", ""),
        handover=ctx.handover(),
    )
    return await ctx.call("implement", spec, fresh, **kwargs)


def _make_handoff_check(ctx):
    async def handoff_check(state: TddState) -> dict[str, Any]:
        iteration = state.get("iteration", 0)
        ctx.set_stage("handoff", iteration=iteration)
        spec = ctx.recipe.handoff
        waived = list(state.get("handoff_waived") or [])
        memo = dict(state.get("landing_gate_base_failures") or {})
        known_red = dict(state.get("known_red") or {})
        journal: list[str] = []
        red: list[CheckResult] = []
        breach = limit_gate(ctx, state, include_iterations=False, include_checks=False)
        selected = gate_checks(spec.checks, ctx.worktrees.changed_files(ctx.worktree, keep_lockfiles=True))
        for check in selected if breach is None else ():
            if check.cmd in waived or ctx.wall_time_breach():
                continue
            result = await run_gate_check(ctx, check, origin="handoff")
            result.iteration = iteration
            if result.ok:
                continue
            if result.infrastructure or not result.runnable:
                journal.append(f"iteration {iteration}: hand-off check `{check.cmd}` did not run: {result.headline()}")
                continue
            excused = await excuse_known_red(ctx, check, result, memo, known_red, where="hand-off")
            if excused is not None:
                journal.append(f"iteration {iteration}: the {excused}")
                continue
            red.append(result)
        repairs = int(state.get("handoff_repairs", 0) or 0)
        repair = bool(red) and repairs < spec.max_repairs
        if red:
            names = ", ".join(f"`{check.command}` ({check.headline()})" for check in red)
            then = "back to the implementer's session" if repair else "left to the landing gate"
            journal.append(f"iteration {iteration}: hand-off checks red: {names}; {then}")
            log.info("%s: %s", ctx.bead.id, journal[-1])
            if not repair:
                waived += [check.command for check in red]
        return {
            "stage": "handoff",
            "handoff_route": "handoff_fix" if repair else "next",
            "handoff_red": [check.model_dump(mode="json") for check in red] if repair else [],
            "handoff_waived": waived,
            "landing_gate_base_failures": memo,
            "known_red": known_red,
            "journal": journal,
        }

    return handoff_check


def _make_handoff_fix(ctx, _capture_bugs):
    async def handoff_fix(state: TddState) -> dict[str, Any]:
        iteration = state.get("iteration", 0)
        ctx.set_stage("handoff-fix", iteration=iteration)
        red = [CheckResult.model_validate(check) for check in state.get("handoff_red") or []]
        repair = int(state.get("handoff_repairs", 0) or 0) + 1
        breach = limit_gate(ctx, state, include_iterations=False, include_checks=False)
        if breach:
            # Hand over: the verifier's own limit gate stops the run.
            return {"handoff_route": "next", "handoff_red": []}
        before = await asyncio.to_thread(tree_fingerprint, ctx.worktree.path)
        result = await _repair_call(ctx, state, repair_instructions(red, repair, ctx.recipe.handoff.max_repairs))
        after = await asyncio.to_thread(tree_fingerprint, ctx.worktree.path)
        changed = not before or after != before
        reported_bugs = _capture_bugs("implement", result, state, iteration)
        update: dict[str, Any] = {
            "stage": "handoff",
            "handoff_repairs": repair,
            "handoff_red": [],
            "handoff_route": "handoff_check" if changed else "next",
            "reported_bugs": reported_bugs,
            "implementer_stopped": any(bug.get("blocks_task") for bug in reported_bugs),
        }
        if not result.ok:
            update["journal"] = [f"iteration {iteration}: the hand-off repair call failed ({result.summary})"]
            return update
        ctx.leave_handover("implement", extract_handover(result.text))
        summary = extract_summary(result.text)
        update["implementer"] = result.runner
        update["change_summary"] = f"{state.get('change_summary', '')}\nHand-off repair: {summary}".strip()
        update["implement_call"] = session_record(result)
        if state.get("implement_session") and update["implement_call"]:
            # The next iteration continues the session that holds this repair.
            update["implement_session"] = {**state["implement_session"], **update["implement_call"]}
        if not changed:
            update["handoff_waived"] = [*(state.get("handoff_waived") or []), *(check.command for check in red)]
            why = f"the hand-off repair changed nothing; left to the landing gate: {clip(summary, 400)}"
            update["journal"] = [f"iteration {iteration}: {why}"]
        return update

    return handoff_fix


def route_after_handoff(state: TddState) -> str:
    route = state.get("handoff_route") or "next"
    if route != "next" and not state.get("implementer_stopped"):
        return route
    return "triage" if untriaged(state) else "verifier_step"


def add_handoff_nodes(graph, ctx, _capture_bugs) -> None:
    """The two nodes and their edges. Added whatever the recipe says, so a run
    checkpointed here still finds its node after `handoff:` was removed."""
    graph.add_node("handoff_check", _make_handoff_check(ctx))
    graph.add_node("handoff_fix", _make_handoff_fix(ctx, _capture_bugs))
    graph.add_conditional_edges("handoff_check", route_after_handoff, ["handoff_fix", "triage", "verifier_step"])
    graph.add_conditional_edges("handoff_fix", route_after_handoff, ["handoff_check", "triage", "verifier_step"])
