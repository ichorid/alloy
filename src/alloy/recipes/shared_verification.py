"""Shared TDD and landing verification loop."""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from dataclasses import replace
from typing import Any, Awaitable, Callable, NamedTuple

from alloy.config import RoleSpec
from alloy.memory_retrieval import retrieved_keys as lesson_keys
from alloy.memory_retrieval import with_retrieved
from alloy.models import (
    AcceptanceVerdict,
    AgentResult,
    Attempt,
    CheckResult,
    CodeReviewVerdict,
    JudgeDecision,
    ScopeVerdict,
    VerifierAction,
    clip,
    format_regression_areas,
    is_placeholder_answer,
    is_unavailable,
    parse_check_hints,
    parse_pinned_check_hints,
)
from alloy.prompts import assemble
from alloy.recipes.gate_policy import GATE_ONLY_REFUSAL, gate_only_commands, gate_only_note, is_gate_only
from alloy.recipes.known_red import EVALUATOR_ADVICE, VERIFIER_ADVICE, excused_note, review_red_check
from alloy.recipes.landing_gate import gate_checks
from alloy.recipes.role_prompts import (
    _project_layer,
    _render_history,
    _render_results,
    _run_layer,
    _task_layer,
    acceptance_prompt,
    clip_diff,
    judge_prompt,
    log,
    verifier_prompt,
)
from alloy.recipes.state import TddState
from alloy.runtime import LIMIT_REFUSED_KEY, RunContext
from alloy.step_schema import SessionStep
from alloy.verify import (
    checks_label,
    detect_commands,
    normalize_command,
    spent_check_count,
    verifier_check_requests,
)
from alloy.worktree import is_test_path


def verifier_context(state: TddState, ctx: RunContext) -> dict[str, Any]:
    """Supply ordinary repository hints when a recipe omits context gathering."""
    context = state.get("context") or {}
    if context.get("check_hints"):
        return context
    hints = _check_hints(
        [],
        ctx.bead.check_hint,
        (ctx.worktree.path, ctx.worktrees.repo),
        memory_hints=parse_check_hints(state.get("memory_check_hints", "")),
    )
    return {**context, "check_hints": hints}


def _checks_of(state: TddState, iteration: int) -> list[dict[str, Any]]:
    return [item for item in state.get("checks") or [] if item.get("iteration") == iteration]


def _checks_headline(checks: list[dict[str, Any]]) -> str:
    if not checks:
        return "(no checks run)"
    results = [CheckResult.model_validate(item) for item in checks]
    return "; ".join(f"[{result.kind}] {result.headline()}" for result in results)


def _evidence_packet(state: TddState, ctx: RunContext, diff: str) -> str:
    """A plain `str`: the packet is graph state (see CriticInput) and a layer
    of the critic and synthesize prompts, not a prompt of its own."""
    volatile = "\n\n".join(
        [
            f"## Current diff\n```diff\n{clip_diff(diff)}\n```",
            f"## Test results\n"
            f"{_render_results(_checks_of(state, state.get('iteration', 0)), state.get('verifier_stop'))}",
            f"## Attempt history\n{_render_history(state.get('attempts', [])) or '(none)'}",
        ]
    )
    regressions = format_regression_areas(
        state.get("memory_regressions") or {},
        (state.get("context") or {}).get("relevant_files") or [],
    )
    if regressions:
        volatile = f"{regressions}\n\n{volatile}"
    return str(
        assemble(
            "",
            _project_layer(state.get("memory_block", "")),
            _run_layer(state.get("context")),
            _task_layer(ctx.task_brief(), ctx.bead.acceptance_criteria),
            volatile,
        ).text
    )


async def classify(
    ctx: RunContext,
    role: str,
    spec: RoleSpec,
    prompt: str,
    *,
    model_cls,
    default,
    iteration: int = 0,
    retrieved_keys: Sequence[str] | None = None,
):
    """Validate a classifier's answer, returning the supplied default on failure.

    `retrieved_keys`: the lesson keys the prompt carries (`RunContext.call`).

    The default's reason records the failure; its identity signals defaulting.
    An answer whose reason is placeholder text ("test") is asked for once
    more, then treated as a failure.
    """
    answer = default
    for _ in range(2):
        try:
            result = await ctx.call(
                role,
                spec,
                prompt,
                schema=model_cls.schema_for_agents(),
                iteration=iteration,
                retrieved_keys=retrieved_keys,
            )
        except Exception as exc:
            default.reason = f"{role} failed: {exc}"
            return default
        answer = answer_of(role, result, model_cls=model_cls, default=default)
        if answer is default or model_cls not in _SANITY_CHECKED or not is_placeholder_answer(answer):
            return answer
        log.warning("%s answered with placeholder text (%r); asking again", role, answer.reason)
    default.reason = f"{role} failed: it answered with placeholder text twice ({answer.reason!r})"
    return default


# Gate verdicts whose `reason` is the whole signal a human later reads.
_SANITY_CHECKED = (AcceptanceVerdict, CodeReviewVerdict, ScopeVerdict)


def answer_of(role: str, result: AgentResult, *, model_cls, default):
    """`classify`'s validation step for a call made elsewhere."""
    try:
        if not result.ok:
            raise ValueError(result.error or result.summary)
        return model_cls.model_validate(result.structured)
    except Exception as exc:
        default.reason = f"{role} failed: {exc}"
        return default


def resumable_session(spec: RoleSpec, session: dict[str, Any] | None) -> str | None:
    """The tests writer's session id, if `spec`'s primary runner is the harness
    that opened it -- a cursor session cannot be resumed by claude."""
    if not session or not session.get("session_id"):
        return None
    if session.get("runner") != spec.runner:
        return None
    return str(session["session_id"])


