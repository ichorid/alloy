"""Everything a recipe graph needs to touch the outside world.

Nodes stay declarative because all the I/O -- running a harness, running tests,
reading the diff, writing the ledger, enforcing limits -- lives here behind small
named methods.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from alloy import check_stats, jobs
from alloy import pipeline as pl
from alloy.beads import META_COMPLEXITY_ESTIMATED, META_STAGE, Bead, BeadsClient
from alloy.config import Limits, RecipeConfig, RoleSpec, resolve_max_agent_calls, resolve_max_cheap_agent_calls
from alloy.handover import clip_handover
from alloy.limits import breaker, harness_for_runner, parse_retry_at
from alloy.limits.retry import parse_limit
from alloy.models import (
    BAD_STEP_ANSWER_KEY,
    CHECK_ORIGINS,
    UNAVAILABLE_KEY,
    AgentResult,
    CheckRequest,
    CheckResult,
    ProjectMemory,
    ProjectSnapshot,
    RunnerUnavailable,
    is_unavailable,
    prompt_hash,
    timed_out,
    utcnow,
)
from alloy.paths import project_brief
from alloy.runners import RunnerRegistry
from alloy.runners.base import AGENT_ENV
from alloy.store import CHAIN_FREE_KEY, CHEAP_KEY, Store
from alloy.verify import noop_reason, run_check, spent_check_count
from alloy.worktree import Worktree, WorktreeManager, tree_fingerprint

log = logging.getLogger("alloy.runtime")

LIMIT_REFUSED_KEY = "limit_refused"
"""usage_json flag on the synthetic result `RunContext.call` returns when it
refused to start a call because the run's wall time was already spent."""

PRECALL_EXEMPT_ROLES: frozenset[str] = frozenset({"harvest", "memory_reviewer"})
"""Roles that run after the loop has ended (lesson harvest, memory review):
the pre-call wall-time stop never refuses them."""

_WEAK_LIMIT_MAX_DURATION_S = 120.0
"""A failed call whose error only says "rate limit" (no harness limit
wording) trips the runner breaker only when it failed this fast."""


