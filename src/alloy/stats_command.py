"""`alloy stats`: where the factory's time goes (docs/stats.md).

Read-only: the database is opened with `mode=ro` and never migrated, so a
report is safe beside a live scheduler and works on a database older than
the statistics tables (missing tables read as empty). Every report is a pure
function over the rows `load` returns, so tests can call them directly.

Rows with `source='backfill'` (see alloy.stats_backfill) are estimates; every
report says how many of its rows were backfilled.
"""

from __future__ import annotations

import json
import math
import sqlite3
import statistics
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from alloy.call_outcomes import derive_outcomes
from alloy.check_stats import EXECUTED_OUTCOMES, OUTCOME_CACHED, OUTCOME_INTERRUPTED, STAGE_GATE
from alloy.events import EventLog, parse_since
from alloy.metrics_command import needs_human_cause
from alloy.usage import normalize

DEFAULT_SINCE = "14d"
RANK_SCHEMA = "alloy.stats.checks.rank/1"
RANK_PSEUDO_COUNT = 2.0
"""Beta prior strength (in observations) for the smoothed failure rate."""
BACKFILL_WEIGHT = 0.5
"""Weight of a backfilled check row in the rank's failure counts and mean cost."""

_RESOLVING_EVENTS = ("resumed", "cancelled", "done", "hand-landed", "budget-landed", "escalated", "failed")
_LANDING_EVENTS = ("done", "hand-landed", "budget-landed")


# -- loading ------------------------------------------------------------------


def open_readonly(path: Path) -> sqlite3.Connection | None:
    """A read-only connection, or None when the database does not exist."""
    if not Path(path).exists():
        return None
    conn = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}


def _select(conn: sqlite3.Connection | None, tables: set[str], table: str, where: str = "", params=()) -> list[dict]:
    if conn is None or table not in tables:
        return []
    return [dict(row) for row in conn.execute(f"SELECT * FROM {table} {where}", tuple(params)).fetchall()]


def _bead_match(bead_id: str | None, bead: str | None) -> bool:
    """`--bead X` matches X and its descendants (X.1, X.1.2, ...)."""
    return bead is None or bead_id == bead or str(bead_id or "").startswith(bead + ".")


@dataclass
class StatsData:
    since: datetime
    bead: str | None = None
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    runs: list[dict] = field(default_factory=list)
    """Runs started in the window (matching --bead)."""
    bead_runs: list[dict] = field(default_factory=list)
    """Every run of the beads in `runs`, any time (rework detection)."""
    calls: list[dict] = field(default_factory=list)
    checks: list[dict] = field(default_factory=list)
    landings: list[dict] = field(default_factory=list)
    scheduler_events: list[dict] = field(default_factory=list)
    idle: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    gate_decisions: list[dict] = field(default_factory=list)
    """Gate batching (alloy.gate_batch): one row per landing decision."""
    gate_landings: list[dict] = field(default_factory=list)
    gate_runs: list[dict] = field(default_factory=list)
    dispositions: list[dict] = field(default_factory=list)
    """What the landing gate did with each red check (gate_dispositions): excused, returned, rerun
    (stopped before it finished, run again) or timeout (stopped again)."""
    has_check_runs: bool = False
    has_lifecycle: bool = False
    pipeline_runs: list[dict] = field(default_factory=list)
    """Speculative runs (alloy.pipeline) started in the window."""
    has_pipeline: bool = False
    parked_texts: dict[str, str] = field(default_factory=dict)
    """Parked patch (path -> text) of each given-back run with a redo."""
    commit_diffs: dict[str, str] = field(default_factory=dict)
    """`git show` of each redo's landed commit (sha -> diff)."""

    @property
    def since_iso(self) -> str:
        return self.since.isoformat()


def load(db_path: Path, events_path: Path | None, *, since: datetime, bead: str | None = None) -> StatsData:
    data = StatsData(since=since, bead=bead)
    conn = open_readonly(db_path)
    try:
        tables = _tables(conn) if conn is not None else set()
        data.has_check_runs = "check_runs" in tables
        data.has_lifecycle = "scheduler_events" in tables
        data.has_pipeline = "pipeline_runs" in tables
        since_iso = since.isoformat()
        runs = _select(conn, tables, "runs", "WHERE started_at >= ? ORDER BY started_at", (since_iso,))
        data.runs = [r for r in runs if _bead_match(r.get("bead_id"), bead)]
        bead_ids = sorted({r["bead_id"] for r in data.runs})
        if bead_ids and conn is not None:
            marks = ",".join("?" for _ in bead_ids)
            data.bead_runs = _select(conn, tables, "runs", f"WHERE bead_id IN ({marks})", bead_ids)
            data.landings = _select(conn, tables, "landing_operations", f"WHERE bead_id IN ({marks})", bead_ids)
        run_ids = [r["run_id"] for r in data.runs]
        if run_ids and conn is not None:
            marks = ",".join("?" for _ in run_ids)
            data.calls = _select(conn, tables, "agent_calls", f"WHERE run_id IN ({marks}) ORDER BY id", run_ids)
        if data.has_check_runs:
            checks = _select(conn, tables, "check_runs", "WHERE started_at >= ? ORDER BY started_at, id", (since_iso,))
            data.checks = [c for c in checks if _bead_match(c.get("bead_id"), bead)]
        data.gate_decisions = [
            r
            for r in _select(conn, tables, "gate_decisions", "WHERE created_at >= ? ORDER BY id", (since_iso,))
            if _bead_match(r.get("bead_id"), bead)
        ]
        data.gate_landings = [
            r
            for r in _select(conn, tables, "gate_batch_landings", "WHERE created_at >= ? ORDER BY id", (since_iso,))
            if _bead_match(r.get("bead_id"), bead)
        ]
        data.dispositions = [
            r
            for r in _select(conn, tables, "gate_dispositions", "WHERE at >= ? ORDER BY id", (since_iso,))
            if _bead_match(r.get("bead_id"), bead)
        ]
        if bead is None:
            data.gate_runs = _select(conn, tables, "gate_batch_runs", "WHERE started_at >= ? ORDER BY id", (since_iso,))
        data.pipeline_runs = [
            r
            for r in _select(conn, tables, "pipeline_runs", "WHERE started_at >= ? ORDER BY started_at", (since_iso,))
            if _bead_match(r.get("bead_id"), bead)
        ]
        if bead is None:
            data.scheduler_events = _select(
                conn, tables, "scheduler_events", "WHERE at >= ? ORDER BY at, id", (since_iso,)
            )
            data.idle = _select(
                conn,
                tables,
                "scheduler_idle",
                "WHERE COALESCE(ended_at, '9999') >= ? ORDER BY started_at, id",
                (since_iso,),
            )
    finally:
        if conn is not None:
            conn.close()
    if events_path is not None and Path(events_path).exists():
        data.events = [e for e in EventLog(Path(events_path)).read(since=since) if _bead_match(e.get("bead"), bead)]
    if data.has_pipeline:
        _load_redo_sources(data)
    return data


