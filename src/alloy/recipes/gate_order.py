"""Landing-gate check order: expected value of failing early.

The landing gate stops at its first red check, so a check that is likely to
fail and cheap to run should go first: every minute spent on a green check
ahead of the red one is wasted (the tree changes, the gate runs again). With
`landing_gate_order: {ranking: <file>}` the selected checks are ordered by
the project's ranking file, highest `p_fail / cost` first; nothing is ever
skipped, only reordered.

The ranking file (version 1) is written by a project script from its run
history:

    {
      "version": 1,
      "generated_at": "2026-12-06T12:00:00+00:00",
      "areas": {"client": ["packages/client/**"], "server": ["packages/server/**"]},
      "commands": {
        "<cmd>": {"by_area": {"*": {"p_fail": 0.1, "cost_s": 300},
                              "client+server": {"p_fail": 0.2, "cost_s": 320}}}
      },
      "constraints": [{"before": "<cmd>", "after": "<cmd>", "why": "..."}]
    }

The diff's bucket is the sorted names of the areas whose globs a changed path
matches, joined by `+` ("other" when none). A command's stats come from its
bucket, else from `*`. `constraints` are real dependencies (code generation,
a shared resource): `before` always runs ahead of `after` when both are
selected; a check that is the last one holding back a successor is ranked by
the pair's combined ratio when that is higher. Ties keep recipe order.

Fallback to recipe order, with the reason in the gate log: no ranking
configured, the file missing, unreadable, of another version, older than
`max_age_days`, or without stats for a selected command.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from alloy.config import CommandSpec, GateOrderSpec

RANKING_VERSION = 1
MIN_COST_S = 1.0


@dataclass(frozen=True)
class GateOrder:
    checks: list[CommandSpec]
    lines: list[str]
    """One line per check in run order: its stats and ratio, for the gate log."""
    fallback: str | None = None
    """Why recipe order was kept; None when the ranking decided."""
    bucket: str = ""

    def report(self) -> str:
        head = (
            f"landing gate order: recipe order ({self.fallback})"
            if self.fallback
            else f"landing gate order: ranked by p_fail/cost for the {self.bucket!r} diff"
        )
        return "\n".join([head, *self.lines])


def bucket_of(areas: dict[str, Sequence[str]], changed_paths: Iterable[str]) -> str:
    from alloy.recipes.landing_gate import path_matches

    paths = list(changed_paths)
    hit = sorted(name for name, globs in areas.items() if any(path_matches(p, g) for p in paths for g in globs))
    return "+".join(hit) or "other"


def load_ranking(
    spec: GateOrderSpec | None, roots: Sequence[Path], now: datetime | None = None
) -> tuple[dict | None, str]:
    """The ranking mapping, or None and why it cannot be used."""
    if spec is None:
        return None, "no landing_gate_order configured"
    path = next((root / spec.ranking for root in roots if (root / spec.ranking).is_file()), None)
    if path is None:
        return None, f"ranking file {spec.ranking} not found"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"ranking file {spec.ranking} unreadable: {exc}"
    if not isinstance(data, dict) or data.get("version") != RANKING_VERSION:
        return None, f"ranking file {spec.ranking} is not version {RANKING_VERSION}"
    try:
        generated = datetime.fromisoformat(str(data["generated_at"]))
    except (KeyError, ValueError):
        return None, f"ranking file {spec.ranking} has no valid generated_at"
    if generated.tzinfo is None:
        generated = generated.replace(tzinfo=timezone.utc)
    age_days = ((now or datetime.now(timezone.utc)) - generated).total_seconds() / 86400
    if age_days > spec.max_age_days:
        return None, f"ranking file {spec.ranking} is stale ({age_days:.0f} days > {spec.max_age_days:g})"
    return data, ""


def _stats(data: dict, command: str, bucket: str) -> dict[str, Any] | None:
    entry = (data.get("commands") or {}).get(command)
    if not isinstance(entry, dict):
        return None
    by_area = entry.get("by_area") or {}
    stats = by_area.get(bucket) or by_area.get("*")
    if not isinstance(stats, dict):
        return None
    try:
        p_fail = float(stats["p_fail"])
        cost = max(float(stats["cost_s"]), MIN_COST_S)
    except (KeyError, TypeError, ValueError):
        return None
    return {
        **stats,
        "p_fail": p_fail,
        "cost_s": cost,
        "ratio": p_fail / cost,
        "from": bucket if bucket in by_area else "*",
    }


def _priority(command: str, stats: dict[str, dict[str, Any]], before: dict[str, set[str]], placed: set[str]) -> float:
    """`command`'s ratio, or -- when it is the last thing holding back a
    successor -- the ratio of the two run back to back, if that is higher
    (the chain rule for precedence: a cheap code-generation gate in front of
    a likely-red suite moves up with the suite instead of blocking it)."""
    own = stats[command]
    best = own["ratio"]
    for successor, needs in before.items():
        if successor in placed or command not in needs or needs - placed - {command}:
            continue
        nxt = stats[successor]
        p_either = 1 - (1 - own["p_fail"]) * (1 - nxt["p_fail"])
        best = max(best, p_either / (own["cost_s"] + nxt["cost_s"]))
    return best


def _recipe_order(checks: Sequence[CommandSpec], why: str) -> GateOrder:
    return GateOrder(list(checks), [f"  {i}. `{c.cmd}`" for i, c in enumerate(checks, 1)], fallback=why)


def order_checks(
    checks: Sequence[CommandSpec], changed_paths: Iterable[str], data: dict | None, why_not: str = ""
) -> GateOrder:
    """`checks` (the gate's selection, recipe order) reordered by `data`."""
    checks = list(checks)
    if data is None:
        return _recipe_order(checks, why_not or "no ranking")
    if len(checks) < 2:
        return _recipe_order(checks, "fewer than two checks")
    areas = data.get("areas") or {}
    bucket = bucket_of(areas, changed_paths) if isinstance(areas, dict) else "other"
    stats: dict[str, dict[str, Any]] = {}
    for spec in checks:
        found = _stats(data, spec.cmd, bucket)
        if found is None:
            return _recipe_order(checks, f"no stats for `{spec.cmd}` in the ranking")
        stats[spec.cmd] = found
    selected = {spec.cmd for spec in checks}
    before: dict[str, set[str]] = {spec.cmd: set() for spec in checks}
    for rule in data.get("constraints") or []:
        if isinstance(rule, dict) and rule.get("before") in selected and rule.get("after") in selected:
            before[rule["after"]].add(rule["before"])
    position = {spec.cmd: index for index, spec in enumerate(checks)}
    ordered: list[CommandSpec] = []
    remaining = list(checks)
    while remaining:
        placed = {spec.cmd for spec in ordered}
        ready = [spec for spec in remaining if before[spec.cmd] <= placed]
        if not ready:  # a cycle: keep the rest in recipe order
            return _recipe_order(checks, "the ranking's constraints form a cycle")
        best = max(ready, key=lambda spec: (_priority(spec.cmd, stats, before, placed), -position[spec.cmd]))
        ordered.append(best)
        remaining.remove(best)
    lines = []
    for index, spec in enumerate(ordered, 1):
        s = stats[spec.cmd]
        after = f", after {', '.join(sorted(before[spec.cmd]))}" if before[spec.cmd] else ""
        lines.append(
            f"  {index}. `{spec.cmd}` p_fail={s['p_fail']:.3f} cost={s['cost_s']:.0f}s "
            f"ratio={s['ratio'] * 3600:.3f}/h (stats: {s['from']}{', n=' + str(s['n']) if 'n' in s else ''}{after})"
        )
    return GateOrder(ordered, lines, bucket=bucket)
