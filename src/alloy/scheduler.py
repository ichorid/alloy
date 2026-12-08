"""The scheduler: poll Beads, claim one task, run it, repeat.

Deliberately dumb. It contains no LLM and no heuristics -- readiness and priority
are Beads' answers, and concurrency is one. Everything interesting happens inside
the workflow it starts.
"""

from __future__ import annotations

import asyncio
import contextlib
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
from typing import Callable

from alloy import beads as bd
from alloy import gate_batch, lanes
from alloy.config import ConfigError, DispatchSpec, MemorySpec, RecipeConfig, discover_recipes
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

LABEL_NEEDS_TEST_CMD = "alloy-needs-test-cmd"
"""A ready bead its recipe's `dispatch.require_test_cmd` keeps from running."""
LABEL_STALE_BASE = "alloy-stale-base"
"""A ready bead whose work already shows up upstream but not in the checkout."""
PRIMARY_CHECKOUT_HOLDER = "primary-checkout"
"""The pseudo holder named while a dirty primary checkout holds dispatch."""
RECIPE_CACHE_SECONDS = 60.0
UPSTREAM_REREAD_SECONDS = 60.0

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
    _lifecycle: LifecycleRecorder | None = field(default=None, init=False)
    _idle_why: str | None = field(default=None, init=False)
    """Why the last tick started nothing (statistics only; see _record_idle)."""
    """Why the last tick that reached memory maintenance did not run it; None
    after a tick that ran it (alloy-cgf.7: measure starvation first)."""

    def __post_init__(self) -> None:
        self.lane = lanes.normalize(self.lane)
        if self.recipe_filter is not None:
            self.engine.validate_recipe(self.recipe_filter)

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
        running = [r for r in store.active_runs(self.engine.repo) if r["status"] == RUN_RUNNING]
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
        if len(self._running()) >= self.concurrency:
            self._idle_why = IDLE_SLOT_BUSY
            return False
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

    async def _pick_and_run(self) -> bool:
        """Pick the next bead, or run the last batch when the queue drains."""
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
    ):
        """Run one bead as a task we can cancel from a signal handler."""
        if self._lifecycle is not None:
            self._lifecycle.note(None)  # dispatching: any idle interval ends here
        coro = (
            self.engine.resume(bead_id, resume_instructions)
            if resume
            else self.engine.run(bead_id, recipe_name=recipe_name)
        )
        self._current = asyncio.ensure_future(coro)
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

    def _dispatch_holder(self, bead_id: str) -> tuple[str, str] | None:
        """(holder bead, why) while another epic or standalone bead has an
        unfinished run or sits at review-ready; None when `bead_id` may go.

        Top-level units run strictly one after another: a run that is running
        or parked at waiting-human holds the repo until it lands, so a stuck
        bead never lets unrelated work pile up merge conflicts behind it.
        """
        unit = self._top_level_unit(bead_id)
        for run in self.engine.store.active_runs(self.engine.repo):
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
        return [
            run
            for run in self.engine.store.active_runs()
            if run["status"] in (RUN_RUNNING, RUN_CLAIMING) and _pid_alive(run.get("pid"))
        ]

    # -- process control --------------------------------------------------

    def stop(self, *, now: bool = False) -> None:
        """First call: finish the current task, then exit. Second call (or
        `now`): cancel the current task -- its harness dies with it and the
        run stays resumable -- and exit."""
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
        that bead right now."""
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