PARKED_READ_CAP = 2 * 1024 * 1024
COMMIT_READ_CAP = 8 * 1024 * 1024


def _load_redo_sources(data: StatsData) -> None:
    """The parked patch of every given-back run that has a redo, and the
    redo's landed commit, for `hunk_reuse`. Read-only (files, `git show`);
    anything unreadable is simply missing."""
    for given, redo in _redo_pairs(data):
        path = _parked_path(data, given["run_id"])
        if path and path not in data.parked_texts:
            try:
                with open(path, "rb") as handle:
                    data.parked_texts[path] = handle.read(PARKED_READ_CAP).decode("utf-8", errors="replace")
            except OSError:
                pass
        sha = redo.get("committed_sha")
        if sha and sha != "none" and redo.get("repo") and sha not in data.commit_diffs:
            try:
                proc = subprocess.run(
                    ["git", "--no-optional-locks", "show", "--format=", "--no-renames", "--no-color", "--no-ext-diff"]
                    + [sha],
                    cwd=str(redo["repo"]),
                    capture_output=True,
                    timeout=60,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if proc.returncode == 0:
                data.commit_diffs[sha] = proc.stdout[:COMMIT_READ_CAP].decode("utf-8", errors="replace")


# -- small helpers ------------------------------------------------------------


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)


def quantile(values: Iterable[float], p: float) -> float | None:
    """Nearest-rank quantile; None for no values."""
    ordered = sorted(v for v in values if v is not None)
    if not ordered:
        return None
    rank = max(1, math.ceil(p * len(ordered)))
    return ordered[min(len(ordered), rank) - 1]


def median(values: Iterable[float]) -> float | None:
    items = [v for v in values if v is not None]
    return statistics.median(items) if items else None


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


def _hours(seconds: float) -> float:
    return round(seconds / 3600.0, 2)


def _command_key(command: str) -> str:
    return " ".join((command or "").split())


def _wall_s(run: dict, now: datetime) -> float:
    start = _parse(run.get("started_at"))
    end = _parse(run.get("ended_at")) or (now if run.get("status") in ("running", "claiming") else None)
    end = end or _parse(run.get("updated_at")) or start
    if start is None or end is None:
        return 0.0
    return max(0.0, (end - start).total_seconds())


def _paused_s(run: dict, now: datetime) -> float:
    paused = float(run.get("paused_s") or 0.0)
    since = _parse(run.get("paused_at"))
    if since is not None and not run.get("ended_at"):
        paused += max(0.0, (now - since).total_seconds())
    return paused


def _check_s(check: dict) -> float:
    if check.get("outcome") in EXECUTED_OUTCOMES or check.get("outcome") == OUTCOME_INTERRUPTED:
        return float(check.get("duration_ms") or 0) / 1000.0
    return 0.0


def _backfilled(rows: Iterable[dict]) -> int:
    return sum(1 for row in rows if row.get("source") == "backfill")


def _usable_call(call: dict) -> bool:
    try:
        usage = json.loads(call.get("usage_json") or "{}")
    except ValueError:
        usage = {}
    return not (isinstance(usage, dict) and usage.get("unavailable"))


# -- time ---------------------------------------------------------------------


