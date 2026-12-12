"""The scheduler: poll Beads, claim one task, run it, repeat.

Deliberately dumb. It contains no LLM and no heuristics -- readiness and priority
are Beads' answers, and concurrency is one. Everything interesting happens inside
the workflow it starts.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import re
import signal
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

from alloy import beads as bd
from alloy import gate_batch, lanes
from alloy import pipeline as pl
from alloy.config import SCRIPT_GRAPH, ConfigError, DispatchSpec, MemorySpec, RecipeConfig, discover_recipes
from alloy.engine import ESCALATED_REASON_PREFIX, Engine, EngineError
from alloy.events import EVENT_STALLED
from alloy.lifecycle import (
    HOLD_LIVE_RUN,
    IDLE_BD_UNAVAILABLE,
    IDLE_HOLD,
    IDLE_IDLE,
    IDLE_NO_READY,
    IDLE_REFUSED,
    IDLE_RESUME_REFUSED,
    IDLE_SLOT_BUSY,
    IDLE_STOPPING,
    LifecycleRecorder,
    hold_kind,
)
from alloy.memory_embed import last_review_date
from alloy.memory_schedule import (
    MEMORY_REVIEW_RECIPE,
    apply_review,
    dirty_instruction_files,
    embed_instruction_files,
    review_bead_for_note,
    review_due,
    review_plan,
    review_run_id,
)
from alloy.models import (
    DEFAULT_RECIPE_KEY,
    EMBED_STALE_KEY,
    ProjectMemory,
    utcnow,
)
from alloy.outbox import deliver_pending
from alloy.paths import AlloyPaths
from alloy.procs import read_pid
from alloy.sandbox import ENV_MODE as ENV_SANDBOX_MODE
from alloy.sandbox import host_info as sandbox_host_info
from alloy.sandbox import write_status as write_sandbox_status
from alloy.store import RUN_CANCELLED, RUN_CLAIMING, RUN_DONE, RUN_FAILED, RUN_RUNNING, RUN_WAITING_HUMAN, _pid_alive
from alloy.worktree import Worktree, WorktreeManager

LABEL_NEEDS_TEST_CMD = "alloy-needs-test-cmd"
"""A ready bead its recipe's `dispatch.require_test_cmd` keeps from running."""
LABEL_STALE_BASE = "alloy-stale-base"
"""A ready bead whose work already shows up upstream but not in the checkout."""
PRIMARY_CHECKOUT_HOLDER = "primary-checkout"
"""The pseudo holder named while a dirty primary checkout holds dispatch."""
RECIPE_CACHE_SECONDS = 60.0
UPSTREAM_REREAD_SECONDS = 60.0

PIPELINE_SWEEP_SECONDS = 600.0
"""How often the pipeline watcher garbage-collects idle buffers."""
PIPELINE_WATCH_SECONDS = 5.0
"""Longest pause between two looks for a speculative pick."""
LANDING_GATE_STAGE = "landing-gate"
PIPELINE_OVERLAP_SECONDS = 30.0
"""Once the head has left its landing gate (a red gate sent it back), how
often the watcher compares its live changes with the speculative buffer's."""

DEFAULT_POLL_SECONDS = 15.0
DEFAULT_STALL_MINUTES = 30.0
DEFAULT_HELD_IDLE_MINUTES = 15.0
"""`held-idle`: announce once when a hold that is not a live run has kept at
least one ready bead idle this long (docs/downtime-analysis-2026-12.md)."""
HUMAN_RESUME_MEMORY_PREFIX = "alloy:human:"
FALLBACK_DEFAULT_RECIPE = "fast-track"
"""Session default when neither `--recipe` nor `alloy:default:recipe` names
one: most beads now carry their own `alloy_recipe` metadata set at intake, so
this only ever picks up the minority that slipped through without it -- a
single conservative, fast role beats leaving them undispatched forever."""

log = logging.getLogger("alloy.scheduler")


class SchedulerBusy(RuntimeError):
    pass


EXIT_SCHEDULER_BUSY = 75
"""Exit code of `alloy start --foreground` when this root's scheduler is
already running (EX_TEMPFAIL). Distinct from 1 so a supervisor
(scripts/alloy-scheduler@.service, `RestartPreventExitStatus=75`) does not
restart a second scheduler against the pid file forever."""


class RunCancelled(Exception):
    """The operator cancelled the run the scheduler was executing (`alloy
    cancel`); the run is already booked cancelled and the scheduler keeps
    serving."""


