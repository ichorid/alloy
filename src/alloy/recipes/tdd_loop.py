"""The `tdd-loop` recipe.

    context -> estimate -> write failing tests -> implement -> verification loop -> acceptance gate -> guard
                                         ^              |        ^        |            |  escalate ^
                                         |          <bug> reports |  red required     |  -> judge --+
                                         |              v        |  check -> guard  repair -> guard; verify_more -> loop
                                         |            triage ----+
                                         |         (blocking -> folded into instructions, back to implement;
                                         |          needs-human -> human gate)
                                         +----- synthesize <- critics (parallel)

    With `handoff:` checks, implement goes through them first, and a red one back
    to its own session without a new iteration (alloy.recipes.handoff).

    guard: done, no final pass yet -> start_final_pass -> verifier_step (once more, broadest check) -> ... -> guard
    guard: done, final pass already ran green -> finish

Everything runs directly in the primary checkout, on whatever branch is
already checked out -- no isolated worktree, no separate bead branch, no
merge. A blocking bug found mid-run, or a red result on the final broader
pass, is this task's own responsibility: it loops back to `implement` with
the finding folded into `instructions` and `journal`, never a separate bead.

Two rules shape everything below:

* the graph carries summaries and artifact paths, never transcripts; and
* only `guard` decides whether the loop continues. The judge proposes; Alloy
  disposes. An LLM can never talk its way past a limit.
"""

from __future__ import annotations

import asyncio as asyncio
from datetime import date as date
from typing import Any as Any

from langgraph.graph import END as END
from langgraph.graph import START as START
from langgraph.graph import StateGraph as StateGraph
from langgraph.types import Send as Send
from langgraph.types import interrupt as interrupt

