"""Lanes: several schedulers on one Beads database, each with its own beads.

A bead belongs to the lane its `lane:<name>` label names; a bead with no such
label belongs to the default lane, `main`. A scheduler serves exactly one lane
(`alloy start --lane <name>`, else `$ALLOY_LANE`, else the lane its `--root`
last ran with, else `main`), so two schedulers started from two checkouts of
one project, each with its own `--root`, never pick the same bead: `main`
dispatches only beads without any `lane:*` label, `client` only beads labelled
`lane:client`.

Everything a scheduler holds dispatch on (a review-ready bead, an epic
sibling's run, a parked run) is looked up within its own lane only, and a bug
Alloy files for a run carries the run's lane label (see `with_lane`).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

LANE_LABEL_PREFIX = "lane:"
DEFAULT_LANE = "main"
ENV_LANE = "ALLOY_LANE"
_LANE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class LaneError(ValueError):
    pass


def normalize(name: str | None) -> str:
    """A valid lane name (`main` for None/empty); raises LaneError otherwise."""
    text = (name or "").strip()
    if text.startswith(LANE_LABEL_PREFIX):
        text = text[len(LANE_LABEL_PREFIX) :]
    if not text:
        return DEFAULT_LANE
    if not _LANE_NAME.match(text):
        raise LaneError(f"invalid lane name {name!r}: letters, digits, '.', '_' and '-' only")
    return text


def label_for(lane: str) -> str | None:
    """The label that puts a bead in `lane`; None for the default lane."""
    lane = normalize(lane)
    return None if lane == DEFAULT_LANE else f"{LANE_LABEL_PREFIX}{lane}"


def lane_of_labels(labels: Iterable[str] | None) -> str:
    """The lane a bead with these labels belongs to. Several lane labels is a
    labelling mistake; the alphabetically first one wins, deterministically."""
    names = sorted(
        str(label)[len(LANE_LABEL_PREFIX) :]
        for label in labels or ()
        if str(label).startswith(LANE_LABEL_PREFIX) and len(str(label)) > len(LANE_LABEL_PREFIX)
    )
    return names[0] if names else DEFAULT_LANE


def lane_of(bead: Any) -> str:
    """The lane of a `Bead` (or a raw bd row dict)."""
    labels = bead.get("labels") if isinstance(bead, dict) else getattr(bead, "labels", None)
    return lane_of_labels(labels)


def in_lane(bead: Any, lane: str | None) -> bool:
    """True when `bead` belongs to `lane`; `lane=None` means every lane."""
    return lane is None or lane_of(bead) == lane


def with_lane(labels: list[str], parent: Any) -> list[str]:
    """`labels` plus the parent's lane label, so a bead Alloy files while
    running `parent` (a bug, a follow-up) is dispatched by the same lane."""
    label = label_for(lane_of(parent))
    if label is None or label in labels:
        return list(labels)
    return [*labels, label]


# -- the lane a --root serves ---------------------------------------------------


def recorded_lane(root: Path) -> str | None:
    """The lane the scheduler of this state directory last ran with
    (`scheduler.json`), or None when it never recorded one."""
    data = _session_file(root)
    value = data.get("lane") if data else None
    if not value:
        return None
    try:
        return normalize(str(value))
    except LaneError:
        return None


def recorded_repo(root: Path) -> Path | None:
    """The repository the scheduler of this state directory last served."""
    data = _session_file(root)
    value = data.get("repo") if data else None
    return Path(str(value)) if value else None


def resolve(explicit: str | None, root: Path | None, *, environ: dict[str, str] | None = None) -> str:
    """The lane to serve: `explicit` (`--lane`), else `$ALLOY_LANE`, else the
    lane `root` last ran with, else `main`."""
    if explicit:
        return normalize(explicit)
    env = os.environ if environ is None else environ
    if env.get(ENV_LANE):
        return normalize(env[ENV_LANE])
    if root is not None:
        recorded = recorded_lane(root)
        if recorded:
            return recorded
    return DEFAULT_LANE


def root_lane(root: Path) -> str:
    """The lane a state directory serves, for read-only commands (status,
    reconcile, monitor): what its scheduler recorded, else `main`. Unlike
    `resolve`, `$ALLOY_LANE` is not consulted: it describes the caller's
    shell, not the directory being read."""
    return recorded_lane(root) or DEFAULT_LANE


def _session_file(root: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((Path(root) / "scheduler.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