@dataclass
class RunContext:
    """Bound to exactly one bead, one worktree and one workflow run."""

    bead: Bead
    recipe: RecipeConfig
    run_id: str
    worktree: Worktree
    worktrees: WorktreeManager
    registry: RunnerRegistry
    store: Store
    checkpointer: Any
    log_dir: Path
    beads: BeadsClient | None = None
    checkout_note: str = ""
    """Set by the engine; see `task_brief`."""
    recovering: bool = False
    """Set by the engine when it continues a run it did not just claim (an
    adopted orphan or a resume): `initial_state` then starts a run that may
    predate this process, so a missing retrieval selection means legacy,
    never "select now" (alloy.memory_retrieval.run_retrieval)."""
    started_monotonic: float = field(default_factory=time.monotonic)
    _stage: str = "starting"
    _iteration: int = 0
    limit_state: breaker.StateReader | None = None
    """harness -> its current rate-limit state from local files (see
    `alloy.limits.breaker.read_state`); None reads nothing, so the breaker
    relies on the limit message and probe calls alone."""
    clock: Any = utcnow
    """Aware-UTC wall clock of the runner breaker (tests pass a fake one)."""
    probe_rng: Any = None
    """random.Random for probe jitter (tests pass a seeded one)."""
    _dispatch_tier: str | None = None
    """The live-routing tier last set by `set_dispatch_tier` (statistics only)."""
    _areas: dict[str, str | None] = field(default_factory=dict)
    """tree fingerprint -> change area of the run's diff (see `check_area`)."""
    _budget_multiplier: int | None = None
    """The run's budget window (1 + human extensions) as last seen by
    `check_limits`; None until a node has consulted the limits in this
    process, in which case the pre-call wall-time check is skipped."""
    pipeline: Any = None
    """A speculative run's `alloy.pipeline.SpeculativeHandle` (None for every
    ordinary run): `run_check` waits at its transplant point first."""
    suite_lock: Path | None = None
    """The pipeline's suite lock (`Engine.suite_lock`; None at depth 1): every
    check holds it, and a speculative run's agents wait for it."""
    foreign_sessions: frozenset[str] = frozenset()
    """Harness sessions this run opened in a pipeline buffer. They are never
    resumed or forked after the run moved into the primary checkout (their
    history names buffer paths); the caller's cold fallback runs instead."""

    def task_brief(self) -> str:
        """The bead's brief as every role sees it, plus -- for an in-place run
        -- where the work lives: straight on the checked-out branch, with no
        separate bead branch for anything to be compared against."""
        brief = self.bead.task_brief()
        return f"{brief}\n\n## Checkout\n{self.checkout_note}" if self.checkout_note else brief

    def leave_handover(self, role: str, note: str) -> None:
        """Keep `note` for the next agent on this bead, in this run or a later
        one (a reroute, an escalation). An empty note keeps the previous one."""
        note = clip_handover(note)
        if note:
            self.store.set_handover(self.bead.id, note=note, run_id=self.run_id, role=role)

    def handover(self) -> str:
        return self.store.handover(self.bead.id)

    # -- agent invocation -------------------------------------------------

    async def call(
        self,
        role: str,
        spec: RoleSpec,
        prompt: str,
        *,
        schema: dict[str, Any] | None = None,
        iteration: int = 0,
        resume_session: str | None = None,
        fork_session: str | None = None,
        retrieved_keys: Sequence[str] | None = None,
    ) -> AgentResult:
        """Run one harness, always inside this task's worktree, always recorded.

        If the role names a fallback and the primary runner is unavailable,
        times out, or exits non-zero, the same prompt goes to the fallback.
        Every attempt is recorded, so the ledger shows what actually ran.

        `resume_session` continues an earlier session of the primary runner;
        `fork_session` branches a new session off one. A fallback is a
        different harness and can do neither, so it always starts cold.

        `retrieved_keys` are the lesson keys the prompt carries (None: no
        retrieval, recorded as unknown). Every ledger row of this one logical
        call -- fallbacks and timeout resumes included -- carries them and the
        same `attempt_id`, which is derived from the run, role, iteration and
        prompt, so a resume's replay of the call gets the same one too.
        """
        foreign = self._refuse_foreign_session(role, spec, resume_session or fork_session)
        if foreign is not None:
            return foreign
        exposure = {
            "retrieved_keys": retrieved_keys,
            "attempt_id": attempt_identity(self.run_id, role, iteration, prompt),
        }
        # Runner circuit breaker: a harness that recently reported a usage,
        # spend or rate limit is skipped -- no ledger row, no budget -- and
        # the chain goes straight to its fallback. The last spec of the chain
        # always runs, as a probe, even when it is marked too.
        refused = self._refuse_call(role, spec)
        if refused is not None:
            return refused
        skipped_from = spec
        spec = self._skip_blocked(role, spec)
        if spec is not skipped_from and (resume_session is not None or fork_session is not None):
            log.warning(
                "%s: dropping session %s -- %s was skipped",
                role,
                resume_session or fork_session,
                skipped_from.label,
            )
            resume_session = fork_session = None
        result = await self._call_resuming_timeouts(
            role,
            spec,
            prompt,
            schema=schema,
            iteration=iteration,
            resume_session=resume_session,
            fork_session=fork_session,
            exposure=exposure,
        )
        # The primary and its fallbacks are one logical call: only the first
        # attempt that actually ran spends the run's agent-call budget.
        counted = not is_unavailable(result)
        while not result.ok and spec.fallback is not None:
            log.warning(
                "%s: %s failed (%s); falling back to %s",
                role,
                spec.label,
                (result.error or f"exit {result.exit_code}")[:200],
                spec.fallback.label,
            )
            if resume_session is not None:
                log.warning(
                    "%s: dropping resume session %s -- %s cannot resume a %s session",
                    role,
                    resume_session,
                    spec.fallback.label,
                    spec.label,
                )
                resume_session = None
            refused = self._refuse_call(role, spec.fallback)
            if refused is not None:
                # The primary already spent the window; a fallback would only
                # push the run further past its wall-time limit.
                return refused
            spec = self._skip_blocked(role, spec.fallback)
            result = await self._call_resuming_timeouts(
                role,
                spec,
                prompt,
                schema=schema,
                iteration=iteration,
                resume_session=None,
                chain_free=counted,
                exposure=exposure,
            )
            counted = counted or not is_unavailable(result)
        if self.pipeline is not None and result.session_id:
            self.pipeline.note_session(result.session_id)
        return result

    def _refuse_foreign_session(self, role: str, spec: RoleSpec, session: str | None) -> AgentResult | None:
        """A synthetic failed call for a session opened in a pipeline buffer
        (`foreign_sessions`); every session-continuing caller then starts the
        role cold with its full prompt. No ledger row, no budget."""
        if not session or session not in self.foreign_sessions:
            return None
        log.info("%s: not continuing session %s -- it was opened in a pipeline buffer", role, session)
        now = utcnow()
        return AgentResult(
            runner=spec.runner,
            model=spec.model,
            ok=False,
            exit_code=-1,
            started_at=now,
            ended_at=now,
            duration_s=0.0,
            error=f"alloy: session {session} was opened in a pipeline buffer; starting cold",
            usage={UNAVAILABLE_KEY: True, "pipeline_session": session},
        )

    async def _call_resuming_timeouts(
        self,
        role: str,
        spec: RoleSpec,
        prompt: str,
        *,
        schema: dict[str, Any] | None,
        iteration: int,
        resume_session: str | None,
        fork_session: str | None = None,
        chain_free: bool = False,
        exposure: Mapping[str, Any] | None = None,
    ) -> AgentResult:
        """One attempt of `spec`; a call Alloy stopped at the role's time limit
        then continues its own session (`limits.timeout_resumes` times, 1 by
        default) before the chain falls back to a cold harness: the session
        still has its prompt cache warm and knows what it already did.

        Only a time-limit stop resumes. A harness that failed, or reported a
        usage, spend or token limit, goes to the fallback as before -- resuming
        a session that ran out of context or quota would just fail again. A
        resumed attempt is part of the same logical call (no extra agent-call
        budget) and is still refused once the run's wall time is spent."""
        result = await self._call_one(
            role,
            spec,
            prompt,
            schema=schema,
            iteration=iteration,
            resume_session=resume_session,
            fork_session=fork_session,
            chain_free=chain_free,
            exposure=exposure,
        )
        if (result.usage or {}).get(BAD_STEP_ANSWER_KEY) and result.session_id and self._can_resume(spec):
            # The shared tool cannot require the step's key, so the harness's
            # own schema retries do not cover it: ask once more, in the session.
            if self._refuse_call(role, spec) is None:
                result = await self._call_one(
                    role,
                    spec,
                    f"Your answer was rejected ({result.error}). Call StructuredOutput again with the same "
                    "content, corrected. Do no other work.",
                    schema=schema,
                    iteration=iteration,
                    resume_session=result.session_id,
                    chain_free=True,
                    exposure=exposure,
                )
        limits = getattr(self.recipe, "limits", None)
        allowed = getattr(limits, "timeout_resumes", 0) if limits is not None else 0
        resumes = 0
        while timed_out(result) and result.session_id and resumes < allowed and self._can_resume(spec):
            if self._refuse_call(role, spec) is not None:
                return result
            resumes += 1
            log.warning(
                "%s: %s stopped at its time limit; resuming its session %s (%d/%d) instead of starting cold",
                role,
                spec.label,
                result.session_id,
                resumes,
                allowed,
            )
            result = await self._call_one(
                role,
                spec,
                timeout_resume_prompt(spec),
                schema=schema,
                iteration=iteration,
                resume_session=result.session_id,
                chain_free=True,
                exposure=exposure,
            )
        return result

    def can_branch(self, spec: RoleSpec, *, fork: bool) -> bool:
        """Whether `spec`'s harness can fork (`fork=True`) or resume a session
        right now: it supports it and the breaker has not marked it."""
        if not fork:
            return self._can_resume(spec)
        try:
            runner = self.registry.get(spec.runner)
        except RunnerUnavailable:
            return False
        can_fork = getattr(runner, "can_fork", None)
        return bool(can_fork and can_fork()) and not self._breaker_entries(spec)

    def _can_resume(self, spec: RoleSpec) -> bool:
        """The harness can continue a session and the breaker has not marked
        it unavailable since the call started."""
        try:
            runner = self.registry.get(spec.runner)
        except RunnerUnavailable:
            return False
        if not _accepts_kwarg(runner, "resume_session"):
            return False
        try:
            if "resume_session" not in inspect.signature(runner.build_command).parameters:
                return False
        except (TypeError, ValueError):
            return False
        return not self._breaker_entries(spec)

    def wall_time_breach(self) -> str | None:
        """The wall-time breach under the last budget window `check_limits`
        saw, or None (also when no window is known yet in this process)."""
        if self._budget_multiplier is None:
            return None
        limits = getattr(self.recipe, "limits", None)
        if limits is None:
            return None
        return self._wall_breach(limits.max_wall_time_minutes * self._budget_multiplier)

    def _wall_breach(self, allowed_minutes: float) -> str | None:
        elapsed = self.elapsed()
        allowed_wall = timedelta(minutes=allowed_minutes)
        if elapsed > allowed_wall:
            return (
                f"max_wall_time reached ({elapsed.total_seconds() / 60:.0f}m/{allowed_wall.total_seconds() / 60:.0f}m)"
            )
        return None

    def _refuse_call(self, role: str, spec: RoleSpec) -> AgentResult | None:
        """Wall time is checked before every agent call, not only between
        nodes: a call that would start after the run's wall-time budget is
        spent is not started. The synthetic failed result leaves no ledger
        row and spends no budget; the node's own limit gate (or guard) turns
        the breach into the usual needs-human / budget-landed stop."""
        if role in PRECALL_EXEMPT_ROLES:
            return None
        breach = self.wall_time_breach()
        if breach is None:
            return None
        log.warning("%s: not calling %s -- %s", role, spec.label, breach)
        now = utcnow()
        return AgentResult(
            runner=spec.runner,
            model=spec.model,
            ok=False,
            exit_code=-1,
            started_at=now,
            ended_at=now,
            duration_s=0.0,
            error=f"alloy: {breach}; the call was not started",
            usage={LIMIT_REFUSED_KEY: True, "limit": breach},
        )

    def _skip_blocked(self, role: str, spec: RoleSpec) -> RoleSpec:
        """The first spec of the chain starting at `spec` whose harness the
        breaker lets run; the chain's last spec when every one is marked (it
        runs as a probe). A blocked spec with a fallback also runs as a probe
        when its probe is due (`_claim_probe`). Skipped specs leave no ledger
        row and spend nothing."""
        while True:
            entries = self._breaker_entries(spec)
            if not entries:
                return spec
            blocked_until = entries[0]["until_dt"]
            if spec.fallback is None:
                log.warning(
                    "%s: %s is marked unavailable until %s but is the last runner in the chain; probing it",
                    role,
                    spec.label,
                    blocked_until.isoformat(),
                )
                return spec
            if self._claim_probe(entries):
                log.warning(
                    "%s: %s is marked unavailable until %s (%s window); probing it once in case it was reset early",
                    role,
                    spec.label,
                    blocked_until.isoformat(),
                    entries[0]["window"],
                )
                return spec
            log.warning(
                "%s: skipping %s -- harness marked unavailable until %s (%s window); using %s",
                role,
                spec.label,
                blocked_until.isoformat(),
                entries[0]["window"],
                spec.fallback.label,
            )
            spec = spec.fallback

    def _breaker_entries(self, spec: RoleSpec) -> list[dict[str, Any]]:
        """Active breaker rows covering `spec`, latest `until` first, after
        re-checking the harness's rate-limit state (rows whose blocking
        windows reset early are cleared here)."""
        harness = harness_for_runner(spec.runner)
        if harness is None:
            return []
        try:
            now = self.clock()
            entries = self.store.runner_breaker_entries(harness, spec.model, now=now)
            if entries and self.limit_state is not None:
                entries = [e for e in entries if not self._recheck(e, now)]
            return entries
        except Exception:
            log.warning("runner breaker lookup failed for %s", spec.label, exc_info=True)
            return []

    def _recheck(self, entry: dict[str, Any], now: datetime) -> bool:
        """Re-read the harness's state for one row at most every
        `breaker.CHECK_INTERVAL`; True when it cleared the row early.
        Per-model rows are never re-checked (the state is per harness)."""
        if entry["model"]:
            return False
        last = _parse_time(entry["checked_at"]) or entry["marked_dt"]
        if last is not None and now - last < breaker.CHECK_INTERVAL:
            return False
        sample = self.limit_state(entry["harness"]) if self.limit_state is not None else None
        verdict = None
        if entry["marked_dt"] is not None:
            verdict = breaker.recovery_verdict(
                sample,
                window=entry["window"],
                window_keys=entry["window_keys"],
                marked_at=entry["marked_dt"],
                now=now,
            )
        if verdict == "reset":
            self.store.clear_breaker_entry(entry["harness"], entry["model"])
            log.warning(
                "breaker cleared early: %s reset detected (%s, was marked until %s)",
                entry["window"],
                entry["harness"],
                entry["until_dt"].isoformat(),
            )
            return True
        # Fresh state that still shows the window exhausted makes a probe
        # pointless: push it out.
        pushed = breaker.next_probe_at(now, self.probe_rng) if verdict == "blocked" else None
        self.store.set_breaker_checked(entry["harness"], entry["model"], now, next_probe_at=pushed)
        return False

    def _claim_probe(self, entries: list[dict[str, Any]]) -> bool:
        """Whether a call that would skip this runner probes it instead: every
        covering row's probe is due (`next_probe_at`, else `marked_at` +
        `PROBE_INTERVAL`) and lies before its `until`. Claiming moves
        `next_probe_at` on, so concurrent calls probe once per interval."""
        try:
            now = self.clock()
            for entry in entries:
                due = _parse_time(entry["next_probe_at"])
                if due is None and entry["marked_dt"] is not None:
                    due = entry["marked_dt"] + breaker.PROBE_INTERVAL
                if due is None or due > now or due >= entry["until_dt"]:
                    return False
            for entry in entries:
                next_at = breaker.next_probe_at(now, self.probe_rng)
                if not self.store.claim_breaker_probe(
                    entry["harness"], entry["model"], entry["next_probe_at"], next_at
                ):
                    return False
            return True
        except Exception:
            log.warning("runner breaker probe claim failed", exc_info=True)
            return False

    def _update_breaker(self, spec: RoleSpec, result: AgentResult) -> None:
        """Mark the harness unavailable after a limit, clear it after a success."""
        harness = harness_for_runner(spec.runner)
        if harness is None:
            return
        try:
            if result.ok:
                self.store.clear_runner_unavailable(harness, spec.model)
                return
            now = self.clock()
            hit = parse_limit(result.error or result.text, now=now.astimezone().replace(tzinfo=None))
            if hit is None or (not hit.strong and result.duration_s > _WEAK_LIMIT_MAX_DURATION_S):
                # A bare "rate limit" in the answer of a call that worked for
                # minutes is more likely the task's own subject than a limit.
                return
            model = spec.model if hit.model_scoped else None
            # Per-model limits are not in the per-harness state.
            sample = None
            if model is None and self.limit_state is not None:
                try:
                    sample = self.limit_state(harness)
                except Exception:
                    log.warning("rate-limit state read failed for %s", harness, exc_info=True)
            available = breaker.resolve(hit, sample, failed_at=result.started_at, now=now)
            until = available.until.astimezone()
            self.store.mark_runner_unavailable(
                harness,
                until,
                model=model,
                reason=hit.reason,
                parsed=available.source != "default",
                window=available.window,
                source=available.source,
                window_keys=available.window_keys,
                next_probe_at=breaker.next_probe_at(now, self.probe_rng),
                now=now,
            )
            log.warning(
                "runner breaker: %s%s marked unavailable until %s (%s window; time from %s)",
                harness,
                f":{model}" if model else "",
                until.isoformat(),
                available.window,
                {"window": "the harness's rate-limit state", "message": "the message"}.get(
                    available.source, "no reset time given; default wait"
                ),
            )
        except Exception:
            log.warning("runner breaker update failed for %s", spec.label, exc_info=True)

    def _annotate(self, role: str, spec: RoleSpec, result: AgentResult, *, chain_free: bool) -> None:
        """Budget flags for the ledger row, and the runner breaker's verdict."""
        if chain_free:
            result.usage = {**result.usage, CHAIN_FREE_KEY: True}
        if self._is_cheap_role(role):
            result.usage = {**result.usage, CHEAP_KEY: True}
        self._update_breaker(spec, result)

    def _is_cheap_role(self, role: str) -> bool:
        limits = getattr(self.recipe, "limits", None)
        return bool(limits is not None and limits.is_cheap_role(role))

    async def _call_one(
        self,
        role: str,
        spec: RoleSpec,
        prompt: str,
        *,
        schema: dict[str, Any] | None,
        iteration: int,
        resume_session: str | None = None,
        fork_session: str | None = None,
        chain_free: bool = False,
        exposure: Mapping[str, Any] | None = None,
    ) -> AgentResult:
        """One harness invocation, visible in `inflight_calls` while it runs
        and moved into `agent_calls` in the same transaction when it ends."""
        log.info("%s: calling %s (iteration %d)", role, spec.label, iteration)
        call_id = uuid.uuid4().hex
        self.store.start_call(
            call_id,
            run_id=self.run_id,
            bead_id=self.bead.id,
            role=role,
            runner=spec.runner,
            model=spec.model,
        )
        finished = False
        try:
            try:
                runner = self.registry.get(spec.runner)
                jobs_dir = self.log_dir / "jobs" / call_id
                extra = self._run_kwargs(runner, spec, call_id, resume_session, fork_session, jobs_dir, role)
                try:
                    result = await runner.run(
                        prompt,
                        self.worktree.path,
                        model=spec.model,
                        timeout=spec.timeout,
                        structured_schema=schema,
                        **extra,
                    )
                finally:
                    # Success, failure, time limit or cancellation: a job the
                    # agent started detached (setsid) escaped the harness's
                    # process-tree kill, so stop it here.
                    self._reap_jobs(role, jobs_dir)
            except RunnerUnavailable as exc:
                now = utcnow()
                result = AgentResult(
                    runner=spec.runner,
                    model=spec.model,
                    ok=False,
                    exit_code=127,
                    started_at=now,
                    ended_at=now,
                    duration_s=0.0,
                    error=str(exc),
                )
            _record_session(result, resume_session, fork_session)
            if not result.ok and result.retry_at is None:
                # journal 38: "resets 1:20am" is local wall-clock time; keep it
                # timezone-aware so the scheduler can compare it with utcnow().
                retry_at = parse_retry_at(result.error or result.text, now=datetime.now())
                if retry_at is not None:
                    result.retry_at = retry_at.astimezone()
            if is_unavailable(result):
                # The harness never ran (missing binary, spend or rate limit):
                # the ledger keeps the row but it does not spend the run's
                # agent-call budget.
                result.usage = {**result.usage, UNAVAILABLE_KEY: True}
            self._annotate(role, spec, result, chain_free=chain_free)
            self.store.finish_call(
                call_id,
                run_id=self.run_id,
                bead_id=self.bead.id,
                role=role,
                iteration=iteration,
                result=result,
                **(exposure or {}),
                effort=spec.effort,
                model_alias=spec.model,
                harness=harness_for_runner(spec.runner),
                tier=self._dispatch_tier,
            )
            finished = True
        finally:
            if not finished:
                self.store.discard_call(call_id)
        log.info(
            "%s: %s %s in %.0fs%s",
            role,
            result.runner,
            "ok" if result.ok else f"failed (exit {result.exit_code})",
            result.duration_s,
            f" -- {result.error[:200]}" if result.error else "",
        )
        return result

    def _run_kwargs(
        self,
        runner: Any,
        spec: RoleSpec,
        call_id: str,
        resume_session: str | None,
        fork_session: str | None,
        jobs_dir: Path,
        role: str,
    ) -> dict[str, Any]:
        """The optional `run` keywords this runner declares."""
        extra: dict[str, Any] = {}
        if _accepts_on_spawn(runner):
            # journal 9: the row exists before the harness does; the
            # pid lands on it as soon as the spawn succeeds.
            extra["on_spawn"] = lambda pid: self.store.set_call_pid(call_id, pid)
        if spec.effort is not None and _accepts_kwarg(runner, "effort"):
            extra["effort"] = spec.effort
        if resume_session is not None and _accepts_kwarg(runner, "resume_session"):
            extra["resume_session"] = resume_session
        if fork_session is not None and _accepts_kwarg(runner, "fork_session"):
            extra["fork_session"] = fork_session
        if _accepts_kwarg(runner, "env"):
            extra["env"] = {**self._jobs_env(runner, jobs_dir), AGENT_ENV: role}
            if self.pipeline is not None and self.pipeline.promoted is None and self.suite_lock is not None:
                # In a pipeline buffer: the agent's own suites wait for the
                # suite lock the head's checks hold (docs/pipeline.md, rule 3).
                guard = pl.write_guard(self.log_dir / "pipeline-guard")
                extra["env"].update(pl.guard_env(guard, self.suite_lock, base_env={**os.environ, **extra["env"]}))
        return extra

    def _jobs_env(self, runner: Any, jobs_dir: Path) -> dict[str, str]:
        """The call's own `ALLOY_JOBS_DIR` (one per call: a job never outlives
        the call that started it, so nothing in it is ever another call's),
        the recipe's job limits, and `alloy` on PATH."""
        limits = getattr(self.recipe, "limits", None) or Limits()
        return jobs.agent_env(
            jobs_dir,
            jobs.write_shim(self.log_dir / "bin"),
            wait_minutes=limits.job_wait_minutes,
            abandon_minutes=limits.job_abandon_minutes,
            base_env={**os.environ, **(getattr(runner, "env_overrides", None) or {})},
        )

    def _reap_jobs(self, role: str, jobs_dir: Path) -> None:
        if not jobs_dir.is_dir():
            return
        try:
            stopped = jobs.reap(jobs_dir)
        except Exception:
            log.warning("%s: could not stop the jobs in %s", role, jobs_dir, exc_info=True)
            return
        if stopped:
            log.info("%s: stopped %d job(s) the agent left running: %s", role, len(stopped), ", ".join(stopped))

    # -- project memory ---------------------------------------------------

    def project_memory(self) -> ProjectMemory | None:
        """The project memories for this run, or None when memory is disabled,
        no beads client is bound, or bd failed.

        Read from `bd memories` once, at run start, by `initial_state`; what
        the run needs from it lives in graph state so resumes and every
        iteration reuse the same snapshot."""
        spec = self.recipe.memory
        if not spec.enabled or self.beads is None:
            return None
        try:
            memories = self.beads.memories()
        except Exception:
            log.warning("bd memories failed; running without project memory", exc_info=True)
            return None
        return ProjectMemory.from_raw(memories, spec)

    def memory_block(self) -> str:
        """The rendered project memory block for this run's prompts; empty
        when there is no memory to render."""
        memory = self.project_memory()
        return memory.render() if memory is not None else ""

    # -- project context --------------------------------------------------

    def project_context(self, state: Mapping[str, Any] | None = None) -> str:
        """The project context packet for the scope and triage roles.

        Rebuilt on every call because the bead graph moves while a run is
        paused; `state` (the graph state, when the caller has it) supplies the
        attempt history and remediations of this run."""
        from alloy.recipes.tdd_loop import render_project_context

        snapshot = ProjectSnapshot()
        if self.beads is not None:
            try:
                snapshot = self.beads.project_snapshot(self.bead.id)
            except Exception:
                log.warning("project snapshot for %s failed", self.bead.id, exc_info=True)
        state = state or {}
        iteration = state.get("iteration")
        if iteration is None:
            record = self.store.get_run(self.run_id)
            iteration = record.get("iteration") if record else None
        return render_project_context(
            snapshot,
            project_brief(self.worktrees.repo),
            list(state.get("attempts") or []),
            list(state.get("remediations") or []),
            iteration=iteration,
        )

    # -- deterministic work -----------------------------------------------

    async def run_check(
        self, request: CheckRequest, *, timeout_s: float | None = None, origin: str = "unknown"
    ) -> CheckResult:
        """Run one check -- or, when this run already saw the exact same
        command pass against the same worktree fingerprint, return that
        passing result again (`cached=True`) without spending wall time.

        Only passes are reused, and only when the check itself left the tree
        as it found it; a failure always re-runs. `timeout_s` overrides
        `verification.max_command_timeout_minutes` for an operator-declared
        command (a `script` recipe's own `timeout_minutes`). `origin` (`loop`
        or `gate`) is recorded on an executed result; a cached result keeps
        the origin of the execution it reuses (`CheckResult.origin`).

        A speculative run (`pipeline`) first waits at its transplant point:
        no check ever runs in a pipeline buffer (docs/pipeline.md)."""
        if self.pipeline is not None:
            await self.pipeline.before_check(self)
        index = len(list(self.log_dir.glob("check-*.log"))) if self.log_dir.is_dir() else 0
        path = getattr(self.worktree, "path", None)
        started_at = utcnow()
        before = await asyncio.to_thread(tree_fingerprint, path) if path is not None else ""
        if before and not noop_reason(request.command):
            cached = self._cached_check(request, before, index)
            if cached is not None:
                await self._record_check(cached, origin, started_at, before)
                return cached
        try:
            async with pl.holding_suite_lock(self.suite_lock):
                result = await run_check(
                    request,
                    self.worktree.path,
                    timeout_s=(
                        self.recipe.verification.max_command_timeout_minutes * 60 if timeout_s is None else timeout_s
                    ),
                    log_dir=self.log_dir,
                    index=index,
                    queue_wait=self.recipe.verification.queue_wait,
                )
        except BaseException:
            # Cancelled (operator stop/cancel) or crashed mid-check: the time
            # it took is still spent, so it is recorded before re-raising.
            interrupted = CheckResult(**request.model_dump(), exit_code=-1)
            interrupted.origin = origin if origin in CHECK_ORIGINS else "unknown"
            self._record_check_now(interrupted, started_at, before, outcome=check_stats.OUTCOME_INTERRUPTED)
            raise
        after = await asyncio.to_thread(tree_fingerprint, path) if path is not None else ""
        result.fingerprint = after
        result.origin = origin if origin in CHECK_ORIGINS else "unknown"
        await self._record_check(result, origin, started_at, before)
        if result.ok and before and after == before:
            try:
                self.store.cache_check(self.run_id, request.command, before, result.model_dump(mode="json"))
            except Exception:
                log.warning("could not cache check %s", request.command, exc_info=True)
        return result

    def check_area(self, fingerprint: str) -> str | None:
        """The change area (`check_stats.classify_area`) of the run's diff on
        the tree `fingerprint`; computed once per tree, None when unknown."""
        if fingerprint and fingerprint in self._areas:
            return self._areas[fingerprint]
        path = getattr(self.worktree, "path", None)
        base = getattr(self.worktree, "base_commit", None)
        paths = check_stats.changed_paths(path, base) if path is not None else None
        area = check_stats.classify_area(paths) if paths is not None else None
        if fingerprint:
            self._areas[fingerprint] = area
        return area

    async def _record_check(self, result: CheckResult, origin: str, started_at: datetime, fingerprint: str) -> None:
        """Statistics only (docs/stats.md): never raises, never changes `result`."""
        try:
            area = await asyncio.to_thread(self.check_area, fingerprint)
        except Exception:
            area = None
        self._record_check_now(result, started_at, fingerprint, area=area)

    def _record_check_now(
        self,
        result: CheckResult,
        started_at: datetime,
        fingerprint: str,
        *,
        area: str | None = None,
        outcome: str | None = None,
        stage: str | None = None,
    ) -> None:
        try:
            row = check_stats.check_row(
                result,
                run_id=self.run_id,
                bead_id=self.bead.id,
                iteration=self._iteration,
                stage=stage or check_stats.check_stage(result.origin, self._stage),
                run_stage=self._stage,
                started_at=started_at,
                ended_at=utcnow(),
                fingerprint=fingerprint,
                area=area if area is not None else self._areas.get(fingerprint),
                outcome=outcome,
            )
            check_stats.record_check(self.store, row)
        except Exception:
            log.warning("could not record check statistics for %s", result.command, exc_info=True)

    def record_direct_check(self, result: CheckResult, started_at: datetime, *, stage: str) -> None:
        """Record a check run outside `run_check` (known_red's reruns)."""
        self._record_check_now(result, started_at, "", stage=stage)

    def _cached_check(self, request: CheckRequest, fingerprint: str, index: int) -> CheckResult | None:
        try:
            raw = self.store.cached_check(self.run_id, request.command, fingerprint)
        except Exception:
            log.warning("check cache lookup failed for %s", request.command, exc_info=True)
            return None
        if raw is None:
            return None
        original = CheckResult.model_validate(raw)
        if not original.ok:
            return None
        log_path = None
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            target = self.log_dir / f"check-{index}-{request.kind}-{int(time.time() * 1000)}.log"
            target.write_text(
                f"$ {request.command}\npurpose={request.purpose}\nkind={request.kind}\nexit={original.exit_code}\n"
                f"cached=true\noriginal_log={original.log_path or ''}\n\n"
                "Not re-run: this exact command already passed in this run against an unchanged worktree.\n",
                encoding="utf-8",
            )
            log_path = str(target)
        log.info("check `%s`: reusing this run's passing result (worktree unchanged)", request.command)
        return original.model_copy(
            update={
                "purpose": request.purpose,
                "kind": request.kind,
                "required": request.required,
                "duration_s": 0.0,
                "log_path": log_path or original.log_path,
                "cached": True,
                "fingerprint": fingerprint,
            }
        )

    def diff(self, *, stat_only: bool = False) -> str:
        return self.worktrees.diff(self.worktree, stat_only=stat_only)

    # -- consilium --------------------------------------------------------

    def available_critics(self) -> list[RoleSpec]:
        """Critics whose CLI is actually installed. A missing harness is skipped,
        not fatal -- the consilium simply runs narrower."""
        return [spec for spec in self.recipe.consilium.critics if self.registry.available(spec.runner)]

    def critic_spec(self, runner: str, model: str | None) -> RoleSpec:
        for spec in self.recipe.consilium.critics:
            if spec.runner == runner and spec.model == model:
                return spec
        return RoleSpec(runner=runner, model=model)

    # -- deterministic limits ---------------------------------------------

    def budget(self, state: dict[str, Any]) -> int:
        """How many times the configured budget has been granted.

        Starts at 1. Each human resume grants one more window, so an explicit
        human decision -- and only that -- can extend a limit.
        """
        return 1 + int(state.get("budget_extensions", 0) or 0)

    def agent_call_limit(self, state: Mapping[str, Any]) -> int:
        """Tier-scaled agent-call ceiling for this run, before budget extensions."""
        return resolve_max_agent_calls(self.recipe, state.get("complexity"), state.get("memory_calibration", ""))

    def cheap_call_limit(self, state: Mapping[str, Any]) -> int:
        """Tier-scaled ceiling on calls of `limits.cheap_roles`, before budget extensions."""
        return resolve_max_cheap_agent_calls(self.recipe, state.get("complexity"))

    def check_limits(
        self, state: Mapping[str, Any], *, include_iterations: bool = True, include_checks: bool = True
    ) -> str | None:
        """Return a description of the first limit breached, else None.

        `include_iterations=False` is for gates *inside* an iteration (the
        verifier loop, triage, the acceptance gate): `max_iterations` caps how
        many implement iterations may *start*, so the last allowed iteration
        must still be verifiable. `include_checks=False` is for the roles that
        judge evidence already gathered (acceptance, judge): `max_total_checks`
        caps running checks, and a spent check budget must still let the
        evidence be read. Every other limit applies everywhere."""
        limits = self.recipe.limits
        multiplier = self.budget(dict(state))
        self._budget_multiplier = multiplier

        iteration = int(state.get("iteration", 0) or 0)
        allowed_iterations = limits.max_iterations * multiplier
        if include_iterations and iteration >= allowed_iterations:
            return f"max_iterations reached ({iteration}/{allowed_iterations})"

        consiliums = int(state.get("consiliums", 0) or 0)
        if consiliums > limits.max_consiliums * multiplier:
            return f"max_consiliums reached ({consiliums}/{limits.max_consiliums * multiplier})"

        calls = self.store.call_count(self.run_id)
        allowed_calls = self.agent_call_limit(state) * multiplier
        if calls >= allowed_calls:
            return f"max_agent_calls reached ({calls}/{allowed_calls})"

        cheap_calls = self.store.call_count(self.run_id, cheap=True)
        allowed_cheap = self.cheap_call_limit(state) * multiplier
        if cheap_calls >= allowed_cheap:
            return f"max_cheap_agent_calls reached ({cheap_calls}/{allowed_cheap})"

        if include_checks and self.total_checks(state) >= self.total_checks_allowed(state):
            return "max_total_checks reached"

        return self._wall_breach(limits.max_wall_time_minutes * multiplier)

    def total_checks(self, state: Mapping[str, Any]) -> int:
        """Baseline and verifier checks that spend `max_total_checks`.

        Cached and refused commands stay in the evidence without spending a check.
        """
        return spent_check_count(state.get("baseline")) + spent_check_count(state.get("checks"))

    def total_checks_allowed(self, state: Mapping[str, Any]) -> int:
        return self.recipe.verification.max_total_checks * self.budget(dict(state))

    def elapsed(self) -> timedelta:
        """Wall time since the run was first created, across restarts, minus
        the time it spent parked at a human gate -- otherwise a run resumed
        after a night's wait would breach `max_wall_time` on the spot."""
        record = self.store.get_run(self.run_id)
        if record and record.get("started_at"):
            from datetime import datetime

            try:
                started = datetime.fromisoformat(record["started_at"])
            except ValueError:
                return timedelta(seconds=time.monotonic() - self.started_monotonic)
            paused = timedelta(seconds=float(record.get("paused_s") or 0))
            return max(utcnow() - started - paused, timedelta(0))
        return timedelta(seconds=time.monotonic() - self.started_monotonic)

    def limits_note(self, state: dict[str, Any]) -> str:
        limits = self.recipe.limits
        multiplier = self.budget(state)
        return (
            f"{limits.max_iterations * multiplier} iterations allowed, "
            f"{limits.max_consiliums * multiplier} consilium(s) allowed, "
            f"{self.store.call_count(self.run_id)}/"
            f"{self.agent_call_limit(state) * multiplier} agent calls used, "
            f"{self.store.call_count(self.run_id, cheap=True)}/"
            f"{self.cheap_call_limit(state) * multiplier} cheap-role calls used, "
            f"{self.elapsed().total_seconds() / 60:.0f}m of "
            f"{limits.max_wall_time_minutes * multiplier:.0f}m elapsed"
        )

    # -- progress reporting -----------------------------------------------

    def set_stage(self, stage: str, *, iteration: int | None = None) -> None:
        self._stage = stage
        if iteration is not None:
            self._iteration = iteration
        self.store.update_run(
            self.run_id,
            stage=stage,
            iteration=self._iteration,
        )
        if self.beads is not None:
            try:
                self.beads.set_metadata(self.bead.id, {META_STAGE: stage})
            except Exception:
                pass  # progress reporting must never break execution

    def set_tests_summary(self, summary: str) -> None:
        self.store.update_run(self.run_id, tests_summary=summary)

    def role_spec(self, name: str, state: Mapping[str, Any]) -> RoleSpec:
        """The RoleSpec to dispatch `name` with for this run.

        Tiered roles under `routing: live` resolve to the tier chain for the
        run's complexity; everything else (and shadow mode) is the role's own
        spec, so built-in recipes behave exactly as before until an operator
        flips routing.
        """
        return self.recipe.resolve_role(name, state.get("complexity"))

    def set_dispatch_tier(self, tier: str | None) -> None:
        self._dispatch_tier = tier
        self.store.update_run(self.run_id, dispatch_tier=tier)

    def set_complexity(self, level: str, source: str, reason: str) -> None:
        fields: dict[str, Any] = {"complexity": level}
        note = f"Complexity: {level} ({source}). {reason}"
        if source == "escalation":
            record = self.store.get_run(self.run_id) or {}
            fields["escalations"] = (record.get("escalations") or 0) + 1
            note = f"alloy: escalated {record.get('complexity')} -> {level} {reason}"
        self.store.update_run(self.run_id, **fields)
        if self.beads is not None:
            try:
                if source == "estimate":
                    self.beads.set_metadata(self.bead.id, {META_COMPLEXITY_ESTIMATED: level})
                self.beads.note(self.bead.id, note)
            except Exception:
                log.warning(
                    "could not record complexity on bead %s",
                    self.bead.id,
                    exc_info=True,
                )

    def set_consiliums(self, count: int) -> None:
        self.store.update_run(self.run_id, consiliums=count)