from alloy.beads import LABEL_BUG as LABEL_BUG
from alloy.beads import LABEL_HUMAN as LABEL_HUMAN
from alloy.beads import META_DISCOVERED_IN_RUN as META_DISCOVERED_IN_RUN
from alloy.beads import META_RECIPE as META_RECIPE
from alloy.config import RoleSpec as RoleSpec
from alloy.memory_embed import is_block_stale as is_block_stale
from alloy.memory_embed import last_review_date as last_review_date
from alloy.memory_retrieval import RunRetrieval, harvest_selection, retrieval_query
from alloy.memory_retrieval import run_memory as run_memory
from alloy.memory_retrieval import run_retrieval as run_retrieval
from alloy.models import CALIBRATION_KEY as CALIBRATION_KEY
from alloy.models import CHECK_HINTS_KEY as CHECK_HINTS_KEY
from alloy.models import CONTRADICTION_KEY_PREFIX as CONTRADICTION_KEY_PREFIX
from alloy.models import EMBED_STALE_KEY as EMBED_STALE_KEY
from alloy.models import LESSON_KEY_PREFIX as LESSON_KEY_PREFIX
from alloy.models import PINNED_CHECK_HINTS_KEY as PINNED_CHECK_HINTS_KEY
from alloy.models import REGRESSION_KEY_PREFIX as REGRESSION_KEY_PREFIX
from alloy.models import AgentResult as AgentResult
from alloy.models import Attempt as Attempt
from alloy.models import BugReport as BugReport
from alloy.models import BugTriage as BugTriage
from alloy.models import CheckRequest as CheckRequest
from alloy.models import CheckResult as CheckResult
from alloy.models import ComplexityEstimate as ComplexityEstimate
from alloy.models import ContextPacket as ContextPacket
from alloy.models import Critique as Critique
from alloy.models import HarvestAnswer as HarvestAnswer
from alloy.models import JudgeDecision as JudgeDecision
from alloy.models import Outcome as Outcome
from alloy.models import ProjectMemory as ProjectMemory
from alloy.models import ReviewPlan as ReviewPlan
from alloy.models import ReviewVerdict as ReviewVerdict
from alloy.models import ReviewVerdicts as ReviewVerdicts
from alloy.models import TestsOutput as TestsOutput
from alloy.models import TestsReview as TestsReview
from alloy.models import clip as clip
from alloy.models import extract_bug_reports as extract_bug_reports
from alloy.models import format_calibration as format_calibration
from alloy.models import format_check_hints as format_check_hints
from alloy.models import is_unavailable as is_unavailable
from alloy.models import memory_hygiene as memory_hygiene
from alloy.models import merge_review_plan as merge_review_plan
from alloy.models import next_level as next_level
from alloy.models import parse_check_hints as parse_check_hints
from alloy.models import reviewable_key as reviewable_key
from alloy.models import update_calibration as update_calibration
from alloy.models import utcnow as utcnow
from alloy.models import with_provenance as with_provenance
from alloy.recipes.bug_triage import TriageFailure as TriageFailure
from alloy.recipes.bug_triage import _diffstat as _diffstat
from alloy.recipes.bug_triage import bug_acceptance as bug_acceptance
from alloy.recipes.bug_triage import bug_description as bug_description
from alloy.recipes.bug_triage import remediation_call_estimate as remediation_call_estimate
from alloy.recipes.bug_triage import scope_gate as scope_gate
from alloy.recipes.bug_triage import scope_merge_gate as scope_merge_gate
from alloy.recipes.bug_triage import triage_reports as triage_reports
from alloy.recipes.bug_triage import untriaged as untriaged
from alloy.recipes.handoff import add_handoff_nodes
from alloy.recipes.landing_gate import _make_node_landing_gate as _make_node_landing_gate
from alloy.recipes.landing_gate import route_after_landing_gate as route_after_landing_gate
from alloy.recipes.role_prompts import _TREE_SKIP_DIRS as _TREE_SKIP_DIRS
from alloy.recipes.role_prompts import ACCEPTANCE_STATIC as ACCEPTANCE_STATIC
from alloy.recipes.role_prompts import BEAD_DESIGN_OUTRANKS_MEMORY as BEAD_DESIGN_OUTRANKS_MEMORY
from alloy.recipes.role_prompts import BUG_PROTOCOL as BUG_PROTOCOL
from alloy.recipes.role_prompts import CONTEXT_SCHEMA as CONTEXT_SCHEMA
from alloy.recipes.role_prompts import CONTEXT_STATIC as CONTEXT_STATIC
from alloy.recipes.role_prompts import CRITIC_STATIC as CRITIC_STATIC
from alloy.recipes.role_prompts import ESTIMATE_STATIC as ESTIMATE_STATIC
from alloy.recipes.role_prompts import HARVEST_STATIC as HARVEST_STATIC
from alloy.recipes.role_prompts import IMPLEMENT_STATIC as IMPLEMENT_STATIC
from alloy.recipes.role_prompts import JUDGE_STATIC as JUDGE_STATIC
from alloy.recipes.role_prompts import MAX_DIFF_CHARS as MAX_DIFF_CHARS
from alloy.recipes.role_prompts import MEMORY_REVIEW_STATIC as MEMORY_REVIEW_STATIC
from alloy.recipes.role_prompts import PER_FILE_DIFF_CHARS as PER_FILE_DIFF_CHARS
from alloy.recipes.role_prompts import PROJECT_CONTEXT_CHARS as PROJECT_CONTEXT_CHARS
from alloy.recipes.role_prompts import REMEDIATION_MIN_AGENT_CALLS as REMEDIATION_MIN_AGENT_CALLS
from alloy.recipes.role_prompts import SYNTHESIZE_STATIC as SYNTHESIZE_STATIC
from alloy.recipes.role_prompts import TESTS_RESUMED as TESTS_RESUMED
from alloy.recipes.role_prompts import TESTS_REVIEW_STATIC as TESTS_REVIEW_STATIC
from alloy.recipes.role_prompts import TESTS_STATIC as TESTS_STATIC
from alloy.recipes.role_prompts import TREE_SUMMARY_LIMIT as TREE_SUMMARY_LIMIT
from alloy.recipes.role_prompts import VERIFIER_RESUMED as VERIFIER_RESUMED
from alloy.recipes.role_prompts import VERIFIER_STATIC as VERIFIER_STATIC
from alloy.recipes.role_prompts import _diff_section as _diff_section
from alloy.recipes.role_prompts import _project_layer as _project_layer
from alloy.recipes.role_prompts import _render_check_hints as _render_check_hints
from alloy.recipes.role_prompts import _render_check_lines as _render_check_lines
from alloy.recipes.role_prompts import _render_checks as _render_checks
from alloy.recipes.role_prompts import _render_context as _render_context
from alloy.recipes.role_prompts import _render_history as _render_history
from alloy.recipes.role_prompts import _render_results as _render_results
from alloy.recipes.role_prompts import _run_layer as _run_layer
from alloy.recipes.role_prompts import _task_layer as _task_layer
from alloy.recipes.role_prompts import acceptance_prompt as acceptance_prompt
from alloy.recipes.role_prompts import clip_diff as clip_diff
from alloy.recipes.role_prompts import context_prompt as context_prompt
from alloy.recipes.role_prompts import critic_prompt as critic_prompt
from alloy.recipes.role_prompts import embedded_memory_block as embedded_memory_block
from alloy.recipes.role_prompts import estimate_prompt as estimate_prompt
from alloy.recipes.role_prompts import extract_summary as extract_summary
from alloy.recipes.role_prompts import harvest_prompt as harvest_prompt
from alloy.recipes.role_prompts import implement_prompt as implement_prompt
from alloy.recipes.role_prompts import judge_prompt as judge_prompt
from alloy.recipes.role_prompts import log as log
from alloy.recipes.role_prompts import memory_review_prompt as memory_review_prompt
from alloy.recipes.role_prompts import render_project_context as render_project_context
from alloy.recipes.role_prompts import repo_tree_summary as repo_tree_summary
from alloy.recipes.role_prompts import scope_prompt as scope_prompt
from alloy.recipes.role_prompts import synthesize_prompt as synthesize_prompt
from alloy.recipes.role_prompts import tests_prompt as tests_prompt
from alloy.recipes.role_prompts import tests_review_prompt as tests_review_prompt
from alloy.recipes.role_prompts import triage_prompt as triage_prompt
from alloy.recipes.role_prompts import verifier_prompt as verifier_prompt
from alloy.recipes.shared_verification import VerifyLoop as VerifyLoop
from alloy.recipes.shared_verification import _check_hints as _check_hints
from alloy.recipes.shared_verification import _checks_headline as _checks_headline
from alloy.recipes.shared_verification import _checks_of as _checks_of
from alloy.recipes.shared_verification import _decision_from as _decision_from
from alloy.recipes.shared_verification import _evidence_packet as _evidence_packet
from alloy.recipes.shared_verification import _implementer_changed_tests as _implementer_changed_tests
from alloy.recipes.shared_verification import _is_red as _is_red
from alloy.recipes.shared_verification import _last_check_summary as _last_check_summary
from alloy.recipes.shared_verification import _retry_at_iso as _retry_at_iso
from alloy.recipes.shared_verification import _unavailable_decision as _unavailable_decision
from alloy.recipes.shared_verification import answer_of as answer_of
from alloy.recipes.shared_verification import call_in_session as call_in_session
from alloy.recipes.shared_verification import classify as classify
from alloy.recipes.shared_verification import make_verify_loop as make_verify_loop
from alloy.recipes.shared_verification import resumable_session as resumable_session
from alloy.recipes.shared_verification import was_resumed as was_resumed
from alloy.recipes.state import CriticInput as CriticInput
from alloy.recipes.state import TddState as TddState
from alloy.recipes.state import reset_or_extend as reset_or_extend
from alloy.recipes.workflow_nodes import _context_from as _context_from
from alloy.recipes.workflow_nodes import _make_node__capture_bugs as _make_node__capture_bugs
from alloy.recipes.workflow_nodes import _make_node__dispatch_critics as _make_node__dispatch_critics
from alloy.recipes.workflow_nodes import _make_node__file_bug as _make_node__file_bug
from alloy.recipes.workflow_nodes import _make_node__first_available as _make_node__first_available
from alloy.recipes.workflow_nodes import _make_node__park as _make_node__park
from alloy.recipes.workflow_nodes import _make_node_critic as _make_node_critic
from alloy.recipes.workflow_nodes import _make_node_estimate as _make_node_estimate
from alloy.recipes.workflow_nodes import _make_node_finish as _make_node_finish
from alloy.recipes.workflow_nodes import _make_node_gather_context as _make_node_gather_context
from alloy.recipes.workflow_nodes import _make_node_guard as _make_node_guard
from alloy.recipes.workflow_nodes import _make_node_harvest as _make_node_harvest
from alloy.recipes.workflow_nodes import _make_node_human_gate as _make_node_human_gate
from alloy.recipes.workflow_nodes import _make_node_implement as _make_node_implement
from alloy.recipes.workflow_nodes import _make_node_prove_red as _make_node_prove_red
from alloy.recipes.workflow_nodes import (
    _make_node_record_memory_contradictions as _make_node_record_memory_contradictions,
)
from alloy.recipes.workflow_nodes import _make_node_refine as _make_node_refine
from alloy.recipes.workflow_nodes import _make_node_remember_calibration as _make_node_remember_calibration
from alloy.recipes.workflow_nodes import _make_node_remember_check_hints as _make_node_remember_check_hints
from alloy.recipes.workflow_nodes import _make_node_remember_lesson as _make_node_remember_lesson
from alloy.recipes.workflow_nodes import _make_node_review_tests as _make_node_review_tests
from alloy.recipes.workflow_nodes import _make_node_route as _make_node_route
from alloy.recipes.workflow_nodes import _make_node_route_after_human as _make_node_route_after_human
from alloy.recipes.workflow_nodes import _make_node_route_after_implement as _make_node_route_after_implement
from alloy.recipes.workflow_nodes import _make_node_route_after_prove_red as _make_node_route_after_prove_red
from alloy.recipes.workflow_nodes import _make_node_route_after_review as _make_node_route_after_review
from alloy.recipes.workflow_nodes import _make_node_route_after_tests as _make_node_route_after_tests
from alloy.recipes.workflow_nodes import _make_node_route_after_triage as _make_node_route_after_triage
from alloy.recipes.workflow_nodes import _make_node_start_final_pass as _make_node_start_final_pass
from alloy.recipes.workflow_nodes import _make_node_synthesize as _make_node_synthesize
from alloy.recipes.workflow_nodes import _make_node_triage as _make_node_triage
from alloy.recipes.workflow_nodes import _make_node_write_tests as _make_node_write_tests
from alloy.recipes.workflow_nodes import _tests_output_from as _tests_output_from
from alloy.runtime import RunContext as RunContext
from alloy.worktree import is_test_path as is_test_path