def was_resumed(result: AgentResult) -> bool:
    return bool((result.usage or {}).get("resumed"))


async def _ask_verifier(
    ctx: RunContext,
    state: TddState,
    spec: RoleSpec,
    tests_session: dict[str, Any] | None,
    prompt_args: tuple,
    prompt_kwargs: dict[str, Any],
    iteration: int,
) -> tuple[AgentResult | None, str | None, dict[str, Any]]:
    """One verifier call: (result or None, failure reason, state update).

    With `branch_from_tests` the verifier is its own read-only branch of the
    tests writer's session (the agent that wrote the tests chooses how to
    verify them, without seeing the implementer's turns); otherwise it
    continues the tests session itself, as before."""
    prompt = verifier_prompt(*prompt_args, **prompt_kwargs, handover=ctx.handover())
    resumed_prompt = verifier_prompt(*prompt_args, **prompt_kwargs, resumed=True)
    schema = SessionStep("verifier", VerifierAction.schema_for_agents())
    exposed = lesson_keys(state, "verifier")
    if can_branch_tests_session(ctx, spec, tests_session, read_only=True) or state.get("verifier_session"):
        try:
            result, session = await call_on_branch(
                ctx,
                "verifier",
                spec,
                prompt,
                resumed_prompt,
                own=state.get("verifier_session"),
                tests_session=tests_session,
                read_only=True,
                schema=schema,
                iteration=iteration,
                retrieved_keys=exposed,
            )
        except Exception as exc:
            return None, f"verifier failed: {exc}", {}
        return result, None, {"verifier_session": session}
    session_id = resumable_session(spec, tests_session)
    try:
        result = await call_in_session(
            ctx,
            "verifier",
            spec,
            prompt,
            resumed_prompt,
            session_id=session_id,
            schema=schema,
            iteration=iteration,
            retrieved_keys=exposed,
            held_keys=session_keys(tests_session),
        )
    except Exception as exc:
        return None, f"verifier failed: {exc}", {}
    if session_id is not None and not limit_refused(result) and not was_resumed(result):
        # The session is gone (or the harness refused it): stop paying for a
        # failed resume before every fresh call.
        return result, None, {"tests_session": None}
    return result, None, {}


READ_ONLY_TWIN = {"codex": "codex-readonly", "claude-write": "claude"}
"""The read-only harness that can open a branch of a writer's session."""


def _session_spec(spec: RoleSpec, session: dict[str, Any], *, read_only: bool) -> RoleSpec | None:
    runner = session.get("runner")
    if read_only:
        runner = READ_ONLY_TWIN.get(runner, runner if runner in READ_ONLY_TWIN.values() else None)
    if not runner:
        return None
    return replace(spec, runner=runner, model=session.get("model") or spec.model, fallback=None)


def can_branch_tests_session(
    ctx: RunContext, spec: RoleSpec, tests_session: dict[str, Any] | None, *, read_only: bool
) -> bool:
    """Branching is on and the tests writer's harness can fork its session
    (cursor cannot: a cursor tests session is resumed directly, as before)."""
    if not getattr(ctx.recipe, "branch_from_tests", False):
        return False
    if not tests_session or not tests_session.get("session_id"):
        return False
    branch_spec = _session_spec(spec, tests_session, read_only=read_only)
    return branch_spec is not None and ctx.can_branch(branch_spec, fork=True)