def report_time(data: StatsData) -> dict[str, Any]:
    now = data.now
    agent_by_run: dict[str, float] = defaultdict(float)
    agent_by_role: dict[str, float] = defaultdict(float)
    for call in data.calls:
        agent_by_run[call["run_id"]] += float(call.get("duration_s") or 0)
        agent_by_role[call.get("role") or "?"] += float(call.get("duration_s") or 0)
    check_by_run: dict[str, float] = defaultdict(float)
    check_by_stage: dict[str, float] = defaultdict(float)
    run_ids = {r["run_id"] for r in data.runs}
    for check in data.checks:
        if check["run_id"] not in run_ids:
            continue
        seconds = _check_s(check)
        check_by_run[check["run_id"]] += seconds
        check_by_stage[check.get("stage") or "?"] += seconds

    total_wall = total_paused = total_other = total_pipeline_wait = 0.0
    pipeline_wait = {r["run_id"]: float(r.get("wait_s") or 0) for r in data.pipeline_runs}
    recipes: dict[str, dict[str, Any]] = {}
    for run in data.runs:
        wall = _wall_s(run, now)
        paused = min(wall, _paused_s(run, now))
        agent = agent_by_run[run["run_id"]]
        checks = check_by_run[run["run_id"]]
        other = max(0.0, wall - paused - agent - checks)
        total_wall += wall
        # A speculative run's wait at its transplant point is banked as
        # paused time; it is a pipeline wait, not a human's.
        waited = min(paused, pipeline_wait.get(run["run_id"], 0.0))
        total_pipeline_wait += waited
        total_paused += paused - waited
        total_other += other
        row = recipes.setdefault(
            run["recipe"],
            {"runs": 0, "done": 0, "cancelled": 0, "failed": 0, "wall_s": 0.0, "agent_s": 0.0, "check_s": 0.0},
        )
        row["runs"] += 1
        if run.get("status") in ("done", "cancelled", "failed"):
            row[run["status"]] += 1
        row["wall_s"] += wall
        row["agent_s"] += agent
        row["check_s"] += checks
        row.setdefault("paused_s", 0.0)
        row["paused_s"] += paused

    stages = [{"stage": f"agent:{role}", "hours": _hours(s)} for role, s in agent_by_role.items()]
    stages += [{"stage": f"check:{stage}", "hours": _hours(s)} for stage, s in check_by_stage.items()]
    stages += [{"stage": "paused (waiting for a human)", "hours": _hours(total_paused)}]
    stages += [{"stage": "other (setup, git, harvest, unrecorded checks)", "hours": _hours(total_other)}]
    stages += _pipeline_stages(data, total_pipeline_wait)
    stages.sort(key=lambda row: -row["hours"])

    # Landed beads: lead time = active wall (wall - paused) over every run of
    # the bead that started in the window.
    by_bead: dict[str, list[dict]] = defaultdict(list)
    for run in data.runs:
        by_bead[run["bead_id"]].append(run)
    lead: list[float] = []
    lead_by_recipe: dict[str, list[float]] = defaultdict(list)
    for runs in by_bead.values():
        final = max(runs, key=lambda r: r.get("started_at") or "")
        if final.get("status") != "done":
            continue
        minutes = sum(_wall_s(r, now) - min(_wall_s(r, now), _paused_s(r, now)) for r in runs) / 60.0
        lead.append(minutes)
        lead_by_recipe[final["recipe"]].append(minutes)
    recipe_rows = []
    for name, row in sorted(recipes.items(), key=lambda kv: -kv[1]["wall_s"]):
        landed = lead_by_recipe.get(name, [])
        recipe_rows.append(
            {
                "recipe": name,
                "runs": row["runs"],
                "done": row["done"],
                "cancelled": row["cancelled"],
                "failed": row["failed"],
                "wall_h": _hours(row["wall_s"]),
                "agent_h": _hours(row["agent_s"]),
                "check_h": _hours(row["check_s"]),
                "paused_h": _hours(row["paused_s"]),
                "landed_beads": len(landed),
                "landed_median_min": _round(median(landed)),
                "landed_p90_min": _round(quantile(landed, 0.9)),
            }
        )
    return {
        **_pipeline_extra(data, now),
        "runs": len(data.runs),
        "wall_h": _hours(total_wall),
        "checks_recorded": data.has_check_runs and bool(data.checks),
        "stages": stages,
        "recipes": recipe_rows,
        "landed": {
            "beads": len(lead),
            "median_min": _round(median(lead)),
            "p90_min": _round(quantile(lead, 0.9)),
        },
        "backfilled_check_rows": _backfilled(data.checks),
    }


def _pipeline_stages(data: StatsData, waited_s: float) -> list[dict[str, Any]]:
    """The pipeline-wait stage row, on a root that ever pipelined."""
    if not data.has_pipeline:
        return []
    return [{"stage": "pipeline wait (speculative run at its transplant point)", "hours": _hours(waited_s)}]


def _pipeline_extra(data: StatsData, now: datetime) -> dict[str, Any]:
    return {"pipeline": _pipeline_time(data, now)} if data.has_pipeline else {}


def _pipeline_time(data: StatsData, now: datetime) -> dict[str, Any]:
    """Pipelined dispatch (alloy.pipeline): run wall time is per run, so
    with two runs at once the per-stage hours add up to more than the clock.
    `lane_busy_h` is the clock time at least one run was active (the union of
    run intervals), `overlap_h` the time two or more were."""
    points: list[tuple[datetime, int]] = []
    for run in data.runs:
        start = _parse_ts(run.get("started_at"))
        end = _parse_ts(run.get("ended_at")) or now
        if start is None or end <= start:
            continue
        points += [(start, 1), (end, -1)]
    points.sort(key=lambda item: (item[0], item[1]))
    busy = overlap = 0.0
    active = 0
    last: datetime | None = None
    for at, delta in points:
        if last is not None and active > 0:
            span = (at - last).total_seconds()
            busy += span
            if active > 1:
                overlap += span
        active += delta
        last = at
    outcomes: dict[str, int] = defaultdict(int)
    for row in data.pipeline_runs:
        if row.get("promoted_at"):
            outcomes["promoted"] += 1
        elif row.get("ended_at"):
            outcomes["aborted"] += 1
        else:
            outcomes["open"] += 1
    gave_back = [e for e in _give_back_events(data).values()]
    redos = [_redo_row(data, given, redo) for given, redo in _redo_pairs(data)]
    reuse = [row["hunk_reuse"] for row in redos if row["hunk_reuse"] is not None]
    return {
        "speculative_runs": len(data.pipeline_runs),
        "promoted": outcomes["promoted"],
        "aborted": outcomes["aborted"],
        "lane_busy_h": _hours(busy),
        "overlap_h": _hours(overlap),
        "wait_h": _hours(sum(float(r.get("wait_s") or 0) for r in data.pipeline_runs)),
        "refused": _by_class(gave_back, "refused"),
        "given_back": _by_class(gave_back, "given-back"),
        "wasted_pre_agent_s": round(sum(float(e.get("pre_agent_s") or 0) for e in gave_back), 1),
        "wasted_pre_cost_usd": round(sum(float(e.get("pre_cost_usd") or 0) for e in gave_back), 4),
        "redos": redos,
        "hunk_reuse": round(sum(reuse) / len(reuse), 2) if reuse else None,
    }