# --------------------------------------------------------------------------
# prompts
# --------------------------------------------------------------------------


async def review_memory(ctx: RunContext, memory: ProjectMemory, *, today: date) -> ReviewPlan:
    """Plan a memory review: deterministic hygiene, then the memory_reviewer
    role's verdicts on the remaining known keys. Never writes to bd."""

    spec = ctx.recipe.memory
    hygiene = memory_hygiene(memory, spec.ttl_days, today)
    planned = ReviewPlan(items=hygiene)
    if spec.review_batching:
        return await _review_memory_batched(ctx, memory, planned, today=today)
    prompt = memory_review_prompt(
        memory,
        planned,
        embedded_block=embedded_memory_block(ctx.worktree.path, spec.instruction_files),
        tree_summary=repo_tree_summary(ctx.worktree.path),
    )
    default = ReviewVerdicts(verdicts=[])
    answer = await classify(
        ctx,
        "memory_reviewer",
        ctx.recipe.role("memory_reviewer"),
        prompt,
        model_cls=ReviewVerdicts,
        default=default,
    )
    if answer is default:
        log.warning("memory_reviewer: %s; plan is hygiene only", default.reason)
        return merge_review_plan(hygiene, None, set(memory.entries), reviewer_reason=default.reason)
    return merge_review_plan(hygiene, answer, set(memory.entries))