async def call_on_branch(
    ctx: RunContext,
    role: str,
    spec: RoleSpec,
    prompt: str,
    branch_prompt: str,
    *,
    own: dict[str, Any] | None,
    tests_session: dict[str, Any] | None,
    read_only: bool,
    schema: dict[str, Any] | None = None,
    iteration: int = 0,
    retrieved_keys: Sequence[str] | None = None,
) -> tuple[AgentResult, dict[str, Any] | None]:
    """Call `role` on its own branch of the tests writer's session.

    The agent that wrote (or repaired) the tests also writes the code, and a
    second, read-only branch of the same session checks it. Each branch is a
    fork taken from the tests session as it stood when the tests were done, so
    both start with the task, the repo and the tests in context and a warm
    prompt cache, and neither sees the other's turns. The tests writer was
    never told it would implement; it learns that from the first implement
    prompt, in its own branch.

    - `own` is this role's branch from an earlier call: it is continued while
      it was forked from the current tests revision.
    - Otherwise the tests session is forked (implementer: same harness;
      verifier: that harness's read-only twin).
    - A branch that cannot be opened or fails falls back to the role's own
      configured chain, cold, with the full `prompt`; that cold session then
      becomes the role's session for later calls.

    Returns the result and the role's session to keep (None = keep nothing).
    `retrieved_keys` (the lesson keys of the role's task layer) go on a cold
    call, which sends the full prompt. A branch is sent the resumed prompt,
    which has no task layer: it records the keys its session holds instead
    (`session_keys`) -- for a fork of the tests session the tests role's
    keys, for the role's own session whatever it was opened with -- and a
    kept session remembers them.
    """
    revision = (tests_session or {}).get("revision")
    enabled = getattr(ctx.recipe, "branch_from_tests", False)
    # Without a forkable tests session (branching off, no session, or a
    # harness that cannot fork such as cursor) the role runs cold every time,
    # exactly as before; nothing is kept.
    own_or_branch_tried = False
    if enabled and tests_session and tests_session.get("session_id"):
        call_kwargs: dict[str, Any] = {}
        branch_spec: RoleSpec | None = None
        held: Sequence[str] | None = None
        if own and own.get("session_id") and own.get("forked_from_revision") == revision:
            branch_spec = replace(spec, runner=own["runner"], model=own.get("model") or spec.model, fallback=None)
            if ctx.can_branch(branch_spec, fork=False):
                call_kwargs = {"resume_session": own["session_id"]}
                held = session_keys(own)
        if not call_kwargs:
            branch_spec = _session_spec(spec, tests_session, read_only=read_only)
            if branch_spec is not None and ctx.can_branch(branch_spec, fork=True):
                call_kwargs = {"fork_session": tests_session["session_id"]}
                held = session_keys(tests_session)
        if call_kwargs and branch_spec is not None:
            own_or_branch_tried = True
            result = await ctx.call(
                role,
                branch_spec,
                branch_prompt,
                schema=schema,
                iteration=iteration,
                retrieved_keys=held,
                **call_kwargs,
            )
            if result.ok:
                session_id = result.session_id or call_kwargs.get("resume_session")
                kept = with_session_keys(
                    {
                        "runner": branch_spec.runner,
                        "model": branch_spec.model,
                        "session_id": session_id,
                        "forked_from_revision": revision,
                    },
                    held,
                )
                return result, kept if session_id else None
            if limit_refused(result):
                return result, own
            log.warning(
                "%s: its branch of the tests session on %s failed (%s); running cold",
                role,
                branch_spec.label,
                (result.error or f"exit {result.exit_code}")[:200],
            )
    result = await ctx.call(role, spec, prompt, schema=schema, iteration=iteration, retrieved_keys=retrieved_keys)
    kept = None
    if result.ok and result.session_id and own_or_branch_tried:
        # The branch could not be opened this time; the cold session takes
        # its place, so later calls of this role still continue a session.
        kept = with_session_keys(
            {
                "runner": result.runner,
                "model": result.model,
                "session_id": result.session_id,
                "forked_from_revision": revision,
            },
            retrieved_keys,
        )
    return result, kept


SESSION_KEYS = "retrieved_keys"
"""Key of a kept session record (`tests_session`, a role's own branch)
listing the lesson keys that session was given; absent = unknown (retrieval
off, or a record from before it was tracked)."""


def session_keys(session: dict[str, Any] | None) -> list[str] | None:
    """The lesson keys `session` holds (see `SESSION_KEYS`)."""
    keys = (session or {}).get(SESSION_KEYS)
    return list(keys) if isinstance(keys, list) else None


def with_session_keys(session: dict[str, Any], keys: Sequence[str] | None) -> dict[str, Any]:
    """`session` plus the keys it holds; unchanged when they are unknown, so
    a retrieval-off run's session records stay as they were."""
    return session if keys is None else {**session, SESSION_KEYS: list(keys)}


def session_record(result: AgentResult) -> dict[str, Any] | None:
    """{runner, model, session_id} to continue `result`'s session with, else None."""
    if not result.ok or not result.session_id:
        return None
    return {"runner": result.runner, "model": result.model, "session_id": result.session_id}


_OWN_SESSION: Any = object()
"""`call_in_session`'s default `held_keys`: the session is the role's own."""


async def call_in_session(
    ctx: RunContext,
    role: str,
    spec: RoleSpec,
    prompt: str,
    resumed_prompt: str,
    *,
    session_id: str | None,
    schema: dict[str, Any] | None = None,
    iteration: int = 0,
    retrieved_keys: Sequence[str] | None = None,
    held_keys: Any = _OWN_SESSION,
) -> AgentResult:
    """Call `role` inside the tests writer's session when `session_id` is set,
    else fresh with the full `prompt`.

    A resumed call that fails is retried once fresh, through the role's normal
    fallback chain; the ledger's usage_json `resumed` says which happened.
    The fresh call records `retrieved_keys` (its prompt's task layer); the
    resumed one records `held_keys`, the keys the resumed session holds
    (default: `retrieved_keys`, right when it is `role`'s own session)."""
    if session_id is not None:
        result = await ctx.call(
            role,
            replace(spec, fallback=None),
            resumed_prompt,
            schema=schema,
            iteration=iteration,
            resume_session=session_id,
            retrieved_keys=retrieved_keys if held_keys is _OWN_SESSION else held_keys,
        )
        if result.ok:
            return result
        log.warning(
            "%s: resuming session %s on %s failed (%s); running fresh",
            role,
            session_id,
            spec.label,
            (result.error or f"exit {result.exit_code}")[:200],
        )
    return await ctx.call(role, spec, prompt, schema=schema, iteration=iteration, retrieved_keys=retrieved_keys)


def _implementer_changed_tests(ctx: RunContext, state: TddState) -> list[str]:
    """Test files whose contents moved since prove_red: edited, deleted or
    added by the implementer, as opposed to written by the tests role."""
    before = state.get("test_fingerprints") or {}
    current = [path for path in ctx.worktrees.changed_files(ctx.worktree) if is_test_path(path)]
    paths = sorted(set(before) | set(current))
    after = ctx.worktrees.fingerprints(ctx.worktree, paths)
    return [path for path in paths if before.get(path) != after.get(path)]


class VerifyLoop(NamedTuple):
    """The nodes tdd-loop and land share -- the verifier's check loop, the
    acceptance gate and the judge -- plus their routing functions."""

    verifier_step: Callable[[TddState], Awaitable[dict[str, Any]]]
    route_after_verifier: Callable[[TddState], str]
    run_check_step: Callable[[TddState], Awaitable[dict[str, Any]]]
    route_after_check: Callable[[TddState], str]
    acceptance_gate: Callable[[TddState], Awaitable[dict[str, Any]]]
    route_after_acceptance: Callable[[TddState], str]
    judge: Callable[[TddState], Awaitable[dict[str, Any]]]


