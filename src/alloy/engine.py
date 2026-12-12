"""Starting, resuming and finishing one task's workflow.

The engine is the only place that knows how Beads status, the worktree, the run
ledger and the LangGraph checkpoint fit together -- and it keeps them consistent
whether a run ends normally, pauses for a human, or dies mid-flight.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langgraph.types import Command

from alloy import beads as bd
from alloy import gate_batch, recipes
from alloy import pipeline as pl
from alloy.beads import Bead, BeadsClient
from alloy.brief_lint import is_ship_context, lint_bead
from alloy.checkpoints import has_pending_interrupt, open_checkpointer, read_checkpoint
from alloy.config import ConfigError, RecipeConfig, load_recipe
from alloy.events import EVENT_BRIEF_LINT, EVENT_BUDGET_LANDED, EVENT_ESCALATED
from alloy.models import Outcome
from alloy.outbox import deliver_pending
from alloy.paths import AlloyPaths
from alloy.procs import pid_alive, read_pid, terminate_group, terminate_pid
from alloy.runners import RunnerRegistry
from alloy.runtime import RunContext
from alloy.sandbox import RunSandbox, SandboxError, SandboxSpec
from alloy.sandbox import activate as sandbox_activate
from alloy.sandbox import write_status as write_sandbox_status
from alloy.store import (
    RUN_CANCELLED,
    RUN_CLAIMING,
    RUN_DONE,
    RUN_FAILED,
    RUN_RUNNING,
    RUN_WAITING_HUMAN,
    ActiveRunExists,
    LandingInProgress,
    Store,
)
from alloy.worktree import Worktree, WorktreeError, WorktreeManager

RECURSION_LIMIT = 200

_UNTRACKED_SHOWN = 10

ESCALATED_REASON_PREFIX = "escalated from "
"""Outcome reason of a run that escalated (fast-track `escalate:`). Its edits
stay in the checkout for the target recipe's run of the same bead."""
"""How many untracked files the in-place start refusal names."""

log = logging.getLogger("alloy.engine")


class EngineError(RuntimeError):
    pass


@dataclass
class RunResult:
    bead_id: str
    run_id: str
    outcome: str
    reason: str = ""
    interrupt: dict[str, Any] | None = None
    worktree: str | None = None

    @property
    def paused(self) -> bool:
        return self.outcome == Outcome.WAITING_HUMAN.value