async def _review_memory_batched(
    ctx: RunContext, memory: ProjectMemory, planned: ReviewPlan, *, today: date
) -> ReviewPlan:
    """The batched review (alloy-cgf.7, ``memory.review_batching``): every
    reviewable entry not decided by hygiene and changed since its last
    review goes, whole, to one of several byte-budgeted reviewer calls.
    Verdicts count only for the keys of the batch that gave them; a failed
    batch leaves its keys unreviewed (the review is then incomplete)."""
    from alloy import memory_review as mr
    from alloy.recipes.role_prompts import memory_review_batch_context, memory_review_batch_prompt

    spec = ctx.recipe.memory
    hygiene = planned.items
    decided = planned.keys()
    previous = mr.load_coverage(memory)
    pending = sorted(key for key in memory.entries if reviewable_key(key) and key not in decided)
    carried = [key for key in pending if previous.get(key, {}).get("digest") == mr.entry_digest(memory, key)]
    to_send = [key for key in pending if key not in set(carried)]
    duplicates = mr.near_duplicate_clusters({key: memory.entries[key].body for key in pending})
    section = mr.REVIEW_CONTEXT_SECTION_BYTES
    context = memory_review_batch_context(
        planned,
        embedded_block=embedded_memory_block(ctx.worktree.path, spec.instruction_files),
        tree_summary=repo_tree_summary(ctx.worktree.path),
        section_chars=section,
    )
    overhead = sum(len(text.encode("utf-8")) for text in context.values()) + section + 400
    budget = max(mr.REVIEW_BATCH_BYTES - overhead, mr.REVIEW_MIN_ENTRY_BYTES)
    rows = {key: mr.review_row(memory, memory.entries[key]) for key in to_send}
    batches = mr.pack_batches([(key, rows[key]) for key in to_send], budget)

    verdicts: list[ReviewVerdict] = []
    reviewed: set[str] = set()
    failure = ""
    for index, batch in enumerate(batches, 1):
        keys = set(batch)
        prompt = memory_review_batch_prompt(
            [rows[key] for key in batch],
            batch=index,
            batches=len(batches),
            context=context,
            duplicates=[cluster for cluster in duplicates if keys.intersection(cluster)],
            section_chars=section,
        )
        default = ReviewVerdicts(verdicts=[])
        answer = await classify(
            ctx,
            "memory_reviewer",
            ctx.recipe.role("memory_reviewer"),
            prompt,
            model_cls=ReviewVerdicts,
            default=default,
        )
        if answer is default:
            log.warning("memory_reviewer batch %d/%d: %s", index, len(batches), default.reason)
            failure = failure or default.reason or "memory_reviewer gave no answer"
            continue
        reviewed |= keys
        verdicts.extend(verdict for verdict in answer.verdicts if verdict.key in keys)

    plan = merge_review_plan(
        hygiene,
        ReviewVerdicts(verdicts=verdicts),
        set(memory.entries),
        reviewer_reason=failure,
        reviewer_ok=not failure,
        covered=set(carried),
    )
    plan.batches = len(batches)
    plan.carried = carried
    plan.duplicates = duplicates
    plan.coverage = mr.review_coverage_after(
        memory, plan, previous, reviewed=reviewed, today=today, quarantine=spec.quarantine
    )
    return plan


