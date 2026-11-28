"""`alloy memory stats` and `alloy memory promote-candidates`
(memory-lifecycle P2.3 reports and P2.5).

Both are read-only reports over the call ledger, the runs' graph state and
the lesson metadata sidecar; neither writes to bd or the store.

Exposure comes from `Store.memory_exposure`: per lesson key, the logical
calls whose prompt carried it (`calls`) and the distinct beads it was shown
in (`beads`). Reuse (did the agent apply it) is not measured.

Arm outcomes count finished (`done`/`failed`) top-level runs; remediation
children are left out, as in `alloy metrics`. Per arm (`treated`, `holdout`,
`unknown` -- a run with no arm assigned): `runs`, distinct `beads`, `done`,
`first_pass` (done in at most one iteration) and its rate over `runs`,
`iterations_mean` over `runs`, and `check_minutes_mean`, the minutes spent
running checks (cached answers excluded) read from the run's last checkpoint,
over the `check_minutes_runs` runs that have one.

A promotion candidate is a lesson still in the store, marked `enforceable`,
shown in at least `PROMOTE_MIN_BEADS` distinct beads; the report suggests a
mechanism from its kind and files nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from rich.table import Table

from alloy import beads as bd
from alloy.checkpoints import read_checkpoint
from alloy.cli_common import _emit, _engine, _fail, console, err
from alloy.config import MemorySpec
from alloy.events import parse_since
from alloy.memory_meta import UNKNOWN_META, LessonMeta, lesson_metadata
from alloy.models import ProjectMemory
from alloy.store import ARM_HOLDOUT, ARM_TREATED, ARM_UNKNOWN, RUN_DONE, RUN_FAILED
from alloy.verify import is_cached_check

PROMOTE_MIN_BEADS = 3
"""Distinct beads a lesson must have been shown in to be a promotion candidate."""

ARMS: tuple[str, ...] = (ARM_TREATED, ARM_HOLDOUT, ARM_UNKNOWN)
_FINISHED = (RUN_DONE, RUN_FAILED)

MECHANISMS: dict[str, str] = {
    "check": "a pinned check hint (check-hints) or a landing_gate check",
    "convention": "a lint rule (or an AGENTS.md rule if no linter can express it)",
    "pitfall": "a regression test",
    "process": "a manager skill or AGENTS.md rule (not a worker check)",
    "unknown": "a test, lint rule or check",
}
"""Suggested promotion mechanism by lesson kind."""


def run_check_minutes(state: Mapping[str, Any] | None) -> float | None:
    """Minutes the run spent running checks, from its graph state; cached
    answers ran nothing. None without a state (no checkpoint)."""
    if state is None:
        return None
    seconds = 0.0
    for check in state.get("checks") or []:
        if is_cached_check(check) or not isinstance(check, Mapping):
            continue
        try:
            seconds += float(check.get("duration_s") or 0.0)
        except (TypeError, ValueError):
            continue
    return seconds / 60


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def arm_outcomes(runs: list[dict[str, Any]], check_minutes: Mapping[str, float | None]) -> dict[str, dict[str, Any]]:
    """Per arm, in `ARMS` order, the outcomes of the finished top-level
    `runs` (ledger rows); `check_minutes` maps run id to `run_check_minutes`."""
    grouped: dict[str, list[dict[str, Any]]] = {arm: [] for arm in ARMS}
    for run in runs:
        if run.get("parent_run_id") or run.get("status") not in _FINISHED:
            continue
        arm = run.get("arm") if run.get("arm") in (ARM_TREATED, ARM_HOLDOUT) else ARM_UNKNOWN
        grouped[arm].append(run)
    report: dict[str, dict[str, Any]] = {}
    for arm, members in grouped.items():
        first_pass = sum(1 for run in members if run.get("status") == RUN_DONE and int(run.get("iteration") or 0) <= 1)
        minutes = [m for m in (check_minutes.get(run["run_id"]) for run in members) if m is not None]
        report[arm] = {
            "runs": len(members),
            "beads": len({run["bead_id"] for run in members}),
            "done": sum(1 for run in members if run.get("status") == RUN_DONE),
            "first_pass": first_pass,
            "first_pass_rate": round(first_pass / len(members), 2) if members else None,
            "iterations_mean": _mean([float(run.get("iteration") or 0) for run in members]),
            "check_minutes_mean": _mean(minutes),
            "check_minutes_runs": len(minutes),
        }
    return report


def lesson_stats(exposure: Mapping[str, Mapping[str, int]], meta: Mapping[str, LessonMeta]) -> list[dict[str, Any]]:
    """One row per lesson in the store (`meta`) or in the ledger
    (`exposure`), most distinct beads first, then most calls, then key.
    `present` is False for a key the ledger knows but the store no longer has."""
    rows = []
    for key in sorted(set(exposure) | set(meta)):
        counts = exposure.get(key) or {}
        entry = meta.get(key, UNKNOWN_META)
        rows.append(
            {
                "key": key,
                "calls": int(counts.get("calls", 0)),
                "beads": int(counts.get("beads", 0)),
                "kind": entry.kind,
                "enforceable": entry.enforceable,
                "present": key in meta,
            }
        )
    rows.sort(key=lambda row: (-row["beads"], -row["calls"], row["key"]))
    return rows


def promote_candidates(
    exposure: Mapping[str, Mapping[str, int]], meta: Mapping[str, LessonMeta]
) -> list[dict[str, Any]]:
    """Enforceable lessons still in the store that were shown in at least
    `PROMOTE_MIN_BEADS` distinct beads, with a suggested mechanism."""
    rows = []
    for row in lesson_stats(exposure, meta):
        entry = meta.get(row["key"])
        if entry is None or not entry.enforceable or row["beads"] < PROMOTE_MIN_BEADS:
            continue
        rows.append(
            {
                "key": row["key"],
                "beads": row["beads"],
                "calls": row["calls"],
                "kind": entry.kind,
                "paths": list(entry.paths),
                "roles": list(entry.roles),
                "mechanism": MECHANISMS.get(entry.kind, MECHANISMS["unknown"]),
            }
        )
    return rows


# -- CLI ---------------------------------------------------------------------


def _since(since: str | None) -> str | None:
    if not since:
        return None
    try:
        return parse_since(since).isoformat()
    except ValueError as exc:
        _fail(str(exc))
        raise  # unreachable: _fail exits


def _lesson_meta(engine: Any) -> dict[str, LessonMeta]:
    memory = ProjectMemory.from_raw(engine.beads.memories(), MemorySpec())
    return lesson_metadata(memory)


def memory_stats_impl(repo, root, json_out: bool, since: str | None) -> None:
    engine = _engine(repo, root)
    since_iso = _since(since)
    try:
        meta = _lesson_meta(engine)
    except bd.BeadsError as exc:
        # Exposure and arms come from the ledger; only the metadata is lost.
        err.print(f"[yellow]bd: could not read memories, lesson metadata unknown:[/yellow] {exc}")
        meta = {}
    exposure = engine.store.memory_exposure(engine.repo, since=since_iso)
    runs, _ = engine.store.metrics_rows(engine.repo, since_iso)
    minutes = {
        run["run_id"]: run_check_minutes(
            (read_checkpoint(engine.paths.workflows_db, run["thread_id"]) or {}).get("values")
        )
        for run in runs
        if not run.get("parent_run_id") and run.get("status") in _FINISHED
    }
    report = {"since": since_iso, "lessons": lesson_stats(exposure, meta), "arms": arm_outcomes(runs, minutes)}
    if json_out:
        _emit(report, True)
        return
    _print_stats(report)


def _cell(value: Any) -> str:
    return "-" if value is None else str(value)


def _print_stats(report: dict[str, Any]) -> None:
    lessons = report["lessons"]
    if lessons:
        table = Table(show_header=True, header_style="bold", title="lesson exposure")
        table.add_column("key", no_wrap=True, min_width=max(len(row["key"]) for row in lessons))
        for column in ("calls", "beads"):
            table.add_column(column, justify="right")
        for column in ("kind", "enforceable"):
            table.add_column(column)
        for row in lessons:
            key = row["key"] if row["present"] else f"{row['key']} (gone)"
            table.add_row(key, str(row["calls"]), str(row["beads"]), row["kind"], "yes" if row["enforceable"] else "")
        console.print(table)
    else:
        console.print("no lessons and no recorded exposure")
    table = Table(show_header=True, header_style="bold", title="finished top-level runs by holdout arm")
    table.add_column("arm", no_wrap=True)
    # "ckpt": runs whose checkpoint gave the check minutes.
    for column in ("runs", "beads", "done", "first-pass", "iterations", "check min", "ckpt"):
        table.add_column(column, justify="right", no_wrap=True)
    for arm, entry in report["arms"].items():
        rate = entry["first_pass_rate"]
        table.add_row(
            arm,
            str(entry["runs"]),
            str(entry["beads"]),
            str(entry["done"]),
            "-" if rate is None else f"{entry['first_pass']} ({rate:.0%})",
            _cell(entry["iterations_mean"]),
            _cell(entry["check_minutes_mean"]),
            str(entry["check_minutes_runs"]),
        )
    console.print(table)


def memory_promote_candidates_impl(repo, root, json_out: bool) -> None:
    engine = _engine(repo, root)
    try:
        meta = _lesson_meta(engine)
    except bd.BeadsError as exc:
        _fail(str(exc))
        return
    rows = promote_candidates(engine.store.memory_exposure(engine.repo), meta)
    if json_out:
        _emit(rows, True)
        return
    if not rows:
        console.print(f"no promotion candidates (enforceable lessons shown in >= {PROMOTE_MIN_BEADS} beads)")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("key", no_wrap=True, min_width=max(len(row["key"]) for row in rows))
    for column in ("beads", "calls"):
        table.add_column(column, justify="right")
    for column in ("kind", "paths", "mechanism"):
        table.add_column(column, overflow="fold")
    for row in rows:
        table.add_row(
            row["key"],
            str(row["beads"]),
            str(row["calls"]),
            row["kind"],
            ", ".join(row["paths"]) or "-",
            row["mechanism"],
        )
    console.print(table)