@dataclass
class Engine:
    repo: Path
    paths: AlloyPaths
    store: Store
    beads: BeadsClient
    suite_lock: Path | None = None
    """Set by a pipelining scheduler (depth 2): every check this process runs
    holds this lock, which a speculative run's agents wait for before their
    own suites (`alloy.pipeline.holding_suite_lock`, docs/pipeline.md). None
    at depth 1: no lock is taken."""

    @classmethod
    def open(cls, repo: Path | str, root: Path | str | None = None) -> "Engine":
        repo = Path(repo).resolve()
        paths = AlloyPaths.resolve(root, project=repo).ensure()
        return cls(
            repo=repo,
            paths=paths,
            store=Store(paths.alloy_db),
            beads=BeadsClient(repo=repo),
        )

    # -- public API -------------------------------------------------------

    async def run(self, bead_id: str, *, recipe_name: str | None = None) -> RunResult:
        """Start a fresh run, or continue one that was interrupted by a crash."""
        try:
            with gate_batch.checkout_lock(self.repo):
                return await self._run(bead_id, recipe_name=recipe_name)
        except gate_batch.CheckoutBusy as exc:
            raise EngineError(str(exc)) from exc

    async def _run(self, bead_id: str, *, recipe_name: str | None) -> RunResult:
        # Land whatever this store already committed for the bead before
        # deciding anything from bd's state: a run that failed locally while
        # bd was unreachable must read as `failed` here, not as an
        # `implementing` bead free for a takeover.
        deliver_pending(self.store, self.beads, bead_id=bead_id)
        # Every dead `claiming` row, not just the latest: with several
        # crashed claimants, resolving only the newest can expose another
        # unresolved one as "latest", which neither `_refuse_if_live` (its
        # pid is dead) nor `_resumable_run` (it is not `running`) stops.
        self._resolve_dead_claims(bead_id)
        bead = self.beads.show(bead_id)
        self._refuse_if_any_live(bead_id)
        existing = self._resumable_run(bead_id)
        if existing is not None:
            log.info("%s: adopting orphaned run %s", bead_id, existing["run_id"])
            if landed := self._settle_recorded_landing(bead, existing):
                return landed
            # Nothing ran between the owner's last write and now; that dead
            # time must not eat the wall-time budget (see Store.mark_resumed).
            if not existing.get("paused_at"):
                self.store.update_run(existing["run_id"], paused_at=existing["updated_at"])
            return await self._execute(
                bead,
                existing["recipe"],
                run_id=existing["run_id"],
                thread_id=existing["thread_id"],
                resume_payload=None,
                expect={"status": existing["status"], "pid": existing.get("pid")},
            )

        if bead.manual:
            raise EngineError(
                f"{bead_id} is marked human-operated (label manual/merge-gate or "
                f"{bd.META_MANUAL}); Alloy does not run it"
            )
        name = recipe_name or bead.recipe
        if not name:
            raise EngineError(
                f"{bead_id} has no recipe; set one with `bd update {bead_id} --set-metadata {bd.META_RECIPE}=tdd-loop`"
            )
        self.validate_recipe(name)
        if bead.status not in (bd.STATUS_READY, bd.STATUS_IMPLEMENTING):
            raise EngineError(f"{bead_id} is '{bead.status}'; only '{bd.STATUS_READY}' beads can start")

        run_id, reverts_to, bead = self._claim(bead, name)
        try:
            return await self._execute(bead, name, run_id=run_id, thread_id=run_id, resume_payload=None, fresh=True)
        except EngineError as exc:
            # Failed before any real work started (worktree, config): hand the
            # bead back so it is offered again instead of looking busy forever
            # -- and always settle the row, or a long-lived scheduler's own
            # pid would keep it "running" (and its concurrency slot taken).
            outbox: list[tuple[str, dict[str, Any]]] = []
            if reverts_to == bd.STATUS_READY:
                outbox = [("status", {"status": bd.STATUS_READY, "if_status": bd.STATUS_IMPLEMENTING})]
            if self.store.finish_run(
                run_id,
                status=RUN_CANCELLED,
                outcome=Outcome.CANCELLED.value,
                reason=str(exc),
                bead_id=bead_id,
                outbox=outbox,
                expect=self._owned(),
            ):
                deliver_pending(self.store, self.beads, bead_id=bead_id)
            raise

    def _claim(self, bead: Bead, name: str, *, worktree: str | None = None) -> tuple[str, str, Bead]:
        """Create this run's `claiming` row and claim the bead in bd: the new
        run_id, the status to revert bd to on an early failure, and the bead
        as bd says it is now. `worktree` (a speculative run's pipeline
        buffer) is on the row from its very first write: a crash at any point
        of the claim leaves a row recovery knows is speculative."""
        bead_id = bead.id
        run_id = uuid.uuid4().hex
        # The row is created before bd is ever touched: a crash between this
        # and the claim leaves a `claiming` row with nothing in bd yet; a
        # crash between the claim and promoting to `running` leaves a row bd
        # already agrees the bead is claimed for. Both are resolved by
        # `_resolve_stuck_claiming`. `exclusive` makes this store the local
        # arbiter: a second claimant here is refused before it can reach bd.
        try:
            self.store.create_claiming_run(
                run_id=run_id,
                bead_id=bead_id,
                thread_id=run_id,
                recipe=name,
                repo=self.repo,
                worktree=worktree,
                branch=None,
                log_dir=None,
                exclusive=True,
            )
        except (ActiveRunExists, LandingInProgress) as exc:
            raise EngineError(f"{bead_id}: {exc}") from exc
        # A bead already `implementing` with no live row (a takeover: its
        # owner's row is terminal or gone) is claimed the same way, CAS'd on
        # `implementing` -- that stamps *this* run as bd's `alloy_run_id`,
        # which is what fences off any stale outbox row the old owner still
        # has pending (see `alloy.outbox`).
        try:
            claimed = self.beads.claim(bead_id, expect=bead.status, run_id=run_id, fence_assignee=_takeover_fence(bead))
        except bd.BeadsError:
            # Unknown whether the claim landed (a timeout can still have
            # applied it). Clearing the pid hands the row to the stuck-claim
            # sweep, which asks bd -- otherwise a long-lived scheduler's own
            # pid would keep this row "live", and the bead wedged, forever.
            self.store.update_run(run_id, expect={"status": RUN_CLAIMING}, pid=None)
            raise
        if not claimed:
            self.store.discard_claiming_run(run_id)
            raise EngineError(f"{bead_id} was claimed by someone else")
        if not self.store.promote_claiming_run(run_id):
            # Lost to a concurrent cancel of this very run_id between the
            # claim landing in bd and this promotion: the row is already
            # booked cancelled (and bd already reverted), so there is
            # nothing left to execute.
            raise EngineError(f"{bead_id}: run {run_id} was cancelled before it could start")
        reverts_to = bead.status
        # What bd says now: the snapshot above predates the claim. Without
        # this, dispatch would enqueue a stale `implementing if <old status>`
        # write that could re-claim a bead someone reopened meanwhile.
        bead = bead.model_copy(
            update={"status": bd.STATUS_IMPLEMENTING, "metadata": {**bead.metadata, bd.META_RUN_ID: run_id}}
        )
        return run_id, reverts_to, bead

    def _refuse_if_superseded(self, bead: Bead, run_id: str, expect: dict[str, Any] | None) -> None:
        """The synchronous half of the outbox's run-id fence, for a run being
        resumed or adopted: if bd was claimed by another run since this one
        last owned it, continuing would execute beside the new owner with
        every bd write of ours silently fenced off. Book it superseded (no bd
        write: bd is not ours to touch), or it would be offered for adoption
        forever."""
        owner = bead.metadata.get(bd.META_RUN_ID)
        if owner and owner != run_id:
            self.store.finish_run(
                run_id,
                status=RUN_CANCELLED,
                outcome=Outcome.CANCELLED.value,
                reason=f"superseded: bd now belongs to run {owner}",
                expect=expect,
            )
            raise EngineError(f"{bead.id}: bd now belongs to run {owner}, not {run_id}; not continuing it")

    def _owned(self) -> dict[str, Any]:
        """The run-row CAS a process executing a run holds: still `running`,
        still recorded as ours. A concurrent cancel or adopter that moved the
        row first makes every later write of ours lose instead of clobber."""
        return {"status": RUN_RUNNING, "pid": os.getpid()}

    def _resolve_dead_claims(self, bead_id: str) -> None:
        for record in self.store.runs_for_bead(bead_id):
            if record["status"] == RUN_CLAIMING and not pid_alive(record.get("pid")):
                self._resolve_stuck_claiming(record)

    def _resolve_stuck_claiming(self, record: dict[str, Any]) -> dict[str, Any] | None:
        """A `claiming` row survived a crash with its owning process gone.

        If bd never saw *this* claim, there is nothing to adopt: discard the
        row and let the bead be offered fresh. If bd shows it `implementing`
        with `alloy_run_id` metadata matching this row's run_id -- stamped
        atomically with the claim itself, see `BeadsClient.claim` -- the claim
        did land: promote the row to `running` (filling in the
        worktree/branch/log_dir a crash this early never recorded) so the
        ordinary orphan-adoption path in `run()`/`Scheduler.recover()` picks
        it up exactly like any other crash survivor.

        Checking `alloy_run_id`, not just the status, matters: two racing
        claimants each create their own `claiming` row before either calls
        `claim()`. Only one's claim can land in bd, but *both* rows could
        independently crash before learning the outcome. Bd's status alone
        can't tell which row is the real winner; the metadata bd's own CAS
        update recorded can.

        A transient read failure (bd itself unreachable) must never discard
        the row -- that would be indistinguishable from "the claim never
        landed" and strand the real winner. Only bd genuinely answering
        "not this one" does.
        """
        bead_id = record["bead_id"]
        run_id = record["run_id"]
        bead = self.beads.show(bead_id)  # BeadsError propagates: unknown stays unresolved, not discarded
        if bead.status != bd.STATUS_IMPLEMENTING or bead.metadata.get(bd.META_RUN_ID) != run_id:
            self.store.discard_claiming_run(run_id)  # a no-op unless the row is still `claiming`
            return self.store.get_run(run_id)
        worktrees = WorktreeManager(repo=self.repo, root=self.paths.worktrees)
        # A speculative claim keeps its buffer: recovery books it cancelled
        # and `_execute` refuses to continue it in the checkout.
        buffer = record.get("worktree") if pl.is_buffer_path(self.paths.root, record.get("worktree")) else None
        # The same CAS as the claim-time promotion: a concurrent cancel (or
        # another resolver) that already moved the row on wins, rather than
        # being silently overwritten back to `running`.
        self.store.promote_claiming_run(
            run_id,
            worktree=buffer or str(self.repo),
            branch=worktrees.current_branch() or "HEAD",
            log_dir=str(self.paths.run_logs(run_id)),
            # `_execute`'s own later repair (see its non-fresh branch) only
            # fires when `worktree` is still NULL -- filling that in above
            # without also recording `base_commit` here would leave it NULL
            # forever, letting a later resume pick a different HEAD as this
            # run's diff base.
            base_commit=worktrees.head(self.repo),
        )
        return self.store.get_run(run_id)

    async def resume(self, bead_id: str, instructions: str = "") -> RunResult:
        """Continue a paused or crashed run, optionally answering the human gate."""
        try:
            with gate_batch.checkout_lock(self.repo):
                return await self._resume(bead_id, instructions)
        except gate_batch.CheckoutBusy as exc:
            raise EngineError(str(exc)) from exc

    async def _resume(self, bead_id: str, instructions: str) -> RunResult:
        record = self.store.latest_run_for_bead(bead_id)
        if record is None:
            raise EngineError(f"no run recorded for {bead_id}")
        if record["status"] in (RUN_DONE, RUN_CANCELLED):
            raise EngineError(f"run for {bead_id} already finished ({record['status']})")
        if record["status"] == RUN_CLAIMING and not pid_alive(record.get("pid")):
            # Same resolution `run()` applies: without it, `resume` could be
            # pointed at a losing claimant's row (bd's status alone can't
            # tell winner from loser) and promote/continue it regardless.
            record = self._resolve_stuck_claiming(record)
            if record is None:
                raise EngineError(f"{bead_id}: that claim never landed in bd; nothing to resume")
            if record["status"] == RUN_CANCELLED:
                raise EngineError(f"run for {bead_id} already finished ({record['status']})")
        self._refuse_if_any_live(bead_id)
        bead = self.beads.show(bead_id)
        if record["status"] == RUN_RUNNING and (landed := self._settle_recorded_landing(bead, record)):
            return landed
        pending = has_pending_interrupt(self.paths.workflows_db, record["thread_id"])
        if record.get("retry_at"):
            self.store.update_run(record["run_id"], retry_at=None)
        return await self._execute(
            bead,
            record["recipe"],
            run_id=record["run_id"],
            thread_id=record["thread_id"],
            resume_payload={"instructions": instructions} if pending else None,
            expect={"status": record["status"], "pid": record.get("pid")},
        )

    def cancel(self, bead_id: str, *, grace_s: float = 5.0, scheduler_timeout_s: float = 60.0) -> bool:
        """Stop the run -- the process too, not just the bookkeeping.

        A run the live scheduler executes in-process records the scheduler's
        own pid, so signalling that pid would take down the whole scheduler.
        Instead the scheduler is asked (SIGUSR1 + `scheduler_cancel`) to
        cancel just that run; it books the run cancelled itself and keeps
        serving. A remediation child the scheduler is running is refused:
        cancel its parent bead.
        """
        for _ in range(3):
            record = self.store.latest_run_for_bead(bead_id)
            if record is None or record["status"] in (RUN_DONE, RUN_FAILED, RUN_CANCELLED):
                return False
            pid = record.get("pid")
            if record["status"] in (RUN_RUNNING, RUN_CLAIMING) and pid_alive(pid) and pid != os.getpid():
                scheduler_pid = read_pid(self.paths.scheduler_pid)
                if scheduler_pid is not None and int(pid) == scheduler_pid:
                    return self._cancel_via_scheduler(bead_id, record, scheduler_pid, timeout_s=scheduler_timeout_s)
                log.info("%s: stopping pid %s", bead_id, pid)
                if not terminate_pid(int(pid), grace_s=grace_s):
                    raise EngineError(f"could not stop pid {pid} running {bead_id}")
            if self._cancel_bookkeeping(bead_id, record, grace_s=grace_s):
                return True
            # The row moved between reading it and booking it (an adopter
            # took a dead run over, or the run settled): look again -- a new
            # live owner gets stopped, a terminal row means nothing to cancel.
            log.info("%s: run %s changed under cancel; re-reading", bead_id, record["run_id"])
        raise EngineError(f"{bead_id}: the run kept changing under cancel; try again")

    def _cancel_via_scheduler(
        self, bead_id: str, record: dict[str, Any], scheduler_pid: int, *, timeout_s: float
    ) -> bool:
        if record.get("parent_run_id"):
            parent = self.store.get_run(record["parent_run_id"]) or {}
            raise EngineError(
                f"{bead_id}: run {record['run_id']} is a remediation child the scheduler is running "
                f"for {parent.get('bead_id') or record['parent_run_id']}; cancel that bead instead"
            )
        path = self.paths.scheduler_cancel
        path.write_text(json.dumps({"bead": bead_id, "run": record["run_id"]}), encoding="utf-8")
        log.info("%s: asking the scheduler (pid %s) to cancel run %s", bead_id, scheduler_pid, record["run_id"])
        try:
            os.kill(scheduler_pid, signal.SIGUSR1)
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                current = self.store.get_run(record["run_id"]) or {}
                if current.get("status") in (RUN_DONE, RUN_FAILED, RUN_CANCELLED):
                    return current["status"] == RUN_CANCELLED
                time.sleep(0.2)
        except ProcessLookupError:
            pass
        finally:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
        raise EngineError(
            f"{bead_id}: the scheduler (pid {scheduler_pid}) did not cancel run {record['run_id']} "
            f"within {timeout_s:.0f}s; see {self.paths.scheduler_log}, or `alloy stop --now`"
        )

    def _cancel_bookkeeping(self, bead_id: str, record: dict[str, Any], *, grace_s: float) -> bool:
        """Book a stopped run cancelled: its orphaned harnesses, its still-active
        remediation children, and the bead (back to ready unless a human
        closed it meanwhile -- a cancel must never reopen finished work)."""
        for child in self.store.children_of(record["run_id"]):
            if child["status"] in (RUN_RUNNING, RUN_WAITING_HUMAN, RUN_CLAIMING):
                self._cancel_bookkeeping(child["bead_id"], child, grace_s=grace_s)
        # journal 9: a run that died without cleanup (SIGKILL, OOM) leaves its
        # harness process group running; the inflight row remembers its pid.
        for call in self.store.active_calls(record["run_id"]):
            harness_pid = call.get("pid")
            if harness_pid and pid_alive(harness_pid):
                log.info("%s: stopping orphaned harness pid %s", bead_id, harness_pid)
                terminate_group(int(harness_pid), grace_s=grace_s)
            self.store.discard_call(call["call_id"])
        if record.get("worktree"):
            WorktreeManager(repo=self.repo, root=self.paths.worktrees).stop_processes(Path(record["worktree"]))
        # The note depends on bd's current status (a best-effort read; None
        # when bd is unreachable). The status revert never does: it is
        # decided at *delivery* time, CAS'd on whichever of the states this
        # run itself could have left bd in -- so a human's close, or any
        # other status, is never overwritten, even when this read failed
        # (an unreadable status must not degrade to an unguarded write), and
        # the outbox's run-id fence drops it outright if a newer run has
        # claimed the bead by the time it is delivered.
        current_bd_status = self._bead_status(bead_id)
        if current_bd_status == bd.STATUS_DONE:
            outbox: list[tuple[str, dict[str, Any]]] = [
                ("note", {"text": f"alloy: run {record['run_id']} cancelled; the bead stays closed"})
            ]
        else:
            outbox = [
                (
                    "status",
                    {"status": bd.STATUS_READY, "if_status_in": [bd.STATUS_IMPLEMENTING, bd.STATUS_WAITING_HUMAN]},
                ),
                (
                    "note",
                    {"text": f"alloy: run {record['run_id']} cancelled; worktree left at {record['worktree']}"},
                ),
            ]
        if not self.store.finish_run(
            record["run_id"],
            status=RUN_CANCELLED,
            outcome=Outcome.CANCELLED.value,
            reason="cancelled by operator",
            bead_id=bead_id,
            outbox=outbox,
            # Only the row this cancel read and stopped: an adopter that
            # took it over meanwhile (new pid) or a settle that finished it
            # wins, and `cancel()` re-reads.
            expect={"status": record["status"], "pid": record.get("pid")},
        ):
            return False
        deliver_pending(self.store, self.beads, bead_id=bead_id)
        return True

    def primary_checkout_dirty(self) -> str | None:
        """Why a fresh in-place start would be refused right now (tracked
        changes or untracked, not-ignored files in the primary checkout), or
        None when it is clean. The scheduler checks this before picking a bead
        so it holds dispatch instead of booking a refused run every poll."""
        worktrees = WorktreeManager(repo=self.repo, root=self.paths.worktrees)
        if worktrees.has_uncommitted_tracked_changes(self.repo):
            return f"primary checkout {self.repo} has uncommitted tracked changes"
        untracked = worktrees.untracked_files(self.repo, exclude=self._own_dirs_in_repo())
        if untracked:
            shown = ", ".join(untracked[:_UNTRACKED_SHOWN])
            more = f" +{len(untracked) - _UNTRACKED_SHOWN} more" if len(untracked) > _UNTRACKED_SHOWN else ""
            return f"primary checkout {self.repo} has untracked files: {shown}{more}"
        return None

    def park(self, bead_id: str, reason: str) -> dict[str, Any]:
        """Take a run parked at the human gate out of the queue's way.

        In this order: save the bead's uncommitted work as a patch under
        `<root>/parked/` (read-only on the tree); for an in-place run, stash
        the work (`git stash push --include-untracked`) so the next bead
        starts on a clean checkout -- a failure here changes nothing else;
        set the bead `deferred` -- BEFORE the cancel, so the cancel's
        revert-to-ready (CAS'd on implementing / waiting-human) leaves it
        alone and the scheduler does not re-pick it two seconds later; then
        cancel the run. Returns what it did."""
        record = self.store.latest_run_for_bead(bead_id)
        if record is None or record["status"] != RUN_WAITING_HUMAN:
            raise EngineError(f"{bead_id}: no run waiting for a human to park")
        worktrees = WorktreeManager(repo=self.repo, root=self.paths.worktrees)
        in_place = Path(record.get("worktree") or self.repo).resolve() == self.repo.resolve()
        tree = self.repo if in_place else Path(record["worktree"])
        stamp = time.strftime("%Y%m%dT%H%M%S")
        patch = self.paths.root / "parked" / f"{bead_id}-{stamp}.patch"
        size = worktrees.save_patch(tree, patch, exclude=self._own_dirs_in_repo())
        note = (
            f"alloy: parked -- waited for a human while holding the queue ({reason}). "
            f"Uncommitted work saved to {patch} ({size} bytes)"
        )
        # Stash first: a stash that fails must leave the run waiting for its
        # human, not cancelled with a deferred bead and a dirty tree that
        # holds every later bead. The run is paused, so nothing writes here.
        stash = None
        if in_place:
            stash = worktrees.stash_all(
                self.repo, f"alloy-park {bead_id} run {record['run_id']}", exclude=self._own_dirs_in_repo()
            )
            if stash:
                note += f" and stashed as {stash} (`git stash list` shows 'alloy-park {bead_id}')"
        self.beads.set_status(bead_id, "deferred")
        self.cancel(bead_id)
        self.beads.note(bead_id, note + ". Undefer the bead to run it again.")
        log.warning("%s: %s", bead_id, note)
        return {"run_id": record["run_id"], "patch": str(patch), "patch_bytes": size, "stash": stash}

    def _bead_status(self, bead_id: str) -> str | None:
        try:
            return self.beads.show(bead_id).status
        except bd.BeadsError:
            return None

    def validate_recipe(self, name: str) -> RecipeConfig:
        """Both halves of a recipe must exist: the YAML and the graph builder."""
        try:
            config = self.load_config(name)
            recipes.get(config.graph or name)
            return config
        except (KeyError, ConfigError) as exc:
            raise EngineError(str(exc)) from exc

    # -- epics --------------------------------------------------------------

    def close_finished_epic(self, bead_id: str) -> RunResult:
        """Close a tracking epic once every descendant has closed.

        Every bead now commits directly on the checked-out branch and closes
        itself as soon as its own final check is green (see `tdd_loop.py`'s
        `final_check` stage) -- an epic never runs and has nothing of its own
        to merge; it is just the parent record that groups its children.
        """
        bead = self.beads.show(bead_id)
        if bead.status == bd.STATUS_DONE:
            raise EngineError(f"{bead_id} is already closed")
        if bead.manual:
            raise EngineError(
                f"{bead_id} is marked human-operated (label manual/merge-gate or {bd.META_MANUAL}); "
                "Alloy does not close it"
            )
        if bead.issue_type != "epic":
            raise EngineError(f"{bead_id} is not an epic")
        open_descendants = self.beads.open_descendants(bead_id)
        if open_descendants:
            names = ", ".join(b.id for b in open_descendants)
            raise EngineError(f"{bead_id} cannot close: it still has open descendants: {names}")
        self.beads.note(bead_id, "alloy: all descendants closed; closing the tracking epic")
        self.beads.close(bead_id)
        log.info("%s: closed (all descendants done)", bead_id)
        return RunResult(bead_id, "", Outcome.DONE.value, reason="all descendants closed")

    def _refuse_if_live(self, bead_id: str, record: dict[str, Any] | None) -> None:
        # `claiming` counts as live too: a second process racing in while the
        # first has already won bd's CAS but not yet promoted its row to
        # `running` must not be let through to dispatch a second execution --
        # bd's own status alone can't tell "mid-claim" from "stuck claim" (see
        # `_resolve_stuck_claiming`), but a live pid here proves it's neither.
        if (
            record is not None
            and record["status"] in (RUN_RUNNING, RUN_CLAIMING)
            and pid_alive(record.get("pid"))
            and record.get("pid") != os.getpid()
        ):
            raise EngineError(
                f"{bead_id} is already being {'claimed' if record['status'] == RUN_CLAIMING else 'run'} "
                f"by pid {record['pid']} (run {record['run_id']}); `alloy cancel {bead_id}` stops it"
            )

    def _refuse_if_any_live(self, bead_id: str) -> None:
        """`_refuse_if_live` over every row still owning the bead, not just
        the latest: a live winner's row can sit behind newer dead ones."""
        for record in self.store.runs_for_bead(bead_id):
            self._refuse_if_live(bead_id, record)

    # -- graph plumbing ---------------------------------------------------

    def load_config(self, name: str) -> RecipeConfig:
        return load_recipe(name, alloy_root=self.paths.shared_root, project=self.repo)

    def build_context(
        self,
        bead: Bead,
        recipe_name: str,
        *,
        run_id: str,
        checkpointer: Any,
        worktree: Worktree | None = None,
        base_commit: str | None = None,
        fresh: bool = False,
    ) -> RunContext:
        config = self.load_config(recipe_name)
        worktrees = WorktreeManager(repo=self.repo, root=self.paths.worktrees)
        if worktree is None:
            if config.gate_batching.enabled:
                try:
                    gate_batch.require_landing_branch(self.store, self.repo)
                except gate_batch.CheckoutChanged as exc:
                    raise EngineError(str(exc)) from exc
            # Every bead runs directly in the primary checkout, on whatever
            # branch is already checked out there -- no isolated worktree, no
            # separate bead branch.
            branch = worktrees.current_branch() if config.gate_batching.enabled else ""
            worktree = Worktree(bead.id, self.repo, branch, base_commit or worktrees.head(self.repo))
            # `run()` always creates this run's own row before calling here,
            # so on a true first-ever dispatch this run_id is the only row
            # for the bead. A resume/orphan-adopt (`not fresh`) or a fresh
            # retry after a past attempt (a *different*, prior run_id already
            # on record) both mean dirty state here is this bead's own work,
            # not something foreign to refuse on.
            # Only a prior run that actually started (it recorded a base commit)
            # makes leftover changes this bead's own: a start refused for a
            # dirty checkout books a row too, and counting it let the very next
            # pick sweep the foreign changes into this bead's commit
            # (tentura-zrf7 9b5e81eb9: another bead's WIP and 66 MB of build
            # artifacts, 2026-11-06).
            # A speculative run that never left its pipeline buffer touched
            # nothing here, so it does not make leftovers this bead's own.
            retrying_own_work = not fresh or any(
                r["run_id"] != run_id
                and r.get("base_commit")
                and not pl.is_buffer_path(self.paths.root, r.get("worktree"))
                for r in self.store.runs_for_bead(bead.id)
            )
            if not base_commit and not retrying_own_work:
                # commit_wip does `git add -A`: on a truly fresh in-place
                # start (never run before, not a resume/retry of this
                # bead's own prior attempt) a pre-existing modified/staged
                # tracked file, or an untracked one (another session's draft,
                # tentura-m8cx.11), would be silently swept into this bead's
                # diff and commit. Refuse instead of mixing it in. Ignored
                # files and Alloy's own state dirs never count.
                if worktrees.has_uncommitted_tracked_changes(self.repo):
                    raise WorktreeError(
                        f"primary checkout {self.repo} has uncommitted tracked changes; "
                        f"commit or stash them before running {bead.id}"
                    )
                untracked = worktrees.untracked_files(self.repo, exclude=self._own_dirs_in_repo())
                if untracked:
                    shown = ", ".join(untracked[:_UNTRACKED_SHOWN])
                    more = f" +{len(untracked) - _UNTRACKED_SHOWN} more" if len(untracked) > _UNTRACKED_SHOWN else ""
                    raise WorktreeError(
                        f"primary checkout {self.repo} has untracked files: {shown}{more}; "
                        f"commit, stash, delete or gitignore them before running {bead.id}"
                    )
        log_dir = self.paths.run_logs(run_id)
        log_dir.mkdir(parents=True, exist_ok=True)
        bead = self._linted_bead(bead, recipe_name, config, run_id=run_id, announce=fresh)
        if pl.is_buffer_path(self.paths.root, worktree.path):
            checkout_note = self.buffer_note(worktree)
        else:
            checkout_note = self.in_place_note()
        ctx = RunContext(
            bead=bead,
            recipe=config,
            run_id=run_id,
            worktree=worktree,
            worktrees=worktrees,
            registry=RunnerRegistry(config.runners, log_dir=log_dir),
            store=self.store,
            checkpointer=checkpointer,
            log_dir=log_dir,
            beads=self.beads,
            checkout_note=checkout_note,
            recovering=not fresh,
            limit_state=self.limit_state_reader(),
        )
        ctx.suite_lock = self.suite_lock
        return ctx

    def in_place_note(self) -> str:
        """The `## Checkout` note of a run working in the primary checkout."""
        branch = WorktreeManager(repo=self.repo, root=self.paths.worktrees).current_branch() or "HEAD"
        return (
            f"This run works in place: directly in the primary checkout, on branch `{branch}`, "
            "not on a separate bead branch. Commits for this task land on "
            f"`{branch}` itself, so a check or test that compares the tree or HEAD with "
            f"`{branch}` (`git show {branch}:...`, `git diff {branch}`) compares this work "
            "with itself."
        )

    def buffer_note(self, worktree: Worktree) -> str:
        """The `## Checkout` note of a speculative run in a pipeline buffer."""
        return (
            f"This run works in a pipeline buffer: a detached copy of the repository at "
            f"`{worktree.path}`, at commit {worktree.base_commit[:12]}, while the task before it "
            "finishes landing in the primary checkout. Work only inside this directory and do not "
            "run the project's test suites or build steps here: Alloy runs every check itself once "
            "this work has moved into the primary checkout. Do not create commits or branches."
        )

    def _own_dirs_in_repo(self) -> tuple[str, ...]:
        """Alloy's state root, relative to the repo, when it lives inside it
        under a name other than `.alloy/` (`ALLOY_ROOT`, `Engine.open(root=)`)."""
        try:
            relative = self.paths.root.relative_to(self.repo).as_posix()
        except ValueError:
            return ()
        return (relative,) if relative != "." else ()

    def _linted_bead(self, bead: Bead, recipe_name: str, config: RecipeConfig, *, run_id: str, announce: bool) -> Bead:
        """The bead this run's agents see -- unchanged. The brief lint
        (alloy.brief_lint) only reports: a fresh run start names git-write
        instruction lines (and, for a ship bead, hard-coded version numbers)
        in one `brief-lint` event, so the bead text gets fixed at its source."""
        result = lint_bead(bead, ship_context=is_ship_context(bead, recipe_name=recipe_name, graph=config.graph))
        if announce and (result.dropped or result.version_pins or result.suspicious):
            parts = []
            if result.dropped:
                parts.append(f"{len(result.dropped)} git-write instruction line(s) in the bead text -- fix the bead")
            if result.suspicious:
                parts.append(f"{len(result.suspicious)} acceptance line(s) read like git-write instructions (kept)")
            if result.version_pins:
                parts.append("hard-coded version(s) in a ship bead: " + ", ".join(result.version_pins))
            reason = "; ".join(parts)
            log.warning("%s: brief lint: %s", bead.id, reason)
            self.store.events.emit(
                EVENT_BRIEF_LINT,
                bead=bead.id,
                run=run_id,
                reason=reason,
                flagged=result.dropped,
                suspicious=result.suspicious,
                version_pins=result.version_pins,
            )
        return bead

    def limit_state_reader(self):
        """harness -> its rate-limit state from local files, for the runner
        breaker (`alloy.limits.breaker.read_state`)."""
        from functools import partial

        from alloy.limits.breaker import read_state

        return partial(read_state, cache_path=self.paths.limits_cache)

    # -- internals --------------------------------------------------------

    def _settle_recorded_landing(self, bead: Bead, record: dict[str, Any]) -> RunResult | None:
        """Finish the ledger and outbox after a crash following a batch commit."""
        run_id = record["run_id"]
        try:
            sha = gate_batch.recorded_landing(self.store, self.repo, run_id)
        except gate_batch.CheckoutChanged as exc:
            raise EngineError(str(exc)) from exc
        base = record.get("base_commit")
        if sha is None and not base:
            return None
        snapshot = read_checkpoint(self.paths.workflows_db, record["thread_id"])
        final = snapshot["values"] if snapshot else {}
        pending = final.get("gate_pending")
        if not pending and gate_batch.is_culprit(self.store, self.repo, bead.id):
            pending = {"paths": [], "deferred": False, "checks": []}
        registered = sha is not None
        if not registered and (pending or gate_batch.open_rows(self.store, self.repo)):
            sha = gate_batch.committed_landing(self.repo, base, run_id, bead_id=bead.id)
        if sha is None:
            return None
        expect = {"status": record["status"], "pid": record["pid"]}
        self._refuse_if_superseded(bead, run_id, expect)
        if final.get("outcome") != Outcome.DONE.value:
            raise EngineError(f"{bead.id}: landing {sha[:12]} has no completed workflow checkpoint")
        if not registered:
            if not pending:
                raise EngineError(f"{bead.id}: landing {sha[:12]} has no batch membership in its checkpoint")
            # Older checkpoints lack the cap. Make their recovered batch due
            # immediately so it cannot grow on a guessed recipe setting.
            self._record_gate_landing(
                bead.id, run_id, sha, record["recipe"], pending, batch_size=pending.get("batch_size", 1)
            )
        reason = final.get("outcome_reason", "")
        if not self._finish_landed(bead.id, run_id, record["recipe"], record["branch"], sha, final, expect):
            raise self._lost_settle(bead.id, run_id, Outcome.DONE.value)
        deliver_pending(self.store, self.beads, bead_id=bead.id)
        return RunResult(bead.id, run_id, Outcome.DONE.value, reason=reason, worktree=record["worktree"])

    async def _execute(
        self,
        bead: Bead,
        recipe_name: str,
        *,
        run_id: str,
        resume_payload: dict[str, Any] | None,
        thread_id: str | None = None,
        worktree: Worktree | None = None,
        parent_run_id: str | None = None,
        fresh: bool = False,
        expect: dict[str, Any] | None = None,
        pipeline: Any = None,
    ) -> RunResult:
        """`fresh=True` means `run_id` already names a `running` row `run()`
        created and populated with bd's claim before calling here (see
        `Engine.run`); this only fills in the worktree/branch/log_dir/
        base_commit a claim-time row cannot know yet. `fresh=False` (resuming
        an existing run, orphaned or paused) never touches those -- they were
        already recorded by this same run's own earlier fresh pass.

        `expect` (required unless `fresh`) is the `(status, pid)` the caller
        read and judged dead/paused: taking the row over is CAS'd on it, so
        two adopters of the same orphan can never both execute it."""
        assert fresh or expect is not None, "adopting/resuming a run needs the (status, pid) it was judged on"
        recipe = recipes.get(self.load_config(recipe_name).graph or recipe_name)
        # One graph thread per run, not per bead: re-running a cancelled bead
        # must start from an empty graph, not inherit the abandoned one.
        thread_id = thread_id or run_id

        async with open_checkpointer(self.paths.workflows_db) as checkpointer:
            recorded_base = None
            prior = None
            if not fresh:
                prior = self.store.get_run(run_id)
                recorded_base = prior.get("base_commit") if prior else None
                if prior is not None and pl.is_buffer_path(self.paths.root, prior.get("worktree")):
                    # A speculative run that never moved into the checkout:
                    # its work is in a pipeline buffer the scheduler's
                    # recovery saves and resets. Continuing it in place would
                    # run its graph on a checkout that has none of that work.
                    raise EngineError(
                        f"{bead.id}: run {run_id} is a speculative run in pipeline buffer "
                        f"{prior.get('worktree')}; it cannot be continued -- the scheduler's recovery "
                        "books it cancelled and the bead runs again in place"
                    )
            try:
                ctx = self.build_context(
                    bead,
                    recipe_name,
                    run_id=run_id,
                    checkpointer=checkpointer,
                    worktree=worktree,
                    base_commit=recorded_base,
                    fresh=fresh,
                )
            except (ConfigError, KeyError, WorktreeError) as exc:
                raise EngineError(str(exc)) from exc
            if pipeline is not None:
                ctx.pipeline = pipeline
            elif not fresh:
                # Sessions a promoted speculative run opened in its buffer.
                ctx.foreign_sessions = pl.Registry(self.store).sessions(run_id)

            # Before dispatch is recorded: a refused sandbox (`mode: bwrap` on
            # a host without bwrap) must not take an adopted row over first.
            try:
                sandbox = self._start_sandbox(ctx, run_id)
            except SandboxError as exc:
                raise EngineError(f"{bead.id}: {exc}") from exc
            try:
                final = await self._invoke(
                    ctx,
                    bead,
                    recipe,
                    recipe_name,
                    sandbox,
                    run_id=run_id,
                    thread_id=thread_id,
                    prior=prior,
                    fresh=fresh,
                    expect=expect,
                    parent_run_id=parent_run_id,
                    resume_payload=resume_payload,
                )
            finally:
                self._stop_sandbox(sandbox)

            if pipeline is not None and pipeline.promoted is None:
                # Ended without ever reaching a check (no transplant): nothing
                # it did may land or wait for a human from a buffer.
                return self._settle_unpromoted(bead, run_id, final, pipeline)
            try:
                result = self._settle(ctx, bead, recipe_name, run_id, final)
            except Exception:
                if final.get("gate_pending") or gate_batch.is_culprit(self.store, self.repo, bead.id):
                    # The gate checkpoint and commit trailer let the next
                    # owner finish recording the landing, even in a daemon.
                    self.store.update_run(run_id, expect=self._owned(), pid=None)
                raise
            log.info("%s: run %s -> %s %s", bead.id, run_id, result.outcome, result.reason)
            return result

    async def run_speculative(self, handle: Any) -> RunResult:
        """Start `handle.bead_id` as a speculative run in its pipeline buffer
        (`handle.path`, detached at `handle.base`; docs/pipeline.md). Claims
        the bead like `run()` does, then runs the graph with the RunContext in
        the buffer until its first check, where `handle.before_check` waits
        for the scheduler to transplant the work into the primary checkout.

        Holds no checkout lock: until the transplant it never touches the
        checkout (the scheduler takes the lock when it promotes the run). An
        abort or cancellation before the transplant books the run cancelled
        and the bead ready again (`pipeline.book_abort`)."""
        import asyncio

        bead_id = handle.bead_id
        deliver_pending(self.store, self.beads, bead_id=bead_id)
        self._resolve_dead_claims(bead_id)
        bead = self.beads.show(bead_id)
        self._refuse_if_any_live(bead_id)
        if self._resumable_run(bead_id) is not None:
            raise EngineError(f"{bead_id} has an interrupted run to continue in place; not speculating")
        if bead.manual:
            raise EngineError(f"{bead_id} is marked human-operated; Alloy does not run it")
        name = handle.recipe
        self.validate_recipe(name)
        if bead.status != bd.STATUS_READY:
            raise EngineError(f"{bead_id} is '{bead.status}'; only '{bd.STATUS_READY}' beads start speculatively")
        run_id, _reverts_to, bead = self._claim(bead, name, worktree=str(handle.path))
        handle.run_id = run_id
        registry = pl.Registry(self.store)
        registry.start_run(
            run_id,
            bead_id=bead_id,
            slot=handle.slot,
            head_run_id=handle.head_run_id,
            head_bead_id=handle.head_bead_id,
            base=handle.base,
        )
        if handle.slot is not None:
            registry.update_slot(handle.slot, run_id=run_id)
        handle.state = pl.STATE_RUNNING
        worktree = Worktree(bead_id, Path(handle.path), "", handle.base)
        try:
            return await self._execute(
                bead,
                name,
                run_id=run_id,
                thread_id=run_id,
                resume_payload=None,
                worktree=worktree,
                fresh=True,
                pipeline=handle,
            )
        except EngineError as exc:
            if handle.promoted is None:
                pl.book_abort(self, run_id, bead_id, f"could not start: {exc}", expect=self._owned())
            raise
        except asyncio.CancelledError:
            if handle.promoted is not None:
                raise  # it is an ordinary in-place run now: stays resumable
            reason = handle.abort_reason or f"{pl.REASON_PREFIX}cancelled before its work moved into the checkout"
            pl.book_abort(self, run_id, bead_id, reason, expect=self._owned())
            if handle.abort_reason is None:
                raise  # not ours: the scheduler itself is going down
            return RunResult(bead_id, run_id, Outcome.CANCELLED.value, reason=reason, worktree=str(handle.path))

    def _settle_unpromoted(self, bead: Bead, run_id: str, final: dict[str, Any], handle: Any = None) -> RunResult:
        """A speculative run whose graph ended before its first check. A
        crash already booked it failed (`_invoke`); every other ending --
        a done verdict, a human gate, a reroute, a failure -- gives the bead
        back: such a verdict was never checked, and a buffer cannot wait for
        a human or carry an escalation's edits. It runs again in place."""
        outcome = final.get("outcome") or ("waiting-human" if final.get("__interrupt__") else "")
        if final.get("reroute"):
            outcome = "reroute"
        why = final.get("outcome_reason") or ""
        reason = (
            f"{pl.REASON_PREFIX}ended ({outcome or 'no outcome'}) before its first check"
            + (f": {why}" if why else "")
            + "; the bead runs again in place"
        )
        if handle is not None and handle.given_back is None:
            # For the scheduler's `given-back` event (emitted once the work is parked).
            try:
                changed = pl.checkout_changes(Path(handle.path)) if handle.path else []
            except Exception:
                changed = []
            handle.given_back = {"class": outcome or "no-outcome", "files": [], "buffer_files": changed}
        pl.book_abort(self, run_id, bead.id, reason, expect=self._owned())
        return RunResult(bead.id, run_id, Outcome.CANCELLED.value, reason=reason)

    async def _invoke(
        self,
        ctx: RunContext,
        bead: Bead,
        recipe: Any,
        recipe_name: str,
        sandbox: RunSandbox,
        *,
        run_id: str,
        thread_id: str,
        prior: dict[str, Any] | None,
        fresh: bool,
        expect: dict[str, Any] | None,
        parent_run_id: str | None,
        resume_payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Take the run row, then run the graph inside `sandbox`."""
        self._record_dispatch(
            bead,
            recipe_name,
            ctx,
            run_id=run_id,
            prior=prior,
            fresh=fresh,
            expect=expect,
            parent_run_id=parent_run_id,
        )
        deliver_pending(self.store, self.beads, bead_id=bead.id)
        graph = recipe.build_graph(ctx)
        config = {
            "configurable": {"thread_id": thread_id},
            "recursion_limit": RECURSION_LIMIT,
        }

        if resume_payload is not None:
            payload: Any = Command(resume=resume_payload)
        elif fresh or read_checkpoint(self.paths.workflows_db, thread_id) is None:
            # A run that died before its first checkpoint has nothing to
            # continue from; LangGraph would refuse an empty input.
            payload = recipe.initial_state(ctx)
        else:
            payload = None  # continue from the last checkpoint

        try:
            with sandbox_activate(sandbox):
                return await graph.ainvoke(payload, config)
        except Exception as exc:
            # A cancellation is not an Exception, so an interrupted process
            # leaves the run marked running -- which is what makes it
            # recoverable later. Only a genuine error fails the task here.
            log.exception("%s: run %s crashed", bead.id, run_id)
            if self.store.finish_run(
                run_id,
                status=RUN_FAILED,
                outcome=Outcome.FAILED.value,
                reason=str(exc),
                bead_id=bead.id,
                outbox=[
                    ("status", {"status": bd.STATUS_FAILED, "if_status": bd.STATUS_IMPLEMENTING}),
                    ("note", {"text": f"alloy: run {run_id} crashed: {exc}. Worktree kept at {ctx.worktree.path}"}),
                ],
                expect=self._owned(),
            ):
                deliver_pending(self.store, self.beads, bead_id=bead.id)
            else:
                self._log_lost_settle(bead.id, run_id, "failed")
            raise
        except BaseException:
            log.warning("%s: run %s interrupted; it stays resumable", bead.id, run_id)
            raise

    def _start_sandbox(self, ctx: RunContext, run_id: str) -> RunSandbox:
        """The run's private-/tmp namespace (alloy.sandbox); `off` is a no-op.
        Started before dispatch is recorded, so a refusal (`mode: bwrap` on
        a host without bwrap) never takes an adopted row over."""
        spec = getattr(ctx.recipe, "sandbox", None) or SandboxSpec()
        own_paths = (ctx.worktree.path, ctx.worktrees.repo, ctx.log_dir, self.paths.root)
        sandbox = RunSandbox(run_id=run_id, spec=spec, extra_share=tuple(str(p) for p in own_paths)).start()
        if sandbox.kind != "off":
            write_sandbox_status(self.paths.root, run=sandbox.info())
        return sandbox

    def _stop_sandbox(self, sandbox: RunSandbox) -> None:
        try:
            sandbox.stop()
        except Exception:
            log.warning("could not stop the sandbox of run %s", sandbox.run_id, exc_info=True)
        if sandbox.kind != "off":
            write_sandbox_status(self.paths.root, drop_run=sandbox.run_id)

    def _record_dispatch(
        self,
        bead: Bead,
        recipe_name: str,
        ctx: RunContext,
        *,
        run_id: str,
        prior: dict[str, Any] | None,
        fresh: bool,
        expect: dict[str, Any] | None,
        parent_run_id: str | None,
    ) -> None:
        """Take (or keep) the run row for this process and enqueue the
        dispatch-time bd writes in the same commit -- CAS'd, so a cancel or a
        rival adopter that moved the row first makes this raise instead."""
        dispatch_metadata = {
            bd.META_RUN_ID: run_id,
            bd.META_WORKTREE: str(ctx.worktree.path),
            bd.META_BRANCH: ctx.worktree.branch,
            bd.META_RECIPE: recipe_name,
        }
        dispatch_outbox: list[tuple[str, dict[str, Any]]] = [("metadata", {"values": dispatch_metadata})]
        if bead.status != bd.STATUS_IMPLEMENTING:
            dispatch_outbox.append(("status", {"status": bd.STATUS_IMPLEMENTING, "if_status": bead.status}))

        if fresh:
            # The row already exists (`run()` created it, running, before
            # ever calling here) -- this only fills in what a claim-time
            # row cannot know yet.
            taken = self.store.update_run(
                run_id,
                bead_id=bead.id,
                outbox=dispatch_outbox,
                worktree=str(ctx.worktree.path),
                branch=ctx.worktree.branch,
                log_dir=str(ctx.log_dir),
                parent_run_id=parent_run_id,
                base_commit=ctx.worktree.base_commit,
                expect=self._owned(),
            )
            if not taken:
                raise EngineError(f"{bead.id}: run {run_id} was cancelled before it could dispatch")
            log.info(
                "%s: run %s started (%s) in %s",
                bead.id,
                run_id,
                recipe_name,
                ctx.worktree.path,
            )
        else:
            self._refuse_if_superseded(bead, run_id, expect)
            self.store.reconcile_inflight()
            repair: dict[str, Any] = {}
            if prior is not None and not prior.get("worktree"):
                # Adopting a row whose fresh pass never got far enough to
                # fill these in (a crash between promoting to `running`
                # and that first update) -- backfill them now rather than
                # leaving them NULL forever; nothing else ever will.
                repair = dict(
                    worktree=str(ctx.worktree.path),
                    branch=ctx.worktree.branch,
                    log_dir=str(ctx.log_dir),
                    base_commit=ctx.worktree.base_commit,
                )
            if not self.store.update_run(
                run_id,
                bead_id=bead.id,
                outbox=dispatch_outbox,
                status=RUN_RUNNING,
                pid=os.getpid(),
                expect=expect,
                **repair,
            ):
                raise EngineError(f"{bead.id}: run {run_id} was taken over or cancelled before it could resume")
            self.store.mark_resumed(run_id)
            log.info("%s: run %s resumed (%s)", bead.id, run_id, recipe_name)

    def _commit_landing(self, ctx: RunContext, bead: Bead, run_id: str, pending: dict[str, Any] | None) -> str | None:
        if pending:
            gate_batch.require_landing_branch(self.store, self.repo)
            if sha := gate_batch.committed_landing(self.repo, ctx.worktree.base_commit, run_id):
                return sha
        message = gate_batch.commit_message(bead, pending, run_id=run_id)
        return ctx.worktrees.commit_wip(ctx.worktree, message)

    def _settle(
        self,
        ctx: RunContext,
        bead: Bead,
        recipe_name: str,
        run_id: str,
        final: dict[str, Any],
    ) -> RunResult:
        pending = final.get("__interrupt__")
        if pending:
            payload = _interrupt_payload(pending)
            retry_at = payload.get("retry_at") or None
            scheduled = f"; the scheduler resumes it after {retry_at}" if retry_at else ""
            if not self.store.update_run(
                run_id,
                bead_id=bead.id,
                expect=self._owned(),
                outbox=[
                    ("status", {"status": bd.STATUS_WAITING_HUMAN, "if_status": bd.STATUS_IMPLEMENTING}),
                    ("metadata", {"values": {bd.META_STAGE: "waiting-human"}}),
                    (
                        "note",
                        {
                            "text": f"alloy: waiting for human -- {payload.get('reason', '')} "
                            f"(resume with `alloy resume {bead.id}`{scheduled})"
                        },
                    ),
                ],
                status=RUN_WAITING_HUMAN,
                stage="waiting-human",
                pid=None,
                retry_at=retry_at,
                event_reason=str(payload.get("reason", "")),
            ):
                raise self._lost_settle(bead.id, run_id, "waiting-human")
            self.store.mark_paused(run_id)
            deliver_pending(self.store, self.beads, bead_id=bead.id)
            return RunResult(
                bead.id,
                run_id,
                Outcome.WAITING_HUMAN.value,
                reason=str(payload.get("reason", "")),
                interrupt=payload,
                worktree=str(ctx.worktree.path),
            )

        if final.get("reroute"):
            return self._settle_reroute(ctx, bead, recipe_name, run_id, final["reroute"])

        outcome = final.get("outcome") or Outcome.FAILED.value
        reason = final.get("outcome_reason", "")

        if outcome == Outcome.DONE.value:
            # The commit happens *before* any of this is recorded, local or
            # bd-facing: if the *process* dies here the run stays `running`,
            # recoverable the ordinary way. But if `commit_wip` merely
            # *raises* while the owning process survives (e.g. the live
            # scheduler, running this in-process) -- nothing would ever mark
            # the row terminal: its pid stays genuinely alive, so
            # `orphaned_runs()` never adopts it, and a single bad commit would
            # permanently occupy the scheduler's (usually one) concurrency
            # slot. So a raised commit_wip is caught here specifically, just
            # to settle the run as failed, then re-raised unchanged.
            gate_pending = final.get("gate_pending") or None
            if gate_pending is None and gate_batch.is_culprit(self.store, self.repo, bead.id):
                # The repair may have switched recipes since deferral. It
                # joins the open batch without changing its workflow state.
                gate_pending = {
                    "paths": ctx.worktrees.changed_files(ctx.worktree, keep_lockfiles=True),
                    "deferred": False,
                    "checks": [],
                }
            try:
                commit_sha = self._commit_landing(ctx, bead, run_id, gate_pending)
            except Exception as exc:
                log.exception("%s: run %s verified done but commit_wip failed", bead.id, run_id)
                settled = self.store.finish_run(
                    run_id,
                    status=RUN_FAILED,
                    outcome=Outcome.FAILED.value,
                    reason=f"commit failed after a done verdict: {exc}",
                    bead_id=bead.id,
                    outbox=[
                        ("status", {"status": bd.STATUS_FAILED, "if_status": bd.STATUS_IMPLEMENTING}),
                        (
                            "note",
                            {
                                "text": f"alloy: {recipe_name} verified done, but committing the work failed: "
                                f"{exc}. Worktree kept at {ctx.worktree.path}"
                            },
                        ),
                    ],
                    expect=self._owned(),
                )
                if settled:
                    deliver_pending(self.store, self.beads, bead_id=bead.id)
                else:
                    self._log_lost_settle(bead.id, run_id, "failed")
                raise
            self._record_gate_landing(
                bead.id, run_id, commit_sha, recipe_name, gate_pending, batch_size=ctx.recipe.gate_batching.group_cap
            )
            settled = self._finish_landed(
                bead.id, run_id, recipe_name, ctx.worktree.branch, commit_sha, final, self._owned()
            )
        else:
            settled = self.store.finish_run(
                run_id,
                expect=self._owned(),
                status=RUN_FAILED,
                outcome=outcome,
                reason=reason,
                bead_id=bead.id,
                outbox=[
                    ("status", {"status": bd.STATUS_FAILED, "if_status": bd.STATUS_IMPLEMENTING}),
                    ("metadata", {"values": {bd.META_STAGE: outcome}}),
                    (
                        "note",
                        {
                            "text": f"alloy: {recipe_name} failed after {final.get('iteration', 0)} iteration(s): "
                            f"{reason}. Worktree kept at {ctx.worktree.path}"
                        },
                    ),
                ],
            )
        if not settled:
            raise self._lost_settle(bead.id, run_id, outcome)
        deliver_pending(self.store, self.beads, bead_id=bead.id)
        return RunResult(bead.id, run_id, outcome, reason=reason, worktree=str(ctx.worktree.path))

    def _finish_landed(
        self,
        bead_id: str,
        run_id: str,
        recipe_name: str,
        branch: str,
        sha: str | None,
        final: dict[str, Any],
        expect: dict[str, Any],
    ) -> bool:
        # `committed_sha` includes the "none" sentinel for verification-only
        # runs, so reconcile can distinguish them from unconfirmed commits.
        landed = final.get("budget_landed") or None
        reason = final.get("outcome_reason", "")
        settled = self.store.finish_run(
            run_id,
            expect=expect,
            status=RUN_DONE,
            outcome=Outcome.DONE.value,
            reason=reason,
            bead_id=bead_id,
            committed_sha=sha or "none",
            outbox=[
                ("status", {"status": bd.STATUS_DONE, "if_status": bd.STATUS_IMPLEMENTING}),
                ("metadata", {"values": {bd.META_STAGE: "finished"}}),
                (
                    "note",
                    {
                        "text": f"alloy: {recipe_name} succeeded in {final.get('iteration', 0)} iteration(s) "
                        f"on branch {branch}. {reason}"
                    },
                ),
                *(_budget_landed_outbox(landed) if landed else []),
            ],
        )
        if settled and landed:
            log.warning(
                "%s: run %s budget-landed (%s); marked %s for audit", bead_id, run_id, landed.get("limit"),
                bd.LABEL_BUDGET_LANDED,
            )
            self.store.events.emit(
                EVENT_BUDGET_LANDED,
                bead=bead_id,
                run=run_id,
                reason=str(landed.get("limit", "")),
                regression=landed.get("regression"),
                green_checks=landed.get("green_checks"),
            )
        return settled

    def _record_gate_landing(
        self,
        bead_id: str,
        run_id: str,
        sha: str | None,
        recipe_name: str,
        pending: dict[str, Any] | None,
        *,
        batch_size: int,
    ) -> None:
        """Record a batch landing before settling the run as done."""
        if not pending or not sha:
            return
        gate_batch.record_landing(
            self.store,
            self.beads,
            repo=self.repo,
            bead_id=bead_id,
            run_id=run_id,
            sha=sha,
            paths=list(pending.get("paths") or []),
            recipe=recipe_name,
            batch_size=batch_size,
            deferred=bool(pending.get("deferred")),
            gate_request=bool(pending.get("gate_request")),
            epic=pending.get("epic"),
            rule=pending.get("rule"),
            reason=pending.get("reason"),
            est_gate_s=pending.get("est_gate_s"),
            commands=pending.get("checks"),
        )

    def _settle_reroute(
        self, ctx: RunContext, bead: Bead, recipe_name: str, run_id: str, reroute: dict[str, Any]
    ) -> RunResult:
        """The run escalated (fast-track `escalate:`): what `alloy reroute`
        does, from inside the run -- pin the target recipe, book the run
        cancelled, hand the bead back ready with the checkout's edits kept.
        The recipe is pinned (first outbox row) before the status write, so a
        polling scheduler never redispatches the bead on the old recipe."""
        target = str(reroute.get("recipe") or "")
        why = str(reroute.get("reason") or "")
        try:
            if self.validate_recipe(target).escalate is not None:
                # A target that escalates in turn could hand the bead back
                # and forth forever; stop here instead.
                raise EngineError(f"recipe '{target}' has its own `escalate` block")
        except EngineError as exc:
            reason = f"escalation to {target!r} refused: {exc}"
            if not self.store.finish_run(
                run_id,
                expect=self._owned(),
                status=RUN_FAILED,
                outcome=Outcome.FAILED.value,
                reason=reason,
                bead_id=bead.id,
                outbox=[
                    ("status", {"status": bd.STATUS_FAILED, "if_status": bd.STATUS_IMPLEMENTING}),
                    ("note", {"text": f"alloy: {recipe_name} {reason}. Worktree kept at {ctx.worktree.path}"}),
                ],
            ):
                raise self._lost_settle(bead.id, run_id, Outcome.FAILED.value)
            deliver_pending(self.store, self.beads, bead_id=bead.id)
            return RunResult(bead.id, run_id, Outcome.FAILED.value, reason=reason, worktree=str(ctx.worktree.path))
        reason = f"{ESCALATED_REASON_PREFIX}{recipe_name} to {target}: {why}"
        if not self.store.finish_run(
            run_id,
            expect=self._owned(),
            status=RUN_CANCELLED,
            outcome=Outcome.CANCELLED.value,
            reason=reason,
            bead_id=bead.id,
            outbox=[
                ("metadata", {"values": {bd.META_RECIPE: target, bd.META_STAGE: "escalated"}}),
                ("status", {"status": bd.STATUS_READY, "if_status": bd.STATUS_IMPLEMENTING}),
                (
                    "note",
                    {
                        "text": f"alloy: run {run_id} {reason}. The checkout's edits are kept; the bead is "
                        f"ready again and pinned to {target}."
                    },
                ),
            ],
        ):
            raise self._lost_settle(bead.id, run_id, Outcome.CANCELLED.value)
        self.store.events.emit(
            EVENT_ESCALATED, bead=bead.id, run=run_id, reason=why, **{"from": recipe_name, "to": target}
        )
        deliver_pending(self.store, self.beads, bead_id=bead.id)
        return RunResult(bead.id, run_id, Outcome.CANCELLED.value, reason=reason, worktree=str(ctx.worktree.path))

    def _log_lost_settle(self, bead_id: str, run_id: str, outcome: str) -> None:
        current = self.store.get_run(run_id) or {}
        log.warning(
            "%s: run %s finished %s, but its row was already moved to %s (pid %s) by someone else; "
            "not recording it, and not telling bd",
            bead_id,
            run_id,
            outcome,
            current.get("status"),
            current.get("pid"),
        )

    def _lost_settle(self, bead_id: str, run_id: str, outcome: str) -> EngineError:
        self._log_lost_settle(bead_id, run_id, outcome)
        return EngineError(
            f"{bead_id}: run {run_id} finished {outcome} after it had already been cancelled or taken over"
        )

    def _resumable_run(self, bead_id: str) -> dict[str, Any] | None:
        """A run left behind by a crash: marked running, but nobody is running it."""
        record = self.store.latest_run_for_bead(bead_id)
        if record is None:
            return None
        if record["status"] == RUN_RUNNING and not _pid_alive(record["pid"]):
            return record
        return None

    def graph_snapshot(self, bead_id: str) -> dict[str, Any] | None:
        """The last persisted graph state of this bead's most recent run."""
        record = self.store.latest_run_for_bead(bead_id)
        if record is None:
            return None
        return read_checkpoint(self.paths.workflows_db, record["thread_id"])

    def graph_snapshot_for_run(self, run_id: str) -> dict[str, Any] | None:
        """The last persisted graph state for this specific run."""
        record = self.store.get_run(run_id)
        if record is None:
            return None
        return read_checkpoint(self.paths.workflows_db, record["thread_id"])


def _takeover_fence(bead: Bead) -> str | None:
    """The assignee a claim of `bead` CASes on and replaces with its own
    `alloy:<run>` token, or None to leave the assignee alone.

    Only a takeover (the bead already `implementing`, so the claim changes no
    status) stamps: that is the one ownership change a stale writer's status
    CAS could not otherwise see. Ordinary claims stay as they were, and a
    human's assignment is never overwritten."""
    if bead.status != bd.STATUS_IMPLEMENTING:
        return None
    assignee = bead.assignee or ""
    if assignee and not assignee.startswith(bd.OWNER_ASSIGNEE_PREFIX):
        return None
    return assignee


def _budget_landed_outbox(landed: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """bd side effects that make a budget-landed bead findable for an audit
    (`bd list --label budget-landed`)."""
    green = ", ".join(f"`{command}`" for command in landed.get("green_checks") or []) or "(none recorded)"
    return [
        ("metadata", {"values": {bd.META_BUDGET_LANDED: "true"}}),
        ("label", {"label": bd.LABEL_BUDGET_LANDED}),
        (
            "note",
            {
                "text": f"alloy: budget-landed -- the run hit {landed.get('limit')} while the acceptance gate "
                + (
                    "asked for a repair beyond the acceptance criteria, all of which were met (follow-up: "
                    f"{landed.get('follow_up') or 'not filed'})"
                    if landed.get("kind") == "criteria_met"
                    else "only wanted more verification"
                )
                + "; it was landed as done because every check was green on an "
                f"unchanged tree. Regression check: `{landed.get('regression')}`. Green checks: {green}. "
                "Audit with `bd list --label budget-landed`."
            },
        ),
    ]


def _interrupt_payload(pending: Any) -> dict[str, Any]:
    if isinstance(pending, (list, tuple)) and pending:
        first = pending[0]
        value = getattr(first, "value", first)
        return value if isinstance(value, dict) else {"reason": str(value)}
    if isinstance(pending, dict):
        return pending
    return {"reason": str(pending)}


def _pid_alive(pid: int | None) -> bool:
    return pid_alive(pid)


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