def _make_implementer(ctx, implementer_fallback):

    def _implementer(state: TddState) -> str:
        if state.get("implementer"):
            return str(state["implementer"])
        if implementer_fallback is not None:
            return implementer_fallback
        return ctx.role_spec("implement", state).runner

    return _implementer


LIMIT_GATE_PREFIX = "Alloy limit gate: "
"""Reason prefix of the decision a node's limit gate hands guard."""


def limit_gate(ctx, state, *, include_iterations: bool, include_checks: bool = True) -> str | None:
    """The breach a node must stop on before it starts more agent work, else
    None. Every loop edge passes one of these -- `implement` (with
    `max_iterations`, it starts a new iteration), triage, the verifier loop,
    the acceptance gate, the judge, the tests stage -- so no cycle (the
    reported-bug repair cycle implement -> triage -> implement included) can
    run past a limit just because it never reaches guard. Iteration-internal
    gates pass `include_iterations=False`: the last allowed iteration must
    still be verifiable; the acceptance gate and the judge pass
    `include_checks=False` (see `RunContext.check_limits`)."""
    return ctx.check_limits(state, include_iterations=include_iterations, include_checks=include_checks)


def limit_refused(result: AgentResult | None) -> bool:
    """`RunContext.call` refused to start the call: the wall time is spent."""
    return result is not None and bool((result.usage or {}).get(LIMIT_REFUSED_KEY))


def limit_stop(breach: str, where: str, *, next_instructions: str = "") -> dict[str, Any]:
    """State update a node's limit gate returns; the caller adds its own
    route to guard. Guard sees a plain retry plus the breach and applies the
    same needs-human / budget-landed handling as any other limit stop."""
    log.warning("limit gate %s: %s", where, breach)
    return {
        "limit_breach": breach,
        "decision": JudgeDecision(
            decision="retry",
            reason=f"{LIMIT_GATE_PREFIX}{breach} ({where})",
            next_instructions=next_instructions,
        ).model_dump(),
    }


ACCEPTANCE_REPAIR_PREFIX = "acceptance gate asked for a repair: "
"""Reason prefix of the retry the acceptance gate hands guard on a repair."""

VERIFY_MORE_BREACH_PREFIX = "acceptance asked for more verification but "
"""Reason prefix of the decision acceptance_gate hands guard when it wanted
more evidence but a run budget was spent -- the one "nothing is wrong, it
just wants more checks" stop that a budget-stop auto-land may finish."""


GATE_ONLY_AGAIN = "the verifier asked again only for gate-only suites; verification ends, the landing gate runs them"


def _gate_only_end(state: TddState, iteration: int) -> dict[str, Any]:
    """Told once that whole suites are gate-only, the verifier asked for
    nothing else (`gate_only_streak` 2): its targeted checks are done. The
    update that hands the evidence that did run to the acceptance gate
    instead of parking the run; {} otherwise."""
    if int(state.get("gate_only_streak", 0) or 0) < 2:
        return {}
    asked = gate_only_commands(_checks_of(state, iteration)[-4:])
    return {
        "gate_only_streak": 0,
        "verifier_stop": VerifierAction(
            action="stop",
            reason="Alloy ended verification: the verifier asked again only for gate-only suites ("
            + ", ".join(f"`{command}`" for command in asked)
            + "); the landing gate runs them on the final tree",
            remaining_risks=[],
        ).model_dump(),
    }


def _gate_only_prompt_note(ctx: RunContext, changed: list[str]) -> str:
    """The verifier prompt's gate-only paragraph, naming the landing-gate
    commands this diff selects; "" for a recipe without gate_only."""
    if not ctx.recipe.verification.gate_only:
        return ""
    return gate_only_note([spec.cmd for spec in gate_checks(ctx.recipe.landing_gate, changed)])


def _gate_only_streak(state: TddState, requests: list, records: list, refused: int) -> int:
    """Consecutive verifier actions made only of gate-only suites: the first
    is answered (the refusal reaches the verifier's next prompt), a second in
    a row ends verification (`_gate_only_end`); any check that ran resets it."""
    if requests and refused == len(records):
        return int(state.get("gate_only_streak", 0) or 0) + 1
    return 0