def existing_lessons(memory: ProjectMemory | None) -> dict[str, str]:
    """The live alloy:lesson:* entries, key -> provenance-stripped body. A
    quarantined lesson keeps its key but not its text."""
    if memory is None:
        return {}
    return {
        key: entry.body if entry.quarantine is None else f"(quarantined: {entry.quarantine})"
        for key, entry in memory.entries.items()
        if key.startswith(LESSON_KEY_PREFIX)
    }


# --------------------------------------------------------------------------
# rendering helpers -- these are what keep state small
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# graph
# --------------------------------------------------------------------------


def _make_node_already_fixed(ctx: RunContext):
    async def already_fixed_step(state: TddState) -> dict[str, Any]:
        """A bug Alloy filed for failing tests that pass by now closes as done
        with nothing to commit (`known_red.already_fixed`)."""
        from alloy.models import Outcome
        from alloy.recipes.known_red import already_fixed

        reason = await already_fixed(ctx)
        if reason is None:
            return {}
        log.warning("%s: %s; closing without a change", ctx.bead.id, reason)
        return {"stage": "finish", "outcome": Outcome.DONE.value, "outcome_reason": reason}

    return already_fixed_step


def build_graph(ctx: RunContext, *, skip_context: bool = False):
    """Compile the tdd-loop graph bound to one task's runtime.

    ``skip_context`` drops the context-gathering phase entirely (no
    "context" node, no role lookup): estimate runs first, off of START,
    and every prompt that reads ``state.get("context", {})`` sees the
    empty dict it already tolerates.
    """

    _capture_bugs = _make_node__capture_bugs(ctx)
    record_memory_contradictions = _make_node_record_memory_contradictions(ctx)
    estimate = _make_node_estimate(ctx)
    refine = _make_node_refine(ctx)
    write_tests = _make_node_write_tests(ctx, _capture_bugs)
    route_after_tests = _make_node_route_after_tests()
    route_after_human = _make_node_route_after_human()
    prove_red = _make_node_prove_red(ctx)
    route_after_prove_red = _make_node_route_after_prove_red(ctx)
    route_after_review = _make_node_route_after_review()
    implement = _make_node_implement(ctx, _capture_bugs)
    route_after_implement = _make_node_route_after_implement(handoff=bool(ctx.recipe.handoff.checks))
    _first_available = _make_node__first_available(ctx)
    _park = _make_node__park()
    _file_bug = _make_node__file_bug(ctx)
    triage = _make_node_triage(ctx, _first_available, _park, _file_bug)
    route_after_triage = _make_node_route_after_triage()
    start_final_pass = _make_node_start_final_pass(ctx)
    guard = _make_node_guard(ctx)
    _dispatch_critics = _make_node__dispatch_critics(ctx)
    critic = _make_node_critic(ctx)
    synthesize = _make_node_synthesize(ctx)
    human_gate = _make_node_human_gate(ctx)
    remember_check_hints = _make_node_remember_check_hints(ctx)
    remember_calibration = _make_node_remember_calibration(ctx)
    remember_lesson = _make_node_remember_lesson(ctx)
    gather_context = _make_node_gather_context(ctx, _capture_bugs, record_memory_contradictions)
    review_tests = _make_node_review_tests(ctx, _first_available)
    gated = bool(ctx.recipe.landing_gate)
    route = _make_node_route(_dispatch_critics, gated=gated, verify_node=True)
    finish = _make_node_finish(ctx, remember_check_hints, remember_calibration)
    harvest = _make_node_harvest(ctx, remember_lesson)

    verify = make_verify_loop(ctx)

    graph = StateGraph(TddState)
    if not skip_context:
        graph.add_node("context", gather_context)
    graph.add_node("estimate", estimate)
    graph.add_node("tests", write_tests)
    graph.add_node("prove_red", prove_red)
    graph.add_node("tests_review", review_tests)
    graph.add_node("implement", implement)
    graph.add_node("triage", triage)
    graph.add_node("start_final_pass", start_final_pass)
    graph.add_node("verifier_step", verify.verifier_step)
    graph.add_node("run_check_step", verify.run_check_step)
    graph.add_node("acceptance_gate", verify.acceptance_gate)
    graph.add_node("judge", verify.judge)
    graph.add_node("guard", guard)
    graph.add_node("critic", critic, input_schema=CriticInput)
    graph.add_node("synthesize", synthesize)
    graph.add_node("human_gate", human_gate)
    graph.add_node("finish", finish)
    graph.add_node("harvest", harvest)
    if gated:
        graph.add_node("landing_gate", _make_node_landing_gate(ctx))
        graph.add_conditional_edges("landing_gate", route_after_landing_gate, ["finish", "implement", "human_gate"])

    graph.add_node("refine", refine)
    graph.add_node("already_fixed", _make_node_already_fixed(ctx))
    graph.add_edge(START, "already_fixed")
    first = "refine" if skip_context else "context"
    graph.add_conditional_edges("already_fixed", lambda state: END if state.get("outcome") else first, [END, first])
    if not skip_context:
        graph.add_edge("context", "refine")
    graph.add_edge("refine", "estimate")
    graph.add_edge("estimate", "tests")
    graph.add_conditional_edges("tests", route_after_tests, ["prove_red", "finish", "human_gate"])
    graph.add_conditional_edges(
        "prove_red",
        route_after_prove_red,
        ["tests", "tests_review", "implement", "human_gate"],
    )
    graph.add_conditional_edges("tests_review", route_after_review, ["tests", "implement"])
    graph.add_conditional_edges(
        "implement",
        route_after_implement,
        ["handoff_check", "triage", "verifier_step", "human_gate", "guard"],
    )
    add_handoff_nodes(graph, ctx, _capture_bugs)
    graph.add_conditional_edges(
        "triage",
        route_after_triage,
        ["human_gate", "implement", "verifier_step", "guard"],
    )
    graph.add_edge("start_final_pass", "verifier_step")
    graph.add_conditional_edges(
        "verifier_step",
        verify.route_after_verifier,
        ["run_check_step", "acceptance_gate", "guard", "human_gate"],
    )
    graph.add_conditional_edges(
        "run_check_step",
        verify.route_after_check,
        ["verifier_step", "guard", "human_gate"],
    )
    graph.add_conditional_edges(
        "acceptance_gate",
        verify.route_after_acceptance,
        ["guard", "verifier_step", "judge"],
    )
    graph.add_edge("judge", "guard")
    graph.add_conditional_edges(
        "guard",
        route,
        [
            "implement",
            "critic",
            "human_gate",
            "finish",
            "start_final_pass",
            "verifier_step",
            *(["landing_gate"] if gated else []),
        ],
    )
    graph.add_edge("critic", "synthesize")
    graph.add_edge("synthesize", "implement")
    graph.add_conditional_edges("human_gate", route_after_human, ["implement", "tests"])
    graph.add_edge("finish", "harvest")
    graph.add_edge("harvest", END)

    return graph.compile(checkpointer=ctx.checkpointer)


