"""The `review` node of the gated-review recipe (fast-track plus a `review` role).

    implement -> run_check -> ... -> guard(done) -> review -> landing_gate -> finish
                                                      \\-> implement (repair)

A read-only role reads the diff, the tests the implementer changed and the
headlines of the checks it ran, and decides `accept` or `repair` against the
acceptance criteria. It never runs a test and never asks for more
verification: the landing gate and the implementer's own required checks are
the only test authority. The node never parks a run:

- accept: `review_passed` is set and `route` goes on (landing gate, or the
  final broader pass when the recipe has no gate);
- repair: an ordinary new implement iteration with the review's reason as
  instructions, at most `limits.max_review_rounds` times;
- a repair past that budget, one that says every criterion is met, or one the
  next iteration's limits would stop: accepted, the request journaled, filed
  as a P3 follow-up bug and appended to the outcome reason;
- a failed or unavailable review call, or a spent run limit: accepted
  without review, journaled.
"""

from __future__ import annotations

from typing import Any

from alloy.models import Attempt, CodeReviewVerdict, JudgeDecision
from alloy.recipes.known_red import EVALUATOR_ADVICE, excused_note
from alloy.recipes.role_prompts import log, review_prompt
from alloy.recipes.shared_verification import (
    _checks_headline,
    _checks_of,
    _implementer_changed_tests,
    classify,
    limit_gate,
)
from alloy.recipes.workflow_nodes import _file_follow_up
from alloy.runtime import RunContext

REVIEW_ROLE = "review"

REVIEW_REPAIR_PREFIX = "the review asked for a repair: "
"""Reason prefix of the retry the review hands implement on a repair."""


def has_review(ctx: RunContext) -> bool:
    """The recipe runs the review node: it names a `review` role."""
    return REVIEW_ROLE in ctx.recipe.roles


def review_reset(ctx: RunContext, state: dict[str, Any]) -> dict[str, Any]:
    """implement's update for a review recipe: a new change needs its own
    review. The final broader pass re-verifies the reviewed change and keeps
    the accept; without a `review` role nothing changes."""
    if has_review(ctx) and not state.get("final_pass"):
        return {"review_passed": False}
    return {}


def _accepted(state: dict[str, Any], verdict: CodeReviewVerdict | None, follow_ups: list[str], journal: list[str]):
    return {
        "stage": "review",
        "review_passed": True,
        "review": verdict.model_dump() if verdict is not None else None,
        "review_follow_ups": [*(state.get("review_follow_ups") or []), *follow_ups],
        "journal": journal,
    }


def _why_not_repair(ctx: RunContext, state: dict[str, Any], verdict: CodeReviewVerdict) -> str | None:
    """Why a repair verdict is accepted instead, else None."""
    if verdict.criteria_met:
        return "it says every acceptance criterion is met"
    limit = ctx.recipe.limits.max_review_rounds
    if int(state.get("review_rounds", 0) or 0) >= limit:
        return f"max_review_rounds ({limit}) is spent"
    # The repair is a new implement iteration; implement checks exactly this
    # before it starts one. Accepting beats a park on a green change.
    breach = ctx.check_limits(state)
    if breach:
        return f"another implement iteration would stop the run ({breach})"
    return None


def _make_node_review(ctx: RunContext):
    async def review(state: dict[str, Any]) -> dict[str, Any]:
        iteration = state.get("iteration", 0)
        ctx.set_stage("review", iteration=iteration)
        breach = limit_gate(ctx, state, include_iterations=False, include_checks=False)
        if breach:
            log.warning("%s: review skipped: %s", ctx.bead.id, breach)
            return _accepted(
                state, None, [], [f"iteration {iteration}: review skipped ({breach}); accepted without review"]
            )
        changed_tests = _implementer_changed_tests(ctx, state)
        # A fast-track done is judged on the checks the previous implement
        # call proposed (`_make_node_fast_implement`): those carry the
        # previous iteration number.
        checks = [*_checks_of(state, iteration - 1), *_checks_of(state, iteration)]
        default = CodeReviewVerdict(decision="accept", reason="review role failed")
        verdict = await classify(
            ctx,
            REVIEW_ROLE,
            ctx.recipe.role(REVIEW_ROLE),
            review_prompt(
                ctx.bead.acceptance_criteria,
                ctx.diff(),
                changed_tests,
                checks,
                not_ours=excused_note(state.get("known_red") or {}, ctx.worktree.base_commit, advice=EVALUATOR_ADVICE),
            ),
            model_cls=CodeReviewVerdict,
            default=default,
            iteration=iteration,
        )
        if verdict is default:
            # An unavailable or failed review never blocks: the landing gate
            # still runs.
            log.warning("%s: %s; accepted without review", ctx.bead.id, verdict.reason)
            return _accepted(
                state,
                None,
                [],
                [f"iteration {iteration}: the review could not run ({verdict.reason}); accepted without review"],
            )
        follow_ups = list(verdict.follow_ups)
        journal = [f"iteration {iteration}: review follow-up -- {item}" for item in follow_ups]
        if verdict.decision == "accept":
            journal.insert(0, f"iteration {iteration}: the review accepted -- {verdict.reason}")
            return _accepted(state, verdict, follow_ups, journal)

        why_not = _why_not_repair(ctx, state, verdict)
        if why_not is not None:
            log.warning("%s: review repair accepted instead (%s): %s", ctx.bead.id, why_not, verdict.reason)
            bug = _file_follow_up(
                ctx,
                verdict.reason,
                why=f"The review of {ctx.bead.id} asked for this repair, but {why_not}; the bead finished without it:",
            )
            unresolved = f"unresolved review repair ({why_not}): {verdict.reason}" + (f" [{bug}]" if bug else "")
            journal.insert(0, f"iteration {iteration}: {unresolved}")
            return _accepted(state, verdict, [*follow_ups, unresolved], journal)

        reason = f"{REVIEW_REPAIR_PREFIX}{verdict.reason}"
        instructions = f"The independent review asked for a repair: {verdict.reason}"
        rounds = int(state.get("review_rounds", 0) or 0) + 1
        return {
            "stage": "review",
            "review_passed": False,
            "review": verdict.model_dump(),
            "review_rounds": rounds,
            "review_follow_ups": [*(state.get("review_follow_ups") or []), *follow_ups],
            "instructions": instructions,
            "final_pass": False,
            "decision": JudgeDecision(
                decision="retry",
                reason=reason,
                next_instructions=instructions,
                confidence=verdict.confidence,
            ).model_dump(),
            "attempts": [
                Attempt(
                    iteration=iteration,
                    implementer=state.get("implementer") or ctx.role_spec("implement", state).runner,
                    change_summary=state.get("change_summary", ""),
                    checks=_checks_headline(checks),
                    decision="repair",
                    reason=reason,
                    changed_tests=changed_tests,
                ).model_dump()
            ],
            "journal": [
                f"iteration {iteration}: review round {rounds}/{ctx.recipe.limits.max_review_rounds} "
                f"asked for a repair -- {verdict.reason}",
                *journal,
            ],
        }

    return review
