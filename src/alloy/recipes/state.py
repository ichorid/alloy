"""Checkpoint state contracts for the TDD recipe."""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict


class TddState(TypedDict, total=False):
    bead_id: str
    run_id: str
    title: str

    context: dict[str, Any]
    memory_block: str  # rendered project memory, fixed at run start
    memory_check_hints: str  # stored alloy:check-hints body, fixed at run start
    memory_pinned_checks: str  # the operator's check-hints body, fixed at run start
    memory_calibration: str  # stored alloy:calibration body, fixed at run start
    memory_keys: list[str]  # every stored memory key, fixed at run start
    memory_lessons: dict[str, str]  # stored alloy:lesson:* bodies, fixed at run start
    memory_regressions: dict[str, str]  # refreshed after an unmerged remediation
    memory_retrieval: dict[str, Any] | None
    """memory.retrieval (alloy.memory_retrieval): the run's lesson selection,
    fixed at run start; absent (older checkpoints, retrieval off) = legacy."""
    memory_harvest_keys: list[str]
    """memory.harvest_bounded: the lessons whose bodies harvest is shown,
    fixed at run start; absent (older checkpoints, switch off) = every body."""
    complexity: str
    complexity_source: str
    retries_on_tier: int
    escalations: Annotated[list[dict[str, Any]], operator.add]
    baseline_checks: list[dict[str, Any]]  # CheckRequest dicts from the tests role
    baseline: list[dict[str, Any]] | None  # CheckResult dicts from prove_red
    baseline_repairs: int
    tests_reviews: int  # independent reviews of the tests so far
    review_notes: list[str]  # the latest review's non-blocking points, for the implementer
    tests_session: dict[str, Any] | None  # {runner, model, session_id, revision} of the last tests call
    # Branches of the tests session (see shared_verification.call_on_branch):
    # {runner, model, session_id, forked_from_revision}.
    implement_session: dict[str, Any] | None
    verifier_session: dict[str, Any] | None
    test_fingerprints: dict[str, str]  # path -> sha256 of every test file after prove_red

    iteration: int
    consiliums: int
    instructions: str
    implementer: str  # the runner that actually produced the last change

    checks: Annotated[list[dict[str, Any]], operator.add]  # CheckResult dicts, every iteration
    iteration_checks: int  # checks run in the current iteration
    judge_verify_iteration: int  # the iteration whose judge already sent the run back to verify
    verifier_stop: dict[str, Any] | None  # the VerifierAction that ended the last loop
    last_check: dict[str, Any] | None  # the most recent CheckResult
    last_instructions: str  # what the last implement call was told
    pending_check: dict[str, Any] | None  # the VerifierAction run_check_step executes
    unrunnable_streak: int  # consecutive checks that could not run
    gate_only_streak: int  # consecutive verifier actions made only of gate-only suites
    verify_more_at_checks: int | None  # len(checks) when acceptance last said verify_more
    verify_more_declined: int  # verify_more rounds asked this iteration
    verify_route: str | None  # where verifier_step / run_check_step sent the run
    acceptance: dict[str, Any] | None  # the AcceptanceVerdict after post-processing
    acceptance_route: str | None  # where acceptance_gate sent the run
    decision: dict[str, Any] | None
    change_summary: str
    attempts: Annotated[list[dict[str, Any]], operator.add]
    reported_bugs: Annotated[list[dict[str, Any]], operator.add]
    triaged_titles: list[str]  # reports the triage role has labelled
    filed_bugs: list[dict[str, Any]]  # {bead_id, title, where, severity}
    implementer_stopped: bool  # the last implement call reported blocks_task yes
    triage_route: str | None  # where the last triage sent the run
    critiques: Annotated[list[dict[str, Any]], reset_or_extend]
    budget_extensions: int
    journal: Annotated[list[str], operator.add]
    """Short entries this run appends for itself: a blocking bug folded into
    `instructions` instead of spawning a child, or a final broader check that
    came back red. `implement` sees the running history, not just the latest
    instruction -- the bead is self-contained and may take several such
    cycles, since anything a later check finds is a direct result of its own
    diff."""
    # The quick checks between implement and the verifier (alloy.recipes.handoff):
    implement_call: dict[str, Any] | None  # {runner, model, session_id} of the last implement call
    handoff_route: str | None  # "handoff_fix", or "next" (triage or the verifier)
    handoff_red: list[dict[str, Any]]  # CheckResult dicts the next repair call gets
    handoff_repairs: int  # repair calls made this iteration
    handoff_waived: list[str]  # commands left red at an earlier hand-off; the landing gate decides on them
    landing_gate_route: str | None  # where the landing gate sent the run (alloy.recipes.landing_gate)
    review_passed: bool
    review_follow_ups: list[str]
    """gated-review only (FastTrackState): the review accepted this change,
    and what it left for later. Declared here because `route` and `finish`
    read them, and LangGraph hands a node or branch only the keys of its
    annotated input schema (TddState)."""
    gate_pending: dict[str, Any] | None  # {paths, deferred, checks}: a batched landing (alloy.gate_batch)
    landing_gate_base_failures: dict[str, Any]  # gate cmd -> {files, failures} rerun on the base commit
    known_red: dict[str, str]  # failing test key -> pre-existing | flaky (alloy.recipes.known_red)
    final_pass: bool
    """True once the normal verify loop said done and Alloy sent the run back
    through the verify loop one more time asking for the broadest check
    available, in place of a separate worktree-merge landing step. A red
    result here re-enters the ordinary retry path just like any other red
    check; `final_pass` resets to False so the next `done` gets its own
    final pass."""

    stage: str
    outcome: str | None
    outcome_reason: str
    limit_hit: str | None
    refined: dict[str, Any] | None
    """The refine role's answer (`workflow_nodes.refine`), if it ran."""
    exhaustion: str | None
    """Why a limit parked the run (`workflow_nodes.classify_exhaustion`)."""
    limit_breach: str | None
    """Set by a node's limit gate (see `workflow_nodes.limit_gate`) when it
    refused to start more work because a run limit is spent; the node routes
    to guard, which turns it into the needs-human / budget-landed stop."""
    budget_landed: dict[str, Any] | None
    """Set when guard finished a budget-stopped run as done because every
    check was green on an unchanged tree (see `workflow_nodes.budget_landing`);
    the engine then marks the bead `budget-landed` for a later audit."""
    human_note: str
    implement_unavailable: bool  # implement's whole fallback chain was unavailable
    resume_to: str | None  # stage that parked the run at the human gate
    resume_target: str | None  # where human_gate sends the resumed run