_GIVE_BACK_ACTIONS = ("refused", "given-back")
_PIPELINE_REASON = "pipeline: "  # alloy.pipeline.REASON_PREFIX


def _give_back_events(data: StatsData) -> dict[str, dict]:
    """run id -> its `pipeline` refused / given-back event (alloy.pipeline)."""
    return {
        str(e.get("run")): e
        for e in data.events
        if e.get("event") == "pipeline" and e.get("action") in _GIVE_BACK_ACTIONS and e.get("run")
    }


def _by_class(events: list[dict], action: str) -> dict[str, int]:
    return dict(sorted(Counter(str(e.get("class") or "error") for e in events if e.get("action") == action).items()))


def _redo_pairs(data: StatsData) -> list[tuple[dict, dict]]:
    """(a run the pipeline gave back, the bead's next run) for every run in
    the window whose reason starts with `pipeline: ` and that has a next run."""
    by_bead: dict[str, list[dict]] = defaultdict(list)
    for run in data.bead_runs or data.runs:
        by_bead[run["bead_id"]].append(run)
    pairs = []
    for run in data.runs:
        if not (run.get("outcome_reason") or "").startswith(_PIPELINE_REASON):
            continue
        started = run.get("started_at") or ""
        later = sorted(
            (r for r in by_bead[run["bead_id"]] if (r.get("started_at") or "") > started),
            key=lambda r: r.get("started_at") or "",
        )
        if later:
            pairs.append((run, later[0]))
    return pairs


def _parked_path(data: StatsData, run_id: str) -> str | None:
    row = next((r for r in data.pipeline_runs if r["run_id"] == run_id), None) or {}
    event = _give_back_events(data).get(run_id) or {}
    return row.get("parked_patch") or event.get("parked") or None


_REDO_OUTCOMES = {"done": "done", "waiting-human": "human", "running": "open", "claiming": "open"}


def _redo_row(data: StatsData, given: dict, redo: dict) -> dict[str, Any]:
    """The redo's spend and wall time up to its first check, its outcome, and
    the share of the parked hunks its landed commit carries."""
    from alloy.pipeline import call_spend

    checks = sorted(c["started_at"] for c in data.checks if c["run_id"] == redo["run_id"] and c.get("started_at"))
    first = _parse(checks[0]) if checks else None
    calls = [
        c
        for c in data.calls
        if c["run_id"] == redo["run_id"] and (first is None or (_parse(c.get("started_at")) or first) < first)
    ]
    spend = call_spend(calls)
    started = _parse(redo.get("started_at"))
    event = _give_back_events(data).get(given["run_id"]) or {}
    parked = data.parked_texts.get(_parked_path(data, given["run_id"]) or "")
    diff = data.commit_diffs.get(redo.get("committed_sha") or "")
    return {
        "bead": redo["bead_id"],
        "after_run": given["run_id"],
        "class": event.get("class"),
        "run": redo["run_id"],
        "pre_check_agent_s": spend["pre_agent_s"],
        "pre_check_cost_usd": spend["pre_cost_usd"],
        "to_first_check_s": round((first - started).total_seconds(), 1) if first and started else None,
        "outcome": _REDO_OUTCOMES.get(redo.get("status") or "", redo.get("status")),
        "hunk_reuse": hunk_reuse(parked, diff) if parked is not None and diff is not None else None,
    }


def _diff_hunks(text: str) -> list[tuple[str, list[str], list[str]]]:
    """(file, removed lines, added lines) per hunk of a unified git diff.
    Binary hunks carry no lines and are left out."""
    hunks: list[tuple[str, list[str], list[str]]] = []
    old = new = ""
    current: tuple[str, list[str], list[str]] | None = None
    in_header = False
    for line in text.splitlines():
        if line.startswith("diff --git "):
            current, in_header, old, new = None, True, "", ""
        elif in_header and line.startswith("--- "):
            old = line[4:].strip().removeprefix("a/")
        elif in_header and line.startswith("+++ "):
            new = line[4:].strip().removeprefix("b/")
        elif line.startswith("@@"):
            in_header = False
            name = new if new and new != "/dev/null" else old
            current = (name, [], [])
            hunks.append(current)
        elif current is not None and not in_header:
            if line.startswith("+"):
                current[2].append(line[1:])
            elif line.startswith("-"):
                current[1].append(line[1:])
    return hunks


def hunk_reuse(parked: str, landed: str) -> float | None:
    """The share of the parked patch's hunks the landed commit carries: a
    hunk counts when every non-blank line it adds is among the lines the
    commit adds to the same file (whitespace at either end ignored); a hunk
    that only removes, when every line it removes is among the commit's
    removed lines. None when the patch has no hunk. An estimate of how much
    of the speculative work a repair could have kept."""
    hunks = [h for h in _diff_hunks(parked) if any(s.strip() for s in h[1] + h[2])]
    if not hunks:
        return None
    added: dict[str, set[str]] = defaultdict(set)
    removed: dict[str, set[str]] = defaultdict(set)
    for name, minus, plus in _diff_hunks(landed):
        added[name].update(line.strip() for line in plus)
        removed[name].update(line.strip() for line in minus)
    kept = 0
    for name, minus, plus in hunks:
        wanted = [line.strip() for line in plus if line.strip()]
        pool = added[name]
        if not wanted:
            wanted, pool = [line.strip() for line in minus if line.strip()], removed[name]
        kept += all(line in pool for line in wanted)
    return round(kept / len(hunks), 2)


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)


