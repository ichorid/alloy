"""Landing groups by judgement (docs/plans/gate-batching.md, `mode: marked`).

A bead's `alloy_gate` metadata says what happens to the batch landing gate
when it lands, after its own targeted checks are green:

- `here`: the full gate runs now and covers every gate-pending landing since
  the last green gate (a group of one when nothing is pending);
- `defer`: it lands gate-pending and the gate waits;
- `auto` (the default, also for a missing or unknown value): `decide()` looks
  at the ACTUAL diff and a few hints -- deterministic, no model call.

Safety nets win over every mark: the group cap (`max_group`), the last open
bead of an epic, a `gate_always` path and a red batch (alloy.gate_batch), and
on the scheduler's side an empty queue and an explicit request
(`alloy gate request`, before a push or a lane merge).

`BeadGraph` is the bd dependency graph the node and the planner
(alloy.gate_plan) both read: epics, lanes and `blocks` edges.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from alloy import lanes
from alloy.config import CommandSpec, GateBatchSpec

log = logging.getLogger("alloy.gate_policy")

META_GATE_MARK = "alloy_gate"
MARK_HERE, MARK_DEFER, MARK_AUTO = "here", "defer", "auto"
MARKS = (MARK_HERE, MARK_DEFER, MARK_AUTO)

GATE_NOW, DEFER = "gate-now", "defer"
OWN_GATE = "own-gate"
"""Recorded for a gate-now decision with nothing pending: the bead's own
landing gate runs in its run (a group of one), red stays in its loop."""

CLOSED = "closed"


def mark_of(metadata: dict[str, Any] | None) -> str:
    value = str((metadata or {}).get(META_GATE_MARK) or "").strip().lower()
    return value if value in MARKS else MARK_AUTO


# -- the diff ----------------------------------------------------------------------


def package_of(path: str, roots: Sequence[str]) -> str:
    """`packages/client/lib/x.dart` -> `packages/client`; `scripts/a.sh` ->
    `scripts`; a top-level file -> `.`."""
    parts = path.strip().lstrip("/").split("/")
    if len(parts) == 1:
        return "."
    if parts[0] in roots and len(parts) > 2:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def _matching(paths: Iterable[str], globs: Iterable[str]) -> tuple[str, ...]:
    from alloy.recipes.landing_gate import path_matches

    globs = tuple(globs)
    return tuple(sorted({p for p in paths for g in globs if path_matches(p, g)}))


@dataclass(frozen=True)
class DiffShape:
    files: int
    packages: tuple[str, ...]
    foundation: tuple[str, ...] = ()
    wire: tuple[str, ...] = ()
    estimated: bool = False
    """From the paths a bead's text names (the planner), not from a diff."""

    def describe(self) -> str:
        how = "named in the bead text" if self.estimated else "in the diff"
        pkgs = ", ".join(self.packages[:3]) + (" ..." if len(self.packages) > 3 else "")
        return f"{self.files} file(s) {how}, {len(self.packages)} package(s) ({pkgs or '-'})"


def shape(spec: GateBatchSpec, paths: Iterable[str], *, estimated: bool = False) -> DiffShape:
    """Size, packages, foundation and wire paths of a change; `neutral_paths`
    (docs) count for none of them."""
    paths = sorted({p.strip().lstrip("/") for p in paths if p and p.strip()})
    neutral = set(_matching(paths, spec.neutral_paths))
    sized = [p for p in paths if p not in neutral]
    return DiffShape(
        files=len(sized),
        packages=tuple(sorted({package_of(p, spec.package_roots) for p in sized})),
        foundation=_matching(paths, spec.foundation_paths),
        wire=_matching(paths, spec.wire_paths),
        estimated=estimated,
    )


def p_fail(recipe, roots: Sequence[Path], selected: Sequence[CommandSpec], changed: Iterable[str]) -> float | None:
    """The chance that this diff's landing gate is red, from the landing-gate
    ranking (`landing_gate_order: {ranking: ...}`, per command and change
    area): 1 - prod(1 - p_fail). None without a usable ranking."""
    from alloy.recipes.gate_order import _stats, bucket_of, load_ranking

    spec = getattr(recipe, "landing_gate_order", None)
    if spec is None or not selected:
        return None
    data, _why = load_ranking(spec, roots)
    if data is None:
        return None
    areas = data.get("areas") or {}
    bucket = bucket_of(areas, changed) if isinstance(areas, dict) else "other"
    green = 1.0
    for check in selected:
        stats = _stats(data, check.cmd, bucket)
        if stats is None:
            return None
        green *= 1.0 - min(max(stats["p_fail"], 0.0), 1.0)
    return 1.0 - green