def initial_state(ctx: RunContext) -> TddState:
    memory, retrieval = run_memory(ctx)  # a legacy run reads no live memory
    flag_stale_embed_block(ctx, memory)
    return with_retrieval(ctx, memory, retrieval, _tdd_initial_state(ctx, memory, arm_memory(memory, retrieval)))


def arm_memory(memory: ProjectMemory | None, retrieval: RunRetrieval) -> ProjectMemory | None:
    """The memory the run's prompt layer renders from: the legacy render for
    the holdout (control) arm, ``memory`` itself otherwise."""
    return memory.legacy() if memory is not None and retrieval.holdout else memory


def with_retrieval(ctx: RunContext, memory: ProjectMemory | None, retrieval: RunRetrieval, state: Any) -> Any:
    """``state`` plus ``memory_retrieval`` when ``memory.retrieval`` selected
    (and persisted) lessons for this run, and plus ``memory_harvest_keys``
    with ``memory.harvest_bounded`` on; unchanged otherwise (legacy)."""
    if retrieval.snapshot is not None:
        state["memory_retrieval"] = retrieval.snapshot
    spec = ctx.recipe.memory
    if spec.enabled and spec.harvest_bounded and memory is not None:
        state["memory_harvest_keys"] = harvest_selection(memory, retrieval_query(ctx.bead))
    return state


