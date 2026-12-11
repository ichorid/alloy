"""Alloy's command line.

Every command is also an API: `--json` output is stable enough for a manager
agent to drive Alloy without a human in the loop.
"""

from __future__ import annotations

import asyncio
import json as jsonlib
import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any, Optional

import typer
from rich.table import Table
from typer.core import TyperCommand

from alloy import beads as bd
from alloy import jobs
from alloy.cli_common import T as T
from alloy.cli_common import _emit as _emit
from alloy.cli_common import _engine as _engine
from alloy.cli_common import _fail as _fail
from alloy.cli_common import _run_async as _run_async
from alloy.cli_common import console as console
from alloy.cli_common import err as err
from alloy.config import (
    ConfigError,
    discover_recipes,
)
from alloy.engine import Engine, EngineError
from alloy.events import ATTENTION_EVENTS, EVENT_PROMISE_DUE, EventLog, format_line, parse_since
from alloy.lanes import DEFAULT_LANE, ENV_LANE, LaneError, recorded_repo, root_lane
from alloy.lanes import normalize as normalize_lane
from alloy.lanes import resolve as resolve_lane
from alloy.limits import probe_all
from alloy.manager_brief import render_manager_brief
from alloy.manager_memory import (
    MANAGER_SNAPSHOT_FILE,
    MANAGER_STATE_FILE,
    DecisionLog,
    ManagerLedger,
    Pending,
    attention_candidates,
    candidates,
    format_manager_entry,
    install_manager_hooks,
    recall_for_event,
    write_manager_snapshot,
)
from alloy.manager_memory import format_recall as _format_recall
from alloy.memory_commands import _apply_review as _apply_review
from alloy.memory_commands import _review_plan as _review_plan
from alloy.memory_commands import memory_embed_impl as memory_embed_impl
from alloy.memory_commands import memory_list_impl as memory_list_impl
from alloy.memory_commands import memory_review_impl as memory_review_impl
from alloy.memory_schedule import (
    MEMORY_REVIEW_RECIPE,
)
from alloy.memory_stats import memory_promote_candidates_impl, memory_stats_impl
from alloy.metrics_command import metrics_impl
from alloy.models import (
    utcnow,
    with_provenance,
)
from alloy.monitor import build_snapshot, merge_snapshots
from alloy.monitor.app import MonitorApp
from alloy.monitor.icons import resolve_mode
from alloy.monitor.render import (
    activity_line,
    header_line,
    limits_lines,
    once_table,
)
from alloy.paths import AlloyPaths
from alloy.pipeline import PipelineSettings
from alloy.recipe_commands import _probe_tiers as _probe_tiers
from alloy.recipe_commands import recipes_command_impl as recipes_command_impl
from alloy.runners import BUILTIN, RunnerRegistry
from alloy.runners.base import AGENT_ENV, MANAGER_AGENT
from alloy.scheduler import (
    DEFAULT_HELD_IDLE_MINUTES,
    DEFAULT_STALL_MINUTES,
    EXIT_SCHEDULER_BUSY,
    Scheduler,
    SchedulerBusy,
    read_pid,
    signal_stop,
    spawn_detached,
)
from alloy.status_command import status_impl as status_impl
from alloy.status_display import _EMPTY_RUN_FIELDS as _EMPTY_RUN_FIELDS
from alloy.status_display import _STAGE_ROLES as _STAGE_ROLES
from alloy.status_display import _STATUS_RANK as _STATUS_RANK
from alloy.status_display import _agent_label as _agent_label
from alloy.status_display import _bead_row as _bead_row
from alloy.status_display import _coloured as _coloured
from alloy.status_display import _current_agent as _current_agent
from alloy.status_display import _landing_of as _landing_of
from alloy.status_display import _parse as _parse
from alloy.status_display import _role_label as _role_label
from alloy.status_display import _status_row as _status_row
from alloy.status_display import _status_sort_key as _status_sort_key
from alloy.status_display import _truncate as _truncate
from alloy.store import Store
from alloy.verify import check_logs

app = typer.Typer(
    name="alloy",
    help="Durable, adaptive coding-agent workflows over Beads + git worktrees.",
    no_args_is_help=True,
    add_completion=False,
)

RepoOption = typer.Option(None, "--repo", help="Repository root (default: cwd)")
RootOption = typer.Option(
    None,
    "--root",
    help="Project state directory (default: $ALLOY_ROOT or <repo>/.alloy)",
)
WhyOption = typer.Option(None, "--why", help="Reason for the decision")


def _setup_logging(verbose: bool = True) -> None:
    """Progress on stderr for the long-running commands; `--json` stays clean
    because JSON goes to stdout."""
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
        force=True,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


# --------------------------------------------------------------------------


@app.command()
def init(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json"),
) -> None:
    """Create the project's state directory and register its statuses with Beads."""
    repo_path = (repo or Path.cwd()).resolve()
    paths = AlloyPaths.resolve(root, project=repo_path).ensure()
    Store(paths.alloy_db)

    report: dict[str, Any] = {
        "root": str(paths.root),
        "repo": str(repo_path),
        "recipes": sorted(discover_recipes(paths.shared_root, repo_path)),
        "beads": "ok",
        "runners": {},
    }

    client = bd.BeadsClient(repo=repo_path)
    if not client.available():
        report["beads"] = "missing: install with `npm install -g @beads/bd`"
    else:
        try:
            client.ensure_statuses()
        except bd.BeadsError as exc:
            report["beads"] = f"not initialized here ({exc}); run `bd init` in {repo_path}"

    registry = RunnerRegistry()
    for name in BUILTIN:
        if name != "generic":
            report["runners"][name] = registry.available(name)

    if json:
        _emit(report, True)
        return

    console.print(f"[bold]Project state[/bold]  {paths.root}")
    console.print(f"[bold]Repository[/bold]  {repo_path}")
    console.print(f"[bold]Recipes[/bold]     {', '.join(report['recipes']) or '(none)'}")
    console.print(f"[bold]Beads[/bold]       {report['beads']}")
    for name, ok in report["runners"].items():
        mark = "[green]available[/green]" if ok else "[yellow]not installed[/yellow]"
        console.print(f"  runner {name:<8} {mark}")


@app.command()
def run(
    bead_id: str = typer.Argument(..., help="Bead to execute, e.g. bd-179"),
    recipe: Optional[str] = typer.Option(None, "--recipe", help="Override the bead's recipe"),
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json"),
) -> None:
    """Run one bead's workflow to completion, a human gate, or failure."""
    _setup_logging(verbose=not json)
    engine = _engine(repo, root)
    try:
        result = _run_async(engine.run(bead_id, recipe_name=recipe))
    except (EngineError, ConfigError, bd.BeadsError) as exc:
        _fail(str(exc))
        return
    except asyncio.CancelledError:
        err.print(f"[yellow]interrupted[/yellow] {bead_id}; resume with [bold]alloy run {bead_id}[/bold]")
        raise typer.Exit(130)

    payload = {
        "bead": result.bead_id,
        "run_id": result.run_id,
        "outcome": result.outcome,
        "reason": result.reason,
        "worktree": result.worktree,
        "interrupt": result.interrupt,
    }
    if json:
        _emit(payload, True)
        return
    colour = {"done": "green", "waiting-human": "yellow"}.get(result.outcome, "red")
    console.print(f"[{colour}]{result.outcome}[/{colour}] {result.bead_id} -- {result.reason}")
    console.print(f"worktree: {result.worktree}")
    if result.paused:
        console.print(f"resume with: [bold]alloy resume {result.bead_id} -m '...'[/bold]")
    if result.outcome not in ("done", "waiting-human"):
        raise typer.Exit(1)


