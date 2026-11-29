"""One inter-process lock for Alloy's read-compare-write memory writers.

``bd`` has no compare-and-set, so a write that reads, compares and then calls
``bd remember`` can silently overwrite a rival write that lands in between.
The guarded harvest write (``memory.harvest_write_guard``), the lesson
metadata sidecar writer (``alloy.memory_meta.update_lesson_meta``) and an
applied memory review take this lock around their compare and write, so no
two Alloy writers interleave there. It is an exclusive ``flock`` of
``<repo>/.alloy/locks/memory-write.lock``; a write by anything that does not take
it (a human ``bd remember``) is still caught only by each writer's read-back.
The lock file lives in ``.alloy/locks/``, which carries its own ``.gitignore``
so a bead's ``git add -A`` never commits it.

The lock is reentrant within one thread (an applied review re-records the
sidecar while holding it) and a no-op for a client not bound to a
repository directory.
"""

from __future__ import annotations

import fcntl
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

MEMORY_LOCK_DIR = Path(".alloy") / "locks"
MEMORY_LOCK_FILE = MEMORY_LOCK_DIR / "memory-write.lock"

_held = threading.local()


def memory_lock_path(beads: Any) -> Path | None:
    """The lock file for the repository ``beads`` is bound to; None when it
    is bound to none."""
    repo = getattr(beads, "repo", None)
    if not isinstance(repo, (str, os.PathLike)):
        return None
    return Path(repo).resolve() / MEMORY_LOCK_FILE


@contextmanager
def memory_write_lock(beads: Any) -> Iterator[None]:
    """Hold the repository's memory write lock for the ``with`` body."""
    path = memory_lock_path(beads)
    held: set[Path] = getattr(_held, "paths", None) or set()
    _held.paths = held
    if path is None or path in held:
        yield
        return
    _ensure_lock_dir(path.parent)
    with open(path, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        held.add(path)
        try:
            yield
        finally:
            held.discard(path)


def _ensure_lock_dir(directory: Path) -> None:
    """Create the lock directory with a ``.gitignore`` ignoring everything in it."""
    directory.mkdir(parents=True, exist_ok=True)
    ignore = directory / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n")