def _tdd_initial_state(ctx: RunContext, memory: ProjectMemory | None, prompt: ProjectMemory | None) -> TddState:
    """``prompt`` (``arm_memory``) feeds what the worker prompts render;
    ``memory`` what harvest reads."""
    return TddState(
        bead_id=ctx.bead.id,
        run_id=ctx.run_id,
        title=ctx.bead.title,
        memory_block=prompt.render() if prompt is not None else "",
        memory_check_hints=prompt.prompt_body(CHECK_HINTS_KEY) if prompt is not None else "",
        memory_pinned_checks=prompt.body_of(PINNED_CHECK_HINTS_KEY) if prompt is not None else "",
        memory_calibration=prompt.body_of(CALIBRATION_KEY) if prompt is not None else "",
        memory_keys=sorted(memory.entries) if memory is not None else [],
        memory_lessons=existing_lessons(memory),
        memory_regressions={
            key: entry.body
            for key, entry in prompt.entries.items()
            if key.startswith(REGRESSION_KEY_PREFIX) and entry.quarantine is None
        }
        if prompt is not None
        else {},
        iteration=0,
        consiliums=0,
        retries_on_tier=0,
        escalations=[],
        instructions="",
        baseline_checks=[],
        baseline=None,
        baseline_repairs=0,
        tests_reviews=0,
        review_notes=[],
        tests_session=None,
        test_fingerprints={},
        implementer="",
        checks=[],
        iteration_checks=0,
        pending_check=None,
        unrunnable_streak=0,
        gate_only_streak=0,
        verifier_stop=None,
        last_check=None,
        last_instructions="",
        verify_route=None,
        acceptance=None,
        acceptance_route=None,
        verify_more_at_checks=None,
        verify_more_declined=0,
        attempts=[],
        reported_bugs=[],
        triaged_titles=[],
        filed_bugs=[],
        implementer_stopped=False,
        triage_route=None,
        critiques=[],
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


def flag_stale_embed_block(ctx: RunContext, memory: ProjectMemory | None) -> None:
    """Run start (alloy-4ef.20): when a managed embed block in the worktree's
    instruction files has drifted from the run-start memory snapshot or
    outlived its review, set ``alloy:meta:embed-stale=true`` once and leave
    one note on the bead. Files without a block are skipped; the flag itself
    carries no provenance because the scheduler forgets it after the review."""
    if memory is None or ctx.beads is None or not ctx.recipe.memory.enabled:
        return
    spec = ctx.recipe.memory
    reviewed = last_review_date(memory)
    stale = [
        name
        for name in spec.instruction_files
        if (path := ctx.worktree.path / name).is_file()
        and is_block_stale(path.read_text(encoding="utf-8"), memory, reviewed, spec)
    ]
    if not stale:
        return
    try:
        ctx.beads.remember(EMBED_STALE_KEY, "true")
    except Exception:
        log.warning("could not remember %s", EMBED_STALE_KEY, exc_info=True)
        return
    ctx.beads.note(
        ctx.bead.id,
        f"alloy: run {ctx.run_id} found a stale managed memory block in "
        + ", ".join(stale)
        + f"; set {EMBED_STALE_KEY}=true for review",
    )
