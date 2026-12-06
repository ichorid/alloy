"""`alloy gate plan`: propose landing groups for the open beads (read-only).

The manager-side half of `gate_batching: {mode: marked}`
(docs/plans/gate-batching.md). It walks the open Alloy beads of one bd
database and proposes `alloy_gate` marks:

- chains: `blocks` edges between open beads of one epic and one lane, as
  linear runs of at most `chain_cap` -- every bead `defer` but the last, `here`;
- small-fix runs: ready beads whose text names a small change in one package
  (at most `small_files` paths, no foundation path) and whose complexity is
  in `defer_complexity`, per lane and package, at most `max_group` -- the
  last one (in queue order) `here`;
- singletons: a bead whose text names a foundation or wire path, or a wide
  change, gets `here`;
- everything else stays `auto`: the scheduler decides at landing time from
  the actual diff.

No diff exists before a bead runs, so sizes are ESTIMATED from the paths the
bead's title, description, design and acceptance text name (a token with a
`/` that exists in the repository or ends in a file extension). The plan says
so. `--apply` writes only the `alloy_gate` metadata of the `here`/`defer`
beads; it never touches anything else.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from alloy import gate_policy as gp
from alloy.beads import MANUAL_LABELS, META_MANUAL, META_RECIPE, metadata_flag
from alloy.config import GateBatchSpec

_TOKEN = re.compile(r"[\w.*/@-]*/[\w.*/@-]+")
_EXTENSION = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}$")
CHAIN, SMALL, SINGLETON, AUTO = "chain", "small-run", "here", "auto"


def named_paths(text: str, repo: Path | None) -> list[str]:
    """Repository paths a bead's text names: a token with a `/` whose first
    directory exists at the repository root (without a repo: one that ends in
    a file extension). URLs, `a/b` prose and package-relative paths such as
    `lib/x.dart` are left out -- the estimate errs small, the landing-time
    decision reads the real diff."""
    found: set[str] = set()
    for raw in _TOKEN.findall(text or ""):
        token = raw.strip(".,;:()[]`'\"").lstrip("./").rstrip("/")
        if not token or "//" in raw or "/" not in token:
            continue
        top = token.split("/", 1)[0]
        if (repo is not None and top and "*" not in top and (repo / top).is_dir()) or (
            repo is None and _EXTENSION.search(token)
        ):
            found.add(token)
    return sorted(found)


@dataclass
class PlannedBead:
    id: str
    title: str
    lane: str
    epic: str | None
    priority: int
    complexity: str | None
    shape: gp.DiffShape | None
    current: str
    mark: str = gp.MARK_AUTO
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "lane": self.lane,
            "epic": self.epic,
            "mark": self.mark,
            "current": self.current,
            "reason": self.reason,
            "complexity": self.complexity,
            "estimate": self.shape.describe() if self.shape else None,
        }


@dataclass
class Group:
    kind: str
    lane: str
    key: str
    beads: list[PlannedBead] = field(default_factory=list)
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "lane": self.lane,
            "key": self.key,
            "reason": self.reason,
            "beads": [b.as_dict() for b in self.beads],
        }


def _candidate(graph: gp.BeadGraph, row: dict[str, Any], lane: str | None) -> bool:
    meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    bead_id = str(row.get("id"))
    return (
        graph.is_open(bead_id)
        and not graph.is_epic(bead_id)
        and bool(meta.get(META_RECIPE))
        and not metadata_flag(meta, META_MANUAL)
        and not MANUAL_LABELS.intersection(row.get("labels") or [])
        and (lane is None or graph.lane(bead_id) == lane)
    )


def _planned(graph: gp.BeadGraph, row: dict[str, Any], spec: GateBatchSpec, repo: Path | None) -> PlannedBead:
    meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    bead_id = str(row["id"])
    text = "\n".join(str(row.get(k) or "") for k in ("title", "description", "design", "acceptance_criteria"))
    estimate = gp.shape(spec, named_paths(text, repo), estimated=True)
    complexity = meta.get("alloy_complexity") or meta.get("alloy_complexity_estimated")
    return PlannedBead(
        id=bead_id,
        title=str(row.get("title") or ""),
        lane=graph.lane(bead_id),
        epic=graph.epic(bead_id),
        priority=int(row.get("priority") if row.get("priority") is not None else 2),
        complexity=str(complexity) if complexity else None,
        shape=estimate if estimate.files else None,
        current=gp.mark_of(meta),
    )


def _singleton_reason(spec: GateBatchSpec, bead: PlannedBead) -> str | None:
    if bead.shape is None:
        return None
    decision = gp._shape_rules(spec, bead.shape, None)
    return f"{decision.rule}: {decision.reason}" if decision is not None else None


def _is_small(spec: GateBatchSpec, bead: PlannedBead) -> bool:
    s = bead.shape
    return (
        s is not None
        and s.files <= spec.small_files
        and len(s.packages) <= 1
        and not s.foundation
        and not s.wire
        and (bead.complexity or "") in spec.defer_complexity
    )


def _chains(graph: gp.BeadGraph, pool: dict[str, PlannedBead], spec: GateBatchSpec) -> list[Group]:
    """Linear `blocks` runs inside one epic and one lane, split at chain_cap."""

    def linked(a: str, b: str) -> bool:
        return pool[a].epic is not None and pool[a].epic == pool[b].epic and pool[a].lane == pool[b].lane

    preds = {i: [b for b in graph.blockers(i) if b in pool and linked(i, b)] for i in pool}
    succs = {i: [d for d in graph.dependents(i) if d in pool and linked(i, d)] for i in pool}
    groups: list[Group] = []
    seen: set[str] = set()
    for start in sorted(pool, key=lambda i: (pool[i].priority, i)):
        if start in seen or not succs[start]:
            continue
        if len(preds[start]) == 1 and len(succs[preds[start][0]]) == 1:
            continue  # not the head of its run
        run = [start]
        while len(succs[run[-1]]) == 1 and len(preds[succs[run[-1]][0]]) == 1 and succs[run[-1]][0] not in seen:
            run.append(succs[run[-1]][0])
        if len(run) < 2:
            continue
        seen.update(run)
        for offset in range(0, len(run), spec.chain_cap):
            part = [pool[i] for i in run[offset : offset + spec.chain_cap]]
            if len(part) < 2:
                continue
            group = Group(CHAIN, part[0].lane, part[0].epic or "-")
            group.reason = (
                f"dependency chain in epic {part[0].epic} ({len(part)} of {len(run)}, chain_cap {spec.chain_cap})"
            )
            for bead in part[:-1]:
                bead.mark, bead.reason = gp.MARK_DEFER, "chain: the next bead of the chain depends on it"
            part[-1].mark, part[-1].reason = gp.MARK_HERE, "chain end: the gate covers the chain"
            group.beads = part
            groups.append(group)
    return groups


def _small_runs(
    graph: gp.BeadGraph, rest: dict[str, PlannedBead], chained: set[str], spec: GateBatchSpec
) -> list[Group]:
    """Ready small fixes per lane and package, at most max_group; the last in queue order gates."""
    groups: list[Group] = []
    small: dict[tuple[str, str], list[PlannedBead]] = {}
    for bead in sorted(rest.values(), key=lambda b: (b.priority, b.id)):
        ready = all(not graph.is_open(b) for b in graph.blockers(bead.id))
        if bead.id in chained or not ready or not _is_small(spec, bead):
            continue
        small.setdefault((bead.lane, bead.shape.packages[0] if bead.shape.packages else "."), []).append(bead)
    for (lane_name, package), beads in sorted(small.items()):
        for offset in range(0, len(beads), spec.max_group):
            part = beads[offset : offset + spec.max_group]
            if len(part) < 2:
                continue
            for bead in part[:-1]:
                bead.mark, bead.reason = gp.MARK_DEFER, f"small fix in {package}"
            part[-1].mark, part[-1].reason = gp.MARK_HERE, f"last small fix of the run in {package} (queue order)"
            reason = f"run of {len(part)} small ready fixes in {package} (max_group {spec.max_group})"
            groups.append(Group(SMALL, lane_name, package, part, reason))
    return groups


def plan(graph: gp.BeadGraph, spec: GateBatchSpec, *, repo: Path | None, lane: str | None = None) -> dict[str, Any]:
    pool = {str(r["id"]): _planned(graph, r, spec, repo) for r in graph.rows.values() if _candidate(graph, r, lane)}
    groups: list[Group] = []
    for bead in sorted(pool.values(), key=lambda b: (b.priority, b.id)):
        why = _singleton_reason(spec, bead)
        if why:
            bead.mark, bead.reason = gp.MARK_HERE, why
            groups.append(Group(SINGLETON, bead.lane, bead.id, [bead], why))
    rest = {i: b for i, b in pool.items() if b.mark == gp.MARK_AUTO}
    chains = _chains(graph, rest, spec)
    groups += chains
    chained = {b.id for g in chains for b in g.beads}
    groups += _small_runs(graph, rest, chained, spec)
    for bead in pool.values():
        if bead.mark == gp.MARK_AUTO and not bead.reason:
            bead.reason = (
                "no code paths named in the bead text: decided at landing from the diff"
                if bead.shape is None
                else f"{bead.shape.describe()}: decided at landing from the diff"
            )
    auto = sorted((b for b in pool.values() if b.mark == gp.MARK_AUTO), key=lambda b: (b.priority, b.id))
    return {
        "lane": lane,
        "beads": len(pool),
        "estimated": True,
        "groups": [g.as_dict() for g in groups],
        "auto": [b.as_dict() for b in auto],
        "_objects": {"groups": groups, "auto": auto},
    }


def apply(beads, result: dict[str, Any]) -> list[tuple[str, str]]:
    """Write `alloy_gate` for every planned here/defer bead whose mark
    differs. Returns (bead, mark) for each write."""
    written = []
    for group in result["_objects"]["groups"]:
        for bead in group.beads:
            if bead.mark in (gp.MARK_HERE, gp.MARK_DEFER) and bead.current != bead.mark:
                beads.set_metadata(bead.id, {gp.META_GATE_MARK: bead.mark})
                written.append((bead.id, bead.mark))
    return written


def render(result: dict[str, Any], *, limit_auto: int = 15) -> list[str]:
    lines = [
        f"gate plan (lane {result['lane'] or 'all'}): {result['beads']} open Alloy bead(s); sizes ESTIMATED from the "
        "paths each bead's text names (no diff exists yet)"
    ]
    for group in result["_objects"]["groups"]:
        lines.append(f"{group.kind:<9} [{group.lane}] {group.key}: {group.reason}")
        for bead in group.beads:
            est = f" [{bead.shape.describe()}]" if bead.shape else ""
            lines.append(f"    {bead.mark:<5} {bead.id}  {bead.title[:60]}{est}")
            lines.append(f"          {bead.reason}")
    auto = result["_objects"]["auto"]
    lines.append(f"auto      {len(auto)} bead(s) left to the landing-time policy:")
    for bead in auto[:limit_auto]:
        lines.append(f"    auto  {bead.id}  {bead.title[:60]} -- {bead.reason}")
    if len(auto) > limit_auto:
        lines.append(f"    ... {len(auto) - limit_auto} more (--json for all)")
    return lines