# -- checks -------------------------------------------------------------------


def _executed(checks: Iterable[dict]) -> list[dict]:
    return [c for c in checks if c.get("outcome") in EXECUTED_OUTCOMES]


def _command_rows(checks: list[dict], limit: int) -> list[dict]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for check in checks:
        groups[_command_key(check["command"])].append(check)
    rows = []
    for command, items in groups.items():
        seconds = [_check_s(c) for c in items]
        rows.append(
            {
                "command": command,
                "kind": items[0].get("kind"),
                "stages": sorted({c.get("stage") or "?" for c in items}),
                "runs": len(items),
                "fails": sum(1 for c in items if c.get("outcome") != "pass"),
                "total_s": round(sum(seconds), 1),
                "median_s": _round(median(seconds)),
                "p90_s": _round(quantile(seconds, 0.9)),
                "estimated": any(c.get("estimated") for c in items),
            }
        )
    rows.sort(key=lambda r: -r["total_s"])
    return rows[:limit] if limit else rows


def report_checks(data: StatsData, *, limit: int = 20, stage: str | None = None) -> dict[str, Any]:
    checks = [c for c in data.checks if stage is None or c.get("stage") == stage]
    executed = _executed(checks)
    by_total = _command_rows(executed, limit)
    by_median = sorted((r for r in _command_rows(executed, 0) if r["runs"] >= 2), key=lambda r: -(r["median_s"] or 0))[
        :limit
    ]
    kinds: dict[str, list[float]] = defaultdict(list)
    for check in executed:
        kinds[check.get("kind") or "other"].append(_check_s(check))
    kind_rows = sorted(
        (
            {"kind": k, "runs": len(v), "total_h": _hours(sum(v)), "median_s": _round(median(v))}
            for k, v in kinds.items()
        ),
        key=lambda r: -r["total_h"],
    )

    # Same command on the same tree fingerprint: everything after the first
    # execution is a rerun; a fail followed by a pass there is flaky.
    same: dict[tuple[str, str], list[dict]] = defaultdict(list)
    cached_on_same: Counter = Counter()
    for check in checks:
        if not check.get("fingerprint"):
            continue
        key = (_command_key(check["command"]), check["fingerprint"])
        if check.get("outcome") == OUTCOME_CACHED:
            cached_on_same[key] += 1
        elif check.get("outcome") in EXECUTED_OUTCOMES:
            same[key].append(check)
    reruns = []
    flaky = []
    for (command, fingerprint), items in same.items():
        items.sort(key=lambda c: c.get("started_at") or "")
        if len(items) > 1:
            reruns.append(
                {
                    "command": command,
                    "fingerprint": fingerprint,
                    "executions": len(items),
                    "wasted_s": round(sum(_check_s(c) for c in items[1:]), 1),
                    "runs": sorted({c["run_id"] for c in items}),
                    "outcomes": [c["outcome"] for c in items],
                    "estimated": any(c.get("estimated") for c in items),
                }
            )
        outcomes = [c["outcome"] for c in items]
        first_fail = next((i for i, o in enumerate(outcomes) if o != "pass"), None)
        if first_fail is not None and "pass" in outcomes[first_fail + 1 :]:
            flaky.append(
                {
                    "command": command,
                    "fingerprint": fingerprint,
                    "outcomes": outcomes,
                    "runs": sorted({c["run_id"] for c in items}),
                    "estimated": any(c.get("estimated") for c in items),
                }
            )
    reruns.sort(key=lambda r: -r["wasted_s"])
    return {
        "executed": len(executed),
        "total_h": _hours(sum(_check_s(c) for c in executed)),
        "cached": sum(1 for c in checks if c.get("outcome") == OUTCOME_CACHED),
        "not_a_check": sum(1 for c in checks if c.get("outcome") == "not-a-check"),
        "interrupted": sum(1 for c in checks if c.get("outcome") == OUTCOME_INTERRUPTED),
        "by_total": by_total,
        "by_median": by_median,
        "kinds": kind_rows,
        "reruns": {
            "count": sum(r["executions"] - 1 for r in reruns),
            "wasted_h": _hours(sum(r["wasted_s"] for r in reruns)),
            "cache_hits": sum(cached_on_same.values()),
            "top": reruns[:limit],
        },
        "flaky": flaky[:limit],
        "flaky_count": len(flaky),
        "backfilled_rows": _backfilled(checks),
        "checks_recorded": data.has_check_runs,
    }