def estimated_gate_seconds(store, commands: Iterable[str], *, sample: int = 50) -> float | None:
    """What this landing's own gate would have cost: the sum of each
    command's median landing-gate duration (executed runs only). None when a
    command has no history."""
    from alloy.check_stats import OUTCOME_CACHED, STAGE_GATE

    total = 0.0
    try:
        with store.connect() as conn:
            for command in commands:
                rows = conn.execute(
                    "SELECT duration_ms FROM check_runs WHERE command = ? AND stage = ? AND duration_ms IS NOT NULL"
                    " AND outcome != ? ORDER BY id DESC LIMIT ?",
                    (command, STAGE_GATE, OUTCOME_CACHED, sample),
                ).fetchall()
                values = sorted(float(r[0]) for r in rows)
                if not values:
                    return None
                total += values[len(values) // 2] / 1000.0
    except Exception:
        log.debug("no check history for the gate estimate", exc_info=True)
        return None
    return total


# -- the bead graph ----------------------------------------------------------------


def _dep_type(dep: dict[str, Any]) -> str:
    return str(dep.get("type") or dep.get("dependency_type") or "blocks")


def _dep_target(dep: dict[str, Any]) -> str:
    return str(dep.get("depends_on_id") or dep.get("id") or "")


@dataclass
class BeadGraph:
    """Rows of one `bd list --all` (the bd JSON shape) as a graph."""

    rows: dict[str, dict[str, Any]]
    _dependents: dict[str, set[str]] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        for bead_id in self.rows:
            for blocker in self.blockers(bead_id):
                self._dependents.setdefault(blocker, set()).add(bead_id)

    @classmethod
    def load(cls, beads) -> "BeadGraph":
        return cls({str(r.get("id")): r for r in beads.all_rows() if r.get("id")})

    def is_open(self, bead_id: str) -> bool:
        row = self.rows.get(bead_id)
        return row is not None and row.get("status") != CLOSED

    def is_epic(self, bead_id: str) -> bool:
        return (self.rows.get(bead_id) or {}).get("issue_type") == "epic"

    def parent(self, bead_id: str) -> str | None:
        row = self.rows.get(bead_id) or {}
        if row.get("parent"):
            return str(row["parent"])
        for dep in row.get("dependencies") or []:
            if isinstance(dep, dict) and _dep_type(dep) == "parent-child":
                return _dep_target(dep) or None
        return None

    def epic(self, bead_id: str, *, max_depth: int = 4) -> str | None:
        current = bead_id
        for _ in range(max_depth):
            parent = self.parent(current)
            if not parent:
                return None
            if self.is_epic(parent):
                return parent
            current = parent
        return None

    def lane(self, bead_id: str) -> str:
        return lanes.lane_of_labels((self.rows.get(bead_id) or {}).get("labels") or [])

    def blockers(self, bead_id: str) -> list[str]:
        """The beads `bead_id` depends on (`blocks` edges)."""
        row = self.rows.get(bead_id) or {}
        deps = [d for d in row.get("dependencies") or [] if isinstance(d, dict)]
        out = [_dep_target(d) for d in deps if _dep_type(d) == "blocks"]
        out += [str(b) for b in row.get("blocked_by") or []]
        return sorted({b for b in out if b and b != bead_id})

    def dependents(self, bead_id: str) -> list[str]:
        return sorted(self._dependents.get(bead_id, ()))

    def siblings_in_chain(self, bead_id: str, other: str) -> bool:
        """`other` is in the same epic and the same lane as `bead_id`."""
        epic = self.epic(bead_id)
        return epic is not None and self.epic(other) == epic and self.lane(other) == self.lane(bead_id)

    def open_epic_members(self, epic: str) -> list[str]:
        return sorted(
            bead_id
            for bead_id in self.rows
            if self.is_open(bead_id) and not self.is_epic(bead_id) and self.epic(bead_id) == epic
        )


@dataclass(frozen=True)
class Place:
    """Where a landing bead sits in its epic's dependency graph."""

    epic: str | None = None
    has_next: bool = False
    """An open bead of the same epic and lane depends on it (a chain goes on)."""
    after_pending: bool = False
    """It depends on a gate-pending landing of the same epic (a chain ends here)."""
    epic_completing: bool = False
    """No other open bead is left in its epic."""
    note: str = ""


def place_of(graph: BeadGraph | None, bead_id: str, pending_beads: Iterable[str]) -> Place:
    if graph is None or bead_id not in graph.rows:
        return Place(note="bead graph unreadable" if graph is None else "bead not in the graph")
    epic = graph.epic(bead_id)
    if epic is None:
        return Place()
    nexts = [d for d in graph.dependents(bead_id) if graph.is_open(d) and graph.siblings_in_chain(bead_id, d)]
    pending = set(pending_beads)
    after = any(b in pending and graph.siblings_in_chain(bead_id, b) for b in graph.blockers(bead_id))
    others = [b for b in graph.open_epic_members(epic) if b != bead_id]
    return Place(epic=epic, has_next=bool(nexts), after_pending=after, epic_completing=not others)


# -- the decision ------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    action: str
    rule: str
    reason: str

    @property
    def gate_now(self) -> bool:
        return self.action == GATE_NOW


def _now(rule: str, reason: str) -> Decision:
    return Decision(GATE_NOW, rule, reason)


def _defer(rule: str, reason: str) -> Decision:
    return Decision(DEFER, rule, reason)


def decide(
    spec: GateBatchSpec,
    *,
    mark: str,
    diff: DiffShape,
    complexity: str | None,
    p_fail: float | None,
    pending: int,
    chain_pending: int,
    place: Place,
) -> Decision:
    """Gate now or defer, for a landing whose own checks are green.

    `pending`: open landings of the group before this one; `chain_pending`:
    those in this bead's epic. Rules in order -- the first that applies wins
    (the table in docs/plans/gate-batching.md): safety nets, the mark, the
    diff's shape, the epic chain, then small-or-not."""
    return (
        _safety_nets(spec, pending, place)
        or _marked(mark)
        or _shape_rules(spec, diff, p_fail)
        or _chain_rules(spec, chain_pending, place)
        or _size_rule(spec, diff, complexity)
    )


def _safety_nets(spec: GateBatchSpec, pending: int, place: Place) -> Decision | None:
    size = pending + 1
    if size >= spec.max_group:
        return _now("cap", f"group of {size} reaches max_group {spec.max_group}")
    if place.epic_completing:
        return _now("epic-complete", f"last open bead of epic {place.epic}")
    return None


def _marked(mark: str) -> Decision | None:
    if mark == MARK_HERE:
        return _now("marked-here", "alloy_gate=here")
    if mark == MARK_DEFER:
        return _defer("marked-defer", "alloy_gate=defer")
    return None


def _shape_rules(spec: GateBatchSpec, diff: DiffShape, p_fail: float | None) -> Decision | None:
    if diff.foundation:
        return _now("foundation", f"touches foundation paths ({', '.join(diff.foundation[:3])})")
    if diff.wire:
        return _now("wire", f"changes the public wire/schema ({', '.join(diff.wire[:3])})")
    if len(diff.packages) > spec.max_packages:
        return _now("wide", f"{len(diff.packages)} packages > max_packages {spec.max_packages}")
    if diff.files > spec.max_files:
        return _now("wide", f"{diff.files} files > max_files {spec.max_files}")
    if p_fail is not None and p_fail >= spec.p_fail_high:
        return _now("p-fail", f"ranked p_fail {p_fail:.2f} >= p_fail_high {spec.p_fail_high:g}")
    return None


def _chain_rules(spec: GateBatchSpec, chain_pending: int, place: Place) -> Decision | None:
    if place.has_next:
        if chain_pending + 1 >= spec.chain_cap:
            return _now("chain-cap", f"chain of {chain_pending + 1} in epic {place.epic} reaches chain_cap")
        return _defer("chain", f"an open bead of epic {place.epic} depends on it")
    if place.after_pending:
        return _now("chain-end", f"ends a deferred chain in epic {place.epic}")
    return None


def _size_rule(spec: GateBatchSpec, diff: DiffShape, complexity: str | None) -> Decision:
    if diff.files <= spec.small_files and len(diff.packages) <= 1 and (complexity or "") in spec.defer_complexity:
        return _defer("small", f"small: {diff.describe()}, complexity {complexity}")
    return _now("default", f"not small enough to defer: {diff.describe()}, complexity {complexity or 'unknown'}")