class FastTrackState(TypedDict, total=False):
    """State for the `fast-track` recipe: one role implements, proposes and
    runs its own real checks, and judges its own done/retry/human. A deliberate
    subset of TddState -- only the fields fast_track's own nodes read or write,
    plus the handful of fields the reused `guard`/`finish`/`harvest`/
    `start_final_pass`/`human_gate` closures read defensively via `.get(...)`."""

    bead_id: str
    run_id: str
    title: str

    memory_block: str
    memory_check_hints: str
    memory_pinned_checks: str
    memory_calibration: str
    memory_keys: list[str]
    memory_lessons: dict[str, str]
    memory_regressions: dict[str, str]
    memory_retrieval: dict[str, Any] | None  # as TddState.memory_retrieval
    memory_harvest_keys: list[str]  # as TddState.memory_harvest_keys

    iteration: int
    consiliums: int
    retries_on_tier: int
    escalations: Annotated[list[dict[str, Any]], operator.add]

    instructions: str
    implementer: str
    worker_session: dict[str, Any] | None  # {runner, session_id} of the last implement call

    pending_checks: list[dict[str, Any]]  # CheckRequest dicts the implementer proposed
    checks: Annotated[list[dict[str, Any]], operator.add]
    iteration_checks: int
    unrunnable_streak: int
    last_check: dict[str, Any] | None
    last_instructions: str
    verify_route: str | None  # where implement / run_check sent the run

    attempts: Annotated[list[dict[str, Any]], operator.add]
    reported_bugs: Annotated[list[dict[str, Any]], operator.add]
    implementer_stopped: bool
    change_summary: str
    budget_extensions: int
    journal: Annotated[list[str], operator.add]
    final_pass: bool
    landing_gate_route: str | None
    gate_pending: dict[str, Any] | None
    landing_gate_base_failures: dict[str, Any]
    known_red: dict[str, str]
    reroute: dict[str, Any] | None  # {recipe, reason} once `escalate:` fired; the engine reroutes
    # gated-review (a `review` role): the static review before the landing gate.
    review_passed: bool  # the review accepted this change; implement resets it
    review_rounds: int  # repairs the review asked for (limits.max_review_rounds)
    review: dict[str, Any] | None  # the last CodeReviewVerdict
    review_follow_ups: list[str]  # what the review left for later; appended to outcome_reason

    stage: str
    outcome: str | None
    outcome_reason: str
    limit_hit: str | None
    limit_breach: str | None
    human_note: str
    resume_to: str | None
    resume_target: str | None
    decision: dict[str, Any] | None


class ScriptState(TypedDict, total=False):
    """State for the `script` graph: no agent, just the recipe's `prepare:`
    commands and `checks:` run in order. The indices are the resume points --
    each command is its own graph step, so a crash or a human resume never
    runs a finished prepare command (a version bump) a second time."""

    bead_id: str
    run_id: str
    title: str

    iteration: int
    prepare_index: int  # the next `prepare:` command to run
    prepare_started: int | None  # index of a prepare command checkpointed as started, not yet recorded
    check_index: int  # the next `checks:` entry to run
    prepared: Annotated[list[dict[str, Any]], operator.add]  # CheckResult dicts of prepare commands
    checks: Annotated[list[dict[str, Any]], operator.add]  # CheckResult dicts, reruns included
    last_check: dict[str, Any] | None
    flaky: Annotated[list[str], operator.add]  # commands red once, green on the isolated rerun

    instructions: str
    human_note: str
    budget_extensions: int
    retries_on_tier: int
    stage: str
    decision: dict[str, Any] | None
    outcome: str | None
    outcome_reason: str
    limit_hit: str | None
    limit_breach: str | None
    resume_to: str | None
    resume_target: str | None


class CriticInput(TypedDict):
    """Each critic sees the same evidence and nothing from its peers."""

    critic_index: int
    runner: str
    model: str | None
    evidence: str
    bead_id: str
    run_id: str
    iteration: int


def reset_or_extend(
    current: list[dict[str, Any]] | None, incoming: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """Append critiques as they arrive; a None update clears the round."""
    if incoming is None:
        return []
    return [*(current or []), *incoming]