def report_rank(data: StatsData, *, stage: str | None = None) -> dict[str, Any]:
    """Per (command, change area): smoothed failure rate, duration and
    p_fail/cost, for ordering checks so likely failures run first (schema
    RANK_SCHEMA, docs/stats.md). An `area` of `*` aggregates every area."""
    executed = [c for c in _executed(data.checks) if stage is None or c.get("stage") == stage]

    def weight(check: dict) -> float:
        return BACKFILL_WEIGHT if check.get("source") == "backfill" else 1.0

    total_w = sum(weight(c) for c in executed)
    fails_w = sum(weight(c) for c in executed if c["outcome"] != "pass")
    prior = fails_w / total_w if total_w else 0.0
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for check in executed:
        command = _command_key(check["command"])
        groups[(command, check.get("area") or "unknown")].append(check)
        groups[(command, "*")].append(check)
    rows = []
    for (command, area), items in groups.items():
        w = sum(weight(c) for c in items)
        wf = sum(weight(c) for c in items if c["outcome"] != "pass")
        p_fail = (wf + RANK_PSEUDO_COUNT * prior) / (w + RANK_PSEUDO_COUNT)
        durations = [float(c.get("duration_ms") or 0) for c in items]
        cost = sum(weight(c) * float(c.get("duration_ms") or 0) for c in items) / w if w else 0.0
        backfill = sum(1 for c in items if c.get("source") == "backfill")
        rows.append(
            {
                "command": command,
                "area": area,
                "runs": len(items),
                "fails": sum(1 for c in items if c["outcome"] != "pass"),
                "p_fail_smoothed": round(p_fail, 4),
                "median_ms": int(median(durations) or 0),
                "p90_ms": int(quantile(durations, 0.9) or 0),
                "expected_cost_ms": int(cost),
                "ratio": round(p_fail / max(cost, 1.0) * 60000.0, 6),
                "estimated": backfill > 0 or any(c.get("estimated") for c in items),
                "live_runs": len(items) - backfill,
                "backfill_runs": backfill,
            }
        )
    rows.sort(key=lambda r: (-r["ratio"], r["command"], r["area"]))
    return {
        "schema": RANK_SCHEMA,
        "since": data.since_iso,
        "stage": stage,
        "prior": {
            "p_fail_global": round(prior, 4),
            "pseudo_count": RANK_PSEUDO_COUNT,
            "backfill_weight": BACKFILL_WEIGHT,
        },
        "rows": rows,
    }


# -- gate ---------------------------------------------------------------------


def report_gate(data: StatsData, *, limit: int = 30) -> dict[str, Any]:
    gate = [c for c in data.checks if c.get("stage") == STAGE_GATE]
    executed = _executed(gate)
    total = sum(_check_s(c) for c in executed)
    rows = _command_rows(executed, limit)
    by_command: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    totals: dict[str, int] = defaultdict(int)
    for item in data.dispositions:
        by_command[_command_key(item["command"])][item["disposition"]] += 1
        totals[item["disposition"]] += 1
    for row in rows:
        row["share"] = round(row["total_s"] / total, 3) if total else 0.0
        row["excused"] = by_command[row["command"]]["excused"]
        row["returned"] = by_command[row["command"]]["returned"]
    per_run: dict[str, float] = defaultdict(float)
    for check in executed:
        per_run[check["run_id"]] += _check_s(check)
    per_area: dict[str, float] = defaultdict(float)
    for check in executed:
        per_area[check.get("area") or "unknown"] += _check_s(check)
    return {
        "executions": len(executed),
        "total_h": _hours(total),
        "runs": len(per_run),
        "per_run_median_min": _round((median(per_run.values()) or 0) / 60.0) if per_run else None,
        "per_run_p90_min": _round((quantile(per_run.values(), 0.9) or 0) / 60.0) if per_run else None,
        "commands": rows,
        "dispositions": dict(totals),
        "areas": {area: _hours(s) for area, s in sorted(per_area.items(), key=lambda kv: -kv[1])},
        "cached": sum(1 for c in gate if c.get("outcome") == OUTCOME_CACHED),
        "backfilled_rows": _backfilled(gate),
        "batching": report_batching(data),
    }


def report_batching(data: StatsData) -> dict[str, Any] | None:
    """Gate batching (alloy.gate_batch): decisions by rule, group sizes and
    results, and the gate time saved -- the own gates the grouped landings
    skipped (each landing's estimate: its checks' median landing-gate time)
    minus the group gates actually run (bisects included). None when the
    window has no batching rows."""
    if not (data.gate_decisions or data.gate_landings or data.gate_runs):
        return None
    by_rule: dict[str, dict[str, Any]] = {}
    for row in data.gate_decisions:
        entry = by_rule.setdefault(row["rule"], {"rule": row["rule"], "decisions": 0, "actions": defaultdict(int)})
        entry["decisions"] += 1
        entry["actions"][row["action"]] += 1
    rules = [
        {"rule": e["rule"], "decisions": e["decisions"], "actions": dict(e["actions"])}
        for e in sorted(by_rule.values(), key=lambda e: -e["decisions"])
    ]
    sizes = [int(r["landings"]) for r in data.gate_runs]
    results: dict[str, int] = defaultdict(int)
    for run in data.gate_runs:
        results[run["result"]] += 1
    skipped_s = sum(float(r["est_gate_s"]) for r in data.gate_landings if r.get("est_gate_s") is not None)
    unestimated = sum(1 for r in data.gate_landings if r.get("est_gate_s") is None)
    gate_s = sum(float(r["duration_s"]) for r in data.gate_runs)
    return {
        "decisions": len(data.gate_decisions),
        "rules": rules,
        "groups": len(data.gate_runs),
        "group_size_mean": _round(sum(sizes) / len(sizes)) if sizes else None,
        "group_size_median": median(sizes),
        "group_size_max": max(sizes) if sizes else None,
        "results": dict(results),
        "grouped_landings": len(data.gate_landings),
        "own_gates_skipped_h": _hours(skipped_s),
        "unestimated_landings": unestimated,
        "group_gate_h": _hours(gate_s),
        "saved_h": _hours(skipped_s - gate_s),
    }


# -- stops --------------------------------------------------------------------


