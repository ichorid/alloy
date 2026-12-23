"""The `fast-track` recipe: for simple beads, or beads TDD fits poorly.

    implement -> run_check -> implement -> ... -> guard -> start_final_pass -> run_check -> ...
           \\-> guard (done/retry/human, nothing to check)        \\-> human_gate -> implement

One role (`implement`) proposes the change, proposes its own real verification
commands, and judges its own done/retry/human -- there is no separate tests,
verifier, acceptance, judge or consilium role. Alloy's only server-side rule:
a `done` claim is rejected unless at least one real check ran this iteration
(see `_make_node_fast_implement`); this is the whole of "minimal, not zero,
verification".

With a `review` role (the gated-review recipe) a done change goes through a
static review first: guard(done) -> review -> landing_gate (or the final
pass) -> finish, and a review repair is a new implement iteration (see
alloy.recipes.review_gate). Without the role the graph has no review node.

`guard`, `start_final_pass`, `human_gate`, `finish` and `harvest` are the exact
same closures tdd_loop.py uses -- reused verbatim because this graph's nodes
are named the same way (`implement`) and the state shape is a deliberate
subset of TddState (see `state.FastTrackState`).
"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph

from alloy.memory_retrieval import retrieved_keys as lesson_keys
from alloy.memory_retrieval import with_retrieved
from alloy.models import (
    CHECK_HINTS_KEY,
    CheckRequest,
    FastTrackVerdict,
    JudgeDecision,
    Outcome,
    ProjectMemory,
    is_unavailable,
)
from alloy.recipes.known_red import excused_note, review_red_check
from alloy.recipes.landing_gate import _make_node_landing_gate, path_matches, route_after_landing_gate
from alloy.recipes.review_gate import _make_node_review, has_review, review_reset
from alloy.recipes.role_prompts import extract_summary, fast_track_prompt, log
from alloy.recipes.shared_verification import (
    _checks_of,
    _unavailable_decision,
    answer_of,
    call_in_session,
    limit_gate,
    limit_refused,
    limit_stop,
    resumable_session,
)
from alloy.recipes.state import FastTrackState
from alloy.recipes.tdd_loop import arm_memory, existing_lessons, flag_stale_embed_block, run_memory, with_retrieval
from alloy.recipes.workflow_nodes import (
    _make_node__capture_bugs,
    _make_node__dispatch_critics,
    _make_node_finish,
    _make_node_guard,
    _make_node_harvest,
    _make_node_human_gate,
    _make_node_remember_calibration,
    _make_node_remember_check_hints,
    _make_node_remember_lesson,
    _make_node_route,
    _make_node_route_after_human,
    _make_node_start_final_pass,
)
from alloy.runtime import RunContext


def package_roots_touched(changed_paths: list[str], roots: tuple[str, ...]) -> list[str]:
    """The distinct package roots (directories matching one of the `roots`
    globs) that hold at least one of `changed_paths`."""
    touched: set[str] = set()
    for path in changed_paths:
        parts = path.strip("/").split("/")
        for glob in roots:
            depth = len(glob.split("/"))
            prefix = "/".join(parts[:depth])
            if len(parts) > depth and path_matches(prefix, glob):
                touched.add(prefix)
                break
    return sorted(touched)


def escalation_reason(ctx: RunContext, state: FastTrackState) -> str | None:
    """Why this bead outgrew fast-track (`escalate:`), else None."""
    spec = ctx.recipe.escalate
    if spec is None:
        return None
    if spec.after_iterations is not None:
        rounds = sum(1 for row in state.get("attempts") or [] if row.get("decision") == "retry")
        if rounds >= spec.after_iterations:
            return (
                f"{rounds} implement round(s) ended without done (escalate.after_iterations: {spec.after_iterations})"
            )
    if spec.when_packages_touched_over is not None:
        roots = package_roots_touched(
            ctx.worktrees.changed_files(ctx.worktree, keep_lockfiles=True), spec.package_roots
        )
        if len(roots) > spec.when_packages_touched_over:
            return (
                f"the diff touches {len(roots)} package roots ({', '.join(roots)}), over "
                f"escalate.when_packages_touched_over: {spec.when_packages_touched_over}"
            )
    return None


def _escalate(ctx: RunContext, reason: str) -> dict[str, Any]:
    """End the run for a reroute; the engine pins the target recipe, books
    the run cancelled and hands the bead back ready, edits kept."""
    target = ctx.recipe.escalate.to
    log.warning("%s: escalating from %s to %s: %s", ctx.bead.id, ctx.recipe.name, target, reason)
    ctx.set_stage("escalate")
    return {
        "stage": "escalate",
        "verify_route": "escalate",
        "reroute": {"recipe": target, "reason": reason},
        "outcome": Outcome.CANCELLED.value,
        "outcome_reason": f"escalated to {target}: {reason}",
    }


def _make_node_fast_implement(ctx: RunContext, _capture_bugs):
    async def implement(state: FastTrackState) -> dict[str, Any]:
        previous_iteration = state.get("iteration", 0)
        iteration = previous_iteration + 1
        # Escalation outranks the limits: a bead that outgrew fast-track is
        # rerouted rather than parked at max_iterations.
        reason = escalation_reason(ctx, state)
        if reason:
            return _escalate(ctx, reason)
        # implement <-> run_check loops without guard, so the limits are
        # checked before every implement call. Coming straight back from a
        # green run_check the worker is still verifying the same change (its
        # "done" needs a check of this iteration), so that edge is bounded by
        # agent calls, total checks and wall time, not by max_iterations --
        # otherwise a run would park on the very call that says done.
        from_check = state.get("verify_route") == "implement"
        breach = limit_gate(ctx, state, include_iterations=not from_check)
        if breach:
            ctx.set_stage("implement", iteration=previous_iteration)
            return {
                "stage": "implement",
                "verify_route": "guard",
                **limit_stop(
                    breach,
                    f"before implement iteration {iteration}",
                    next_instructions=state.get("instructions", ""),
                ),
            }
        ctx.set_stage("implement", iteration=iteration)
        spec = ctx.role_spec("implement", state)
        worker_session = state.get("worker_session")
        session_id = resumable_session(spec, worker_session)
        prompt_args = (
            with_retrieved(ctx.task_brief(), state, "implement"),
            ctx.bead.acceptance_criteria,
            state.get("instructions", ""),
        )
        prompt_kwargs = dict(
            history=state.get("attempts", []),
            last_checks=_checks_of(state, previous_iteration) if session_id else [],
            diff=ctx.diff(),
            memory=state.get("memory_block", ""),
            not_ours=excused_note(state.get("known_red") or {}, ctx.worktree.base_commit),
        )
        result = await call_in_session(
            ctx,
            "implement",
            spec,
            fast_track_prompt(*prompt_args, **prompt_kwargs, handover=ctx.handover()),
            fast_track_prompt(*prompt_args, **prompt_kwargs),
            session_id=session_id,
            schema=FastTrackVerdict.schema_for_agents(),
            iteration=iteration,
            retrieved_keys=lesson_keys(state, "implement"),
        )
        reported_bugs = _capture_bugs("implement", result, state, iteration)
        if limit_refused(result):
            return {
                "reported_bugs": reported_bugs,
                "iteration": iteration,
                "stage": "implement",
                "verify_route": "guard",
                **limit_stop(result.usage.get("limit") or result.error, f"during implement iteration {iteration}"),
            }
        if is_unavailable(result):
            return {
                "reported_bugs": reported_bugs,
                "iteration": iteration,
                "stage": "implement",
                "resume_to": "implement",
                "decision": _unavailable_decision("implement", result).model_dump(),
            }
        default = FastTrackVerdict(action="retry", reason="malformed or failed answer")
        verdict = answer_of("implement", result, model_cls=FastTrackVerdict, default=default)
        ctx.leave_handover("implement", verdict.handover)
        ran_checks_this_iteration = bool(_checks_of(state, previous_iteration))
        if verdict.action == "done" and not ran_checks_this_iteration:
            # Alloy enforces "minimal, not zero, verification": a done claim
            # with no check that has actually run this iteration is never
            # honored directly -- whether the model proposed no checks at all,
            # or proposed some but declared done before they ran.
            if verdict.checks:
                verdict = FastTrackVerdict(
                    action="run_check",
                    checks=verdict.checks,
                    reason=verdict.reason,
                    next_instructions=verdict.next_instructions,
                    confidence=verdict.confidence,
                )
            else:
                verdict = FastTrackVerdict(
                    action="retry",
                    reason="done claimed with no check run this iteration; Alloy requires at least one",
                    next_instructions="Propose and run at least one real verification command "
                    "(action=run_check) before claiming done.",
                )
        update: dict[str, Any] = {
            "limit_breach": None,
            "reported_bugs": reported_bugs,
            "implementer_stopped": any(bug.get("blocks_task") for bug in reported_bugs),
            "iteration": iteration,
            "worker_session": {"runner": result.runner, "session_id": result.session_id} if result.session_id else None,
            "last_instructions": state.get("instructions", ""),
            "implementer": result.runner,
            "change_summary": extract_summary(result.text) if result.ok else result.summary,
            "stage": "implement",
            "instructions": verdict.next_instructions,
        }
        update.update(review_reset(ctx, state))
        if verdict.action == "run_check":
            update.update(pending_checks=[c.model_dump() for c in verdict.checks], verify_route="run_check")
        else:
            decision_by_action = {"done": "done", "retry": "retry", "human": "human"}
            update.update(
                verify_route="guard",
                decision=JudgeDecision(
                    decision=decision_by_action[verdict.action],
                    reason=verdict.reason,
                    next_instructions=verdict.next_instructions,
                    confidence=verdict.confidence,
                ).model_dump(),
            )
            if verdict.action == "human":
                update["resume_to"] = "implement"
        return update

    return implement


def _make_node_fast_run_check(ctx: RunContext):
    async def run_check(state: FastTrackState) -> dict[str, Any]:
        iteration = state.get("iteration", 0)
        requests = [CheckRequest.model_validate(c) for c in state.get("pending_checks") or []]
        records: list[dict[str, Any]] = []
        streak = int(state.get("unrunnable_streak", 0) or 0)
        failed_required = None
        known = dict(state.get("known_red") or {})
        journal: list[str] = []
        for request in requests:
            result = await ctx.run_check(request, origin="loop")
            result.iteration = iteration
            result, known, excused = await review_red_check(ctx, result, known, iteration)
            journal += excused
            records.append(result.model_dump(mode="json"))
            if not result.runnable:
                streak += 1
                if streak >= 2:
                    return {
                        "checks": records,
                        "last_check": records[-1],
                        "unrunnable_streak": streak,
                        "iteration_checks": int(state.get("iteration_checks", 0) or 0) + len(records),
                        "pending_checks": [],
                        "known_red": known,
                        "journal": journal,
                        "verify_route": "human_gate",
                        "resume_to": "implement",
                        "decision": JudgeDecision(
                            decision="human",
                            reason="two unrunnable verification commands in a row",
                            next_instructions="Check the worktree's toolchain, then resume; implement runs again.",
                        ).model_dump(),
                    }
            else:
                streak = 0
            if request.required and not result.ok and not result.all_excused:
                failed_required = result
        update: dict[str, Any] = {
            "checks": records,
            "last_check": records[-1] if records else None,
            "unrunnable_streak": streak,
            "iteration_checks": int(state.get("iteration_checks", 0) or 0) + len(records),
            "pending_checks": [],
            "known_red": known,
            "journal": journal,
        }
        if failed_required is not None:
            reason = f"required check `{failed_required.command}` failed ({failed_required.headline()})"
            update.update(
                verify_route="guard",
                decision=JudgeDecision(
                    decision="retry",
                    reason=reason,
                    next_instructions=(
                        f"The required check `{failed_required.command}` exited "
                        f"{failed_required.exit_code}. Fix it without weakening or skipping it."
                    ),
                ).model_dump(),
            )
        else:
            update["verify_route"] = "implement"
        return update

    def route_after_fast_check(state: FastTrackState) -> str:
        return state.get("verify_route") or "implement"

    return run_check, route_after_fast_check


def route_after_fast_implement(state: FastTrackState) -> str:
    return state.get("verify_route") or "guard"


def build_graph(ctx: RunContext):
    _capture_bugs = _make_node__capture_bugs(ctx)
    implement = _make_node_fast_implement(ctx, _capture_bugs)
    run_check, route_after_fast_check = _make_node_fast_run_check(ctx)
    start_final_pass = _make_node_start_final_pass(ctx)
    guard = _make_node_guard(ctx)
    _dispatch_critics = _make_node__dispatch_critics(ctx)
    gated = bool(ctx.recipe.landing_gate)
    reviewed = has_review(ctx)
    route = _make_node_route(_dispatch_critics, gated=gated, review=reviewed)
    human_gate = _make_node_human_gate(ctx)
    route_after_human = _make_node_route_after_human()
    remember_check_hints = _make_node_remember_check_hints(ctx)
    remember_calibration = _make_node_remember_calibration(ctx)
    remember_lesson = _make_node_remember_lesson(ctx)
    finish = _make_node_finish(ctx, remember_check_hints, remember_calibration)
    harvest = _make_node_harvest(ctx, remember_lesson)

    graph = StateGraph(FastTrackState)
    graph.add_node("implement", implement)
    graph.add_node("run_check", run_check)
    graph.add_node("guard", guard)
    graph.add_node("start_final_pass", start_final_pass)
    graph.add_node("human_gate", human_gate)
    graph.add_node("finish", finish)
    graph.add_node("harvest", harvest)
    if gated:
        # A red gate check goes back to the worker as a failed check, as a
        # new iteration; see alloy.recipes.landing_gate.
        graph.add_node("landing_gate", _make_node_landing_gate(ctx))
        graph.add_conditional_edges("landing_gate", route_after_landing_gate, ["finish", "implement", "human_gate"])
    after_guard = ["implement", "human_gate", "finish", "start_final_pass", *(["landing_gate"] if gated else [])]
    if reviewed:
        # The review's accept leaves the decision `done` with `review_passed`
        # set, so `route` sends it on; a repair is a retry, back to implement.
        graph.add_node("review", _make_node_review(ctx))
        graph.add_conditional_edges("review", route, after_guard)

    graph.add_edge(START, "implement")
    graph.add_conditional_edges(
        "implement",
        route_after_fast_implement,
        {"run_check": "run_check", "guard": "guard", "human_gate": "human_gate", "escalate": END},
    )
    graph.add_conditional_edges("run_check", route_after_fast_check, ["implement", "guard", "human_gate"])
    # start_final_pass only sets `instructions`; it never proposes a check
    # itself (unlike tdd_loop's verifier_step, there is no separate role to ask
    # here). `implement` is the only node that can propose a fresh check, so
    # the final pass re-enters there, not at run_check.
    graph.add_edge("start_final_pass", "implement")
    # `route`'s "critic"/"consilium" branch is unreachable here: this recipe
    # has no consilium.critics, so _dispatch_critics always returns "implement".
    graph.add_conditional_edges("guard", route, [*after_guard, *(["review"] if reviewed else [])])
    graph.add_conditional_edges("human_gate", route_after_human, ["implement"])
    graph.add_edge("finish", "harvest")
    graph.add_edge("harvest", END)

    return graph.compile(checkpointer=ctx.checkpointer)


def initial_state(ctx: RunContext) -> FastTrackState:
    memory, retrieval = run_memory(ctx)  # a legacy run reads no live memory
    flag_stale_embed_block(ctx, memory)
    return with_retrieval(ctx, memory, retrieval, _fast_track_initial_state(ctx, memory, arm_memory(memory, retrieval)))


def _fast_track_initial_state(
    ctx: RunContext, memory: ProjectMemory | None, prompt: ProjectMemory | None
) -> FastTrackState:
    """``prompt`` (``arm_memory``) feeds what the worker prompts render;
    ``memory`` what harvest reads."""
    review = dict(review_passed=False, review_rounds=0, review=None, review_follow_ups=[]) if has_review(ctx) else {}
    return FastTrackState(
        **review,
        bead_id=ctx.bead.id,
        run_id=ctx.run_id,
        title=ctx.bead.title,
        memory_block=prompt.render() if prompt is not None else "",
        memory_check_hints=prompt.prompt_body(CHECK_HINTS_KEY) if prompt is not None else "",
        memory_pinned_checks="",
        memory_calibration="",
        memory_keys=sorted(memory.entries) if memory is not None else [],
        memory_lessons=existing_lessons(memory),
        memory_regressions={},
        iteration=0,
        consiliums=0,
        retries_on_tier=0,
        escalations=[],
        instructions="",
        implementer="",
        worker_session=None,
        pending_checks=[],
        checks=[],
        iteration_checks=0,
        unrunnable_streak=0,
        last_check=None,
        last_instructions="",
        verify_route=None,
        attempts=[],
        reported_bugs=[],
        implementer_stopped=False,
        change_summary="",
        budget_extensions=0,
        journal=[],
        final_pass=False,
        stage="starting",
        outcome=None,
        outcome_reason="",
        limit_hit=None,
        limit_breach=None,
    )