class _OptionalValueCommand(TyperCommand):
    """Typer has no optional-value options. Let ``--remember`` stand alone by
    rewriting a bare flag (followed by another option or nothing) to
    ``--remember=`` before Click parses it."""

    optional_value_opts = ("--remember",)

    def parse_args(self, ctx, args):
        fixed = []
        for i, arg in enumerate(args):
            nxt = args[i + 1] if i + 1 < len(args) else None
            if arg in self.optional_value_opts and (nxt is None or nxt.startswith("-")):
                arg = f"{arg}="
            fixed.append(arg)
        return super().parse_args(ctx, fixed)


@app.command(name="close-epic")
def close_epic(
    bead_id: str = typer.Argument(..., help="Tracking epic whose descendants have all closed"),
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json"),
) -> None:
    """Close a tracking epic by hand (the scheduler already does this on its
    own once every descendant has closed; use this to force it)."""
    _setup_logging(verbose=not json)
    engine = _engine(repo, root)
    try:
        result = engine.close_finished_epic(bead_id)
    except (EngineError, bd.BeadsError) as exc:
        _fail(str(exc))
        return
    payload = {"bead": bead_id, "outcome": result.outcome, "reason": result.reason}
    if json:
        _emit(payload, True)
        return
    console.print(f"[green]closed[/green] {bead_id}")


def _capture_manager_decision(engine: Engine, bead_id: str) -> tuple[DecisionLog, Pending] | None:
    # Journaling is best effort and must preserve the command's result.
    with suppress(Exception):
        journal = DecisionLog(engine.paths.root / "manager-decisions.jsonl")
        return journal, journal.capture(bead_id, engine.store.events)
    return None