def _make_verifier_nodes(ctx):

    async def verifier_step(state: TddState) -> dict[str, Any]:
        """Ask the verifier for one action: the next check to run, or stop.

        One agent call per node so LangGraph checkpoints between the proposal
        and its execution (`run_check_step`); a run killed mid-check resumes
        with every finished check already in the state. The verifier
        proposes; Alloy enforces the budgets here. A stop, or the
        per-iteration budget, hands the evidence to the acceptance gate; the
        run-wide cap routes to guard, which parks the run like
        max_iterations."""
        iteration = state.get("iteration", 0)
        ctx.set_stage("verify", iteration=iteration)
        spec = ctx.recipe.role("verifier")
        tests_session = state.get("tests_session")
        per_iteration = ctx.recipe.verification.max_checks_per_iteration
        allowed_total = ctx.total_checks_allowed(state)
        checks = list(state.get("checks") or [])
        iteration_checks = int(state.get("iteration_checks", 0) or 0)
        total = ctx.total_checks(state)  # cached answers are free
        update: dict[str, Any] = {
            "stage": "verify",
            "pending_check": None,
            "verify_route": "acceptance_gate",
            "verifier_stop": None,
        }

        gate_only_end = _gate_only_end(state, iteration)
        if gate_only_end:
            return {**update, **gate_only_end}
        if total >= allowed_total and _checks_of(state, iteration):
            # The run's check budget is spent, but this iteration has
            # evidence: let the acceptance gate read it instead of parking a
            # run whose checks may all be green (bench calibration: finished
            # work stopped on max_total_checks). A verify_more answer goes to
            # guard as a budget stop, which `budget_landing` may still finish.
            update["verifier_stop"] = VerifierAction(
                action="stop",
                reason=f"Alloy stopped verification: the run's check budget is spent ({total} checks)",
                remaining_risks=["no further checks can run in this run"],
            ).model_dump()
            return update
        if total >= allowed_total:
            update.update(
                verify_route="guard",
                decision=JudgeDecision(
                    decision="retry",
                    reason=f"the run's verification budget is spent ({total} checks)",
                ).model_dump(),
            )
            return update
        breach = limit_gate(ctx, state, include_iterations=False)
        if breach:
            update.update(verify_route="guard", **limit_stop(breach, f"verifier in iteration {iteration}"))
            return update
        if iteration_checks >= per_iteration:
            # `pending_check` still holds the action behind the check that just ran.
            last_action = state.get("pending_check") or {}
            risks = list(last_action.get("remaining_risks") or [])
            stop = VerifierAction(
                action="stop",
                reason=f"Alloy stopped verification after {iteration_checks} checks this iteration",
                remaining_risks=[*risks, "verifier check budget exhausted"],
            )
            update["verifier_stop"] = stop.model_dump()
            return update

        failure = VerifierAction(action="stop")
        diff = ctx.diff()
        changed_before = ctx.worktrees.changed_files(ctx.worktree)
        prompt_args = (
            with_retrieved(ctx.task_brief(), state, "verifier"),
            ctx.bead.acceptance_criteria,
            verifier_context(state, ctx),
            diff,
            changed_before,
            checks,
            iteration,
            per_iteration - iteration_checks,
            allowed_total - total,
            state.get("attempts", []),
        )
        prompt_kwargs = dict(
            baseline_checks=state.get("baseline_checks", []),
            instructions=state.get("instructions", ""),
            memory=state.get("memory_block", ""),
            repo_root=ctx.worktree.path,
            pinned_checks=parse_pinned_check_hints(state.get("memory_pinned_checks", "")),
            not_ours=excused_note(state.get("known_red") or {}, ctx.worktree.base_commit, advice=VERIFIER_ADVICE),
            gate_only=_gate_only_prompt_note(ctx, changed_before),
        )
        result, error, session_update = await _ask_verifier(
            ctx, state, spec, tests_session, prompt_args, prompt_kwargs, iteration
        )
        update.update(session_update)
        if error is not None:
            failure.reason = error
        if limit_refused(result):
            update.update(
                verify_route="guard",
                **limit_stop(result.usage.get("limit") or result.error, f"verifier in iteration {iteration}"),
            )
            return update
        # The verifier is read-only by contract; an edit would let it pass
        # or fail the task for the wrong reason, so a human decides.
        changed_after = ctx.worktrees.changed_files(ctx.worktree)
        if changed_after != changed_before or ctx.diff() != diff:
            touched = sorted(set(changed_after) ^ set(changed_before)) or changed_after
            update.update(
                verify_route="human_gate",
                resume_to="implement",
                decision=JudgeDecision(
                    decision="human",
                    reason="verifier modified the worktree: " + ", ".join(touched),
                    next_instructions="Revert or keep the verifier's edits, then resume; the implementer runs again.",
                ).model_dump(),
            )
            return update
        action = failure if result is None else answer_of("verifier", result, model_cls=VerifierAction, default=failure)
        requests = verifier_check_requests(action) if action.action == "run" else []
        if action is failure or (action.action == "run" and not requests):
            why = failure.reason if action is failure else "verifier proposed a run without a command"
            stop = VerifierAction(
                action="stop",
                reason=f"verifier failed: {why}",
                remaining_risks=["verifier did not answer; no further checks were run"],
            )
            update["verifier_stop"] = stop.model_dump()
            return update
        if action.action == "stop":
            update["verifier_stop"] = action.model_dump()
            return update
        update.update(pending_check=action.model_dump(), verify_route="run_check_step")
        return update

    def route_after_verifier(state: TddState) -> str:
        return state.get("verify_route") or "acceptance_gate"

    return verifier_step, route_after_verifier


