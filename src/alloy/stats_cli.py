"""Printing for `alloy stats` (the reports are in alloy.stats_command)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from rich.table import Table

from alloy.cli_common import _emit, _fail, console
from alloy.lanes import DEFAULT_LANE, root_lane
from alloy.paths import AlloyPaths
from alloy.stats_command import REPORTS, build, load, resolve_since


def stats_impl(
    name: str,
    repo: Path | None,
    root: Path | None,
    as_json: bool,
    since: str | None,
    bead: str | None,
    **options: Any,
) -> None:
    if name not in REPORTS:
        _fail(f"unknown report {name}")
        return
    try:
        start = resolve_since(since)
    except ValueError as exc:
        _fail(str(exc))
        return
    paths = AlloyPaths.resolve(root, project=repo)
    data = load(paths.alloy_db, paths.root / "events.jsonl", since=start, bead=bead)
    payload = build(name, data, **options)
    lane = root_lane(paths.root)
    if lane != DEFAULT_LANE:
        payload = {**payload, "lane": lane}
    if as_json:
        _emit(payload, True)
        return
    RENDER[("rank" if options.get("rank") else name)](payload)


def _table(title: str, rows: Iterable[dict], columns: list[str], *, width: int = 70) -> None:
    rows = list(rows)
    if not rows:
        console.print(f"[dim]{title}: none[/dim]")
        return
    table = Table(title=title, show_header=True, header_style="bold", title_justify="left")
    for column in columns:
        table.add_column(column, overflow="fold", max_width=width if column in ("command", "reason") else None)
    for row in rows:
        table.add_row(*("" if row.get(c) is None else _cell(row.get(c)) for c in columns))
    console.print(table)


def _cell(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else ""
    if isinstance(value, (list, tuple)):
        return ",".join(str(v) for v in value)
    return str(value)


def _header(payload: dict, extra: str = "") -> None:
    scope = f" bead {payload['bead']}" if payload.get("bead") else ""
    scope += f" lane {payload['lane']}" if payload.get("lane") else ""
    console.print(f"[bold]alloy stats {payload['report']}[/bold] since {payload['since'][:16]}{scope} {extra}")


def _render_time(p: dict) -> None:
    _header(p, f"-- {p['runs']} runs, {p['wall_h']} h run wall")
    if not p["checks_recorded"]:
        console.print("[yellow]no check_runs rows in this window: check time shows up under 'other'[/yellow]")
    _table("wall time by stage", p["stages"], ["stage", "hours"])
    _table(
        "by recipe",
        p["recipes"],
        [
            "recipe",
            "runs",
            "done",
            "cancelled",
            "wall_h",
            "agent_h",
            "check_h",
            "paused_h",
            "landed_beads",
            "landed_median_min",
            "landed_p90_min",
        ],
    )
    landed = p["landed"]
    console.print(f"landed beads: {landed['beads']}, median {landed['median_min']} min, p90 {landed['p90_min']} min")
    if "pipeline" in p:
        pipe = p["pipeline"]
        console.print(
            f"pipeline: {pipe['speculative_runs']} speculative run(s), {pipe['promoted']} moved into the checkout, "
            f"{pipe['aborted']} given back; lane busy {pipe['lane_busy_h']} h, two runs at once {pipe['overlap_h']} h "
            f"(stage hours count each run's own wall time)"
        )
        classes = ", ".join(f"{k} {v}" for k, v in pipe.get("refused", {}).items()) or "none"
        causes = ", ".join(f"{k} {v}" for k, v in pipe.get("given_back", {}).items()) or "none"
        console.print(
            f"pipeline refusals: {classes}; given back before the first check: {causes}; wasted "
            f"{pipe.get('wasted_pre_agent_s', 0)} agent s, ${pipe.get('wasted_pre_cost_usd', 0)} notional; "
            f"hunk reuse {pipe.get('hunk_reuse')}"
        )
        _table(
            "redos after a give-back",
            pipe.get("redos", []),
            [
                "bead",
                "class",
                "run",
                "pre_check_agent_s",
                "pre_check_cost_usd",
                "to_first_check_s",
                "outcome",
                "hunk_reuse",
            ],
        )


def _render_checks(p: dict) -> None:
    _header(
        p, f"-- {p['executed']} executed ({p['total_h']} h), {p['cached']} cached, {p['backfilled_rows']} backfilled"
    )
    cols = ["command", "kind", "runs", "fails", "total_s", "median_s", "p90_s", "estimated"]
    _table("top commands by total time", p["by_total"], cols)
    _table("top commands by median time (>= 2 runs)", p["by_median"], cols)
    _table("by kind", p["kinds"], ["kind", "runs", "total_h", "median_s"])
    reruns = p["reruns"]
    console.print(
        f"identical reruns on an unchanged tree: {reruns['count']} ({reruns['wasted_h']} h); "
        f"check-cache hits {reruns['cache_hits']}"
    )
    _table("top reruns", reruns["top"], ["command", "executions", "wasted_s", "outcomes", "estimated"])
    _table(f"flaky (fail then pass on the same tree): {p['flaky_count']}", p["flaky"], ["command", "outcomes", "runs"])


def _render_rank(p: dict) -> None:
    prior = p["prior"]
    console.print(
        f"[bold]alloy stats checks --rank[/bold] since {p['since'][:16]} -- global p_fail {prior['p_fail_global']},"
        f" prior {prior['pseudo_count']} obs, backfill weight {prior['backfill_weight']}"
    )
    _table(
        "checks ranked by p_fail / cost (failures per minute)",
        p["rows"],
        ["command", "area", "runs", "fails", "p_fail_smoothed", "median_ms", "p90_ms", "ratio", "estimated"],
    )


def _render_gate(p: dict) -> None:
    _header(
        p,
        f"-- {p['executions']} executions in {p['runs']} runs, {p['total_h']} h; per run median "
        f"{p['per_run_median_min']} min, p90 {p['per_run_p90_min']} min",
    )
    _table(
        "landing gate by command (fails = red commands; excused = let through, returned = sent the bead back)",
        p["commands"],
        ["command", "runs", "fails", "excused", "returned", "total_s", "median_s", "p90_s", "share"],
    )
    if p.get("dispositions"):
        console.print(
            "what the gate did with red commands: " + ", ".join(f"{k} {v}" for k, v in p["dispositions"].items())
        )
    if p["areas"]:
        console.print("by change area (h): " + ", ".join(f"{k} {v}" for k, v in p["areas"].items()))
    batching = p.get("batching")
    if batching:
        console.print(
            f"gate batching: {batching['groups']} group gate(s), size mean {batching['group_size_mean']} "
            f"median {batching['group_size_median']} max {batching['group_size_max']}, results {batching['results']}; "
            f"{batching['grouped_landings']} grouped landing(s) skipped ~{batching['own_gates_skipped_h']} h of own "
            f"gates ({batching['unestimated_landings']} without an estimate), group gates took "
            f"{batching['group_gate_h']} h: saved ~{batching['saved_h']} h"
        )
        _table("gate decisions by rule", batching["rules"], ["rule", "decisions", "actions"])


def _render_stops(p: dict) -> None:
    if not p["lifecycle_recorded"]:
        console.print("[yellow]this database has no lifecycle tables yet[/yellow]")
    _header(p, f"-- {p['starts']} starts, {p['stops']} stops, down {p['downtime_h']} h, idle {p['idle_h']} h")
    _table("downtime by reason", p["downtime_by_reason"], ["reason", "count", "hours"])
    if p["ongoing"]:
        console.print(f"down now since {p['ongoing']['since'][:16]} ({p['ongoing']['reason']})")
    _table("stops", p["stop_events"], ["at", "event", "reason", "requested_by", "trigger", "source"])
    _table("idle time by kind", p["idle_by_kind"], ["kind", "hold_kind", "hours"])
    _table("top dispatch holders", p["top_holders"], ["holder", "hold_kind", "hours"])


def _render_models(p: dict) -> None:
    _header(p, f"-- {p['calls']} calls")
    _table(
        "quality per role, model and effort",
        p["rows"],
        [
            "role",
            "model",
            "effort",
            "calls",
            "failed_calls",
            "median_s",
            "p90_s",
            "total_h",
            "cost_usd",
            "bounce_rate",
            "bounce_known",
            "rework_rate",
            "rework_known",
        ],
    )


def _render_waste(p: dict) -> None:
    _header(p, f"-- {p['runs']} runs")
    console.print(
        f"runs past the first iteration: {p['runs_beyond_first_iteration']} ({p['extra_iterations']} extra iterations;"
        f" agent {p['later_iteration_agent_h']} h, checks {p['later_iteration_check_h']} h)"
    )
    console.print(
        f"cancelled runs: {p['cancelled_runs']} ({p['cancelled_wall_h']} h); "
        f"beads run more than once: {p['redone_beads']} ({p['redone_wall_h']} h before the last run)"
    )
    _table("cancel reasons", p["cancel_reasons"], ["reason", "count", "wall_h"])
    nh = p["needs_human"]
    console.print(
        f"needs-human stops: {nh['episodes']} ({nh['open']} open), parked {nh['parked_h']} h; false alarms "
        f"{nh['false_alarms']}/{nh['resolved']} = {nh['false_alarm_rate']} (estimate)"
    )
    _table("needs-human by cause", nh["by_cause"], ["cause", "count", "parked_h", "median_min"])


RENDER = {
    "time": _render_time,
    "checks": _render_checks,
    "rank": _render_rank,
    "gate": _render_gate,
    "stops": _render_stops,
    "models": _render_models,
    "waste": _render_waste,
}