def _accepts_on_spawn(runner: Any) -> bool:
    """Runners without a subprocess (HTTP adapters, test stubs) need not know
    about `on_spawn`; only pass it to those that declare the parameter."""
    return _accepts_kwarg(runner, "on_spawn")


def _record_session(result: AgentResult, resume_session: str | None, fork_session: str | None) -> None:
    """usage_json says which calls continued or branched an earlier session
    (`alloy logs`), and keeps every session id so an operator can resume one
    by hand -- e.g. after a timed-out call, while its cache is still warm."""
    result.usage = {**(result.usage or {}), "resumed": resume_session is not None}
    if fork_session is not None:
        result.usage["forked_from"] = fork_session
    if result.session_id:
        result.usage["session_id"] = result.session_id


def attempt_identity(run_id: str, role: str, iteration: int, prompt: str) -> str:
    """The stable id of one logical agent call (alloy-cgf.10): the same run,
    role, iteration and prompt name the same call, whether it is a fallback,
    a timeout resume or a resume's replay of a node that already ran it."""
    return prompt_hash(f"{run_id}\0{role}\0{iteration}\0{prompt}")


def timeout_resume_prompt(spec: RoleSpec) -> str:
    minutes = spec.timeout.total_seconds() / 60 if spec.timeout else None
    limit = f" ({minutes:.0f} min)" if minutes else ""
    return (
        f"Alloy stopped your previous turn at this role's time limit{limit} before you finished. "
        "The working tree still has every edit you made. Continue the same task from where you "
        "stopped -- do not start over, and skip work you already finished. Keep any test runs short "
        "and targeted. End with the final answer in exactly the format the task asked for."
    )


def _accepts_kwarg(runner: Any, name: str) -> bool:
    """Only pass optional `run` keywords (`on_spawn`, `effort`,
    `resume_session`) to runners that declare them."""
    try:
        return name in inspect.signature(runner.run).parameters
    except (TypeError, ValueError):
        return False


def _parse_time(value: Any) -> datetime | None:
    """A stored ISO timestamp as an aware datetime (naive means UTC), or None."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