def _make_check_nodes(ctx, _implementer):

    async def run_check_step(state: TddState) -> dict[str, Any]:
        """Run the check the verifier proposed, as-is, and record the evidence.

        One command per node: the result is checkpointed before the verifier
        is asked again, so a crash here re-runs only this check. A red
        required check goes straight back to the implementer (through guard,
        so the iteration limits still apply) without a judge call; two
        unrunnable commands in a row ask a human."""
        iteration = state.get("iteration", 0)
        action = VerifierAction.model_validate(state.get("pending_check") or {})
        requests = verifier_check_requests(action)
        batch = len(requests) > 1
        iteration_checks = int(state.get("iteration_checks", 0) or 0)
        records: list[dict[str, Any]] = []
        streak = int(state.get("unrunnable_streak", 0) or 0)
        failed_required: CheckResult | None = None
        known = dict(state.get("known_red") or {})
        journal: list[str] = []
        gate_only_refused = 0

        for request in requests:
            if records and ctx.wall_time_breach():
                # The rest of a batch waits: verifier_step's gate stops the run.
                break
            if is_gate_only(request.command, ctx.recipe.verification.gate_only):
                # Not an unrunnable command: a suite the landing gate owns. It is
                # answered with an explicit refusal and never counts towards the
                # two-unrunnable-commands human stop (13 such parks, every one
                # resumed unchanged by the manager).
                result = CheckResult(**request.model_dump(), exit_code=126, refused=GATE_ONLY_REFUSAL)
                result.iteration = iteration
                records.append(result.model_dump(mode="json"))
                gate_only_refused += 1
                continue
            result = await ctx.run_check(request, origin="loop")
            result.iteration = iteration
            result, known, excused = await review_red_check(ctx, result, known, iteration)
            journal += excused
            records.append(result.model_dump(mode="json"))
            iteration_checks += not result.refused
            if not result.runnable:
                streak += 1
                if streak >= 2:
                    checks = [*(state.get("checks") or []), *records]
                    unrunnable = [CheckResult.model_validate(c) for c in checks[-2:]]
                    return {
                        "stage": "verify",
                        "checks": records,
                        "last_check": records[-1],
                        "iteration_checks": iteration_checks,
                        "unrunnable_streak": streak,
                        "known_red": known,
                        "journal": journal,
                        "verify_route": "human_gate",
                        "resume_to": "implement",
                        "decision": JudgeDecision(
                            decision="human",
                            reason="the verifier proposed two commands in a row that could "
                            "not run: " + ", ".join(f"`{c.command}` ({c.headline()})" for c in unrunnable),
                            next_instructions="Check the worktree's toolchain or tell the "
                            "implementer what to verify, then resume; the implementer "
                            "runs again.",
                        ).model_dump(),
                    }
            else:
                streak = 0
            if result.required and result.runnable and not result.ok and not result.all_excused:
                failed_required = result

        checks = [*(state.get("checks") or []), *records]
        last = CheckResult.model_validate(records[-1]) if records else None
        label = checks_label(checks)
        ctx.set_tests_summary(f"{label}, last: {last.headline()}" if last else label)
        gate_only_streak = _gate_only_streak(state, requests, records, gate_only_refused)
        update: dict[str, Any] = {
            "stage": "verify",
            "checks": records,
            "last_check": records[-1] if records else None,
            "iteration_checks": iteration_checks,
            "verify_route": "verifier_step",
            "unrunnable_streak": streak,
            "gate_only_streak": gate_only_streak,
            "known_red": known,
            "journal": journal,
        }
        if gate_only_streak >= 2:  # verifier_step ends verification without asking again
            update["journal"] = [*journal, f"iteration {iteration}: {GATE_ONLY_AGAIN}"]
            return update

        if batch:
            # After a multi-check batch the verifier sees every result and
            # decides what to do next; the red-required shortcut below only
            # applies to single-check runs.
            return update

        if failed_required is not None:
            reason = f"required check `{failed_required.command}` failed ({failed_required.headline()})"
            update.update(
                verify_route="guard",
                decision=JudgeDecision(
                    decision="retry",
                    reason=reason,
                    next_instructions=(
                        f"The required check `{failed_required.command}` exited "
                        f"{failed_required.exit_code}; see '## Failed check'. Make it pass "
                        "without weakening or skipping it."
                    ),
                ).model_dump(),
                attempts=[
                    Attempt(
                        iteration=iteration,
                        implementer=_implementer(state),
                        change_summary=state.get("change_summary", ""),
                        checks=_checks_headline(_checks_of({"checks": checks}, iteration)),
                        decision="repair",
                        reason=reason,
                    ).model_dump()
                ],
            )
        return update

    def route_after_check(state: TddState) -> str:
        return state.get("verify_route") or "verifier_step"

    return run_check_step, route_after_check


def _normalize_acceptance(verdict, verification, iteration_checks):
    if verdict.decision == "accept" and verdict.confidence < verification.min_acceptance_confidence:
        verdict = AcceptanceVerdict(
            decision="escalate",
            reason=f"{verdict.reason}; confidence below threshold",
            confidence=verdict.confidence,
        )
    if verdict.decision == "verify_more" and iteration_checks >= verification.max_checks_per_iteration:
        verdict = AcceptanceVerdict(
            decision="escalate",
            reason=f"{verdict.reason}; verifier check budget exhausted",
            confidence=verdict.confidence,
        )
    return verdict


def route_after_acceptance(state: TddState) -> str:
    return state.get("acceptance_route") or "judge"