def _append_manager_decision(
    decision: tuple[DecisionLog, Pending] | None,
    action: str,
    why: str | None,
    guidance: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    if decision is not None:
        journal, pending = decision
        with suppress(Exception):
            journal.append(pending, action, why, guidance, extra or {})


@app.command(cls=_OptionalValueCommand)
def resume(
    bead_id: str = typer.Argument(...),
    message: str = typer.Option("", "--message", "-m", help="Guidance for the human gate"),
    remember: Optional[str] = typer.Option(
        None,
        "--remember",
        metavar="[KEY]",
        help="Store the -m message in project memory before resuming; "
        "optional KEY overrides the default alloy:human:<bead-id>",
    ),
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json"),
    why: Optional[str] = WhyOption,
) -> None:
    """Continue a paused or crashed run from its last checkpoint."""
    _setup_logging(verbose=not json)
    engine = _engine(repo, root)
    try:
        if remember is not None:
            _remember_human_note(engine, bead_id, message, remember)
        decision = _capture_manager_decision(engine, bead_id)
        try:
            result = _run_async(engine.resume(bead_id, message))
        except asyncio.CancelledError:
            result = None
    except (EngineError, ConfigError, bd.BeadsError) as exc:
        _fail(str(exc))
        return
    _append_manager_decision(decision, "resume", why, guidance=message)
    if result is None:
        err.print(f"[yellow]interrupted[/yellow] {bead_id}; it stays resumable")
        raise typer.Exit(130)
    payload = {
        "bead": result.bead_id,
        "run_id": result.run_id,
        "outcome": result.outcome,
        "reason": result.reason,
    }
    if json:
        _emit(payload, True)
        return
    console.print(f"{result.outcome} {result.bead_id} -- {result.reason}")


def _remember_human_note(engine: Engine, bead_id: str, message: str, key: str) -> None:
    """Persist the resume guidance as a provenance-stamped project memory."""
    if not message.strip():
        raise EngineError("--remember needs a -m/--message to store")
    record = engine.store.latest_run_for_bead(bead_id)
    if record is None:
        raise EngineError(f"no run found for {bead_id}")
    engine.beads.remember(
        key or f"alloy:human:{bead_id}",
        with_provenance(message.strip(), record["run_id"], bead_id, utcnow().date()),
    )


@app.command()
def cancel(
    bead_id: str = typer.Argument(...),
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json"),
    why: Optional[str] = WhyOption,
) -> None:
    """Stop the run (process included) and return the bead to ready (a bead
    closed meanwhile stays closed). The worktree is kept. A run the live
    scheduler owns is stopped inside the scheduler, which keeps serving."""
    _setup_logging(verbose=not json)
    engine = _engine(repo, root)
    decision = _capture_manager_decision(engine, bead_id)
    try:
        cancelled = engine.cancel(bead_id)
    except EngineError as exc:
        _fail(str(exc))
        return
    if cancelled:
        _append_manager_decision(decision, "cancel", why)
    if json:
        _emit({"bead": bead_id, "cancelled": cancelled}, True)
        return
    console.print(f"{'cancelled' if cancelled else 'nothing to cancel for'} {bead_id}")


@app.command(name="reconcile")
def reconcile_command(
    bead_id: Optional[str] = typer.Argument(None, help="One bead (default: every bead Alloy touched)"),
    apply: bool = typer.Option(False, "--apply", help="Fix what has a mechanical fix"),
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json"),
) -> None:
    """Find beads whose bd status, alloy_* metadata and run ledger disagree
    (a stuck holder, a closed bead with a live run, stale land state) and,
    with --apply, put them back in step."""
    from alloy.reconcile import reconcile

    engine = _engine(repo, root)
    try:
        findings = reconcile(engine, [bead_id] if bead_id else None, apply=apply)
    except (EngineError, bd.BeadsError) as exc:
        _fail(str(exc))
        return
    if json:
        _emit([finding.as_dict() for finding in findings], True)
        return
    if not findings:
        console.print("everything is in step")
        return
    table = Table(show_header=True, header_style="bold")
    for column in ("bead", "problem", "fix", ""):
        table.add_column(column)
    for finding in findings:
        mark = "[green]fixed[/green]" if finding.applied else ("fixable" if finding.action else "")
        table.add_row(finding.bead, finding.problem, finding.fix, mark)
    console.print(table)
    if not apply and any(finding.action for finding in findings):
        console.print("re-run with [bold]--apply[/bold] to fix the fixable ones")


@app.command(name="assign-recipe")
def assign_recipe(
    recipe: str = typer.Argument(..., help="Recipe to assign"),
    from_recipe: Optional[str] = typer.Option(None, "--from", help="Only beads currently on this recipe"),
    apply: bool = typer.Option(False, "--apply", help="Write the change (default: show what would change)"),
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json"),
) -> None:
    """Retarget open beads that pin another alloy_recipe. `alloy start
    --recipe` and alloy:default:recipe only reach unassigned beads. Epics and
    human-operated (manual/merge-gate) beads are never touched."""
    from alloy.reconcile import recipe_candidates

    engine = _engine(repo, root)
    try:
        engine.validate_recipe(recipe)
        beads = recipe_candidates(engine, recipe, from_recipe=from_recipe)
        if apply:
            for bead in beads:
                engine.beads.set_metadata(bead.id, {bd.META_RECIPE: recipe})
    except (EngineError, bd.BeadsError) as exc:
        _fail(str(exc))
        return
    rows = [{"bead": b.id, "title": b.title, "from": b.recipe, "to": recipe} for b in beads]
    if json:
        _emit({"applied": apply, "beads": rows}, True)
        return
    for row in rows:
        console.print(f"{row['bead']}  {row['from']} -> {row['to']}  {row['title']}")
    verb = "retargeted" if apply else "would retarget"
    console.print(f"{verb} {len(rows)} bead(s)" + ("" if apply or not rows else "; add --apply to write"))


@app.command()
def reroute(
    bead_id: str = typer.Argument(...),
    recipe: str = typer.Argument("fast-track", help="Recipe to run the bead on"),
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json"),
    why: Optional[str] = WhyOption,
) -> None:
    """Switch one bead to another recipe now: pin it, cancel its run (parked
    or live; the checkout's edits are kept) and leave it ready, so the
    scheduler redispatches it on the new recipe. For a tdd-loop bead parked on
    "no baseline command given" that has nothing new to prove red."""
    from alloy.reconcile import reroute as reroute_bead

    _setup_logging(verbose=not json)
    engine = _engine(repo, root)
    decision = _capture_manager_decision(engine, bead_id)

    def record_reroute(cancelled: bool) -> None:
        _append_manager_decision(decision, "reroute", why, extra={"to": recipe, "cancelled": cancelled})

    try:
        cancelled = reroute_bead(engine, bead_id, recipe, on_rerouted=record_reroute)
        status = engine.beads.show(bead_id).status
    except (EngineError, bd.BeadsError) as exc:
        _fail(str(exc))
        return
    if json:
        _emit({"bead": bead_id, "recipe": recipe, "cancelled": cancelled, "status": status}, True)
        return
    console.print(f"{bead_id} -> {recipe}" + ("; its run was cancelled" if cancelled else ""))
    if status != bd.STATUS_READY:
        console.print(f"[yellow]{bead_id} is '{status}'[/yellow]; the scheduler only dispatches ready beads")


@app.command()
def start(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    poll: float = typer.Option(15.0, "--poll", help="Seconds between Beads polls"),
    stall_minutes: float = typer.Option(
        DEFAULT_STALL_MINUTES,
        "--stall-minutes",
        help="Announce a running run with no activity for this long (0 disables)",
    ),
    recipe: Optional[str] = typer.Option(
        None,
        "--recipe",
        help="Force this recipe as the session default for unassigned beads "
        "(overrides alloy:default:recipe memory; errors if unknown). "
        "Without this or a known alloy:default:recipe memory, unassigned "
        "beads fall back to fast-track",
    ),
    held_idle_minutes: float = typer.Option(
        DEFAULT_HELD_IDLE_MINUTES,
        "--held-idle-minutes",
        help="Announce held-idle once a hold (not a live run) has kept ready beads idle this long (0 disables)",
    ),
    foreground: bool = typer.Option(False, "--foreground", help="Do not detach"),
    why: Optional[str] = typer.Option(None, "--why", help="Why the scheduler is started (lifecycle statistics)"),
    lane: Optional[str] = typer.Option(
        None,
        "--lane",
        envvar=ENV_LANE,
        help="Serve only beads labelled lane:<name>; 'main' (the default) serves beads without a lane label. "
        "Default: $ALLOY_LANE, else the lane this --root last ran with, else main",
    ),
    pipeline_depth: int = typer.Option(
        1,
        "--pipeline-depth",
        envvar="ALLOY_PIPELINE_DEPTH",
        min=1,
        max=2,
        help="1: one run at a time (default). 2: while a run is in its landing gate, start the next bead's "
        "agent work in one pipeline buffer worktree (docs/pipeline.md)",
    ),
    pipeline_min_available_mib: Optional[int] = typer.Option(
        None,
        "--pipeline-min-available-mib",
        envvar="ALLOY_PIPELINE_MIN_AVAILABLE_MIB",
        help="With --pipeline-depth 2: start no speculative run while MemAvailable is below this many MiB",
    ),
) -> None:
    """Start the scheduler: poll for ready beads and run them one at a time."""
    engine = _engine(repo, root)
    try:
        lane = resolve_lane(lane, engine.paths.root)
    except LaneError as exc:
        _fail(str(exc))
        return
    if recipe is not None:
        try:
            engine.validate_recipe(recipe)
        except (EngineError, ConfigError) as exc:
            _fail(str(exc))
            return
    if not foreground:
        existing = read_pid(engine.paths.scheduler_pid)
        if existing:
            _fail(f"scheduler already running (pid {existing})")
        pid = spawn_detached(
            engine.repo,
            engine.paths.root,
            poll,
            stall_minutes=stall_minutes,
            held_idle_minutes=held_idle_minutes,
            recipe=recipe,
            log_file=engine.paths.scheduler_log,
            why=why,
            lane=lane,
            pipeline_depth=pipeline_depth,
            pipeline_min_available_mib=pipeline_min_available_mib,
        )
        console.print(f"scheduler started (pid {pid}, lane {lane}); log: {engine.paths.scheduler_log}")
        return
    _setup_logging()
    scheduler = Scheduler(
        engine=engine,
        poll_seconds=poll,
        recipe_filter=recipe,
        stall_minutes=stall_minutes,
        held_idle_minutes=held_idle_minutes,
        start_reason=why,
        lane=lane,
        pipeline=PipelineSettings(depth=pipeline_depth, min_available_mib=pipeline_min_available_mib),
    )
    try:
        asyncio.run(scheduler.serve())
    except SchedulerBusy as exc:
        err.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(EXIT_SCHEDULER_BUSY)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


@app.command()
def events(
    root: Optional[Path] = RootOption,
    follow: bool = typer.Option(False, "--follow", "-f", help="Stream new events as they happen"),
    since: Optional[str] = typer.Option(
        None, "--since", help="History from this far back (30m, 2h, 1d) or an ISO time"
    ),
    only: Optional[str] = typer.Option(
        None,
        "--only",
        help="Comma-separated kinds: needs-human,failed,stalled,done,hand-landed,resumed,cancelled,promise-due",
    ),
    attention: bool = typer.Option(False, "--attention", help="Include needs-human,failed,stalled,promise-due"),
    json: bool = typer.Option(False, "--json", help="One JSON object per line"),
    recall: bool = typer.Option(False, "--recall", help="Show past decisions for matching attention events"),
) -> None:
    """The attention feed: what needs a human, failed, stalled or finished.

    Without flags, prints the whole history. `--follow` waits for new events
    (add `--since 1h` to replay recent ones first), one line per event, so a
    supervising agent can block on it instead of polling `alloy status`."""
    paths = AlloyPaths.resolve(root)
    log_ = EventLog(paths.root / "events.jsonl")
    ledger = ManagerLedger(paths.root / MANAGER_STATE_FILE)
    announced: set[str] = set()
    derive = partial(ledger.promise_due, announced=announced)
    journal = DecisionLog(paths.root / "manager-decisions.jsonl") if recall else None
    kinds = frozenset(k.strip() for k in only.split(",") if k.strip()) if only else None
    if attention:
        kinds = (kinds or frozenset()) | ATTENTION_EVENTS | {EVENT_PROMISE_DUE}
    try:
        start = parse_since(since) if since else None
    except ValueError as exc:
        _fail(str(exc))
        return

    lane = root_lane(paths.root)

    def show(record: dict[str, Any]) -> None:
        if lane != DEFAULT_LANE and "lane" not in record:
            # A non-default lane's feed says so on every line, so two lanes'
            # feeds read side by side (or merged) stay told apart.
            record = {**record, "lane": lane}
        past = recall_for_event(record, journal, log_) if journal is not None else None
        if json:
            payload = {**record, "recall": past} if past is not None else record
            lines = [jsonlib.dumps(payload, default=str)]
        else:
            lines = [format_line(record)]
            if past is not None:
                lines.extend(_format_recall(past))
        sys.stdout.write("\n".join(lines) + "\n")
        sys.stdout.flush()

    try:
        source = log_.follow if follow else log_.read
        for record in source(since=start, only=kinds, derive=derive):
            show(record)
    except KeyboardInterrupt:
        pass


@app.command()
def stop(
    root: Optional[Path] = RootOption,
    now: bool = typer.Option(False, "--now", help="Also cancel the task being run; it stays resumable"),
    json: bool = typer.Option(False, "--json"),
    why: Optional[str] = typer.Option(
        None, "--why", help="Why the scheduler is stopped (lifecycle statistics; 'unknown' when absent)"
    ),
) -> None:
    """Signal the scheduler to stop after the current task (or right away)."""
    paths = AlloyPaths.resolve(root)
    _record_stop_request(paths, why, now)
    pid = signal_stop(paths.scheduler_pid, now=now)
    if json:
        _emit({"stopped": pid is not None, "pid": pid, "now": now}, True)
        return
    console.print(f"sent stop{' --now' if now else ''} to pid {pid}" if pid else "scheduler is not running")


def _record_stop_request(paths: AlloyPaths, why: str | None, now: bool) -> None:
    """The `stop-requested` lifecycle row the scheduler reads back as its
    stop reason. Statistics only: written before the signal, never fatal,
    and nothing at all when no scheduler is running."""
    from alloy.lifecycle import EV_STOP_REQUESTED, actor, record_event

    pid = read_pid(paths.scheduler_pid)
    if pid is None or not paths.alloy_db.exists():
        return
    try:
        record_event(
            Store(paths.alloy_db),
            EV_STOP_REQUESTED,
            reason=why,
            pid=pid,
            who=actor(),
            detail={"now": now, "why_given": bool(why and why.strip())},
        )
    except Exception:
        logging.getLogger("alloy.cli").warning("could not record the stop request", exc_info=True)


@app.command()
def status(
    bead_id: Optional[str] = typer.Argument(None, help="Limit to one bead"),
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    limit: int = typer.Option(50, "--limit", help="Cap when listing every bead"),
) -> None:
    return status_impl(bead_id, repo, root, json, limit)


@app.command()
def metrics(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    since: Optional[str] = typer.Option(None, "--since", help="Only runs started since (30m, 2d or an ISO time)"),
    recipe: Optional[str] = typer.Option(None, "--recipe", help="Only runs of this recipe"),
) -> None:
    """Factory health: outcomes, iterations, agent time and cost by role and
    model, needs-human causes, parks, flaky checks and duplicate bugs."""
    return metrics_impl(repo, root, json, since, recipe)


@app.command()
def monitor(
    repo: Optional[Path] = RepoOption,
    root: Optional[list[Path]] = typer.Option(
        None,
        "--root",
        help="Project state directory (default: $ALLOY_ROOT or <repo>/.alloy); repeat it to watch "
        "several schedulers (one per lane) on one Beads database in one view",
    ),
    roots: Optional[str] = typer.Option(
        None, "--roots", help="Comma-separated state directories; same as repeating --root"
    ),
    lane: Optional[str] = typer.Option(
        None, "--lane", help="Show only this lane's queue and runs (default: every lane)"
    ),
    once: bool = typer.Option(False, "--once", help="Take one snapshot and exit"),
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    interval: float = typer.Option(1.0, "--interval", help="Refresh interval in seconds"),
    limits_interval: float = typer.Option(
        60.0,
        "--limits-interval",
        help="Limits probe interval in seconds",
    ),
    limits_style: str = typer.Option(
        "remaining",
        "--limits-style",
        help="Show harness capacity as remaining or spent",
    ),
    no_limits: bool = typer.Option(False, "--no-limits", help="Skip limits probing"),
) -> None:
    """Live view of the scheduler, the queue and every active run.

    `--once --json` prints a single snapshot (the frozen shape from
    docs/plans/execution-monitor.md) and exits; `--once` alone prints it as a
    plain table; the interactive Textual view is the default without flags."""
    if limits_style not in ("remaining", "spent"):
        raise typer.BadParameter("must be 'remaining' or 'spent'", param_hint="--limits-style")
    try:
        lane_filter = normalize_lane(lane) if lane else None
    except LaneError as exc:
        raise typer.BadParameter(str(exc), param_hint="--lane") from None
    all_roots = [*(root or []), *(Path(part.strip()) for part in (roots or "").split(",") if part.strip())]
    engines = _monitor_engines(repo, all_roots)
    engine = engines[0]

    def snapshot_source() -> dict[str, Any]:
        return merge_snapshots([build_snapshot(each, lane=lane_filter) for each in engines])

    if once and json:
        _emit(snapshot_source(), True)
        return
    if once:
        _print_monitor_once(snapshot_source(), limits_style)
        return
    limits_source = None
    if not no_limits:

        def limits_source():
            return probe_all(engine.paths, RunnerRegistry(), home=Path.home())

    app = MonitorApp(
        snapshot_source=snapshot_source,
        interval=interval,
        limits_source=limits_source,
        limits_interval=limits_interval,
        limits_style=limits_style,
    )
    app.run()
    # In-flight refresh workers (a bd call or the limits probe) are non-daemon
    # threads; joining them at interpreter exit made quitting take many seconds.
    # The terminal is already restored and the view holds no state to flush.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


def _print_monitor_once(snapshot: dict[str, Any], limits_style: str) -> None:
    """`alloy monitor --once`: the header, limits, activity and one table."""
    mode = resolve_mode(interactive=False)
    console.print(header_line(snapshot, mode))
    rendered_limits = limits_lines(
        snapshot,
        mode=mode,
        width=console.width,
        usage_style=limits_style,
    )
    if rendered_limits:
        console.print(f"limits ({limits_style})")
    for line in rendered_limits:
        console.print(line)
    console.print(activity_line(snapshot))
    table = Table(show_header=True, header_style="bold")
    columns, rows = once_table(snapshot)
    for column in columns:
        table.add_column(column)
    for row in rows:
        table.add_row(*row)
    console.print(table)


def _monitor_engines(repo: Optional[Path], roots: list[Path]) -> list[Engine]:
    """One engine per watched root. The first uses `--repo`; another root
    serves the checkout its scheduler recorded (scheduler.json `repo`), else
    the directory holding a `.alloy` root, else `--repo` too."""
    if len(roots) <= 1:
        return [_engine(repo, roots[0] if roots else None)]
    engines = [_engine(repo, roots[0])]
    for extra in roots[1:]:
        resolved = extra.expanduser().resolve()
        other_repo = recorded_repo(resolved) or (resolved.parent if resolved.name == ".alloy" else None)
        engines.append(_engine(other_repo or repo, resolved))
    return engines


@app.command()
def limits(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Probe installed harness usage limits and refresh limits.json."""
    engine = _engine(repo, root)
    samples = probe_all(engine.paths, RunnerRegistry(), home=Path.home())
    if json:
        _emit(samples, True)
        return
    table = Table(show_header=True, header_style="bold")
    for column in ("harness", "window", "used", "resets", "as of", "note"):
        table.add_column(column)
    for harness, sample in sorted(samples.items()):
        note = sample.get("error") or sample.get("status") or ""
        as_of = sample.get("as_of") or ""
        windows = sample.get("windows") or []
        if not windows:
            table.add_row(harness, "", "", "", as_of, note)
            continue
        for win in windows:
            used = f"{win['used_percent']:.0f}%"
            resets = win.get("resets_at") or ""
            table.add_row(harness, win.get("label", ""), used, resets, as_of, note)
    console.print(table)


@app.command()
def logs(
    bead_id: str = typer.Argument(...),
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json"),
    tail: int = typer.Option(20, "--tail", help="Most recent agent calls to show"),
) -> None:
    """List the agent calls and the checks of a run and where their raw
    transcripts and outputs live."""
    engine = _engine(repo, root)
    record = engine.store.latest_run_for_bead(bead_id)
    if record is None:
        _fail(f"no run recorded for {bead_id}")
        return
    runs = [record, *engine.store.children_of(record["run_id"])]
    calls = sorted(
        (call for run in runs for call in engine.store.agent_calls(run["run_id"])),
        key=lambda call: call["id"],
    )[-tail:]
    checks = check_logs(record["log_dir"])
    if json:
        _emit(
            {
                "run_id": record["run_id"],
                "log_dir": record["log_dir"],
                "calls": calls,
                "checks": checks,
                "checks_cached": sum(1 for check in checks if check.get("cached")),
            },
            True,
        )
        return
    console.print(f"[bold]run[/bold] {record['run_id']}   [bold]logs[/bold] {record['log_dir']}")
    table = Table(show_header=True, header_style="bold")
    for column in (
        "#",
        "bead",
        "role",
        "runner",
        "model",
        "iter",
        "secs",
        "exit",
        "prefix",
        "artifact",
    ):
        table.add_column(column)
    for index, call in enumerate(calls, 1):
        table.add_row(
            str(index),
            call["bead_id"],
            call["role"],
            call["runner"],
            call["model"] or "-",
            str(call["iteration"]),
            f"{call['duration_s']:.1f}",
            str(call["exit_code"]),
            (call.get("prefix_hash") or "-")[:12],
            call["log_path"] or "-",
        )
    console.print(table)
    if not checks:
        return
    cached = sum(1 for check in checks if check.get("cached"))
    title = f"checks (in start order): {len(checks) - cached}" + (f" (+{cached} cached)" if cached else "")
    table = Table(show_header=True, header_style="bold", title=title)
    for column in ("#", "kind", "exit", "cached", "command", "artifact"):
        table.add_column(column)
    for index, check in enumerate(checks, 1):
        exit_code = check["exit_code"]
        table.add_row(
            str(index),
            check["kind"],
            "-" if exit_code is None else str(exit_code),
            "yes" if check.get("cached") else "",
            check["command"],
            check["log_path"],
        )
    console.print(table)


memory_app = typer.Typer(help="Inspect project memory (bd memories) as Alloy sees it.", no_args_is_help=True)
app.add_typer(memory_app, name="memory")


@memory_app.command(name="list")
def memory_list(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    recipe: Optional[str] = typer.Option(
        None, "--recipe", help="Recipe whose memory settings to use (memory.quarantine flags suspicious entries)"
    ),
) -> None:
    return memory_list_impl(repo, root, json, recipe)


@memory_app.command(name="review")
def memory_review(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    recipe: str = typer.Option(
        MEMORY_REVIEW_RECIPE,
        "--recipe",
        help="Recipe whose memory settings and memory_reviewer role to use",
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Execute the plan: alloy-owned verdicts are applied, human-owned ones become proposals on a review bead",
    ),
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    return memory_review_impl(repo, root, recipe, apply, json)


@memory_app.command(name="embed")
def memory_embed(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    recipe: str = typer.Option(MEMORY_REVIEW_RECIPE, "--recipe", help="Recipe whose memory settings to use"),
) -> None:
    return memory_embed_impl(repo, root, recipe)


@memory_app.command(name="stats")
def memory_stats(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    since: Optional[str] = typer.Option(None, "--since", help="Only runs started since (30m, 2d or an ISO time)"),
) -> None:
    """Per-lesson call and distinct-bead exposure, and first-pass rate,
    iterations and check minutes of finished runs per holdout arm."""
    return memory_stats_impl(repo, root, json, since)


@memory_app.command(name="promote-candidates")
def memory_promote_candidates(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Enforceable lessons shown in at least 3 distinct beads, with a
    suggested mechanism. A report only: files nothing."""
    return memory_promote_candidates_impl(repo, root, json)


gate_app = typer.Typer(
    help="Gate batching (docs/plans/gate-batching.md): pending landings, the push guard, the batch gate.",
    no_args_is_help=True,
)
app.add_typer(gate_app, name="gate")
EXIT_GATE_PENDING = 3
"""`alloy gate pending --fail-if-pending`: unverified landings are reachable from the ref."""


@gate_app.command(name="pending")
def gate_pending(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    ref: str = typer.Option("HEAD", "--ref", help="Only landings reachable from this ref (what a push would publish)"),
    fail_if_pending: bool = typer.Option(
        False, "--fail-if-pending", help="Exit 3 when any is found (a push recipe's first check, a pre-push hook)"
    ),
    local_ref: Optional[str] = typer.Option(None, "--local-ref", help="Local ref reported by Git pre-push"),
    remote_ref: Optional[str] = typer.Option(None, "--remote-ref", help="Destination ref reported by Git pre-push"),
    remote_sha: Optional[str] = typer.Option(None, "--remote-sha", help="Destination SHA reported by Git pre-push"),
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Landings whose batch landing gate has not been green yet (pending or red)."""
    from alloy import gate_batch

    engine = _engine(repo, root)
    try:
        if fail_if_pending:
            gate_batch.seed_push_base(engine, remote_sha)
        rows = gate_batch.pending_reachable(
            engine.store, engine.repo, ref, verify_green_ref=fail_if_pending, local_ref=local_ref, remote_ref=remote_ref
        )
    except (gate_batch.CheckoutChanged, gate_batch.MissingChecks) as exc:
        if json:
            _emit({"ref": ref, "error": str(exc)}, True)
        else:
            err.print(str(exc), markup=False)
        raise typer.Exit(EXIT_GATE_PENDING) from exc
    state = gate_batch.status(engine.store, engine.repo)
    payload = {
        "ref": ref,
        "green_ref": gate_batch.green_ref(engine.repo, engine.paths.root),
        "state": state.get("state"),
        "culprit": state.get("culprit"),
        "detail": state.get("detail"),
        "pending": [{k: r[k] for k in ("bead_id", "sha", "state", "created_at")} for r in rows],
    }
    if json:
        _emit(payload, True)
    elif rows:
        console.print(f"gate batch {payload['state']}: {len(rows)} unverified landing(s) reachable from {ref}")
        for r in rows:
            console.print(f"  {r['sha'][:12]} {r['bead_id']} ({r['state']})")
        console.print(f"last verified lane ref: {payload['green_ref']}")
        if fail_if_pending:
            console.print("Run `alloy gate run` on the lane that owns the pending landings.")
    else:
        console.print(f"no unverified landing reachable from {ref} (gate batch {payload['state']})")
    if fail_if_pending and rows:
        raise typer.Exit(EXIT_GATE_PENDING)


@gate_app.command(name="run")
def gate_run(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    why: Optional[str] = WhyOption,
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Test the lane tip, including ordinary commits after green. Stop the scheduler first."""
    from alloy import gate_batch

    engine = _engine(repo, root)
    if read_pid(engine.paths.scheduler_pid) is not None:
        _fail("the scheduler is running; it runs the batch gate itself between beads (`alloy stop` first)")
    summary = _run_async(gate_batch.run_batch_gate(engine, reason=why or "alloy gate run"))
    if json:
        _emit(summary, True)
    else:
        console.print(summary)
    if summary["result"] != gate_batch.GREEN:
        raise typer.Exit(1)


@gate_app.command(name="request")
def gate_request(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    why: Optional[str] = WhyOption,
) -> None:
    """Ask the scheduler for the group's gate at its next pick (before a push or a lane merge)."""
    from alloy import gate_batch

    if not why or not why.strip():
        _fail("--why is required (e.g. 'push: release 1.4')")
    engine = _engine(repo, root)
    covered = gate_batch.request(engine.store, engine.repo, why.strip())
    console.print(
        f"gate requested over {covered} open landing(s); `alloy gate pending --fail-if-pending` passes once it is green"
    )


@gate_app.command(name="plan")
def gate_plan(
    repo: Optional[Path] = RepoOption,
    lane: Optional[str] = typer.Option(None, "--lane", help="Only this lane's beads (default: every lane)"),
    recipe: Optional[str] = typer.Option(
        None, "--recipe", help="Take the gate_batching thresholds from this recipe (default: the built-in defaults)"
    ),
    apply: bool = typer.Option(False, "--apply", help="Write the proposed alloy_gate here/defer metadata to the beads"),
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Propose landing groups for the open beads (read-only unless --apply)."""
    from alloy import beads as bd
    from alloy import gate_plan as planner
    from alloy.config import GateBatchSpec, load_recipe
    from alloy.gate_policy import BeadGraph

    repo_path = (repo or Path.cwd()).resolve()
    spec = load_recipe(recipe, project=repo_path).gate_batching if recipe else GateBatchSpec()
    client = bd.BeadsClient(repo=repo_path)
    try:
        lane_name = normalize_lane(lane) if lane else None
    except LaneError as exc:
        raise typer.BadParameter(str(exc), param_hint="--lane") from None
    result = planner.plan(BeadGraph.load(client), spec, repo=repo_path, lane=lane_name)
    written = planner.apply(client, result) if apply else []
    if json:
        payload = {k: v for k, v in result.items() if not k.startswith("_")}
        _emit({**payload, "applied": [{"bead": b, "alloy_gate": m} for b, m in written]}, True)
        return
    for line in planner.render(result):
        console.print(line, markup=False, highlight=False)
    if apply:
        console.print(f"applied alloy_gate to {len(written)} bead(s)")


@gate_app.command(name="clear")
def gate_clear(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    why: Optional[str] = WhyOption,
) -> None:
    """Mark every open landing green by hand (a flaky or environmental red batch)."""
    from alloy import gate_batch

    if not why or not why.strip():
        _fail("--why is required: say why the open landings count as green")
    engine = _engine(repo, root)
    try:
        cleared = gate_batch.clear(engine.store, engine.beads, engine.repo, why.strip())
    except gate_batch.CheckoutChanged as exc:
        _fail(str(exc))
    console.print(f"cleared {len(cleared)} landing(s): {', '.join(cleared) or '-'}")


stats_app = typer.Typer(
    help="Read-only statistics: wall time, checks, landing gate, downtime, model quality, waste.",
    no_args_is_help=True,
)
app.add_typer(stats_app, name="stats")
StatsSince = typer.Option("14d", "--since", help="Window start (30m, 2h, 14d or an ISO time)")
StatsBead = typer.Option(None, "--bead", help="Only this bead and its descendants")
StatsJson = typer.Option(False, "--json", help="Machine-readable output")


@stats_app.command(name="time")
def stats_time(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    since: str = StatsSince,
    bead: Optional[str] = StatsBead,
    json: bool = StatsJson,
) -> None:
    """Wall time split per stage and per recipe; landed-bead median and p90."""
    from alloy.stats_cli import stats_impl

    stats_impl("time", repo, root, json, since, bead)


@stats_app.command(name="checks")
def stats_checks(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    since: str = StatsSince,
    bead: Optional[str] = StatsBead,
    json: bool = StatsJson,
    rank: bool = typer.Option(
        False, "--rank", help="Per command and change area: smoothed p_fail, duration, p_fail/cost (schema in docs)"
    ),
    stage: Optional[str] = typer.Option(
        None, "--stage", help="Only checks of this stage (loop, verifier, landing-gate, baseline, known-red)"
    ),
    limit: int = typer.Option(20, "--limit", help="Rows per table"),
) -> None:
    """Top check commands by total and median time, identical reruns on an
    unchanged tree, and flaky checks (fail then pass on the same tree)."""
    from alloy.stats_cli import stats_impl

    stats_impl("checks", repo, root, json, since, bead, rank=rank, stage=stage, limit=limit)


@stats_app.command(name="gate")
def stats_gate(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    since: str = StatsSince,
    bead: Optional[str] = StatsBead,
    json: bool = StatsJson,
    limit: int = typer.Option(30, "--limit", help="Rows per table"),
) -> None:
    """Landing-gate time per command."""
    from alloy.stats_cli import stats_impl

    stats_impl("gate", repo, root, json, since, bead, limit=limit)


@stats_app.command(name="stops")
def stats_stops(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    since: str = StatsSince,
    bead: Optional[str] = StatsBead,
    json: bool = StatsJson,
) -> None:
    """Scheduler downtime by reason and the idle-time attribution."""
    from alloy.stats_cli import stats_impl

    stats_impl("stops", repo, root, json, since, bead)


@stats_app.command(name="models")
def stats_models(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    since: str = StatsSince,
    bead: Optional[str] = StatsBead,
    json: bool = StatsJson,
) -> None:
    """Calls, duration, tokens, cost, bounce and rework rate per role, model and effort."""
    from alloy.stats_cli import stats_impl

    stats_impl("models", repo, root, json, since, bead)


@stats_app.command(name="waste")
def stats_waste(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    since: str = StatsSince,
    bead: Optional[str] = StatsBead,
    json: bool = StatsJson,
) -> None:
    """Extra iterations, cancelled and redone runs, needs-human stops by cause
    with time parked, and the false-alarm rate."""
    from alloy.stats_cli import stats_impl

    stats_impl("waste", repo, root, json, since, bead)


@stats_app.command(name="backfill")
def stats_backfill(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    since: Optional[str] = typer.Option(None, "--since", help="Only runs started since (default: all)"),
    json: bool = StatsJson,
    dry_run: bool = typer.Option(False, "--dry-run", help="Count what would be written; write nothing"),
) -> None:
    """Best-effort history: check_runs from logs/<run>/check-*.log and
    lifecycle rows from scheduler.log, marked source='backfill', estimated=1.
    Idempotent: replaces earlier backfill rows, never touches live ones."""
    from alloy.stats_backfill import backfill

    paths = AlloyPaths.resolve(root, project=repo)
    try:
        start = parse_since(since) if since else None
    except ValueError as exc:
        _fail(str(exc))
        return
    summary = backfill(paths, repo=Path(repo or Path.cwd()).resolve(), since=start, dry_run=dry_run)
    if json:
        _emit(summary, True)
        return
    for key, value in summary.items():
        console.print(f"{key}: {value}")


manager_app = typer.Typer(help="Track manager focus, promises and owner questions.", no_args_is_help=True)
app.add_typer(manager_app, name="manager")


@contextmanager
def _manager_ledger(repo: Path | None, root: Path | None) -> Iterator[ManagerLedger]:
    try:
        paths = AlloyPaths.resolve(root, project=repo)
        yield ManagerLedger(paths.root / MANAGER_STATE_FILE)
    except (OSError, ValueError) as exc:
        _fail(str(exc))


@manager_app.command(name="focus")
def manager_focus(text: str, repo: Optional[Path] = RepoOption, root: Optional[Path] = RootOption) -> None:
    """Record a focus item."""
    with _manager_ledger(repo, root) as ledger:
        typer.echo(ledger.add("focus", text))


@manager_app.command(name="promise")
def manager_promise(
    text: str,
    after: Optional[str] = typer.Option(None, "--after", help="Bead this promise depends on"),
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
) -> None:
    """Record a promise."""
    with _manager_ledger(repo, root) as ledger:
        typer.echo(ledger.add("promise", text, after=after))


@manager_app.command(name="ask-owner")
def manager_ask_owner(
    bead: str, question: str, repo: Optional[Path] = RepoOption, root: Optional[Path] = RootOption
) -> None:
    """Record a question for the owner about a bead."""
    with _manager_ledger(repo, root) as ledger:
        typer.echo(ledger.add("question", question, bead=bead))


@manager_app.command(name="done")
def manager_done(id: str, repo: Optional[Path] = RepoOption, root: Optional[Path] = RootOption) -> None:
    """Close a ledger entry by id."""
    with _manager_ledger(repo, root) as ledger:
        ledger.done(id)


@manager_app.command(name="land")
def manager_land(
    bead: str = typer.Argument(..., help="Bead whose work was committed by hand"),
    why: str = typer.Option(..., "--why", help="Why the bead is landed by hand (required)"),
    commit: Optional[str] = typer.Option(
        None, "--commit", help="Commit that lands it (default: the one commit on this branch naming the bead)"
    ),
    allow_assigned: Optional[str] = typer.Option(
        None,
        "--allow-assigned",
        help="Land a bead assigned to someone other than Alloy; must name the current assignee exactly",
    ),
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Close a bead on a hand-made commit: one hand-land decision, one
    hand-landed event, the run booked done. Repeating it is a no-op; a crash
    midway is finished by `alloy reconcile --apply`. A landing blocked by an
    assignee is finished by repeating it with `--allow-assigned <assignee>`,
    or by reassigning the bead and repeating it."""
    from alloy.hand_land import land

    engine = _engine(repo, root)
    try:
        result = land(engine, bead, why=why, commit=commit, allow_assigned=allow_assigned)
    except (EngineError, bd.BeadsError) as exc:
        _fail(str(exc))
        return
    op = result.operation
    payload = {"bead": bead, "operation": op["op_id"], "commit": op["sha"], "state": op["state"], "noop": result.noop}
    if json:
        _emit(payload, True)
        return
    verb = "already hand-landed" if result.noop else "hand-landed"
    typer.echo(f"{bead} {verb} on {op['sha'][:12]} (operation {op['op_id']}, {op['state']})")


@manager_app.command(name="list")
def manager_list(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """List open ledger entries."""
    with _manager_ledger(repo, root) as ledger:
        entries = ledger.open_entries()
    if json:
        _emit([entry.model_dump(mode="json") for entry in entries], True)
        return
    for entry in entries:
        typer.echo(format_manager_entry(entry))


def _manager_state_root(repo: Path | None, root: Path | None) -> Path:
    if root is None and repo is not None:
        root = repo / ".alloy"
    return AlloyPaths.resolve(root).root


HookOption = typer.Option(
    False,
    "--hook",
    help=f"Run only in the manager's session ({AGENT_ENV}={MANAGER_AGENT}); otherwise do nothing",
)


def _is_manager_session() -> bool:
    """Claude Code runs project hooks in every session in the repo, Alloy's
    own agents included; only the manager's session gets the brief. A
    subagent of the manager shares its environment, so the hook input
    (`agent_id`, set only inside a subagent) rules it out too."""
    if os.environ.get(AGENT_ENV) != MANAGER_AGENT:
        return False
    return not _hook_input().get("agent_id")


def _hook_input() -> dict[str, Any]:
    """The JSON object Claude Code writes to a hook's stdin; empty when run by
    hand from a terminal or when the input is not a JSON object."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        payload = jsonlib.loads(sys.stdin.read() or "{}")
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


@manager_app.command(name="snapshot")
def manager_snapshot(
    repo: Optional[Path] = RepoOption, root: Optional[Path] = RootOption, hook: bool = HookOption
) -> None:
    """Save open manager commitments and unexplained decisions for PreCompact."""
    if hook and not _is_manager_session():
        return
    try:
        state_root = _manager_state_root(repo, root)
        summary = write_manager_snapshot(
            state_root / MANAGER_SNAPSHOT_FILE,
            ManagerLedger(state_root / MANAGER_STATE_FILE),
            DecisionLog(state_root / "manager-decisions.jsonl"),
        )
    except (OSError, ValueError) as exc:
        _fail(str(exc))
        return
    typer.echo(summary if summary is not None else "No Alloy state directory to snapshot.")


def _brief_memories(repo: Path) -> dict[str, str]:
    """Project memories for the brief's manager-memory section, read from the
    Beads database ``repo`` resolves to; none when there is no database."""
    try:
        return bd.BeadsClient(repo=repo, timeout_s=15.0).memories()
    except bd.BeadsError as exc:
        if "no beads database" in str(exc):
            return {}
        raise


@manager_app.command(name="brief")
def manager_brief(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    hook: bool = HookOption,
    memory: bool = typer.Option(
        False,
        "--memory",
        help="Also list the manager's own memory (process lessons, alloy:operator:* keys) read with `bd memories`",
    ),
) -> None:
    """Read manager commitments and recent attention events for SessionStart."""
    if hook and not _is_manager_session():
        return
    try:
        state_root = _manager_state_root(repo, root)
        present = state_root.is_dir()
    except (OSError, ValueError, RuntimeError) as exc:
        typer.echo(f"Alloy state error: {exc}")
        return
    if present:
        if not memory:
            typer.echo(render_manager_brief(state_root))
            return
        beads_repo = (repo or Path.cwd()).resolve()
        typer.echo(render_manager_brief(state_root, lambda: _brief_memories(beads_repo)))


@manager_app.command(name="install-hooks")
def manager_install_hooks(
    repo: Optional[Path] = RepoOption,
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the merged settings without writing"),
) -> None:
    """Install the Claude Code SessionStart and PreCompact hooks."""
    try:
        path = (repo or Path.cwd()).resolve() / ".claude" / "settings.json"
        output = install_manager_hooks(path, Path(sys.argv[0]).absolute(), dry_run=dry_run)
    except (OSError, ValueError) as exc:
        _fail(str(exc))
        return
    typer.echo(output)


@manager_app.command(name="candidates")
def manager_candidates(
    min_count: int = typer.Option(3, "--min", help="Minimum decisions (or attention events) per signature"),
    attention: bool = typer.Option(
        False, "--attention", help="Only the attention-event signatures table (with --json: its rows)"
    ),
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """List recurring decision signatures and their landing rates, then recurring attention signatures."""
    try:
        paths = AlloyPaths.resolve(root, project=repo)
        decisions = DecisionLog(paths.root / "manager-decisions.jsonl").read()
        history = EventLog(paths.root / "events.jsonl").read()
    except OSError as exc:
        _fail(str(exc))
        return
    signals = attention_candidates(history, min_count)
    if json:
        _emit(signals if attention else candidates(decisions, history, min_count), True)
        return
    if not attention:
        _echo_decision_candidates(candidates(decisions, history, min_count))
    if signals:
        if not attention:
            typer.echo("")
        _echo_attention_candidates(signals)


def _echo_decision_candidates(rows: list[dict]) -> None:
    for row in rows:
        ratio = row["landed_ratio"]
        rate = f"{ratio:.1%}" if ratio is not None else "n/a"
        typer.echo(f"{row['signature']}  {row['count']} decisions  {row['landed']}/{row['resolved']} landed ({rate})")
        if row["latest_why"]:
            typer.echo(f"  Why: {row['latest_why']}")
        if row["latest_guidance"]:
            typer.echo(f"  Guidance: {row['latest_guidance']}")


def _echo_attention_candidates(rows: list[dict]) -> None:
    typer.echo("Attention signatures")
    for row in rows:
        typer.echo(f"{row['signature']}  {row['count']} events  {row['beads']} beads")
        if row["latest_reason"]:
            typer.echo(f"  Latest reason: {row['latest_reason']}")


@app.command(name="recipes")
def recipes_command(
    repo: Optional[Path] = RepoOption,
    root: Optional[Path] = RootOption,
    json: bool = typer.Option(False, "--json"),
    probe: bool = typer.Option(False, "--probe", help="Smoke-test each distinct tier entry"),
    recipe: Optional[str] = typer.Option(None, "--recipe", help="Limit to one recipe"),
) -> None:
    return recipes_command_impl(repo, root, json, probe, recipe)


job_app = typer.Typer(
    help="Detached commands polled in bounded waits (see alloy.jobs). Jobs dir: $ALLOY_JOBS_DIR.",
    no_args_is_help=True,
)
app.add_typer(job_app, name="job")


@job_app.command(name="start", context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False})
def job_start(command: list[str] = typer.Argument(..., help="The command, after --")) -> None:
    """Start COMMAND detached; prints the job id."""
    raise typer.Exit(jobs.start(command))


@job_app.command(name="wait")
def job_wait(
    job_id: Optional[str] = typer.Argument(None, metavar="[ID]", help="Default: the newest job"),
    max_wait: Optional[str] = typer.Option(None, "--max", help="e.g. 20m (default $ALLOY_JOB_WAIT or 20m)"),
) -> None:
    """The command's exit code once it ends; 3 while it still runs after --max; 70 if its supervisor died."""
    job = jobs.resolve(jobs.jobs_dir(), job_id)
    if job is None:
        raise typer.Exit(jobs.USAGE)
    try:
        max_s = jobs.parse_duration(max_wait) if max_wait else None
    except ValueError as exc:
        _fail(str(exc))
    raise typer.Exit(jobs.wait(job, max_s))


@job_app.command(name="status")
def job_status() -> None:
    """One line per job, newest first."""
    raise typer.Exit(jobs.status(jobs.jobs_dir()))


@job_app.command(name="log")
def job_log(
    job_id: Optional[str] = typer.Argument(None, metavar="[ID]"),
    lines: Optional[int] = typer.Argument(None, metavar="[LINES]", help="Default 100"),
) -> None:
    """The last LINES lines of a job's log."""
    base = jobs.jobs_dir()
    if job_id is not None and lines is None and job_id.isdigit() and not (base / job_id).exists():
        job_id, lines = None, int(job_id)  # `alloy job log 30`: lines of the newest job
    job = jobs.resolve(base, job_id)
    if job is None:
        raise typer.Exit(jobs.USAGE)
    print(job.tail(100 if lines is None else lines))


@job_app.command(name="kill")
def job_kill(job_id: Optional[str] = typer.Argument(None, metavar="[ID]")) -> None:
    """Stop a job; it still publishes an exit code (see `wait`)."""
    job = jobs.resolve(jobs.jobs_dir(), job_id)
    if job is None:
        raise typer.Exit(jobs.USAGE)
    raise typer.Exit(jobs.kill(job))


# --------------------------------------------------------------------------


# Beads not currently offered by `bd ready` (running, waiting on a human, or
# already terminal) sort first by this rank; a bead that *is* ready sorts by
# its queue position instead (see `_status_sort_key`).


if __name__ == "__main__":
    app()
