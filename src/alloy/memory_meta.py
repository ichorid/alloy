"""Lesson metadata sidecar ``alloy:meta:lessons`` (memory-lifecycle P2.1).

One excluded memory key holds versioned JSON with, per ``alloy:lesson:<key>``,
the lesson's ``kind``, the ``paths`` (repository globs) and worker ``roles``
it concerns, whether it is ``enforceable`` (a test, lint rule or check could
encode it), the ``body_version`` of the lesson text it describes and the date
``at`` which it was written::

    {"lessons": {"alloy:lesson:k": {"at": "2026-11-28", "body_version": "...",
      "enforceable": false, "kind": "pitfall", "paths": ["src/*.py"],
      "roles": ["implement"]}}, "version": 1}

The provenance trailer on the lesson body is not changed. The key sits under
``alloy:meta:`` so it is never rendered, listed, embedded or quarantined;
the review neither sees it nor may forget or rewrite it. It is written only by
``update_lesson_meta`` (read, compare, write, verify, with a bounded retry)
and kept at most ``LESSON_META_MAX_BYTES``. A lesson with no entry, or whose
entry was recorded for another body (a crash between the body write and the
sidecar write, or an edit by hand), reads as ``kind=unknown``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

from alloy.memory_lock import memory_write_lock
from alloy.models import LESSON_KEY_PREFIX, LESSON_KINDS, LESSON_META_KEY, ProjectMemory

log = logging.getLogger("alloy.memory_meta")

__all__ = [
    "LESSON_KINDS",
    "LESSON_META_KEY",
    "LESSON_META_MAX_BYTES",
    "LESSON_META_VERSION",
    "LESSON_ROLES",
    "UNKNOWN_META",
    "LessonMeta",
    "LessonSidecar",
    "body_version",
    "lesson_metadata",
    "make_lesson_meta",
    "parse_lesson_sidecar",
    "render_lesson_sidecar",
    "update_lesson_meta",
    "validate_globs",
    "validate_kind",
    "validate_roles",
]

LESSON_META_VERSION = 1
LESSON_META_MAX_BYTES = 64 * 1024
"""Bound on the stored JSON, below the 128 KiB single-argument limit of the
``bd remember`` command line."""

LESSON_ROLES: tuple[str, ...] = (
    "context",
    "critic",
    "estimate",
    "implement",
    "judge",
    "scope",
    "synthesize",
    "tests",
    "triage",
    "verifier",
)
"""Worker roles a lesson may name. ``acceptance`` never sees memory, and the
post-run roles (``harvest``, ``memory_reviewer``) are not targets."""

MAX_LESSON_PATHS = 8
MAX_GLOB_CHARS = 200
_GLOB_RE = re.compile(r"[A-Za-z0-9_.*?/\-\[\]{}!,+@=~]+")
_BODY_VERSION_CHARS = 16


@dataclass(frozen=True)
class LessonMeta:
    """Validated metadata for one lesson."""

    kind: str = "unknown"
    paths: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    enforceable: bool = False
    body_version: str = ""
    """``body_version`` of the lesson text this entry was recorded for."""
    at: str = ""
    """ISO date the entry was written; "" when not known."""

    def to_json(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "body_version": self.body_version,
            "enforceable": self.enforceable,
            "kind": self.kind,
            "paths": list(self.paths),
            "roles": list(self.roles),
        }

    @classmethod
    def from_json(cls, raw: Any) -> LessonMeta | None:
        """An entry read back from the sidecar, re-validated; None when it is
        not a mapping."""
        if not isinstance(raw, dict):
            return None
        version = raw.get("body_version")
        at = raw.get("at")
        return cls(
            kind=validate_kind(raw.get("kind")),
            paths=validate_globs(raw.get("paths")),
            roles=validate_roles(raw.get("roles")),
            enforceable=raw.get("enforceable") is True,
            body_version=version if isinstance(version, str) and len(version) <= 64 else "",
            at=at if isinstance(at, str) and _iso_date(at) else "",
        )


UNKNOWN_META = LessonMeta()
"""What a lesson without (matching) metadata reads as."""


def _iso_date(text: str) -> bool:
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def body_version(body: str) -> str:
    """Short content hash of a provenance-stripped lesson body."""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:_BODY_VERSION_CHARS]


# -- validation -----------------------------------------------------------------


def validate_kind(raw: Any) -> str:
    """``raw`` as one of ``LESSON_KINDS``; anything else is ``unknown``."""
    if isinstance(raw, str) and raw.strip().lower() in LESSON_KINDS:
        return raw.strip().lower()
    return "unknown"


def validate_roles(raw: Any) -> tuple[str, ...]:
    """The known worker roles in ``raw`` (a list), sorted and deduplicated."""
    if not isinstance(raw, list):
        return ()
    roles = {item.strip().lower() for item in raw if isinstance(item, str)}
    return tuple(sorted(roles & set(LESSON_ROLES)))


def _valid_glob(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    glob = raw.strip()
    while glob.startswith("./"):
        glob = glob[2:]
    if not glob or len(glob) > MAX_GLOB_CHARS or not _GLOB_RE.fullmatch(glob):
        return None
    if glob.startswith("/") or ".." in glob.split("/"):
        return None
    return glob


def validate_globs(raw: Any) -> tuple[str, ...]:
    """Repository-relative globs from ``raw`` (a list): at most
    ``MAX_LESSON_PATHS``, each at most ``MAX_GLOB_CHARS`` of a safe character
    set, not absolute and without ``..``; the rest are dropped."""
    if not isinstance(raw, list):
        return ()
    globs: list[str] = []
    for item in raw:
        glob = _valid_glob(item)
        if glob is not None and glob not in globs:
            globs.append(glob)
        if len(globs) == MAX_LESSON_PATHS:
            break
    return tuple(globs)


def make_lesson_meta(*, kind: Any, paths: Any, roles: Any, enforceable: Any, body: str, at: date) -> LessonMeta:
    """Validated metadata for the lesson whose provenance-stripped text is ``body``."""
    return LessonMeta(
        kind=validate_kind(kind),
        paths=validate_globs(paths),
        roles=validate_roles(roles),
        enforceable=enforceable is True,
        body_version=body_version(body),
        at=at.isoformat(),
    )


# -- format ---------------------------------------------------------------------


@dataclass(frozen=True)
class LessonSidecar:
    """A parsed sidecar: its entries and whether this version may rewrite it.
    A sidecar from a newer format version reads as empty and is never
    overwritten; an unreadable one reads as empty and may be."""

    entries: dict[str, LessonMeta]
    writable: bool = True


def parse_lesson_sidecar(body: str) -> LessonSidecar:
    """Read the sidecar JSON; any unreadable part is metadata that is missing."""
    if not body.strip():
        return LessonSidecar({})
    try:
        data = json.loads(body)
    except ValueError:
        return LessonSidecar({})
    if not isinstance(data, dict):
        return LessonSidecar({})
    version = data.get("version")
    if isinstance(version, int) and not isinstance(version, bool) and version > LESSON_META_VERSION:
        return LessonSidecar({}, writable=False)
    lessons = data.get("lessons")
    if version != LESSON_META_VERSION or not isinstance(lessons, dict):
        return LessonSidecar({})
    entries: dict[str, LessonMeta] = {}
    for key, raw in lessons.items():
        if not isinstance(key, str) or not key.startswith(LESSON_KEY_PREFIX):
            continue
        meta = LessonMeta.from_json(raw)
        if meta is not None:
            entries[key] = meta
    return LessonSidecar(entries)


def _dump(entries: dict[str, LessonMeta]) -> str:
    payload = {
        "lessons": {key: entries[key].to_json() for key in sorted(entries)},
        "version": LESSON_META_VERSION,
    }
    return json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def _prune_order(entries: dict[str, LessonMeta]) -> list[str]:
    """Keys in the order they are dropped over the bound: oldest
    ``unknown``-kind entries first, then the oldest of the rest (undated
    counts as oldest; ties break on key)."""
    return sorted(entries, key=lambda key: (entries[key].kind != "unknown", entries[key].at, key))


def render_lesson_sidecar(entries: dict[str, LessonMeta]) -> str:
    """Canonical sidecar JSON, at most ``LESSON_META_MAX_BYTES`` bytes."""
    kept = dict(entries)
    text = _dump(kept)
    if len(text.encode("utf-8")) <= LESSON_META_MAX_BYTES:
        return text
    order = _prune_order(kept)

    def without(count: int) -> str:
        return _dump({key: kept[key] for key in order[count:]})

    low, high = 1, len(order)  # fewest drops that fit; dropping all always fits
    while low < high:
        middle = (low + high) // 2
        if len(without(middle).encode("utf-8")) <= LESSON_META_MAX_BYTES:
            high = middle
        else:
            low = middle + 1
    log.warning("%s over %d bytes: dropped %d entries", LESSON_META_KEY, LESSON_META_MAX_BYTES, low)
    return without(low)


# -- readers ----------------------------------------------------------------------


def lesson_metadata(memory: ProjectMemory) -> dict[str, LessonMeta]:
    """Metadata for every ``alloy:lesson:*`` entry of ``memory``: the
    sidecar's entry when it was recorded for the current body, else
    ``UNKNOWN_META``. Sidecar entries for lessons that are gone are ignored."""
    sidecar = parse_lesson_sidecar(memory.body_of(LESSON_META_KEY))
    result: dict[str, LessonMeta] = {}
    for key, entry in memory.entries.items():
        if not key.startswith(LESSON_KEY_PREFIX):
            continue
        meta = sidecar.entries.get(key)
        result[key] = meta if meta is not None and meta.body_version == body_version(entry.body) else UNKNOWN_META
    return result


# -- the one writer -------------------------------------------------------------


class _MemoryStore(Protocol):
    def memories(self) -> dict[str, str]: ...

    def remember(self, key: str, content: str) -> None: ...


def update_lesson_meta(
    beads: _MemoryStore,
    mutate: Callable[[dict[str, LessonMeta]], dict[str, LessonMeta]],
    *,
    attempts: int = 3,
    create: bool = True,
    lock: bool = True,
) -> bool:
    """Apply ``mutate`` to the stored sidecar entries and write the result.

    Each attempt, under the memory write lock (``alloy.memory_lock``, so no
    other Alloy memory writer lands in between), reads the sidecar, computes
    the new body, reads it again and writes only if it is unchanged since the
    first read, then reads it back to verify the write; a change by a writer
    that does not take the lock starts the next attempt. With
    ``create=False`` an absent sidecar is left absent. Returns True when the
    stored sidecar ends up as computed (or nothing needed writing), False when
    the attempts ran out or the stored sidecar is from a newer version.
    ``lock=False`` (a legacy review, every memory knob off) skips the lock --
    no lookup, no lock file -- and keeps the compare-before-write."""
    for _ in range(max(attempts, 1)):
        with memory_write_lock(beads) if lock else nullcontext():
            stored = beads.memories().get(LESSON_META_KEY)
            if stored is None and not create:
                return True
            sidecar = parse_lesson_sidecar(stored or "")
            if not sidecar.writable:
                log.warning("%s has a newer format version; left unchanged", LESSON_META_KEY)
                return False
            updated = render_lesson_sidecar(mutate(dict(sidecar.entries)))
            if stored is not None and updated == stored:
                return True
            if beads.memories().get(LESSON_META_KEY) != stored:
                continue
            beads.remember(LESSON_META_KEY, updated)
            if beads.memories().get(LESSON_META_KEY) == updated:
                return True
    log.warning("%s: gave up after %d attempts (concurrent writes)", LESSON_META_KEY, attempts)
    return False


def rebase_after_review(
    beads: _MemoryStore,
    memory: ProjectMemory | None,
    *,
    updated: dict[str, str],
    forgotten: Iterable[str],
    lock: bool = True,
) -> bool:
    """Keep the sidecar in step with an applied review: an updated lesson's
    entry is re-recorded for its new body (kind, paths, roles, enforceable
    unchanged), a forgotten lesson's entry is dropped. Does nothing, and reads
    nothing, when ``memory`` (the review's snapshot) has no sidecar or the
    review touched no lesson. ``lock`` is passed to ``update_lesson_meta``:
    False when the review itself runs without the memory write lock."""
    gone = {key for key in forgotten if key.startswith(LESSON_KEY_PREFIX)}
    changed = {key: body for key, body in updated.items() if key.startswith(LESSON_KEY_PREFIX)}
    if memory is None or LESSON_META_KEY not in memory.entries or not (gone or changed):
        return True

    def mutate(entries: dict[str, LessonMeta]) -> dict[str, LessonMeta]:
        for key in gone:
            entries.pop(key, None)
        for key, body in changed.items():
            meta = entries.get(key)
            if meta is not None:
                entries[key] = LessonMeta(
                    kind=meta.kind,
                    paths=meta.paths,
                    roles=meta.roles,
                    enforceable=meta.enforceable,
                    body_version=body_version(body),
                    at=meta.at,
                )
        return entries

    try:
        return update_lesson_meta(beads, mutate, create=False, lock=lock)
    except Exception:
        log.warning("could not update %s after the review", LESSON_META_KEY, exc_info=True)
        return False