def _make_acceptance_nodes(ctx, _implementer):

    async def acceptance_gate(state: TddState) -> dict[str, Any]:
        """A cheap semantic check after the verifier stops: is the evidence enough?

        The acceptance role proposes accept / verify_more / repair / escalate;
        Alloy post-processes deterministically. Only escalate (including low
        confidence and a failed call) reaches the judge, and guard alone can
        finalise `done`."""
        iteration = state.get("iteration", 0)
        ctx.set_stage("acceptance", iteration=iteration)
        breach = limit_gate(ctx, state, include_iterations=False, include_checks=False)
        if breach:
            return {
                "stage": "acceptance",
                "acceptance_route": "guard",
                **limit_stop(breach, f"acceptance gate in iteration {iteration}"),
            }
        spec = ctx.recipe.role("acceptance")
        verification = ctx.recipe.verification
        iteration_checks = int(state.get("iteration_checks", 0) or 0)
        checks = _checks_of(state, iteration)
        stop_raw = state.get("verifier_stop")
        stop = VerifierAction.model_validate(stop_raw) if stop_raw else None
        changed_tests = _implementer_changed_tests(ctx, state)
        verdict = await classify(
            ctx,
            "acceptance",
            spec,
            acceptance_prompt(
                ctx.bead.acceptance_criteria,
                ctx.diff(),
                changed_tests,
                checks,
                stop_raw,
                declined=int(state.get("verify_more_declined", 0) or 0),
                not_ours=excused_note(state.get("known_red") or {}, ctx.worktree.base_commit, advice=EVALUATOR_ADVICE),
            ),
            model_cls=AcceptanceVerdict,
            default=AcceptanceVerdict(decision="escalate", reason="acceptance role failed"),
            iteration=iteration,
        )
        verdict = _normalize_acceptance(verdict, verification, iteration_checks)

        # The acceptance <-> verifier cycle never passes through guard, so the run's
        # own budgets and a stalled cycle (verify_more with no new evidence) are
        # enforced here.
        # Only checks that actually ran are new evidence; a cached repeat is not.
        n_checks = spent_check_count(state.get("checks"))
        declined = int(state.get("verify_more_declined", 0) or 0)
        if verdict.decision == "verify_more":
            breach = ctx.check_limits(state)
            if breach:
                return {
                    "stage": "acceptance",
                    "acceptance": verdict.model_dump(),
                    "acceptance_route": "guard",
                    "decision": JudgeDecision(
                        decision="retry",
                        reason=f"{VERIFY_MORE_BREACH_PREFIX}{breach}",
                    ).model_dump(),
                }
            if state.get("verify_more_at_checks") == n_checks:
                verdict = AcceptanceVerdict(
                    decision="escalate",
                    reason=f"{verdict.reason}; verify_more produced no new evidence",
                    confidence=verdict.confidence,
                )

        update: dict[str, Any] = {
            "stage": "acceptance",
            "acceptance": verdict.model_dump(),
        }
        risks = "; ".join(stop.remaining_risks) if stop and stop.remaining_risks else ""
        row = dict(
            iteration=iteration,
            implementer=_implementer(state),
            change_summary=state.get("change_summary", ""),
            checks=_checks_headline(checks),
            changed_tests=changed_tests,
        )
        if verdict.decision == "accept":
            update.update(
                acceptance_route="guard",
                decision=JudgeDecision(
                    decision="done",
                    reason=f"acceptance gate: {verdict.reason}",
                    confidence=verdict.confidence,
                ).model_dump(),
            )
        elif verdict.decision == "repair":
            instructions = f"The acceptance gate asked for a repair: {verdict.reason}."
            if risks:
                instructions += f" Remaining risks: {risks}"
            reason = f"{ACCEPTANCE_REPAIR_PREFIX}{verdict.reason}"
            update.update(
                acceptance_route="guard",
                decision=JudgeDecision(
                    decision="retry",
                    reason=reason,
                    next_instructions=instructions,
                    confidence=verdict.confidence,
                ).model_dump(),
                attempts=[Attempt(**row, decision="repair", reason=reason).model_dump()],
            )
        elif verdict.decision == "verify_more":
            instructions = f"The acceptance gate found this unverified: {verdict.reason}"
            if risks:
                instructions += f" Remaining risks: {risks}"
            update.update(
                acceptance_route="verifier_step",
                verifier_stop=None,
                unrunnable_streak=0,
                verify_more_at_checks=n_checks,
                verify_more_declined=declined + 1,
                instructions=instructions,
            )
        else:
            update["acceptance_route"] = "judge"
        return update

    return acceptance_gate, route_after_acceptance


def _make_judge_node(ctx, _implementer):

    async def judge(state: TddState) -> dict[str, Any]:
        ctx.set_stage("judge", iteration=state.get("iteration", 0))
        breach = limit_gate(ctx, state, include_iterations=False, include_checks=False)
        if breach:
            return {"stage": "judge", **limit_stop(breach, f"judge in iteration {state.get('iteration', 0)}")}
        spec = ctx.recipe.role("judge")
        diff = ctx.diff()
        changed_tests = _implementer_changed_tests(ctx, state)
        prompt = judge_prompt(
            with_retrieved(ctx.task_brief(), state, "judge"),
            ctx.bead.acceptance_criteria,
            state.get("context", {}),
            diff,
            _checks_of(state, state.get("iteration", 0)),
            state.get("attempts", []),
            state.get("iteration", 0),
            ctx.limits_note(state),
            verifier_stop=state.get("verifier_stop"),
            changed_tests=changed_tests,
            memory=state.get("memory_block", ""),
            not_ours=excused_note(state.get("known_red") or {}, ctx.worktree.base_commit, advice=EVALUATOR_ADVICE),
        )
        for asked in range(2):
            result = await ctx.call(
                "judge",
                spec,
                prompt,
                schema=JudgeDecision.schema_for_agents(),
                iteration=state.get("iteration", 0),
                retrieved_keys=lesson_keys(state, "judge"),
            )
            if limit_refused(result):
                return {
                    "stage": "judge",
                    **limit_stop(result.usage.get("limit") or result.error, "judge"),
                }
            if is_unavailable(result):
                # The fallback chain is exhausted too: retrying would only burn
                # budget on a harness that cannot answer.
                return {
                    "stage": "judge",
                    "resume_to": "implement",
                    "decision": _unavailable_decision("judge", result).model_dump(),
                }
            decision = _decision_from(result, state)
            if not (result.structured and is_placeholder_answer(decision)):
                break
            if asked == 0:
                log.warning("judge answered with placeholder text (%r); asking again", decision.reason)
                continue
            decision = JudgeDecision(
                decision="human",
                reason=f"the judge answered with placeholder text twice ({decision.reason!r}); no verdict was reached",
                next_instructions="Check the evidence yourself, then resume with guidance.",
            )
        attempt = Attempt(
            iteration=state.get("iteration", 0),
            implementer=_implementer(state),
            change_summary=state.get("change_summary", ""),
            checks=_checks_headline(_checks_of(state, state.get("iteration", 0))),
            decision=decision.decision,
            reason=decision.reason,
            changed_tests=changed_tests,
        )
        return {
            "decision": decision.model_dump(),
            "attempts": [attempt.model_dump()],
            "stage": "judge",
        }

    return judge