def report_stops(data: StatsData) -> dict[str, Any]:
    now = data.now
    events = sorted(data.scheduler_events, key=lambda e: (e.get("at") or "", e.get("id") or 0))
    downtime: dict[str, list[float]] = defaultdict(list)
    gaps = []
    last_end: dict[str, Any] | None = None
    stops = []
    for event in events:
        kind = event.get("event")
        if kind in ("stop", "crash-detected"):
            last_end = event
            detail = _detail(event)
            stops.append(
                {
                    "at": event["at"],
                    "event": kind,
                    "pid": event.get("pid"),
                    "reason": "crash" if kind == "crash-detected" else event.get("reason") or "unknown",
                    "requested_by": detail.get("requested_by"),
                    "trigger": detail.get("trigger"),
                    "source": event.get("source"),
                    "estimated": bool(event.get("estimated")),
                }
            )
        elif kind == "start" and last_end is not None:
            start, end = _parse(event["at"]), _parse(last_end["at"])
            if start and end:
                seconds = max(0.0, (start - end).total_seconds())
                reason = "crash" if last_end["event"] == "crash-detected" else last_end.get("reason") or "unknown"
                downtime[reason].append(seconds)
                gaps.append({"from": last_end["at"], "to": event["at"], "hours": _hours(seconds), "reason": reason})
            last_end = None
    ongoing = None
    if last_end is not None:
        end = _parse(last_end["at"])
        if end is not None:
            seconds = max(0.0, (now - end).total_seconds())
            reason = "crash" if last_end["event"] == "crash-detected" else last_end.get("reason") or "unknown"
            downtime[reason].append(seconds)
            ongoing = {"since": last_end["at"], "hours": _hours(seconds), "reason": reason}
    by_reason = sorted(
        ({"reason": r, "count": len(v), "hours": _hours(sum(v))} for r, v in downtime.items()),
        key=lambda r: -r["hours"],
    )

    idle_kinds: dict[tuple[str, str], float] = defaultdict(float)
    holders: dict[tuple[str, str], float] = defaultdict(float)
    for row in data.idle:
        start = max(_parse(row.get("started_at")) or now, data.since)
        end = _parse(row.get("ended_at")) or now
        seconds = max(0.0, (end - start).total_seconds())
        idle_kinds[(row.get("kind") or "?", row.get("hold_kind") or "?")] += seconds
        if row.get("holder"):
            holders[(row["holder"], row.get("hold_kind") or "?")] += seconds
    return {
        "lifecycle_recorded": data.has_lifecycle,
        "starts": sum(1 for e in events if e.get("event") == "start"),
        "stops": len(stops),
        "downtime_h": _hours(sum(sum(v) for v in downtime.values())),
        "downtime_by_reason": by_reason,
        "gaps": gaps,
        "ongoing": ongoing,
        "stop_events": stops,
        "idle_h": _hours(sum(idle_kinds.values())),
        "idle_by_kind": sorted(
            ({"kind": k, "hold_kind": h, "hours": _hours(s)} for (k, h), s in idle_kinds.items()),
            key=lambda r: -r["hours"],
        ),
        "top_holders": sorted(
            ({"holder": b, "hold_kind": h, "hours": _hours(s)} for (b, h), s in holders.items()),
            key=lambda r: -r["hours"],
        )[:20],
        "backfilled_rows": _backfilled(events) + _backfilled(data.idle),
    }


