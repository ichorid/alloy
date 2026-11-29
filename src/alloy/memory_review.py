"""Batched memory review (alloy-cgf.7, plan P1.1; ``memory.review_batching``).

The legacy review sends every memory in one prompt clipped to 12,000 chars,
so a large store loses its middle. The batched review instead sends whole
entries in byte-budgeted batches, one reviewer call per batch, and records
per-entry coverage under ``alloy:meta:review-coverage`` so a later review
re-sends only the entries whose body (or contradiction flag) changed since
their last review. Entries not re-sent keep their last verdict, embed
included. Token-Jaccard near-duplicate clusters are shown to the reviewer as
advisory input; nothing here ever forgets an entry.

Everything here is pure; ``alloy.recipes.tdd_loop.review_memory`` drives it.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from typing import Any

from alloy.models import (
    CONTRADICTION_KEY_PREFIX,
    REVIEW_COVERAGE_KEY,
    REVIEW_COVERAGE_VERSION,
    MemoryEntry,
    ProjectMemory,
    ReviewPlan,
    review_owned,
    reviewable_key,
)

REVIEW_BATCH_BYTES = 24_000
"""UTF-8 bytes of the volatile part of one batch prompt: the batch's entries
plus the context sections (already planned, near-duplicates, embedded block,
repository tree)."""

REVIEW_CONTEXT_SECTION_BYTES = 3_000
"""Each context section of a batch prompt is clipped to about this size, so
the space left for entries is known before packing."""

REVIEW_MIN_ENTRY_BYTES = 4_000
"""Entry space per batch never drops below this, however big the context."""

NEAR_DUPLICATE_THRESHOLD = 0.8
NEAR_DUPLICATE_MIN_TOKENS = 4

_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def review_digest(body: str, *, flagged: bool) -> str:
    """Identity of what the reviewer judged: the provenance-stripped body and
    whether a contradiction flag was shown with it."""

    payload = f"{'1' if flagged else '0'}\0{body}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def load_coverage(memory: ProjectMemory) -> dict[str, dict[str, Any]]:
    """The per-entry coverage stored under ``alloy:meta:review-coverage``:
    key -> {digest, action, at}. Empty when absent, malformed or of another
    version (every entry is then re-sent once)."""

    raw = memory.body_of(REVIEW_COVERAGE_KEY)
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return {}
    if not isinstance(data, dict) or data.get("v") != REVIEW_COVERAGE_VERSION:
        return {}
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return {}
    return {
        key: record
        for key, record in entries.items()
        if isinstance(key, str) and isinstance(record, dict) and isinstance(record.get("digest"), str)
    }


def flagged(memory: ProjectMemory, key: str) -> bool:
    return CONTRADICTION_KEY_PREFIX + key in memory.entries


def entry_digest(memory: ProjectMemory, key: str) -> str:
    return review_digest(memory.body_of(key), flagged=flagged(memory, key))


def review_row(memory: ProjectMemory, entry: MemoryEntry) -> str:
    """One entry as the reviewer sees it, whole. A quarantined entry is
    shown by its reason, never by its text."""

    if entry.owner == "alloy":
        provenance = (
            f"run={entry.run_id or '-'} bead={entry.bead_id or '-'} at={entry.date.isoformat() if entry.date else '-'}"
        )
    else:
        provenance = "human-written"
    flag = " [contradiction flagged]" if flagged(memory, entry.key) else ""
    body = entry.body if entry.quarantine is None else f"(quarantined: {entry.quarantine})"
    return f"### {entry.key}\nowner: {entry.owner}; {provenance}{flag}\n{body}"


def pack_batches(rows: list[tuple[str, str]], budget: int) -> list[list[str]]:
    """Group ``(key, row)`` pairs, in order, into batches whose rows (one
    newline each) fit ``budget`` UTF-8 bytes. Rows are never split: a row
    larger than the budget gets a batch of its own."""

    batches: list[list[str]] = []
    current: list[str] = []
    used = 0
    for key, row in rows:
        size = len(row.encode("utf-8")) + 1
        if current and used + size > budget:
            batches.append(current)
            current, used = [], 0
        current.append(key)
        used += size
    if current:
        batches.append(current)
    return batches


def _tokens(text: str) -> frozenset[str]:
    return frozenset(_TOKEN_RE.findall(text.lower()))


def near_duplicate_clusters(
    bodies: dict[str, str],
    *,
    threshold: float = NEAR_DUPLICATE_THRESHOLD,
    min_tokens: int = NEAR_DUPLICATE_MIN_TOKENS,
) -> list[list[str]]:
    """Clusters (sorted keys, sorted by first key) of entries whose token
    sets have a Jaccard similarity of at least ``threshold``, linked
    transitively. Bodies with fewer than ``min_tokens`` distinct tokens are
    never clustered. Advisory only: callers must not forget anything on it."""

    tokens = {key: _tokens(body) for key, body in bodies.items()}
    keys = sorted(key for key, found in tokens.items() if len(found) >= min_tokens)
    parent = {key: key for key in keys}

    def root(key: str) -> str:
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for index, left in enumerate(keys):
        for right in keys[index + 1 :]:
            a, b = tokens[left], tokens[right]
            if len(a & b) / len(a | b) >= threshold:
                parent[root(right)] = root(left)
    groups: dict[str, list[str]] = {}
    for key in keys:
        groups.setdefault(root(key), []).append(key)
    return sorted((group for group in groups.values() if len(group) > 1), key=lambda group: group[0])


def review_coverage_after(
    memory: ProjectMemory,
    plan: ReviewPlan,
    previous: dict[str, dict[str, Any]],
    *,
    reviewed: set[str],
    today: date,
    quarantine: bool = False,
) -> dict[str, dict[str, Any]]:
    """The coverage to store once ``plan`` is applied.

    A reviewer verdict on a key in ``reviewed`` (the keys sent in a batch
    that answered) records the digest the stored body will have afterwards
    (``new_content`` for an alloy-owned update). Alloy-owned forgets and
    every hygiene decision drop the key; keys not reviewed now keep their
    previous record, which a changed body no longer matches. Keys gone from
    the store are dropped. Ownership follows ``review_owned`` (with
    ``quarantine`` an ``alloy:human:`` update is a proposal, so the body kept
    is the current one).
    """

    coverage = {key: record for key, record in previous.items() if key in memory.entries and reviewable_key(key)}
    for item in plan.items:
        alloy_owned = review_owned(item.key, quarantine=quarantine)
        if item.source == "hygiene" or (item.action == "forget" and alloy_owned):
            coverage.pop(item.key, None)
            continue
        if item.key not in reviewed:
            continue
        if item.action == "update" and alloy_owned and item.new_content is not None:
            digest = review_digest(item.new_content, flagged=flagged(memory, item.key))
        else:
            digest = entry_digest(memory, item.key)
        coverage[item.key] = {"digest": digest, "action": item.action, "at": today.isoformat()}
    return dict(sorted(coverage.items()))