@dataclass
class Scheduler:
    engine: Engine
    poll_seconds: float = DEFAULT_POLL_SECONDS
    concurrency: int = 1
    recipe_filter: str | None = None
    """When set, forces this recipe as the session default for unassigned
    beads (see next_task), overriding the alloy:default:recipe memory key.
    Validated eagerly in __post_init__: an unknown recipe raises EngineError
    rather than being silently skipped, unlike a bad memory default."""
    once: bool = False
    clock: Callable[[], datetime] = utcnow
    stall_minutes: float = DEFAULT_STALL_MINUTES
    held_idle_minutes: float = DEFAULT_HELD_IDLE_MINUTES
    """Announce `held-idle` (a `stalled` event, stage `held-idle`, and
    `held_idle` in scheduler.json) once a non-live hold has kept ready beads
    idle this long; 0 turns it off. Changes no scheduling decision."""
    _stopping: bool = field(default=False, init=False)
    _cancel_requested: bool = field(default=False, init=False)
    _current: "asyncio.Task | None" = field(default=None, init=False)
    _default_recipe: str | None = field(default=None, init=False)
    _unknown_default_recipe: str | None = field(default=None, init=False)
    _epic_block_logged: set[str] = field(default_factory=set, init=False)
    _stalled: set[str] = field(default_factory=set, init=False)
    _adopt_refused: set[str] = field(default_factory=set, init=False)
    _current_bead: str | None = field(default=None, init=False)
    _cancel_bead: str | None = field(default=None, init=False)
    _hold: tuple[str, str] | None = field(default=None, init=False)
    """(holder bead, why) while top-level dispatch is held; see _note_hold."""
    _hold_since: datetime | None = field(default=None, init=False)
    _hold_announced: datetime | None = field(default=None, init=False)
    _held_ready: int = field(default=0, init=False)
    """Ready beads the current hold keeps idle (see next_task)."""
    _held_idle_announced: str | None = field(default=None, init=False)
    """The holder whose held-idle was announced (once per hold)."""
    _last_ready: int = field(default=0, init=False)
    """Dispatchable-looking ready beads at the last pick (manual and epics left out)."""
    _pinned_reported: bool = field(default=False, init=False)
    _unknown_recipe_noted: set[tuple[str, str]] = field(default_factory=set, init=False)
    _recipe_cache: dict[str, tuple[float, RecipeConfig | None]] = field(default_factory=dict, init=False)
    _policy_skipped: dict[str, str] = field(default_factory=dict, init=False)
    """bead id -> label it was skipped under this session (logged and labelled once)."""
    _last_fetch: dict[str, float] = field(default_factory=dict, init=False)
    _upstream_subjects: tuple[str, float, list[str]] | None = field(default=None, init=False)
    """(upstream, when read, subjects of upstream commits not in HEAD); reread
    at most every UPSTREAM_REREAD_SECONDS, not once per ready bead."""
    _park_failed: set[str] = field(default_factory=set, init=False)
    _skip_refused: set[str] = field(default_factory=set, init=False)
    """Holders `hold_policy` refused to skip as repair blockers (logged once)."""
    memory_skip_reason: str | None = field(default=None, init=False)
    start_reason: str | None = None
    """`alloy start --why`: recorded on the `start` lifecycle event."""
    lane: str = lanes.DEFAULT_LANE
    """The lane this scheduler serves (`alloy.lanes`): it dispatches, and holds
    dispatch on, only beads of this lane. The default lane is every bead
    without a `lane:*` label."""
    pipeline: pl.PipelineSettings = field(default_factory=pl.PipelineSettings)
    """Pipelined dispatch (docs/pipeline.md): depth 1 (the default) is the
    one-run-at-a-time scheduler; depth 2 starts one speculative run in a
    pipeline buffer while the run in the checkout is in its landing gate."""
    _spec: "pl.SpeculativeHandle | None" = field(default=None, init=False)
    """The speculative run not yet moved into the checkout, if any."""
    _buffers: "pl.Buffers | None" = field(default=None, init=False)
    _buffer_jobs: "set[asyncio.Future]" = field(default_factory=set, init=False)
    """Worker-thread futures that touch a buffer or the checkout (release,
    transplant). Not tasks: the cancel-all of `asyncio.run` cannot make them
    look finished while their thread still works; `_stop_pipeline` waits for
    each to end."""
    _last_sweep: float = field(default=0.0, init=False)
    _spec_skip_logged: str | None = field(default=None, init=False)
    _lifecycle: LifecycleRecorder | None = field(default=None, init=False)
    _idle_why: str | None = field(default=None, init=False)
    """Why the last tick started nothing (statistics only; see _record_idle)."""
    """Why the last tick that reached memory maintenance did not run it; None
    after a tick that ran it (alloy-cgf.7: measure starvation first)."""

    def __post_init__(self) -> None:
        self.lane = lanes.normalize(self.lane)
        if self.recipe_filter is not None:
            self.engine.validate_recipe(self.recipe_filter)
        if self.pipeline.enabled:
            # Every check this process runs holds the suite lock, which a
            # speculative run's agents wait for (docs/pipeline.md, rule 3).
            # Depth 1 takes no lock at all.
            self.engine.suite_lock = pl.suite_lock_path(self.engine.paths.root)

    # -- lifecycle --------------------------------------------------------

    async def serve(self) -> None:
        self._write_pidfile()
        previous_session = read_session(self.engine.paths) if hasattr(self.engine, "paths") else None
        self._write_session()
        self._install_signal_handlers()
        self._start_lifecycle(previous_session)
        error: BaseException | None = None
        log.info(
            "scheduler up (pid %d, poll %.0fs, repo %s, lane %s, alloy %s)",
            os.getpid(),
            self.poll_seconds,
            self.engine.repo,
            self.lane,
            alloy_commit(),
        )
        self._report_sandbox()
        watcher = None if self.once else asyncio.create_task(self._stall_watch())
        pipeline_watcher = self._start_pipeline_watch()
        try:
            await self.recover()
            while not self._stopping:
                self._idle_why = None
                try:
                    started = await self.tick()
                except bd.BeadsError as exc:
                    # bd timed out or failed between runs (it can take over a
                    # minute while other bd processes hold the store): wait
                    # one poll and try again rather than take the whole
                    # scheduler down.
                    if self.once:
                        raise
                    log.warning("tick skipped, bd unavailable: %s", exc)
                    self._record_idle(False, bd_error=str(exc))
                    await self._sleep(self.poll_seconds)
                    continue
                self._record_idle(started)
                if self.once:
                    return
                if not started:
                    await self._sleep(self.poll_seconds)
        except BaseException as exc:
            if not isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
                error = exc
            raise
        finally:
            if watcher is not None:
                watcher.cancel()
            await self._stop_pipeline(pipeline_watcher)
            if self._lifecycle is not None:
                self._lifecycle.stopped(error=error, once=self.once)
            self._finish_session()
            self._remove_pidfile()
            log.info("scheduler down")

    async def _stall_watch(self) -> None:
        """Runs beside `tick`, which blocks for the whole of a run."""
        while True:
            try:
                self.check_stalls()
            except Exception:
                log.exception("stall check failed")
            await asyncio.sleep(self.poll_seconds)

    def check_stalls(self) -> list[str]:
        """Announce each running run that has shown no sign of life for
        `stall_minutes` (or whose process died). One event per stall: the run
        is remembered until it moves again or ends, then may stall anew."""
        if self.stall_minutes <= 0:
            return []
        store = self.engine.store
        now = self.clock()
        limit = timedelta(minutes=self.stall_minutes)
        running = [
            r
            for r in store.active_runs(self.engine.repo)
            if r["status"] == RUN_RUNNING and r.get("stage") != pl.STAGE_WAIT
        ]
        flagged: list[str] = []
        current: set[str] = set()
        for run in running:
            idle = now - max(store.last_activity(run), _log_activity(run))
            dead = not _pid_alive(run["pid"])
            if idle < limit and not dead:
                continue
            current.add(run["run_id"])
            if run["run_id"] in self._stalled:
                continue
            calls = store.active_calls(run["run_id"])
            what = f"agent call {calls[0]['role']} still running" if calls else f"stage {run.get('stage') or '?'}"
            why = "run process is gone" if dead else f"no activity for {int(idle.total_seconds() // 60)} min ({what})"
            log.warning("%s: run %s stalled: %s", run["bead_id"], run["run_id"], why)
            store.events.emit(
                EVENT_STALLED,
                bead=run["bead_id"],
                run=run["run_id"],
                reason=why,
                stage=run.get("stage"),
            )
            flagged.append(run["run_id"])
        self._stalled = current
        return flagged

    def _drain_outbox(self) -> None:
        """Retry whatever is still undelivered. `engine.py` already delivers
        inline right after enqueueing, so this only matters when that inline
        attempt failed (bd transiently unreachable) and nothing else would
        ever retry it -- bounded by `Store.pending_bd_bead_ids` (what's
        actually outstanding), not Alloy's whole history."""
        try:
            deliver_pending(self.engine.store, self.engine.beads)
        except Exception:
            log.exception("outbox drain failed")

    def _finish_hand_landings(self) -> None:
        """Finish `alloy manager land` operations a crash left unfinished."""
        from alloy.hand_land import LandingError, finish

        for op in self.engine.store.unfinished_landings():
            try:
                finish(self.engine, op)
            except LandingError as exc:  # e.g. blocked by an assignee: the operator decides
                log.warning("hand-landing %s not finished: %s", op["op_id"], exc)
            except Exception:
                log.exception("could not finish hand-landing %s", op["op_id"])

    def _resolve_stuck_claims(self) -> None:
        """Settle any `claiming` row whose owning process died. `recover()`
        runs this once at startup, but a claim can also go stuck mid-session
        (the process that created it crashes between claiming and its next
        checkpoint) -- `tick()` calls this too so such a row doesn't sit
        wedged until the next restart."""
        for record in self.engine.store.stuck_claiming_runs():
            log.info("resolving stuck claiming run %s for %s", record["run_id"], record["bead_id"])
            try:
                self.engine._resolve_stuck_claiming(record)
            except bd.BeadsError as exc:
                # Could not confirm or deny the claim right now (bd itself
                # unreachable): leave the row as `claiming` for the next
                # pass rather than guessing -- discarding it here could
                # strand the real winner of the claim race.
                log.warning("could not resolve stuck claiming run %s: %s", record["run_id"], exc)

    async def recover(self) -> list[str]:
        """Adopt runs whose process died -- the reboot-survival path."""
        self.engine.store.reconcile_inflight()
        self._recover_pipeline()
        try:
            restored = gate_batch.restore_checkout(self.engine.store, self.engine.repo)
        except Exception:
            log.exception("could not restore the checkout after an interrupted gate-batch bisect")
        else:
            if restored:
                log.warning("%s", restored)
        self._drain_outbox()
        gate_batch.retry_reopen(self.engine)
        # Before adoption: a hand-landed run must be booked done, not re-run.
        self._finish_hand_landings()
        self._resolve_stuck_claims()
        recovered: list[str] = []
        store, repo = self.engine.store, self.engine.repo
        gate_due = gate_batch.due(store, repo, queue_empty=False, beads=self.engine.beads)
        orphans = store.orphaned_runs()
        landings: set[str] = set()
        if gate_due:
            try:
                landings = gate_batch.interrupted_landings(store, repo, orphans, report_unregistered=True)
            except Exception:
                log.exception("cannot inspect interrupted batch landings")
                return recovered
        for record in orphans:
            if (
                record.get("repo") not in (None, str(repo))
                or pl.is_buffer_path(self.engine.paths.root, record.get("worktree"))
                or (
                    gate_due and record["run_id"] not in landings
                    and not gate_batch.is_culprit(store, repo, record["bead_id"])
                )
                or (record["run_id"] not in landings and self._gate_holds(record["bead_id"]))
            ):
                continue
            adopted = await self._adopt(record)
            if adopted is None:
                return recovered
            if adopted:
                recovered.append(record["bead_id"])
        return recovered

    async def _adopt(self, record: dict) -> bool | None:
        """Continue one orphaned run. True if it ran, False if it could not
        be (refused, crashed, cancelled), None if the operator stopped the
        scheduler meanwhile."""
        bead_id = record["bead_id"]
        log.info(
            "recovering %s (run %s left by a dead process)",
            bead_id,
            record["run_id"],
        )
        try:
            await self._run_current(bead_id)
            return True
        except asyncio.CancelledError:
            if self._cancel_requested:
                return None
            raise
        except RunCancelled:
            return False
        except EngineError as exc:
            log.warning("could not recover %s: %s", bead_id, exc)
        except Exception:
            log.exception("recovery of %s crashed", bead_id)
        return False

    async def tick(self) -> bool:
        """Claim and run at most one ready task. True if work was started."""
        self._drain_outbox()
        self._resolve_stuck_claims()
        early = await self._tick_slot()
        if early is not None:
            return early
        gate = await self._gate_batch(queue_empty=False)
        if gate is not None:
            return gate
        gate_batch.retry_reopen(self.engine)
        # A run whose process died mid-session (or a stuck claim the sweep
        # above just promoted) is adopted here, not only at startup: nothing
        # else ever continues it, and until it ends it holds its bead
        # `implementing` and its top-level unit's dispatch hold.
        # One that could not be adopted is not retried every poll this
        # session (and never blocks picking other work); `alloy run`/`alloy
        # cancel` on it, or a restart's `recover()`, still can.
        for record in self.engine.store.orphaned_runs():
            if (
                record["run_id"] in self._adopt_refused
                or record.get("repo") not in (None, str(self.engine.repo))
                or pl.is_buffer_path(self.engine.paths.root, record.get("worktree"))
                or self._gate_holds(record["bead_id"])
            ):
                continue
            adopted = await self._adopt(record)
            if adopted is None:
                self._idle_why = IDLE_STOPPING
                return False
            if adopted:
                return True
            self._adopt_refused.add(record["run_id"])
        due = self.due_resume() or self.due_human_resume()
        if due is not None:
            return await self._resume_due(due)
        if await self._memory_maintenance():
            return True
        if await self._close_completed_epics():
            return True
        return await self._pick_and_run()

    async def _tick_slot(self) -> bool | None:
        """The speculative run's turn at the checkout first (pipelining), then
        the concurrency check; None when the tick goes on to pick work."""
        if self._spec is not None:
            served = await self._serve_speculative()
            if served is not None:
                return served
        if len(self._running()) >= self.concurrency:
            self._idle_why = IDLE_SLOT_BUSY
            return False
        return None

    async def _pick_and_run(self) -> bool:
        """Pick the next bead, or run the last batch when the queue drains."""
        if self._spec is not None:
            # The speculative run is next in line for the checkout. Selection
            # still runs for its hold bookkeeping (hold_policy may park a
            # holder), but nothing else starts ahead of it.
            with self._beads_snapshot():
                self.next_task(preserve_checkout_hold=True)
            self._idle_why = IDLE_HOLD
            return False
        with self._beads_snapshot():
            bead = self.next_task(preserve_checkout_hold=True)
        if bead is None:
            if self._hold is None:
                gate = await self._gate_batch(queue_empty=True)
                if gate is not None:
                    return gate
            self._idle_why = IDLE_HOLD if self._hold is not None else IDLE_NO_READY
            return False
        if self._dirty_checkout_holds(bead):
            self._idle_why = IDLE_HOLD
            return False
        if self._hold is not None:
            self._note_hold(None)
        return await self._run_picked(bead)

    async def _gate_batch(self, *, queue_empty: bool) -> bool | None:
        """Run the batch landing gate when it is due (alloy.gate_batch; only
        recipes with `gate_batching.enabled` ever create landings for it).
        True when it ran, False when it could not run, None when it is not due."""
        store, repo = self.engine.store, self.engine.repo
        why = gate_batch.due(store, repo, queue_empty=queue_empty, beads=self.engine.beads)
        if why is None:
            return None
        # A committed landing can itself make the gate due. Finish its
        # interrupted settlement before selecting checks for the batch.
        try:
            orphans = store.orphaned_runs()
            landings = gate_batch.interrupted_landings(store, repo, orphans)
            for record in orphans:
                if record["run_id"] in landings or (
                    record.get("repo") in (None, str(repo))
                    and gate_batch.is_culprit(store, repo, record["bead_id"])
                ):
                    return bool(await self._adopt(record))
            summary = await gate_batch.run_batch_gate(self.engine, reason=why)
        except Exception:
            log.exception("batch landing gate failed to run; left pending for the next tick")
            self._idle_why = IDLE_HOLD
            return False
        if summary["result"] == "skipped":
            self._note_hold(("batch gate", summary["why"]))
            self._idle_why = IDLE_HOLD
            return False
        log.info("batch landing gate (%s): %s", why, summary)
        return True

    def _escalation_leftover(self) -> str | None:
        """The bead whose escalated run (fast-track `escalate:`) left its edits
        in the dirty checkout, else None. Those edits are that bead's own work,
        which its run on the target recipe picks up, so it dispatches next and
        everything else waits behind it (i2i.16, 0qk.8: the clean-checkout hold
        used to stop all dispatch, the escalated bead's included)."""
        for run in self.engine.store.all_runs(limit=20, repo=self.engine.repo):
            if not run.get("base_commit"):
                continue  # a start refused for a dirty checkout never touched it
            if pl.is_buffer_path(self.engine.paths.root, run.get("worktree")):
                continue  # a speculative run never touched it either
            escalated = run["status"] == RUN_CANCELLED and (run.get("outcome_reason") or "").startswith(
                ESCALATED_REASON_PREFIX
            )
            if escalated and self.engine.primary_checkout_dirty() is not None:
                return run["bead_id"]
            return None
        return None

    def _dirty_checkout_holds(self, bead: bd.Bead) -> bool:
        """An in-place start refuses a dirty primary checkout; holding dispatch
        here keeps the scheduler from booking a refused run every poll (and
        from the retry that used to slip past the refusal). An escalated
        bead's own leftover edits do not hold it (`_escalation_leftover`)."""
        if bead.id == self._escalation_leftover():
            return False
        dirty = self.engine.primary_checkout_dirty()
        if dirty is None:
            return False
        self._note_hold(
            (PRIMARY_CHECKOUT_HOLDER, f"{dirty}; commit, stash or remove them"), ready_idle=max(1, self._last_ready)
        )
        return True

    async def _run_picked(self, bead: bd.Bead) -> bool:
        log.info("picked %s (%s, P%d, lane %s)", bead.id, bead.title, bead.priority, self.lane)
        recipe_name = bead.recipe or self._default_recipe
        try:
            await self._run_current(bead.id, recipe_name=recipe_name)
        except asyncio.CancelledError:
            if self._cancel_requested:
                return False  # the operator stopped this run; serve() exits next
            raise
        except RunCancelled:
            return True
        except EngineError as exc:
            log.warning("%s refused: %s", bead.id, exc)
            self._idle_why = IDLE_REFUSED
            return False
        except Exception:
            log.exception("%s failed", bead.id)
            return True
        return True

    async def _resume_due(self, record: dict) -> bool:
        """journal 38: the harness said when it would be back; that time has passed."""
        bead_id = record["bead_id"]
        retry_at = record.get("retry_at")
        if retry_at:
            log.info(
                "resuming %s (run %s, retry_at %s passed)",
                bead_id,
                record["run_id"],
                retry_at,
            )
        else:
            log.info(
                "resuming %s (run %s, human gate, bead ready)",
                bead_id,
                record["run_id"],
            )
        instructions = self._human_resume_instructions(bead_id) if retry_at is None else ""
        try:
            await self._run_current(bead_id, resume=True, resume_instructions=instructions)
        except asyncio.CancelledError:
            if self._cancel_requested:
                return False
            raise
        except RunCancelled:
            return True
        except EngineError as exc:
            log.warning("%s could not be resumed: %s", bead_id, exc)
            self.engine.store.update_run(record["run_id"], retry_at=None)
            self._idle_why = IDLE_RESUME_REFUSED
            return False
        except Exception:
            log.exception("%s failed after auto-resume", bead_id)
        return True

    async def _run_current(
        self,
        bead_id: str,
        *,
        resume: bool = False,
        recipe_name: str | None = None,
        resume_instructions: str = "",
        task: "asyncio.Future | None" = None,
    ):
        """Run one bead as a task we can cancel from a signal handler. `task`:
        a promoted speculative run, already running, to await as the run in
        the checkout."""
        if self._lifecycle is not None:
            self._lifecycle.note(None)  # dispatching: any idle interval ends here
        if task is None:
            coro = (
                self.engine.resume(bead_id, resume_instructions)
                if resume
                else self.engine.run(bead_id, recipe_name=recipe_name)
            )
            task = asyncio.ensure_future(coro)
        self._current = task
        self._current_bead = bead_id
        try:
            return await self._current
        except asyncio.CancelledError:
            if self._cancel_bead != bead_id or self._cancel_requested:
                raise
            # `alloy cancel` of this very run: the task (and its harness) is
            # gone; book the run cancelled from here, where its recorded pid
            # is our own, and keep serving.
            self._cancel_bead = None
            try:
                self.engine.cancel(bead_id)
            except EngineError as exc:
                log.warning("%s: cancel bookkeeping failed: %s", bead_id, exc)
            log.info("%s: run cancelled by operator; the scheduler keeps serving", bead_id)
            raise RunCancelled(bead_id) from None
        finally:
            self._current = None
            self._current_bead = None

    # -- memory maintenance (alloy-4ef.19) ----------------------------------

    def _skip_memory_maintenance(self, reason: str) -> bool:
        """Log why this tick does not run maintenance: at INFO when the reason
        differs from the previous tick's, at DEBUG when it repeats."""
        level = logging.DEBUG if reason == self.memory_skip_reason else logging.INFO
        self.memory_skip_reason = reason
        log.log(level, "memory maintenance skipped: %s", reason)
        return False

    def _memory_maintenance_blocked(self) -> str | None:
        """Why maintenance cannot run at all now, before any bd read."""
        if self.lane != lanes.DEFAULT_LANE:
            # Project memory is one per Beads database: the default lane's
            # scheduler reviews it, or every lane would review it each day.
            return f"lane {self.lane}: memory maintenance is lane {lanes.DEFAULT_LANE}'s"
        running = self._running()
        if running:
            return f"run active ({', '.join(run['run_id'] for run in running)})"
        if self._spec is not None:
            return f"speculative run active ({self._spec.bead_id})"
        return None

    async def _memory_maintenance(self) -> bool:
        """Run `memory review --apply` then embed when due: at most once per
        calendar day and never while a run is active. True if it ran. Every
        skip logs its reason (`_skip_memory_maintenance`)."""
        blocked = self._memory_maintenance_blocked()
        if blocked is not None:
            return self._skip_memory_maintenance(blocked)
        store = self.engine.store
        today = self.clock().date()
        last_ran_day = _parse_day(store.last_memory_review_day())
        if last_ran_day == today:
            # once per calendar day; skip the bd read entirely
            return self._skip_memory_maintenance(f"already ran today ({today.isoformat()})")
        try:
            config = self.engine.load_config(MEMORY_REVIEW_RECIPE)
            if not config.memory.enabled:
                return self._skip_memory_maintenance("memory disabled in the recipe")
            memory = ProjectMemory.from_raw(self.engine.beads.memories(), config.memory)
        except (ConfigError, bd.BeadsError) as exc:
            return self._skip_memory_maintenance(f"could not read memory: {exc}")
        finished_runs = store.finished_runs_since_last_review()
        reason = review_due(
            memory,
            config.memory,
            today=today,
            finished_runs=finished_runs,
            last_ran_day=last_ran_day,
        )
        if reason is None:
            reviewed = last_review_date(memory)
            age = f"last review {(today - reviewed).days} days ago" if reviewed else "no completed review"
            return self._skip_memory_maintenance(
                f"not due ({age}, every {config.memory.review_every_days}; "
                f"{finished_runs} runs since, every {config.memory.review_every_runs})"
            )
        self.memory_skip_reason = None
        log.info("memory review due: %s", reason)
        store.set_last_memory_review_day(today.isoformat())
        run_id = review_run_id()
        try:
            plan = await review_plan(self.engine, MEMORY_REVIEW_RECIPE, memory, run_id, today=today)
            applied = apply_review(
                self.engine,
                plan,
                run_id,
                today=today,
                quarantine=config.memory.quarantine,
                memory=memory,
                spec=config.memory,
            )
            if not applied["completed"]:
                # alloy-jda: an incomplete review keeps the embed set, the
                # block, the run counter and the stale flag; the once-a-day
                # guard above still stops it repeating today.
                log.warning(
                    "memory review %s incomplete (%s); embed skipped",
                    run_id,
                    plan.reviewer_reason or f"no verdict for {', '.join(plan.unreviewed or [])}",
                )
                return True
            store.set_finished_runs_since_last_review(0)
            if EMBED_STALE_KEY in memory.entries:
                self.engine.beads.forget(EMBED_STALE_KEY)
            self._embed_after_review(config.memory, applied)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("memory review %s failed", run_id)
            return False
        return True

    def _embed_after_review(self, spec: MemorySpec, applied: dict) -> None:
        dirty = dirty_instruction_files(self.engine.repo, spec.instruction_files)
        if dirty:
            files = ", ".join(dirty)
            log.warning("memory embed skipped: %s has uncommitted changes", files)
            self.engine.beads.note(
                review_bead_for_note(self.engine, applied),
                f"alloy: memory embed skipped -- {files} has uncommitted changes; "
                "commit or revert them, then run `alloy memory embed`",
            )
            return
        memory = ProjectMemory.from_raw(self.engine.beads.memories(), spec)
        changed = embed_instruction_files(self.engine.repo, memory, spec)
        log.info("memory embed updated %s", ", ".join(changed) or "nothing")

    # -- selection --------------------------------------------------------

    def _beads_snapshot(self):
        """One `bd list --all` behind a poll-time scan (no-op for clients without it)."""
        snapshot = getattr(self.engine.beads, "snapshot", None)
        return snapshot() if snapshot is not None else contextlib.nullcontext()

    def next_task(self, *, preserve_checkout_hold: bool = False) -> bd.Bead | None:
        """Highest-priority ready bead with a known assigned or default recipe."""
        from alloy import recipes

        # Built-ins plus every recipe file the engine can load for this repo
        # (project-local names with their own `graph:` included).
        known = set(recipes.names()) | set(
            discover_recipes(alloy_root=self.engine.paths.shared_root, project=self.engine.repo)
        )
        self._resolve_default_recipe(known)
        ready = self.engine.beads.ready(include_unassigned=self._default_recipe is not None, lane=self.lane)
        self._report_pinned_recipes(ready)
        held_by: tuple[str, str] | None = None
        held_ready = 0
        self._last_ready = sum(1 for bead in ready if not bead.manual and bead.issue_type != "epic")
        leftover = self._escalation_leftover()
        for bead in ready:
            if leftover is not None and bead.id != leftover:
                held_by = held_by or (
                    leftover,
                    "escalated to a heavier recipe; its edits are in the checkout until that run takes them",
                )
                held_ready += 1
                continue
            if bead.manual or bead.issue_type == "epic":
                continue  # human-operated or tracking only
            if (bead.recipe or self._default_recipe) not in known:
                self._note_unknown_recipe(bead)
                continue
            if self._dispatch_policy_skips(bead):
                continue
            holder = self._pick_holder(bead.id)
            if holder is not None:
                held_by = held_by or holder
                held_ready += 1
                continue
            if self._epic_dispatch_blocked(bead.id):
                continue
            # Only dispatch knows if the checkout is ready. Carry its hold
            # through selection so the next poll can refresh the same timer.
            if not (preserve_checkout_hold and self._hold and self._hold[0] == PRIMARY_CHECKOUT_HOLDER):
                self._note_hold(None)
            return bead
        if held_by is not None and (self._maybe_park(held_by[0]) or self._maybe_skip_hold(held_by[0], held_ready)):
            return None  # the next tick dispatches on the cleaned checkout
        self._note_hold(held_by, ready_idle=held_ready)
        return None

    # -- dispatch policy (recipe `dispatch:`) -------------------------------

    def _recipe(self, name: str | None) -> RecipeConfig | None:
        """The recipe's config, cached briefly (selection runs every poll)."""
        if not name:
            return None
        now = self.clock().timestamp()
        cached = self._recipe_cache.get(name)
        if cached is not None and now - cached[0] < RECIPE_CACHE_SECONDS:
            return cached[1]
        try:
            config: RecipeConfig | None = self.engine.load_config(name)
        except (ConfigError, OSError):
            config = None
        self._recipe_cache[name] = (now, config)
        return config

    def _dispatch_policy(self, bead: bd.Bead) -> DispatchSpec:
        config = self._recipe(bead.recipe or self._default_recipe)
        return config.dispatch if config is not None else DispatchSpec()

    def _dispatch_policy_skips(self, bead: bd.Bead) -> bool:
        """True when the bead's recipe policy keeps it from running now. The
        bead is labelled and logged once; the rest of the queue moves on."""
        policy = self._dispatch_policy(bead)
        label, why = None, ""
        if policy.require_test_cmd and not bead.check_hint:
            label = LABEL_NEEDS_TEST_CMD
            why = "no alloy_test_cmd metadata (the recipe requires one: its tests role must prove a baseline red)"
        elif policy.stale_base_upstream:
            hit = self._landed_upstream(bead, policy)
            if hit:
                label = LABEL_STALE_BASE
                why = (
                    f"{policy.stale_base_upstream} has commits for this work that the checkout lacks "
                    f"({hit}); rebase the checkout first"
                )
        if label is None:
            if self._policy_skipped.pop(bead.id, None) == LABEL_STALE_BASE:
                self.engine.beads.remove_label(bead.id, LABEL_STALE_BASE)
            return False
        if self._policy_skipped.get(bead.id) != label:
            self._policy_skipped[bead.id] = label
            log.warning("%s: not dispatched -- %s", bead.id, why)
            self.engine.beads.add_label(bead.id, label)
            self.engine.beads.note(bead.id, f"alloy: not dispatched -- {why}")
        return True

    def _landed_upstream(self, bead: bd.Bead, policy: DispatchSpec) -> str | None:
        """The first upstream-only commit subject naming this bead or its epic."""
        subjects = self._upstream_only_subjects(policy)
        if not subjects:
            return None
        ids = {bead.id}
        root = self.engine.beads.epic_root(bead.id)
        if root:
            ids.add(root)
        for bead_id in ids:
            pattern = re.compile(rf"(?<![\w.-]){re.escape(bead_id)}(?:\.\d+)*(?![\w-])")
            for subject in subjects:
                if pattern.search(subject):
                    return subject[:120]
        return None

    def _upstream_only_subjects(self, policy: DispatchSpec) -> list[str]:
        upstream = policy.stale_base_upstream or ""
        remote = upstream.split("/", 1)[0]
        now = self.clock().timestamp()
        if now - self._last_fetch.get(remote, 0.0) >= policy.fetch_minutes * 60:
            self._last_fetch[remote] = now
            try:
                proc = subprocess.run(
                    ["git", "fetch", "--quiet", remote],
                    cwd=str(self.engine.repo),
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                if proc.returncode != 0:
                    log.warning("git fetch %s failed: %s", remote, proc.stderr.strip()[:200])
            except (OSError, subprocess.SubprocessError) as exc:
                log.warning("git fetch %s failed: %s", remote, exc)
        cached = self._upstream_subjects
        if cached is not None and cached[0] == upstream and now - cached[1] < UPSTREAM_REREAD_SECONDS:
            return cached[2]
        try:
            proc = subprocess.run(
                ["git", "log", "--format=%s", f"HEAD..{upstream}"],
                cwd=str(self.engine.repo),
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        subjects = [line for line in proc.stdout.splitlines() if line.strip()] if proc.returncode == 0 else []
        self._upstream_subjects = (upstream, now, subjects)
        return subjects

    def _maybe_park(self, holder: str) -> bool:
        """Park the run that holds the queue when it has waited for a human
        longer than its recipe's `dispatch.park_after_human_minutes`. True
        when it was parked. A stop whose diff the judge already called
        complete (a red landing gate, or a limit after a `done` verdict) is
        left for the human; so is a run whose harness said when it is back."""
        if holder in self._park_failed:
            return False
        run = self.engine.store.latest_run_for_bead(holder)
        if run is None or run["status"] != RUN_WAITING_HUMAN or run.get("retry_at"):
            return False
        config = self._recipe(run.get("recipe"))
        minutes = config.dispatch.park_after_human_minutes if config is not None else None
        paused_at = _parse_iso(run.get("paused_at") or run.get("updated_at") or "")
        if minutes is None or paused_at is None:
            return False
        waited = (self.clock() - paused_at).total_seconds() / 60
        if waited < minutes:
            return False
        reason = run.get("outcome_reason") or ""
        if _diff_called_complete(reason, self.engine.store.agent_calls(run["run_id"])):
            return False
        try:
            parked = self.engine.park(holder, f"waited {int(waited)} min; {reason[:200]}")
        except Exception:
            log.exception("%s: parking failed; leaving it for a human", holder)
            self._park_failed.add(holder)
            return False
        log.warning("%s: parked after %d min at the human gate: %s", holder, int(waited), parked)
        self.engine.store.events.emit(
            EVENT_STALLED,
            bead=holder,
            run=run["run_id"],
            reason=f"parked after {int(waited)} min waiting for a human; work saved to {parked['patch']}"
            + (f", stash {parked['stash']}" if parked.get("stash") else "")
            + "; bead deferred",
            stage="parked",
        )
        return True

    def _maybe_skip_hold(self, holder: str, ready_idle: int) -> bool:
        """`dispatch.hold_policy: {skip_after_minutes: N}` (off by default):
        move past a run at the human gate that has held at least one ready
        bead for N minutes -- parked like `_maybe_park` (patch, stash,
        deferred, cancelled) -- unless it is a repair blocker of the ready
        beads (`_repair_blocker`), its diff was already called complete, or
        it waits for a harness reset (`retry_at`). True when it was moved
        aside."""
        if ready_idle <= 0 or holder in self._park_failed:
            return False
        run = self.engine.store.latest_run_for_bead(holder)
        if run is None or run["status"] != RUN_WAITING_HUMAN or run.get("retry_at"):
            return False
        config = self._recipe(run.get("recipe"))
        minutes = config.dispatch.hold_skip_after_minutes if config is not None else None
        paused_at = _parse_iso(run.get("paused_at") or run.get("updated_at") or "")
        if minutes is None or paused_at is None:
            return False
        waited = (self.clock() - paused_at).total_seconds() / 60
        if waited < minutes:
            return False
        blocker = self._repair_blocker(holder)
        if blocker is not None:
            if holder not in self._skip_refused:
                self._skip_refused.add(holder)
                log.info("%s: hold_policy does not skip it: %s", holder, blocker)
            return False
        reason = run.get("outcome_reason") or ""
        if _diff_called_complete(reason, self.engine.store.agent_calls(run["run_id"])):
            return False
        try:
            parked = self.engine.park(
                holder, f"hold_policy: held {ready_idle} ready bead(s) for {int(waited)} min; {reason[:200]}"
            )
        except Exception:
            log.exception("%s: skipping the hold failed; leaving it for a human", holder)
            self._park_failed.add(holder)
            return False
        log.warning("%s: skipped after %d min at the human gate (hold_policy): %s", holder, int(waited), parked)
        self.engine.store.events.emit(
            EVENT_STALLED,
            bead=holder,
            run=run["run_id"],
            reason=f"hold_policy: moved past after {int(waited)} min waiting for a human with {ready_idle} ready "
            f"bead(s) idle; work saved to {parked['patch']}"
            + (f", stash {parked['stash']}" if parked.get("stash") else "")
            + "; bead deferred",
            stage="hold-skipped",
            ready_idle=ready_idle,
        )
        return True

    def _repair_blocker(self, holder: str) -> str | None:
        """Why the held bead must not be skipped, or None: a review-ready bead
        waits on it to land (`alloy_land_repair`), or it is a known-red bug
        (`alloy_known_red`), whose failing tests the next beads' checks would
        hit too. An unreadable bead counts as a blocker (never skip blind)."""
        for held in self.engine.beads.list_by_status(bd.STATUS_REVIEW_READY):
            if held.metadata.get(bd.META_LAND_REPAIR) == holder:
                return f"review-ready {held.id} waits on it to land"
        try:
            bead = self.engine.beads.show(holder)
        except bd.BeadsError as exc:
            return f"bead unreadable: {exc}"
        if bead.metadata.get(bd.META_KNOWN_RED):
            return "known-red bug: the ready beads' checks fail for its reason until it lands"
        return None

    def _resolve_default_recipe(self, known: set[str]) -> None:
        if self.recipe_filter is not None:
            # Validated in __post_init__; it stands in for the memory
            # default this session and wins over it, but still yields to a
            # bead's own alloy_recipe metadata (see the check below).
            self._default_recipe = self.recipe_filter
            self._unknown_default_recipe = None
            return
        self._default_recipe = None
        default = self.engine.beads.memories().get(DEFAULT_RECIPE_KEY)
        if default and default not in known:
            if default != self._unknown_default_recipe:
                log.warning(
                    "ignoring unknown default recipe %r from %s",
                    default,
                    DEFAULT_RECIPE_KEY,
                )
            self._unknown_default_recipe = default
        else:
            self._unknown_default_recipe = None
            self._default_recipe = default or None
        if self._default_recipe is None:
            # Neither --recipe nor alloy:default:recipe named one: fall
            # back to fast-track rather than leaving unassigned beads
            # undispatched forever.
            self._default_recipe = FALLBACK_DEFAULT_RECIPE

    def _note_unknown_recipe(self, bead: bd.Bead) -> None:
        """Say once per bead and recipe that a ready bead is skipped because
        no recipe of that name exists -- otherwise it waits silently forever."""
        key = (bead.id, bead.recipe or self._default_recipe or "")
        if key in self._unknown_recipe_noted:
            return
        self._unknown_recipe_noted.add(key)
        log.warning("%s: skipped -- recipe %r is not a known recipe for this repo", bead.id, key[1])

    def _report_pinned_recipes(self, ready: list[bd.Bead]) -> None:
        """Once per scheduler: say how many ready beads pin their own recipe
        and so ignore the session/memory default (journal-operating-tentura 4)."""
        if self._pinned_reported or not self._default_recipe:
            return
        self._pinned_reported = True
        pinned: dict[str, int] = {}
        for bead in ready:
            if bead.recipe and bead.recipe != self._default_recipe and not bead.manual:
                pinned[bead.recipe] = pinned.get(bead.recipe, 0) + 1
        if pinned:
            counts = ", ".join(f"{name}: {n}" for name, n in sorted(pinned.items()))
            log.info(
                "default recipe %s applies to unassigned beads only; %d ready bead(s) pin their own "
                "(%s) -- `alloy assign-recipe %s` retargets them",
                self._default_recipe,
                sum(pinned.values()),
                counts,
                self._default_recipe,
            )

    def _pick_holder(self, bead_id: str) -> tuple[str, str] | None:
        """What holds `bead_id` at pick time: a red gate batch (every bead but
        its culprit, alloy.gate_batch), else `_dispatch_holder`."""
        holder = gate_batch.holder(self.engine.store, self.engine.repo, bead_id)
        if holder or gate_batch.status(self.engine.store, self.engine.repo).get("culprit") == bead_id:
            return holder
        return self._dispatch_holder(bead_id)

    def _gate_holds(self, bead_id: str) -> bool:
        return gate_batch.holder(self.engine.store, self.engine.repo, bead_id) is not None

    def _top_level_unit(self, bead_id: str) -> str:
        """The epic root a bead belongs to, or the bead itself when standalone."""
        return self.engine.beads.epic_root(bead_id) or bead_id

    def _top_level_dispatch_blocked(self, bead_id: str) -> bool:
        return self._dispatch_holder(bead_id) is not None

    def _dispatch_holder(self, bead_id: str, *, ignore_runs: frozenset[str] = frozenset()) -> tuple[str, str] | None:
        """(holder bead, why) while another epic or standalone bead has an
        unfinished run or sits at review-ready; None when `bead_id` may go.

        Top-level units run strictly one after another: a run that is running
        or parked at waiting-human holds the repo until it lands, so a stuck
        bead never lets unrelated work pile up merge conflicts behind it.
        """
        unit = self._top_level_unit(bead_id)
        spec = self._spec.bead_id if self._spec is not None else None
        for run in self.engine.store.active_runs(self.engine.repo):
            if run["run_id"] in ignore_runs or run["bead_id"] == spec:
                continue  # the speculative run waits behind the others; it holds nothing
            if self._top_level_unit(run["bead_id"]) != unit:
                return run["bead_id"], _run_hold_reason(run)
        # A review-ready bead holds its unit until it lands, except for the
        # repair bug it is waiting on, which must run for it to ever land.
        for held in self.engine.beads.list_by_status(bd.STATUS_REVIEW_READY):
            if held.metadata.get(bd.META_LAND_REPAIR) == bead_id:
                continue
            if not lanes.in_lane(held, self.lane):
                continue  # another lane's scheduler holds on it, not this one
            if self._top_level_unit(held.id) != unit:
                return held.id, self._review_ready_hold_reason(held)
        return None

    def _review_ready_hold_reason(self, held: bd.Bead) -> str:
        repair = held.metadata.get(bd.META_LAND_REPAIR)
        if held.metadata.get(bd.META_LAND_STATE) == "repairing" and repair:
            try:
                status = self.engine.beads.show(str(repair)).status
            except bd.BeadsError:
                status = "missing"
            return f"review-ready, waiting on land-repair bug {repair} ({status})"
        return f"review-ready; a human must close or reopen {held.id} (`alloy land` no longer exists)"

    def _note_hold(self, hold: tuple[str, str] | None, *, ready_idle: int = 0) -> None:
        """Log a dispatch hold when it starts or changes, and re-announce it
        (warning + `stalled` event) every `stall_minutes` while a holder with
        no live run of its own keeps everything else waiting -- a hold that
        was only logged once looked exactly like a hung scheduler. Also the
        one-time `held-idle` announcement (`_note_held_idle`)."""
        if hold is None:
            if self._held_idle_announced is not None:
                self._write_held_idle(None)
            self._hold = self._hold_since = self._hold_announced = None
            self._held_ready, self._held_idle_announced = 0, None
            return
        now = self.clock()
        self._held_ready = ready_idle
        if self._hold is None or self._hold[0] != hold[0]:
            if self._held_idle_announced is not None:
                self._write_held_idle(None)
            self._hold, self._hold_since, self._hold_announced = hold, now, now
            self._held_idle_announced = None
            log.info("dispatch held by %s: %s (lane %s)", hold[0], hold[1], self.lane)
            return
        self._hold = hold
        self._note_held_idle(now)
        if self.stall_minutes <= 0 or hold[1].startswith(_LIVE_RUN_PREFIX):
            return  # a live run is working; check_stalls watches it
        period = timedelta(minutes=self.stall_minutes)
        if now - (self._hold_announced or now) < period:
            return
        self._hold_announced = now
        minutes = int((now - (self._hold_since or now)).total_seconds() // 60)
        idle = f" ({self._held_ready} ready bead(s) idle)" if self._held_ready else ""
        why = (
            f"dispatch held by {hold[0]} for {minutes} min{idle}: {hold[1]}; "
            f"`alloy reconcile {hold[0]}` shows what is out of step"
        )
        log.warning("%s", why)
        self.engine.store.events.emit(
            EVENT_STALLED, bead=hold[0], reason=why, stage="dispatch-hold", ready_idle=self._held_ready
        )

    def _note_held_idle(self, now: datetime) -> None:
        """Once per hold: a hold that is not a live run has kept ready beads
        idle for `held_idle_minutes` -- a `stalled` event (stage `held-idle`)
        on the attention feed and `held_idle` in scheduler.json, which
        `alloy status` shows. Signal only; nothing is dispatched or parked."""
        if self.held_idle_minutes <= 0 or self._hold is None or self._held_ready <= 0:
            return
        holder, why = self._hold
        kind = hold_kind(holder, why)
        if kind == HOLD_LIVE_RUN:
            return
        since = self._hold_since or now
        minutes = (now - since).total_seconds() / 60
        if minutes < self.held_idle_minutes:
            return
        if self._held_idle_announced == holder:
            self._write_held_idle(holder, kind, since, refresh_only=True)
            return
        self._held_idle_announced = holder
        # It is this period's hold announcement too: one `stalled` event per
        # stall period, the first one earlier when ready beads are idle.
        self._hold_announced = now
        reason = (
            f"held-idle: {self._held_ready} ready bead(s) idle for {int(minutes)} min; "
            f"dispatch held by {holder} ({kind}): {why}; `alloy reconcile {holder}` shows what is out of step"
        )
        log.warning("%s", reason)
        self.engine.store.events.emit(
            EVENT_STALLED,
            bead=holder,
            reason=reason,
            stage="held-idle",
            ready_idle=self._held_ready,
            idle_minutes=int(minutes),
            hold_kind=kind,
        )
        self._write_held_idle(holder, kind, since)

    def _write_held_idle(
        self, holder: str | None, kind: str | None = None, since: datetime | None = None, *, refresh_only: bool = False
    ) -> None:
        """`held_idle` in scheduler.json (None clears it). Best effort."""
        path = self.engine.paths.scheduler_session
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return
        if not isinstance(data, dict) or data.get("pid") != os.getpid():
            return
        value = (
            None
            if holder is None
            else {
                "holder": holder,
                "hold_kind": kind,
                "since": since.isoformat() if since else None,
                "ready_idle": self._held_ready,
            }
        )
        if refresh_only and data.get("held_idle") == value:
            return
        data["held_idle"] = value
        try:
            path.write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            log.warning("could not write held_idle to %s", path, exc_info=True)

    def _epic_dispatch_blocked(self, bead_id: str) -> bool:
        """True when an epic child must wait for a sibling or its own prior run."""
        epic_id = self.engine.beads.epic_root(bead_id)
        if epic_id is None:
            # An epic is not a child of itself: the children do the work and
            # the epic lands (via _completed_epics) once they are all closed.
            # Sorting puts the epic ahead of its children in `ready`, so without
            # this an idle epic with no run yet was picked for an empty
            # epic-level run -- and a tracking epic whose children had all
            # closed was "implemented" from scratch.
            return bool(self.engine.beads.children(bead_id))
        culprit = gate_batch.is_culprit(self.engine.store, self.engine.repo, bead_id)
        blocker = self._epic_blocking_sibling(epic_id, allow_clean_parked=culprit)
        if blocker is not None:
            if blocker not in self._epic_block_logged:
                log.info(
                    "skipping epic children: %s blocks dispatch",
                    blocker,
                )
                self._epic_block_logged.add(blocker)
            return True
        latest = self.engine.store.latest_run_for_bead(bead_id)
        if latest is None or latest["status"] != RUN_DONE:
            return False
        # A landed child runs again only as a red gate batch's culprit (alloy.gate_batch).
        return not culprit

    def _epic_blocking_sibling(self, epic_id: str, *, allow_clean_parked: bool = False) -> str | None:
        """Return a descendant id whose run holds the shared epic worktree."""
        for sibling in self.engine.beads.open_descendants(epic_id):
            if not lanes.in_lane(sibling, self.lane):
                continue  # an epic child belongs to its own label's lane, not the epic's
            run = self.engine.store.latest_run_for_bead(sibling.id)
            if run is None:
                continue
            if run["status"] == RUN_RUNNING:
                return sibling.id
            if run["status"] == RUN_WAITING_HUMAN:
                if not allow_clean_parked:
                    return sibling.id
                worktree = run.get("worktree")
                dirty = (
                    self.engine.primary_checkout_dirty() is not None
                    if worktree == str(self.engine.repo)
                    else _worktree_dirty(worktree)
                )
                if dirty:
                    return sibling.id
            if run["status"] == RUN_FAILED and _worktree_dirty(run.get("worktree")):
                return sibling.id
        return None

    def due_resume(self) -> dict | None:
        """The oldest waiting-human run whose scheduled retry_at has passed."""
        now = utcnow()
        for run in self.engine.store.active_runs():
            if run["status"] != RUN_WAITING_HUMAN or not run.get("retry_at"):
                continue
            if self._gate_holds(run["bead_id"]):
                continue
            retry_at = _parse_iso(run["retry_at"])
            if retry_at is not None and retry_at <= now and not self._is_epic(run["bead_id"]):
                return run
        return None

    def due_human_resume(self) -> dict | None:
        """A ready bead whose run is parked at the human gate without a retry_at."""
        parked = [
            run
            for run in self.engine.store.active_runs()
            if run["status"] == RUN_WAITING_HUMAN and not run.get("retry_at")
        ]
        if not parked:
            return None  # the common idle case: skip the bd read entirely
        ready_ids = {bead.id for bead in self.engine.beads.ready(limit=1000, lane=self.lane)}
        for run in parked:
            bead_id = run["bead_id"]
            if bead_id not in ready_ids or self._gate_holds(bead_id):
                continue
            bead = self.engine.beads.show(bead_id)
            if not bead.recipe or bead.issue_type == "epic":
                continue
            return run
        return None

    def _is_epic(self, bead_id: str) -> bool:
        """Whether `bead_id` is an epic -- epics are never resumed, only run
        via `next_task` (which already excludes them) or landed once all
        their descendants close."""
        try:
            return self.engine.beads.show(bead_id).issue_type == "epic"
        except bd.BeadsError:
            return False

    def _human_resume_instructions(self, bead_id: str) -> str:
        return self.engine.beads.memories().get(f"{HUMAN_RESUME_MEMORY_PREFIX}{bead_id}", "")

    # -- epic closing ---------------------------------------------------

    async def _close_completed_epics(self) -> bool:
        """Close tracking epics whose descendants have all finished, before
        the next ready pick. At most one per tick, matching the scheduler's
        concurrency of one; a close that refuses is logged and left for a
        later tick or a human, never a serve-loop crash."""
        with self._beads_snapshot():
            due = self._completed_epics()
        for epic_id in due:
            epic = self.engine.beads.show(epic_id)
            if epic.status == bd.STATUS_DONE or epic.manual:
                continue  # closed since the snapshot, or never Alloy's to close
            try:
                self.engine.close_finished_epic(epic_id)
            except EngineError as exc:
                log.warning("closing %s did not complete: %s", epic_id, exc)
            except Exception:
                log.exception("closing %s crashed", epic_id)
            else:
                log.info("closed %s before picking new work", epic_id)
                return True
        return False

    def _completed_epics(self) -> list[str]:
        """Open epics whose descendants have all closed and that Alloy
        actually ran (manual or empty epics, never touched by a run, are left
        alone -- a descendant carrying `alloy_run_id` is the signal)."""
        due: list[str] = []
        for bead in self.engine.beads.list_by_status(bd.STATUS_READY):
            if bead.issue_type != "epic" or bead.manual or not lanes.in_lane(bead, self.lane):
                continue
            if self.engine.beads.open_descendants(bead.id):
                continue
            if not self._any_descendant_ran(bead.id):
                continue
            due.append(bead.id)
        return due

    def _any_descendant_ran(self, epic_id: str) -> bool:
        for child in self.engine.beads.children(epic_id):
            if child.issue_type == "epic":
                if self._any_descendant_ran(child.id):
                    return True
            elif child.metadata.get(bd.META_RUN_ID):
                return True
        return False

    def _running(self) -> list[dict]:
        """Runs actually occupying a slot: a live process behind a `running`
        or `claiming` row. A dead one's row is an orphan for `tick` to adopt,
        not a slot -- counting it would wedge dispatch at concurrency 1."""
        spec = self._spec.bead_id if self._spec is not None else None
        return [
            run
            for run in self.engine.store.active_runs()
            if run["status"] in (RUN_RUNNING, RUN_CLAIMING) and _pid_alive(run.get("pid")) and run["bead_id"] != spec
        ]

    # -- pipelined dispatch (docs/pipeline.md) ------------------------------

    @property
    def speculative(self) -> "pl.SpeculativeHandle | None":
        """The speculative run not yet moved into the checkout, if any."""
        return self._spec

    def _pool(self) -> pl.Buffers:
        if self._buffers is None:
            self._buffers = pl.Buffers(
                repo=self.engine.repo, root=self.engine.paths.root, store=self.engine.store, settings=self.pipeline
            )
        return self._buffers

    def _recover_pipeline(self) -> list[str]:
        """Crash recovery of speculative runs and buffers, whatever the depth
        (so restarting at depth 1 also removes every buffer). Never fatal."""
        try:
            live = {self._spec.run_id} if self._spec is not None and self._spec.run_id else set()
            return pl.recover(self.engine, self.pipeline, live_run_ids=live)
        except Exception:
            log.exception("pipeline recovery failed; buffers are left for the next sweep")
            return []

    def _start_pipeline_watch(self) -> "asyncio.Task | None":
        if not self.pipeline.enabled or self.once:
            return None
        return asyncio.create_task(self._pipeline_watch())

    async def _stop_pipeline(self, watcher: "asyncio.Task | None") -> None:
        if watcher is not None:
            watcher.cancel()
        try:
            await self._shutdown_speculative()
        finally:
            await self._drain_buffer_jobs()

    async def _pipeline_watch(self) -> None:
        """Beside `tick`, which blocks for the whole of the run in the
        checkout: start a speculative run when that run reaches its landing
        gate, and garbage-collect buffers now and then."""
        interval = max(0.05, min(self.poll_seconds, PIPELINE_WATCH_SECONDS))
        while not self._stopping:
            try:
                await self.maybe_speculate()
                await self.watch_head_overlap()
                await self._maybe_sweep()
            except bd.BeadsError as exc:
                log.debug("pipeline: bd unavailable: %s", exc)
            except Exception:
                log.exception("pipeline watcher failed")
            await asyncio.sleep(interval)

    def _overlap_watch_target(self) -> "tuple[pl.SpeculativeHandle | None, str]":
        """(the waiting speculative run, the head's stage) when its changes
        are due for a comparison with the head's; (None, "") otherwise."""
        handle = self._spec
        if handle is None or handle.promoted is not None or handle.path is None or not handle.head_run_id:
            return None, ""
        if handle.task is None or handle.task.done() or handle.abort_reason is not None:
            return None, ""
        head = self.engine.store.get_run(handle.head_run_id)
        if head is None or head["status"] != RUN_RUNNING:
            return None, ""
        stage = head.get("stage") or ""
        handle.head_left_gate = handle.head_left_gate or stage != LANDING_GATE_STAGE
        now = asyncio.get_running_loop().time()
        due = handle.overlap_checked_at is None or now - handle.overlap_checked_at >= PIPELINE_OVERLAP_SECONDS
        if not (handle.head_left_gate and due):
            return None, ""
        handle.overlap_checked_at = now
        return handle, stage

    async def watch_head_overlap(self) -> list[str]:
        """Instrumentation only (docs/pipeline.md, rule 5): once the head has
        left its landing gate while a speculative run waits -- its gate went
        red and it is back at work -- compare the files it changes now with
        the buffer's actual changes. Files both change emit `overlap-detected`
        (each file once per speculative run). Nothing is aborted: the
        transplant's rules still decide. Returns the new overlapping files."""
        handle, stage = self._overlap_watch_target()
        if handle is None:
            return []
        exclude = self.engine._own_dirs_in_repo()
        repo, buffer = self.engine.repo, handle.path

        def compare() -> tuple[list[str], list[str]]:
            return pl.checkout_changes(repo, exclude=exclude), pl.checkout_changes(buffer, exclude=exclude)

        head_files, buffer_files = await asyncio.to_thread(compare)
        if self._spec is not handle or handle.promoted is not None:
            return []
        new = sorted((set(head_files) & set(buffer_files)) - handle.overlap_reported)
        if not new:
            return []
        handle.overlap_reported |= set(new)
        log.warning(
            "pipeline: %s, back from its landing gate (%s), now changes %s, which the speculative run of %s "
            "changed too",
            handle.head_bead_id,
            stage,
            ", ".join(new[:5]),
            handle.bead_id,
        )
        try:
            self.engine.store.events.emit(
                pl.EVENT_PIPELINE,
                bead=handle.bead_id,
                run=handle.run_id,
                reason=f"{handle.head_bead_id} (stage {stage}) now changes files the speculative run changed",
                action=pl.ACTION_OVERLAP_DETECTED,
                files=new,
                buffer_files=sorted(buffer_files)[:200],
                head=handle.head_bead_id,
                head_run=handle.head_run_id,
                head_stage=stage,
                head_red_checks=pl.red_gate_checks(self.engine.store, handle.head_run_id, handle.started_at),
            )
        except Exception:
            log.warning("could not record the overlap with the head", exc_info=True)
        return new

    async def _maybe_sweep(self) -> None:
        now = asyncio.get_running_loop().time()
        if self._spec is not None or now - self._last_sweep < PIPELINE_SWEEP_SECONDS:
            return
        self._last_sweep = now
        await asyncio.to_thread(self._pool().sweep, live_run_ids=set())

    def _note_spec_skip(self, why: str) -> None:
        if why != self._spec_skip_logged:
            self._spec_skip_logged = why
            log.info("pipeline: not speculating: %s", why)

    async def maybe_speculate(self) -> "pl.SpeculativeHandle | None":
        """Start one speculative run when pipelining is on, none exists, and
        the run in the checkout is in its landing gate. Returns its handle."""
        head = self._speculation_head()
        if head is None:
            return None
        head_bead = head["bead_id"]
        store, repo = self.engine.store, self.engine.repo
        with self._beads_snapshot():
            bead = self.next_speculative(head_bead, head["run_id"])
        if bead is None:
            return None
        base = WorktreeManager(repo=repo, root=self.engine.paths.worktrees).head(repo)
        try:
            index, path = await asyncio.to_thread(self._pool().acquire, bead.id, base)
        except pl.BufferBusy as exc:
            self._note_spec_skip(str(exc))
            return None
        except Exception:
            log.exception("pipeline: could not prepare a buffer for %s", bead.id)
            return None
        if self._stopping or self._current_bead != head_bead:
            await asyncio.to_thread(self._pool().release, index)
            return None
        self._spec_skip_logged = None
        handle = pl.SpeculativeHandle(
            bead_id=bead.id,
            recipe=bead.recipe or self._default_recipe or "",
            store=store,
            head_bead_id=head_bead,
            head_run_id=head["run_id"],
            slot=index,
            path=path,
            base=base,
            discovered_from_head=self._filed_by(bead, head_bead),
        )
        self._spec = handle
        handle.task = asyncio.ensure_future(self._speculate(handle))
        handle.task.add_done_callback(self._speculation_done)
        log.info(
            "pipeline: %s starts speculatively in %s (base %s) while %s is in its landing gate",
            bead.id,
            path,
            base[:12],
            head_bead,
        )
        store.events.emit(
            pl.EVENT_PIPELINE,
            bead=bead.id,
            reason=f"speculative start in {path} while {head_bead} is in its landing gate",
            action="speculate",
            slot=index,
            head=head_bead,
        )
        return handle

    def _filed_by(self, bead: bd.Bead, head_bead: str) -> bool:
        """`bead` is a bug an Alloy run of `head_bead` filed (its
        `alloy_discovered_in_run` names one of that bead's runs)."""
        run_id = bead.metadata.get(bd.META_DISCOVERED_IN_RUN)
        if not run_id:
            return False
        try:
            run = self.engine.store.get_run(str(run_id))
        except Exception:
            return False
        return bool(run) and run.get("bead_id") == head_bead

    def _speculation_head(self) -> dict | None:
        """The run in the checkout when a speculative run may start beside
        it: it is in its landing gate, no speculative run exists, memory
        allows one and no escalated bead's edits wait in the checkout."""
        if not self.pipeline.enabled or self._stopping or self._spec is not None or self._current_bead is None:
            return None
        head = self.engine.store.latest_run_for_bead(self._current_bead)
        if head is None or head["status"] != RUN_RUNNING or head.get("stage") != LANDING_GATE_STAGE:
            return None
        why = self._memory_short()
        leftover = self._escalation_leftover() if why is None else None
        if leftover is not None:
            why = f"{leftover} escalated; its edits in the checkout go first"
        if why is not None:
            self._note_spec_skip(why)
            return None
        return head

    def _memory_short(self) -> str | None:
        """Why memory is too short for a speculative run (`--pipeline-min-available-mib`)."""
        floor = self.pipeline.min_available_mib
        available = pl.available_mib() if floor is not None else None
        if available is None or available >= floor:
            return None
        return f"{available} MiB available, below the pipeline floor of {floor} MiB"

    def next_speculative(self, head_bead: str, head_run: str) -> bd.Bead | None:
        """The bead to run speculatively beside `head_bead`: the first ready
        bead, in the scheduler's own order, that next_task could pick once the
        head lands and that may run in a buffer. None while anything but the
        head holds dispatch."""
        from alloy import recipes

        repo = self.engine.repo
        known = set(recipes.names()) | set(
            discover_recipes(alloy_root=self.engine.paths.shared_root, project=self.engine.repo)
        )
        self._resolve_default_recipe(known)
        ready = self.engine.beads.ready(include_unassigned=self._default_recipe is not None, lane=self.lane)
        head_unit = self._top_level_unit(head_bead)
        changed: list[str] | None = None
        for bead in ready:
            if not self._may_speculate(bead, head_bead, head_run, head_unit, known):
                continue
            if self._dispatch_holder(bead.id, ignore_runs=frozenset({head_run})) is not None:
                return None  # something besides the head holds dispatch
            if self._epic_dispatch_blocked(bead.id):
                continue
            if self.pipeline.overlap_guard:
                if changed is None:
                    changed = pl.checkout_changes(repo, exclude=self.engine._own_dirs_in_repo())
                if self._overlaps_head(bead, head_bead, changed):
                    continue
            return bead
        return None

    def _may_speculate(self, bead: bd.Bead, head_bead: str, head_run: str, head_unit: str, known: set[str]) -> bool:
        """The per-bead half of `next_speculative`'s rules (docs/pipeline.md)."""
        store, repo = self.engine.store, self.engine.repo
        name = bead.recipe or self._default_recipe
        if bead.id == head_bead or bead.manual or bead.issue_type == "epic" or name not in known:
            return False
        if head_run and bead.metadata.get(bd.META_DISCOVERED_IN_RUN) == head_run:
            # A bug the head's own checks filed: the head often fixes it itself
            # once its gate goes red, so its speculative work would only collide.
            return False
        config = self._recipe(name)
        if config is None or not config.pipeline.speculative or (config.graph or name) == SCRIPT_GRAPH:
            return False
        if bead.metadata.get(bd.META_KNOWN_RED):
            return False  # its first step is a check (already_fixed)
        latest = store.latest_run_for_bead(bead.id)
        if latest is not None and (
            latest["status"] not in (RUN_DONE, RUN_FAILED, RUN_CANCELLED)
            or (latest.get("outcome_reason") or "").startswith(pl.REASON_PREFIX)
        ):
            return False  # unfinished run to continue, or speculation already gave it back once
        if self._top_level_unit(bead.id) == head_unit:
            return False  # same epic: strictly one after another
        return not self._dispatch_policy_skips(bead) and gate_batch.holder(store, repo, bead.id) is None

    def _overlaps_head(self, bead: bd.Bead, head_bead: str, changed: list[str]) -> bool:
        """The cheap overlap guard: the bead text names a path the head changes."""
        full = self.engine.beads.show(bead.id)
        predicted = pl.predicted_paths(f"{full.title}\n{full.description}\n{full.acceptance_criteria}")
        hits = pl.overlapping(predicted, changed)
        if hits:
            self._note_spec_skip(f"{bead.id} names files {head_bead} changes ({', '.join(hits[:3])})")
        return bool(hits)

    async def _speculate(self, handle: "pl.SpeculativeHandle"):
        """The speculative run's task: the engine run, then the buffer's
        release whatever happened (its work saved unless it moved into the
        checkout), the checkout lock dropped and the record closed."""
        try:
            return await self.engine.run_speculative(handle)
        finally:
            try:
                handle.locks.close()
                patch = None
                if handle.slot is not None and handle.promoted is None:
                    patch = await self._release_buffer(handle.slot)
                    if patch:
                        log.info("pipeline: %s's speculative work saved to %s", handle.bead_id, patch)
                        self._record_parked(handle, patch)
                if handle.promoted is None and (handle.refusal or handle.given_back):
                    self._report_give_back(handle, patch)
                if handle.run_id:
                    record = self.engine.store.get_run(handle.run_id) or {}
                    if record.get("status") in (RUN_DONE, RUN_FAILED, RUN_CANCELLED):
                        pl.Registry(self.engine.store).finish_run(
                            handle.run_id, outcome=record["status"], reason=record.get("outcome_reason") or ""
                        )
            finally:
                if self._spec is handle:
                    self._spec = None

    def _record_parked(self, handle: "pl.SpeculativeHandle", patch: str) -> None:
        """Keep the parked patch and its base on the run's record (never fatal)."""
        if not handle.run_id:
            return
        try:
            pl.Registry(self.engine.store).record_parked(handle.run_id, patch, handle.base)
        except Exception:
            log.warning("pipeline: could not record where %s's work was parked", handle.bead_id, exc_info=True)

    def _report_give_back(self, handle: "pl.SpeculativeHandle", parked: str | None) -> None:
        """The `refused` (transplant) or `given-back` (ended before its first
        check) event: its class, the files, what the head did meanwhile and
        the agent spend thrown away. Statistics only: never raises."""
        try:
            store = self.engine.store
            refused = handle.refusal is not None
            facts = dict(handle.refusal or handle.given_back or {})
            row = pl.Registry(store).run(handle.run_id) if handle.run_id else None
            calls = store.agent_calls(handle.run_id) if handle.run_id else []
            extra = {
                "class": facts.get("class") or pl.REFUSED_ERROR,
                "files": list(facts.get("files") or []),
                "buffer_files": list(facts.get("buffer_files") or [])[:200],
                "head": handle.head_bead_id,
                "head_run": handle.head_run_id,
                "head_red_checks": pl.red_gate_checks(store, handle.head_run_id, handle.started_at),
                "discovered_from_head": handle.discovered_from_head,
                **pl.call_spend(calls),
                "wait_s": round(float((row or {}).get("wait_s") or 0.0), 1),
                "parked": parked,
            }
            action = pl.ACTION_REFUSED if refused else pl.ACTION_GIVEN_BACK
            what = "transplant refused" if refused else "ended before its first check"
            store.events.emit(
                pl.EVENT_PIPELINE,
                bead=handle.bead_id,
                run=handle.run_id,
                reason=f"{what} ({extra['class']}); the bead runs again in place",
                action=action,
                **extra,
            )
        except Exception:
            log.warning("pipeline: could not record why %s was given back", handle.bead_id, exc_info=True)

    async def _release_buffer(self, slot: int, *, save: bool = True) -> str | None:
        """`Buffers.release` off the event loop (git resets and a `du` of a
        possibly large warm buffer): never fatal, and never abandoned. A
        cancellation waits for the release to end before it goes through, so
        the caller keeps owning the buffer (`_spec`) until it is free."""
        job = self._buffer_job(functools.partial(self._pool().release, slot, save=save))
        interrupted = await _finish_uninterrupted(job)
        try:
            patch = job.result()
        except pl.BufferInUse as exc:
            log.warning("pipeline: buffer slot-%s left for a later sweep: %s", slot, exc)
            patch = None
        except Exception:
            log.exception("pipeline: could not release buffer slot-%s", slot)
            patch = None
        if interrupted:
            raise asyncio.CancelledError()
        return patch

    def _speculation_done(self, task: asyncio.Future) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if isinstance(exc, EngineError):
            log.warning("pipeline: speculative run refused: %s", exc)
        elif exc is not None:
            log.error("pipeline: speculative run crashed", exc_info=exc)

    async def _await_spec(self, handle: "pl.SpeculativeHandle", timeout: float = 60.0) -> None:
        if handle.task is None or handle.task.done():
            return
        await asyncio.wait({handle.task}, timeout=timeout)

    async def _shutdown_speculative(self) -> None:
        handle = self._spec
        if handle is None:
            return
        handle.abort("scheduler shutting down; its work is saved and the bead runs again after the restart")
        await self._await_spec(handle)

    def _promotion_blocker(self, handle: "pl.SpeculativeHandle") -> tuple[str, str] | None:
        """("abort", why) when the speculative run must give its bead back,
        ("wait", why) while it must stay in its buffer, None when its work may
        move into the checkout now."""
        store, repo = self.engine.store, self.engine.repo
        if self._stopping:
            return "abort", "scheduler stopping; its work is saved and the bead runs again after the restart"
        if gate_batch.holder(store, repo, handle.bead_id) is not None:
            return "abort", "a red gate batch holds dispatch"
        leftover = self._escalation_leftover()
        if leftover is not None and leftover != handle.bead_id:
            return "abort", f"{leftover} escalated and its edits in the checkout go first"
        waited = (utcnow() - handle.started_at).total_seconds() / 3600
        if waited > self.pipeline.slot_idle_hours:
            return "abort", f"waited {waited:.1f} h for the checkout"
        for run in store.active_runs(repo):
            if run["bead_id"] != handle.bead_id:
                return "wait", f"{run['bead_id']} has an unfinished run ({run['status']})"
        holder = self._dispatch_holder(handle.bead_id)
        if holder is not None:
            return "wait", f"dispatch held by {holder[0]}: {holder[1]}"
        if gate_batch.due(store, repo, queue_empty=False, beads=self.engine.beads):
            return "wait", "a batch landing gate is due"
        dirty = self.engine.primary_checkout_dirty()
        if dirty is not None:
            return "wait", f"{dirty}; commit, stash or remove them"
        return None

    async def _serve_speculative(self) -> bool | None:
        """Move the speculative run into the checkout and run it there, once
        nothing else needs the checkout. None: carry on with the ordinary
        tick (the speculative run waits, or is gone)."""
        handle = await self._speculation_at_boundary()
        if handle is None or not await self._promote(handle):
            return None
        try:
            await self._run_current(handle.bead_id, task=handle.task)
        except asyncio.CancelledError:
            if self._cancel_requested:
                return False
            raise
        except RunCancelled:
            return True
        except EngineError as exc:
            log.warning("%s refused: %s", handle.bead_id, exc)
        except Exception:
            log.exception("%s failed", handle.bead_id)
        return True

    def _speculation_alive(self, handle: "pl.SpeculativeHandle | None") -> bool:
        if handle is None:
            return False
        if handle.task is None or handle.task.done():
            if self._spec is handle:
                self._spec = None
            return False
        return True

    async def _speculation_at_boundary(self) -> "pl.SpeculativeHandle | None":
        """The speculative run, parked at its transplant point, when its work
        may move into the checkout now; None otherwise (it waits, was
        aborted, or ended)."""
        handle = self._spec
        if not self._speculation_alive(handle):
            return None
        blocker = self._promotion_blocker(handle)
        if blocker is None and not handle.at_boundary:
            # Nothing else to do on this lane: let it reach its first check.
            await handle.wait_boundary_or_done()
            if not self._speculation_alive(handle):
                return None
            blocker = self._promotion_blocker(handle)
        if blocker is not None:
            await self._hold_or_abort(handle, *blocker)
            return None
        return handle if handle.at_boundary else None

    async def _hold_or_abort(self, handle: "pl.SpeculativeHandle", action: str, why: str) -> None:
        if action == "abort":
            log.warning("pipeline: aborting the speculative run of %s: %s", handle.bead_id, why)
            handle.abort(why)
            await self._await_spec(handle)
        elif why.endswith("commit, stash or remove them"):
            self._note_hold((PRIMARY_CHECKOUT_HOLDER, why), ready_idle=max(1, self._last_ready))
        else:
            log.debug("pipeline: %s waits: %s", handle.bead_id, why)

    async def _promotion_branch(self, handle: "pl.SpeculativeHandle") -> str | None:
        """The branch the run lands on ("" unless its recipe batches gates),
        with the checkout lock taken; None when it cannot be promoted now."""
        repo = self.engine.repo
        config = self._recipe(handle.recipe)
        branch = ""
        if config is not None and config.gate_batching.enabled:
            try:
                gate_batch.require_landing_branch(self.engine.store, repo)
            except gate_batch.CheckoutChanged as exc:
                handle.abort(f"the landing branch changed: {exc}")
                await self._await_spec(handle)
                return None
            branch = WorktreeManager(repo=repo, root=self.engine.paths.worktrees).current_branch() or ""
        try:
            handle.locks.enter_context(gate_batch.checkout_lock(repo))
        except gate_batch.CheckoutBusy as exc:
            log.info("pipeline: %s waits: %s", handle.bead_id, exc)
            return None
        return branch

    async def _transplant_refused(
        self,
        handle: "pl.SpeculativeHandle",
        patch: Path,
        reason: str,
        *,
        kind: str = pl.REFUSED_ERROR,
        files: Iterable[str] = (),
        buffer_files: Iterable[str] = (),
    ) -> None:
        if handle.refusal is None:
            handle.refusal = {"class": kind, "files": list(files), "buffer_files": list(buffer_files)}
        handle.locks.close()
        pool = self._pool()
        if handle.slot is not None and pool.registry.slot(handle.slot) is not None:
            pool.registry.update_slot(handle.slot, state=pl.SLOT_SPECULATIVE)
        patch.unlink(missing_ok=True)
        log.warning("pipeline: %s cannot move into the checkout: %s", handle.bead_id, reason)
        handle.abort(f"could not move into the checkout: {reason}")
        await self._await_spec(handle)

    async def _promote(self, handle: "pl.SpeculativeHandle") -> bool:
        """Transplant the buffer's work into the primary checkout and point
        the run there (the run row's CAS'd update is the commit point). False
        when it did not happen: refused (the run is aborted) or the checkout
        is busy (it waits).

        From the transplant until the commit point the handle is
        `transplanting`: an abort (operator cancel, stop) only records its
        reason, so the run's task keeps the checkout lock and its buffer
        until the apply is over; then the apply is undone and the run is
        aborted. Right after the commit point the handle is promoted, before
        any other bookkeeping: a failure there is logged and never makes the
        run look unpromoted (it owns the checkout now)."""
        engine, store, repo = self.engine, self.engine.store, self.engine.repo
        branch = await self._promotion_branch(handle)
        if branch is None:
            return False
        pool = self._pool()
        patch = pl.transplant_patch(engine.paths.root, handle.run_id or "unknown")
        try:
            note = engine.in_place_note()  # before the commit point: nothing after it may fail into a demotion
        except Exception as exc:
            await self._transplant_refused(handle, patch, f"could not read the checkout: {exc}", kind=pl.REFUSED_ERROR)
            return False

        def mark() -> None:
            pool.registry.update_slot(handle.slot, state=pl.SLOT_TRANSPLANTING)

        handle.transplanting = True
        applied: "pl.TransplantResult | None" = None
        try:
            result = await self._apply_transplant(handle, patch, mark)
            applied = result if result.ok else None
            if result.ok and handle.abort_reason is not None:
                # Aborted while the patch was being applied.
                applied = None
                self._undo_applied(handle, result, patch)
                result = pl.TransplantResult(
                    False, handle.abort_reason, kind=pl.REFUSED_ABORTED, buffer_files=result.buffer_files
                )
            if result.ok:
                moved = store.update_run(
                    handle.run_id,
                    bead_id=handle.bead_id,
                    outbox=[("metadata", {"values": {bd.META_WORKTREE: str(repo), bd.META_BRANCH: branch}})],
                    worktree=str(repo),
                    branch=branch,
                    base_commit=result.base,
                    expect={"status": RUN_RUNNING, "pid": os.getpid()},
                )
                applied = None
                if not moved:
                    self._undo_applied(handle, result, patch)
                    result = pl.TransplantResult(
                        False,
                        "its run row moved on (cancelled or taken over)",
                        kind=pl.REFUSED_ROW_MOVED,
                        buffer_files=result.buffer_files,
                    )
        except BaseException as exc:
            # Interrupted (a cancelled scheduler) or failed before the commit
            # point: the run never moved; take back what was applied.
            handle.transplanting = False
            if applied is not None:
                self._undo_applied(handle, applied, patch)
            await self._transplant_refused(
                handle, patch, f"moving it into the checkout failed: {exc!r}", kind=pl.REFUSED_ERROR
            )
            raise
        handle.transplanting = False
        if not result.ok:
            await self._transplant_refused(
                handle,
                patch,
                result.reason,
                kind=result.kind or pl.REFUSED_ERROR,
                files=result.files if result.kind == pl.REFUSED_OVERLAP else (),
                buffer_files=result.buffer_files,
            )
            return False
        # Committed: the run belongs to the checkout now.
        handle.promote(Worktree(handle.bead_id, repo, branch, result.base), note)
        try:
            await self._after_promotion(handle, result, patch)
        finally:
            if self._spec is handle:
                self._spec = None
        return True

    async def _apply_transplant(
        self, handle: "pl.SpeculativeHandle", patch: Path, mark: Callable[[], None]
    ) -> "pl.TransplantResult":
        """`pl.transplant` in a thread that nothing interrupts: a cancelled
        scheduler waits for the apply to end and undoes it before giving up."""
        engine = self.engine
        job = self._buffer_job(
            functools.partial(
                pl.transplant, engine.repo, handle.path, handle.base, patch, before_apply=mark,
                exclude=engine._own_dirs_in_repo(),
            )
        )
        if await _finish_uninterrupted(job):
            if job.exception() is None:
                self._undo_applied(handle, job.result(), patch)
            raise asyncio.CancelledError()
        return job.result()

    def _buffer_job(self, work: Callable[[], object]) -> "asyncio.Future":
        """Run `work` in a worker thread as a plain future (never a task), and
        keep it until it is done (`_stop_pipeline` waits for it)."""
        job = asyncio.get_running_loop().run_in_executor(None, work)
        self._buffer_jobs.add(job)
        job.add_done_callback(self._buffer_jobs.discard)
        return job

    async def _drain_buffer_jobs(self) -> None:
        """Wait, without a timeout, for every worker thread still touching a
        buffer or the checkout: the process must not hand them over to a
        restarted scheduler half done (each git step has its own timeout)."""
        while self._buffer_jobs:
            # Done jobs leave here at once, not only through their (queued)
            # done-callback: a loop that never yields would never see it run.
            self._buffer_jobs.difference_update({job for job in self._buffer_jobs if job.done()})
            pending = set(self._buffer_jobs)
            if pending:
                log.info("pipeline: waiting for %d buffer operation(s) to finish before exiting", len(pending))
            for job in pending:
                await _finish_uninterrupted(job)
            await asyncio.sleep(0)

    def _undo_applied(self, handle: "pl.SpeculativeHandle", result: "pl.TransplantResult", patch: Path) -> None:
        """Reverse an applied transplant; a checkout left with changes nobody
        owns is reported (the dirty checkout then holds dispatch)."""
        repo = self.engine.repo
        if not result.ok or not result.files or pl.undo_transplant(repo, patch):
            return
        why = (
            f"pipeline: the transplant of {handle.bead_id} (run {handle.run_id}) could not be undone; the "
            f"primary checkout {repo} has changes nobody owns -- inspect, then commit, stash or remove them"
        )
        log.error("%s", why)
        try:
            self.engine.store.events.emit(
                EVENT_STALLED, bead=handle.bead_id, run=handle.run_id, reason=why, stage="pipeline"
            )
        except Exception:
            log.warning("could not record the stalled transplant", exc_info=True)

    async def _after_promotion(self, handle: "pl.SpeculativeHandle", result: "pl.TransplantResult", patch: Path) -> None:
        """Bookkeeping after the commit point. Each step on its own: none of
        them can undo the promotion."""
        engine, store = self.engine, self.engine.store
        pool = self._pool()
        steps: list[tuple[str, Callable[[], object]]] = [
            (
                "record the promotion",
                lambda: pool.registry.update_run(
                    handle.run_id, promoted_at=utcnow().isoformat(), promoted_base=result.base
                ),
            ),
            ("delete the transplant patch", lambda: patch.unlink(missing_ok=True)),
        ]
        for what, step in steps:
            try:
                step()
            except Exception:
                log.exception("pipeline: %s: could not %s (the run stays in the checkout)", handle.bead_id, what)
        await self._release_buffer(handle.slot, save=False)
        try:
            deliver_pending(store, engine.beads, bead_id=handle.bead_id)
        except Exception:
            log.warning("%s: bd delivery after the promotion failed; the outbox retries", handle.bead_id, exc_info=True)
        log.info(
            "pipeline: %s moved into the checkout on %s (%d file(s)); it continues in place",
            handle.bead_id,
            result.base[:12],
            len(result.files),
        )
        try:
            store.events.emit(
                pl.EVENT_PIPELINE,
                bead=handle.bead_id,
                run=handle.run_id,
                reason=f"moved into the checkout on {result.base[:12]} ({len(result.files)} file(s))",
                action="promoted",
                files=result.files[:50],
            )
        except Exception:
            log.warning("could not record the promotion event", exc_info=True)

    # -- process control --------------------------------------------------

    def stop(self, *, now: bool = False) -> None:
        """First call: finish the current task, then exit. Second call (or
        `now`): cancel the current task -- its harness dies with it and the
        run stays resumable -- and exit."""
        spec = self._spec
        if spec is not None:
            spec.abort("scheduler stopping; its work is saved and the bead runs again after the restart")
            if (
                spec.promoted is not None
                and (self._stopping or now)
                and spec.task is not None
                and not spec.task.done()
                and spec.task is not self._current
            ):
                # Promoted, not yet awaited as the current run (its buffer is
                # still being released): cancelled now like the current run;
                # it stays resumable.
                log.info("stop requested twice; cancelling the promoted run of %s", spec.bead_id)
                self._cancel_requested = True
                spec.task.cancel()
        if (self._stopping or now) and self._current is not None and not self._current.done():
            log.info("stop requested twice; cancelling the current run")
            self._cancel_requested = True
            self._current.cancel()
        elif not self._stopping:
            log.info("stop requested; finishing the current run first")
        self._stopping = True

    def request_cancel(self, bead_id: str) -> bool:
        """Cancel the run in progress if it is `bead_id`'s, and keep serving.

        `_run_current` books the run cancelled once its task has unwound (the
        harness dies with the task). False when this scheduler is not running
        that bead right now. A speculative run is aborted the same way (its
        bead goes back to ready, its work saved under `<root>/parked/`)."""
        spec = self._spec
        if spec is not None and spec.bead_id == bead_id and spec.task is not None and not spec.task.done():
            if spec.promoted is not None:
                # Moved into the checkout, not yet awaited as the current run:
                # an ordinary in-place cancel (`_run_current` books it).
                log.info("%s: cancel requested; stopping this run only", bead_id)
                self._cancel_bead = bead_id
                spec.task.cancel()
                return True
            log.info("%s: cancel requested; aborting the speculative run only", bead_id)
            spec.operator_cancel = True
            spec.abort("cancelled by operator (`alloy cancel`)")
            return True
        if self._current is None or self._current.done() or self._current_bead != bead_id:
            return False
        log.info("%s: cancel requested; stopping this run only", bead_id)
        self._cancel_bead = bead_id
        self._current.cancel()
        return True

    def _on_stop_signal(self, sig: signal.Signals) -> None:
        """SIGINT/SIGTERM: recorded for the lifecycle statistics, then `stop`."""
        if self._lifecycle is not None:
            self._lifecycle.signal(signal.Signals(sig).name)
        self.stop()

    def _start_lifecycle(self, previous_session: dict | None) -> None:
        """Statistics only (alloy.lifecycle): never fatal."""
        store = getattr(self.engine, "store", None)
        if store is None:
            return
        try:
            self._lifecycle = LifecycleRecorder(store=store, repo=str(self.engine.repo), clock=self.clock)
            self._lifecycle.started(
                reason=self.start_reason,
                previous_session=previous_session,
                detail={
                    "alloy": alloy_commit(),
                    "poll_seconds": self.poll_seconds,
                    "once": self.once,
                    "lane": self.lane,
                },
            )
        except Exception:
            log.warning("could not record the scheduler start", exc_info=True)

    def _record_idle(self, started: bool, *, bd_error: str | None = None) -> None:
        """Attribute the coming poll interval (statistics only)."""
        if self._lifecycle is None:
            return
        if started:
            self._lifecycle.note(None)
        elif bd_error is not None:
            self._lifecycle.note((IDLE_IDLE, IDLE_BD_UNAVAILABLE, None, bd_error))
        elif self._idle_why == IDLE_HOLD and self._hold is not None:
            holder, why = self._hold
            self._lifecycle.note((IDLE_HOLD, hold_kind(holder, why), holder, why))
        else:
            self._lifecycle.note((IDLE_IDLE, self._idle_why or IDLE_NO_READY, None, ""))

    def _on_cancel_signal(self) -> None:
        """SIGUSR1 from `alloy cancel`: the bead to cancel is in scheduler_cancel."""
        path = self.engine.paths.scheduler_cancel
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            log.warning("cancel signal without a readable %s; ignored", path.name)
            return
        bead_id = str(request.get("bead") or "") if isinstance(request, dict) else ""
        if not self.request_cancel(bead_id):
            log.warning("cancel of %s ignored: this scheduler is not running it", bead_id or "?")

    async def _sleep(self, seconds: float) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(seconds)

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, ValueError):
                loop.add_signal_handler(sig, self._on_stop_signal, sig)
        with contextlib.suppress(NotImplementedError, ValueError, AttributeError):
            loop.add_signal_handler(signal.SIGUSR1, self._on_cancel_signal)

    @property
    def pidfile(self) -> Path:
        return self.engine.paths.scheduler_pid

    def _write_pidfile(self) -> None:
        existing = read_pid(self.pidfile)
        if existing and existing != os.getpid():
            raise SchedulerBusy(f"scheduler already running (pid {existing})")
        self.pidfile.parent.mkdir(parents=True, exist_ok=True)
        self.pidfile.write_text(str(os.getpid()), encoding="utf-8")

    def _remove_pidfile(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            if read_pid(self.pidfile) == os.getpid():
                self.pidfile.unlink()

    def _report_sandbox(self) -> None:
        """One start line on the per-run sandbox (alloy.sandbox): whether
        bwrap works here and what `tmp_size: auto` resolves to; also written
        to <root>/sandbox.json for `alloy status --json`. Never fatal."""
        try:
            info = sandbox_host_info()
            size = info["tmp_size"]
            log.info(
                "sandbox: bwrap %s (%s); private /tmp cap for tmp_size=auto: %s (%s)%s",
                "available" if info["bwrap_available"] else "UNAVAILABLE -- runs fall back to a per-run TMPDIR",
                info["probe"],
                size["human"],
                size["source"],
                f"; {ENV_SANDBOX_MODE}={info['env_override']} overrides every recipe" if info["env_override"] else "",
            )
            if size.get("warning"):
                log.warning("sandbox: %s", size["warning"])
            write_sandbox_status(self.engine.paths.root, host={**info, "scheduler_pid": os.getpid()})
        except Exception:
            log.warning("sandbox: could not report the sandbox configuration", exc_info=True)

    def _write_session(self) -> None:
        path = self.engine.paths.scheduler_session
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": os.getpid(),
            "started_at": self.clock().isoformat(),
            "ended_at": None,
            # Read back by `alloy.lanes` (status, monitor, the next start).
            "lane": self.lane,
            "repo": str(self.engine.repo),
        }
        if self.pipeline.enabled:
            payload["pipeline_depth"] = self.pipeline.depth
        path.write_text(json.dumps(payload), encoding="utf-8")

    def _finish_session(self) -> None:
        path = self.engine.paths.scheduler_session
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return
        if not isinstance(data, dict) or data.get("pid") != os.getpid():
            return
        data["ended_at"] = self.clock().isoformat()
        path.write_text(json.dumps(data), encoding="utf-8")


SESSION_KEYS = ("pid", "started_at", "ended_at")


async def _finish_uninterrupted(job: "asyncio.Future") -> bool:
    """Await `job` (a thread's future) to its end, whatever cancels the
    caller meanwhile: a worker thread cannot be stopped, so whoever started it
    keeps owning what it touches until it is done. True when the caller was
    cancelled meanwhile (it must re-raise CancelledError)."""
    interrupted = False
    while not job.done():
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError:
            interrupted = True  # the job itself is never cancelled: this was the caller
        except Exception:
            break
    return interrupted


def read_session(paths: AlloyPaths) -> dict | None:
    """Scheduler session metadata from scheduler.json (pid, started_at,
    ended_at), or None if absent/unreadable. The `lane` and `repo` the file
    also carries are read by `alloy.lanes`."""
    try:
        data = json.loads(paths.scheduler_session.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict) or not set(SESSION_KEYS) <= set(data.keys()):
        return None
    return {key: data[key] for key in SESSION_KEYS}


def read_held_idle(paths: AlloyPaths) -> dict | None:
    """The live scheduler's `held_idle` from scheduler.json (holder,
    hold_kind, since, ready_idle), or None. Written once a non-live hold has
    kept ready beads idle for `--held-idle-minutes`, cleared when it ends."""
    try:
        data = json.loads(paths.scheduler_session.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict) or data.get("ended_at") is not None:
        return None
    held = data.get("held_idle")
    return held if isinstance(held, dict) else None


def alloy_commit(source: Path | None = None) -> str:
    """The Alloy commit this process loaded, for the startup log line.

    A scheduler keeps running the code it imported: a fix committed to Alloy
    later does nothing until it restarts, and that once went unnoticed for an
    hour. Resolved from Alloy's own source file, never the `--repo` target;
    "-dirty" when Alloy's tree had uncommitted edits at startup. "unknown"
    outside a git checkout -- including an install that merely sits inside
    some other repository (a venv in the target project), which `ls-files`
    rules out."""
    source = (source or Path(__file__)).resolve()

    def git(*args: str) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                ["git", *args], cwd=str(source.parent), capture_output=True, text=True, check=False, timeout=5
            )
        except (OSError, subprocess.SubprocessError):
            return None

    tracked = git("ls-files", "--error-unmatch", source.name)
    head = git("rev-parse", "--short", "HEAD")
    if tracked is None or tracked.returncode != 0 or head is None or head.returncode != 0:
        return "unknown"
    dirty = git("status", "--porcelain", "--untracked-files=no", ".")
    suffix = "-dirty" if dirty is not None and dirty.stdout.strip() else ""
    return head.stdout.strip() + suffix


_LIVE_RUN_PREFIX = "run is live"


def _log_activity(run: dict) -> datetime:
    """Newest write to the run's check logs (`check-*.log` and the
    `.log.partial` a running check streams into). A landing-gate suite can run
    for an hour with no agent call and no run update; its growing log is the
    sign of life. Epoch when the run has no log dir or no check files."""
    newest = datetime.fromtimestamp(0, tz=timezone.utc)
    log_dir = run.get("log_dir")
    if not log_dir:
        return newest
    try:
        for path in Path(log_dir).glob("check-*"):
            try:
                stamp = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            except OSError:
                continue
            newest = max(newest, stamp)
    except OSError:
        pass
    return newest


def _run_hold_reason(run: dict) -> str:
    """Why an active run record holds dispatch, with the command that clears it."""
    bead_id, run_id = run["bead_id"], run["run_id"]
    if run["status"] == RUN_WAITING_HUMAN:
        return f"run {run_id} waits for a human; `alloy resume {bead_id} -m ...` or `alloy cancel {bead_id}`"
    if _pid_alive(run.get("pid")):
        return f"{_LIVE_RUN_PREFIX} (run {run_id}, pid {run['pid']}, stage {run.get('stage') or '?'})"
    return (
        f"run {run_id} is marked {run['status']} but its process is gone; "
        f"`alloy run {bead_id}` adopts it, `alloy cancel {bead_id}` drops it"
    )


def _diff_called_complete(reason: str, calls: list[dict]) -> bool:
    """Whether a human-gate stop came after the diff was already judged
    complete: a red landing gate (the judge said done first), or the run's
    last judge verdict was `done`."""
    if reason.startswith("landing gate check"):
        return True
    for call in reversed(calls):
        if call.get("role") != "judge" or not call.get("structured_json"):
            continue
        try:
            return json.loads(call["structured_json"]).get("decision") == "done"
        except (TypeError, ValueError):
            return False
    return False


def _worktree_dirty(worktree: str | None) -> bool:
    """True when the path has uncommitted git changes (porcelain output)."""
    if not worktree:
        return False
    path = Path(worktree)
    if not path.is_dir():
        return False
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(path),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    if proc.returncode != 0:
        return False
    return bool(proc.stdout.strip())


def _parse_day(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _parse_iso(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    # A naive time is local wall-clock time (the form "resets 1:20am" gives).
    return parsed if parsed.tzinfo is not None else parsed.astimezone()


def signal_stop(pidfile: Path, *, now: bool = False) -> int | None:
    """Ask the scheduler to stop; `now` also cancels the task it is running."""
    import time

    pid = read_pid(pidfile)
    if pid is None:
        return None
    os.kill(pid, signal.SIGTERM)
    if now:
        time.sleep(0.5)  # let the first handler run before the second signal
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    return pid


def spawn_detached(
    repo: Path,
    root: Path | None,
    poll_seconds: float,
    *,
    log_file: Path | None = None,
    stall_minutes: float = DEFAULT_STALL_MINUTES,
    held_idle_minutes: float = DEFAULT_HELD_IDLE_MINUTES,
    recipe: str | None = None,
    why: str | None = None,
    lane: str | None = None,
    pipeline_depth: int = 1,
    pipeline_min_available_mib: int | None = None,
) -> int:
    """Start `alloy start --foreground` as a background process.

    Output goes to `log_file` (appended) so a scheduler that dies overnight
    leaves a trace, not silence.
    """
    argv = [
        sys.executable,
        "-m",
        "alloy.cli",
        "start",
        "--foreground",
        "--repo",
        str(repo),
        "--poll",
        str(poll_seconds),
        "--stall-minutes",
        str(stall_minutes),
    ]
    if held_idle_minutes != DEFAULT_HELD_IDLE_MINUTES:
        argv += ["--held-idle-minutes", str(held_idle_minutes)]
    if recipe:
        argv += ["--recipe", recipe]
    if why:
        argv += ["--why", why]
    if lane:
        argv += ["--lane", lane]
    if pipeline_depth != 1:
        argv += ["--pipeline-depth", str(pipeline_depth)]
    if pipeline_min_available_mib is not None:
        argv += ["--pipeline-min-available-mib", str(pipeline_min_available_mib)]
    if root:
        argv += ["--root", str(root)]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        sink = open(log_file, "ab")
    else:
        sink = subprocess.DEVNULL
    try:
        process = subprocess.Popen(
            argv,
            stdout=sink,
            stderr=subprocess.STDOUT if log_file is not None else subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    finally:
        if log_file is not None:
            sink.close()
    return process.pid