def make_verify_loop(ctx: RunContext, *, implementer_fallback: str | None = None) -> VerifyLoop:
    """Bind the shared verify/judge nodes to one run's context.

    `implementer_fallback` labels Attempt rows when the state names no
    implementer and the recipe has no implement role to ask (land)."""

    _implementer = _make_implementer(ctx, implementer_fallback)

    verifier_step, route_after_verifier = _make_verifier_nodes(ctx)

    run_check_step, route_after_check = _make_check_nodes(ctx, _implementer)

    acceptance_gate, route_after_acceptance = _make_acceptance_nodes(ctx, _implementer)

    judge = _make_judge_node(ctx, _implementer)

    return VerifyLoop(
        verifier_step=verifier_step,
        route_after_verifier=route_after_verifier,
        run_check_step=run_check_step,
        route_after_check=route_after_check,
        acceptance_gate=acceptance_gate,
        route_after_acceptance=route_after_acceptance,
        judge=judge,
    )


def _last_check_summary(state: TddState) -> dict[str, Any] | None:
    """The human gate's `last_check` field: the last verifier check once one
    has run, else the last baseline check; None before either."""
    check = state.get("last_check")
    if not check:
        baseline = state.get("baseline") or []
        check = baseline[-1] if baseline else None
    if not check:
        return None
    return {"command": check.get("command"), "exit_code": check.get("exit_code")}


def _is_red(check: dict[str, Any]) -> bool:
    """A runnable, required check that did not pass, unless every failure
    was excused as not this bead's (pre-existing or flaky)."""
    result = CheckResult.model_validate(check)
    return result.required and result.runnable and not result.ok and not result.all_excused


def _check_target(command: str) -> str:
    """What a check runs, ignoring how it was quoted: `--plain-name=a b` and
    `--plain-name="a b"` are the same intent, the second its corrected form."""
    try:
        return " ".join(shlex.split(command))
    except ValueError:
        return " ".join(command.split())


def _latest_per_target(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The checks that decide whether an iteration is green: per target, only
    the latest *runnable* result.

    A verifier that re-runs a failed command (after fixing its quoting, or
    after the implementer's fix landed mid-iteration) and sees it pass has
    replaced the stale failure; counting both twice parked finished beads as
    needs-human. A later run that timed out or could not start proves nothing,
    so it never clears an earlier failure, and a target that was required on
    any run stays required."""
    latest: dict[str, dict[str, Any]] = {}
    required: set[str] = set()
    for check in checks:
        result = CheckResult.model_validate(check)
        target = _check_target(result.command)
        if result.required:
            required.add(target)
        if result.runnable or target not in latest:
            latest[target] = check
    return [{**check, "required": True} if target in required else check for target, check in latest.items()]


def _retry_at_iso(result) -> str | None:
    """The harness's own "available again at" time, for the human-gate payload."""
    retry_at = getattr(result, "retry_at", None)
    return retry_at.isoformat() if retry_at is not None else None


def _unavailable_decision(role: str, result) -> JudgeDecision:
    """Park at the human gate: every runner in the role's chain was unavailable."""
    return JudgeDecision(
        decision="human",
        reason=f"the {role} role could not run (primary and fallback unavailable): "
        f"{result.error or 'runner unavailable'}",
        next_instructions="Resume when a harness is available again.",
    )


def _decision_from(result, state: TddState) -> JudgeDecision:
    if result.structured:
        try:
            return JudgeDecision.model_validate(result.structured)
        except Exception:
            pass
    if not result.ok:
        return JudgeDecision(
            decision="retry",
            reason=f"judge runner failed: {result.error}",
            next_instructions="Judge was unavailable; continue from the test output.",
            retry_at=_retry_at_iso(result),
        )
    return JudgeDecision(
        decision="retry",
        reason="judge returned unparseable output; treating as retry",
        next_instructions=clip(result.text, 2000),
    )


def _check_hints(
    from_context: list[str],
    bead_hint: str | None,
    roots,
    memory_hints: list[str] | None = None,
) -> list[str]:
    """The operator's `alloy_test_cmd` hint comes first, then what the last
    DONE run's verifier could run (alloy:check-hints), then the context role's
    suggestions; autodetection from the project layout (the worktree, then the
    repository it was cut from) fills in only when the context role suggested
    nothing."""
    hints: list[str] = []
    for hint in [*(memory_hints or []), *from_context]:
        hint = normalize_command(hint) if hint else ""
        if hint and hint not in hints:
            hints.append(hint)
    if not any(from_context):
        for root in roots:
            for command in detect_commands(root):
                command = normalize_command(command)
                if command not in hints:
                    hints.append(command)
    if bead_hint:
        bead_hint = normalize_command(bead_hint)
        hints = [bead_hint] + [hint for hint in hints if hint != bead_hint]
    return hints
