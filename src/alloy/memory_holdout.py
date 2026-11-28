"""The memory holdout arm (memory-lifecycle P2.4).

``memory.holdout_percent`` puts that share of beads in the control arm
(``holdout``): with ``memory.retrieval`` on they run exactly as with it off --
the legacy memory block, no retrieved block. The rest are ``treated``.

The arm is a pure function of the bead id: ``holdout_bucket`` hashes the bead
id with a fixed seed under a numbered algorithm (``HOLDOUT_HASH_VERSION``)
into 0..99, and a bead whose bucket is below the percent is held out. Raising
the percent only moves beads into the holdout. The seed or the algorithm may
change only under a new version number; version 1 is pinned by tests.

``assign_run_arm`` runs once at run start (``initial_state`` of both graphs,
through ``alloy.memory_retrieval.run_retrieval``) and writes the arm on the run
row. The row's arm wins over the hash from then on: a resume keeps the row, a
reroute or a remediation child starts a row that inherits the bead's (or the
parent's) arm (``Store.create_run``), and ``Store.set_run_arm`` is write-once
-- so a later change of the percent never moves a bead between arms. With the
percent 0, or retrieval off, no arm is assigned (``unknown``).
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any

from alloy.store import ARM_HOLDOUT, ARM_TREATED

if TYPE_CHECKING:
    from alloy.config import MemorySpec

HOLDOUT_HASH_VERSION = 1
_SEEDS = {1: "alloy-memory-holdout:v1"}
"""Per hash version, the seed prefixed to the bead id. Never edit an entry."""


def holdout_bucket(bead_id: str, *, version: int = HOLDOUT_HASH_VERSION) -> int:
    """The bead's bucket, 0..99: the first 8 bytes of
    ``sha256("<seed>:<bead id>")``, big-endian, modulo 100."""
    seed = _SEEDS.get(version)
    if seed is None:
        raise ValueError(f"unknown holdout hash version {version!r}; known: {', '.join(map(str, sorted(_SEEDS)))}")
    digest = hashlib.sha256(f"{seed}:{bead_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % 100


def holdout_arm(bead_id: str, percent: int, *, version: int = HOLDOUT_HASH_VERSION) -> str | None:
    """``holdout`` when the bead's bucket is below ``percent``, else
    ``treated``; None (no assignment) when ``percent`` is 0."""
    if percent <= 0:
        return None
    return ARM_HOLDOUT if holdout_bucket(bead_id, version=version) < percent else ARM_TREATED


def holdout_active(spec: MemorySpec) -> bool:
    """A holdout only exists while there is retrieval to hold out."""
    return spec.enabled and spec.retrieval.enabled and spec.holdout_percent > 0


def assign_run_arm(store: Any, run_id: str, bead_id: str, spec: MemorySpec, *, retrieved: bool = False) -> str | None:
    """The run's arm: the one its row already has (resume, reroute, child),
    else the hash's, written once; None when no holdout is active and the row
    has none. ``retrieved``: the run already persisted a selection (started
    before the holdout was turned on), so it is ``treated`` whatever the hash
    says."""
    arm = None
    if holdout_active(spec):
        arm = ARM_TREATED if retrieved else holdout_arm(bead_id, spec.holdout_percent)
    return store.set_run_arm(run_id, arm)