def _detail(row: dict) -> dict:
    try:
        value = json.loads(row.get("detail_json") or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


# -- models -------------------------------------------------------------------


def report_models(data: StatsData) -> dict[str, Any]:
    calls = [c for c in data.calls if _usable_call(c)]
    derived = derive_outcomes(data.bead_runs or data.runs, calls, data.checks, data.landings)
    groups: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for call in calls:
        model = call.get("model") or call.get("model_alias") or call.get("runner") or "?"
        groups[(call.get("role") or "?", model, call.get("effort") or "")].append(call)
    rows = []
    for (role, model, effort), items in groups.items():
        durations = [float(c.get("duration_s") or 0) for c in items]
        usage = [normalize(_usage(c)) for c in items]
        outcomes = [derived.get(int(c["id"]), (None, None, None)) for c in items]
        bounced = [o[1] for o in outcomes if o[1] is not None]
        rework = [o[2] for o in outcomes if o[2] is not None]
        cost = [u["cost_usd"] for u in usage if u.get("cost_usd") is not None]
        rows.append(
            {
                "role": role,
                "model": model,
                "effort": effort or None,
                "harness": items[0].get("harness"),
                "calls": len(items),
                "failed_calls": sum(1 for c in items if not c.get("ok")),
                "median_s": _round(median(durations)),
                "p90_s": _round(quantile(durations, 0.9)),
                "total_h": _hours(sum(durations)),
                "input_tokens": sum(u.get("input_tokens") or 0 for u in usage),
                "output_tokens": sum(u.get("output_tokens") or 0 for u in usage),
                "cost_usd": round(sum(cost), 4) if cost else None,
                "bounce_known": len(bounced),
                "bounce_rate": _round(sum(bounced) / len(bounced), 3) if bounced else None,
                "rework_known": len(rework),
                "rework_rate": _round(sum(rework) / len(rework), 3) if rework else None,
            }
        )
    rows.sort(key=lambda r: (r["role"], -r["calls"]))
    return {"calls": len(calls), "rows": rows, "effort_recorded": any(c.get("effort") for c in calls)}


def _usage(call: dict) -> dict:
    try:
        value = json.loads(call.get("usage_json") or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


# -- waste --------------------------------------------------------------------


def report_waste(data: StatsData) -> dict[str, Any]:
    now = data.now
    later_iter_agent = sum(float(c.get("duration_s") or 0) for c in data.calls if int(c.get("iteration") or 0) >= 2)
    later_iter_checks = sum(_check_s(c) for c in data.checks if int(c.get("iteration") or 0) >= 2)
    beyond = [r for r in data.runs if int(r.get("iteration") or 0) >= 2]
    cancelled = [r for r in data.runs if r.get("status") == "cancelled"]
    by_bead: dict[str, list[dict]] = defaultdict(list)
    for run in data.runs:
        by_bead[run["bead_id"]].append(run)
    redone = {b: rs for b, rs in by_bead.items() if len(rs) > 1}
    redone_wall = sum(
        _wall_s(r, now) for rs in redone.values() for r in sorted(rs, key=lambda r: r.get("started_at") or "")[:-1]
    )
    cancel_reasons: dict[str, list[float]] = defaultdict(list)
    for run in cancelled:
        cancel_reasons[(run.get("outcome_reason") or "")[:60]].append(_wall_s(run, now))

    # needs-human episodes: from the event to the next resolving event of the run.
    events = sorted(data.events, key=lambda e: e.get("ts") or "")
    episodes = []
    open_by_run: dict[str, dict] = {}
    for event in events:
        run = event.get("run") or event.get("bead")
        if event.get("event") == "needs-human":
            open_by_run[run] = event
        elif event.get("event") in _RESOLVING_EVENTS and run in open_by_run:
            start = open_by_run.pop(run)
            episodes.append((start, event))
    for start in open_by_run.values():
        episodes.append((start, None))
    runs_by_id = {r["run_id"]: r for r in (data.bead_runs or data.runs)}
    landing_events = [e for e in events if e.get("event") in _LANDING_EVENTS]
    causes: dict[str, list[float]] = defaultdict(list)
    resolved = false_alarms = 0
    for start, end in episodes:
        begin = _parse(start.get("ts"))
        finish = _parse(end.get("ts")) if end else now
        seconds = max(0.0, (finish - begin).total_seconds()) if begin and finish else 0.0
        causes[needs_human_cause(start)].append(seconds)
        if end is None:
            continue
        resolved += 1
        if _false_alarm(start, end, landing_events, runs_by_id):
            false_alarms += 1
    cause_rows = sorted(
        (
            {
                "cause": c,
                "count": len(v),
                "parked_h": _hours(sum(v)),
                "median_min": _round((median(v) or 0) / 60.0),
            }
            for c, v in causes.items()
        ),
        key=lambda r: -r["parked_h"],
    )
    return {
        "runs": len(data.runs),
        "runs_beyond_first_iteration": len(beyond),
        "extra_iterations": sum(max(0, int(r.get("iteration") or 0) - 1) for r in data.runs),
        "later_iteration_agent_h": _hours(later_iter_agent),
        "later_iteration_check_h": _hours(later_iter_checks),
        "cancelled_runs": len(cancelled),
        "cancelled_wall_h": _hours(sum(_wall_s(r, now) for r in cancelled)),
        "cancel_reasons": sorted(
            ({"reason": k, "count": len(v), "wall_h": _hours(sum(v))} for k, v in cancel_reasons.items()),
            key=lambda r: -r["wall_h"],
        )[:15],
        "redone_beads": len(redone),
        "redone_wall_h": _hours(redone_wall),
        "needs_human": {
            "episodes": len(episodes),
            "open": sum(1 for _, end in episodes if end is None),
            "parked_h": _hours(sum(sum(v) for v in causes.values())),
            "by_cause": cause_rows,
            "resolved": resolved,
            "false_alarms": false_alarms,
            "false_alarm_rate": _round(false_alarms / resolved, 3) if resolved else None,
            "false_alarm_estimated": True,
        },
    }


def _false_alarm(start: dict, end: dict, landings: list[dict], runs_by_id: dict[str, dict]) -> bool:
    """The stop's bead landed afterwards with no code change by the manager
    (as far as the ledger can tell): its run resumed and ended done, or the
    bead was hand-landed on the run's own commit (or on a commit with no run
    commit to compare, e.g. "already fixed on main")."""
    bead = start.get("bead")
    landed = next((e for e in landings if e.get("bead") == bead and (e.get("ts") or "") >= (end.get("ts") or "")), None)
    if landed is None:
        return False
    if landed.get("event") == "hand-landed":
        run = runs_by_id.get(start.get("run") or "") or {}
        committed = run.get("committed_sha")
        return not committed or committed == "none" or committed == landed.get("commit")
    return end.get("event") == "resumed" and landed.get("run") == start.get("run")


REPORTS = ("time", "checks", "gate", "stops", "models", "waste")


def build(name: str, data: StatsData, **options: Any) -> dict[str, Any]:
    if name == "time":
        body = report_time(data)
    elif name == "checks":
        body = (
            report_rank(data, stage=options.get("stage"))
            if options.get("rank")
            else report_checks(data, limit=options.get("limit", 20), stage=options.get("stage"))
        )
    elif name == "gate":
        body = report_gate(data, limit=options.get("limit", 30))
    elif name == "stops":
        body = report_stops(data)
    elif name == "models":
        body = report_models(data)
    elif name == "waste":
        body = report_waste(data)
    else:
        raise ValueError(f"unknown report {name!r}")
    if options.get("rank"):
        return body
    return {"report": name, "since": data.since_iso, "bead": data.bead, **body}


def resolve_since(value: str | None, now: datetime | None = None) -> datetime:
    return parse_since(value or DEFAULT_SINCE, now=now)


def window_days(data: StatsData) -> float:
    return (data.now - data.since) / timedelta(days=1)
