"""One inter-process lock for Alloy's read-compare-write memory writers.

``bd`` has no compare-and-set, so a write that reads, compares and then calls
``bd remember`` can silently overwrite a rival write that lands in between.
The guarded harvest write (``memory.harvest_write_guard``), the lesson
metadata sidecar writer (``alloy.memory_meta.update_lesson_meta``) and an
applied memory review take this lock around their compare and write, so no
two Alloy writers interleave there. A write by anything that does not take it
(a human ``bd remember``, the legacy unguarded harvest write) is still caught
only by each writer's read-back, and only when it lands after our write
(docs/plans/memory-lifecycle.md section 8, "Memory write lock").

The lock follows the Beads database, not the checkout: two checkouts (a git
worktree, a second clone with a ``.beads/redirect``) that ``bd`` resolves to
one database take one lock. ``bd context --json`` names the database; for an
embedded database the lock is ``<beads dir>/alloy-memory-write.lock``, which
bd's own ``.beads/.gitignore`` (``*.lock``) keeps out of ``git add -A``. A
database on a server is keyed by its project id and name in a per-user
runtime directory. When bd names no database (no bd, a client not bound to a
Beads project) the lock is ``<repo>/.alloy/locks/memory-write.lock``, with a
``.gitignore`` of its own.

Acquisition waits at most ``MEMORY_LOCK_TIMEOUT_S`` (120 s) and then raises
``MemoryLockTimeout``: a suspended holder cannot block every writer forever.
A lock file left behind by a dead process is harmless (``flock`` is released
when its holder exits).

The lock is reentrant within one thread (an applied review re-records the
sidecar while holding it) and a no-op for a client not bound to a
repository directory.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

MEMORY_LOCK_DIR = Path(".alloy") / "locks"
MEMORY_LOCK_FILE = MEMORY_LOCK_DIR / "memory-write.lock"
DATABASE_LOCK_NAME = "alloy-memory-write.lock"
MEMORY_LOCK_TIMEOUT_S: float = 120.0
_POLL_S = 0.05
_CONTEXT_TIMEOUT_S = 30.0

_held = threading.local()
_resolved: dict[tuple[str, str, tuple[tuple[str, str], ...]], Path] = {}
_resolved_guard = threading.Lock()


class MemoryLockTimeout(TimeoutError):
    """The memory write lock stayed held past the acquisition timeout."""


def memory_lock_path(beads: Any) -> Path | None:
    """The lock file for the Beads database ``beads`` is bound to (see the
    module docstring); None when it is bound to no repository directory."""
    repo = getattr(beads, "repo", None)
    if not isinstance(repo, (str, os.PathLike)):
        return None
    repo = Path(repo).resolve()
    binary = str(getattr(beads, "binary", None) or "bd")
    env = getattr(beads, "env", None)
    env_items = tuple(sorted(env.items())) if isinstance(env, dict) else ()
    cache_key = (binary, str(repo), env_items)
    with _resolved_guard:
        cached = _resolved.get(cache_key)
    if cached is not None:
        return cached
    path = _database_lock_path(repo, binary, dict(env_items)) or repo / MEMORY_LOCK_FILE
    with _resolved_guard:
        _resolved[cache_key] = path
    return path


def _database_lock_path(repo: Path, binary: str, env: dict[str, str]) -> Path | None:
    try:
        proc = subprocess.run(
            [binary, "context", "--json"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=_CONTEXT_TIMEOUT_S,
            env={**os.environ, **env},
        )
        context = json.loads(proc.stdout) if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not isinstance(context, dict) or not context.get("beads_dir"):
        return None
    if context.get("dolt_mode") in (None, "", "embedded"):
        return Path(str(context["beads_dir"])).resolve() / DATABASE_LOCK_NAME
    identity = f"{context.get('project_id') or context['beads_dir']}:{context.get('database') or ''}"
    digest = hashlib.sha256(identity.encode()).hexdigest()[:24]
    runtime = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    return Path(runtime) / f"alloy-{os.getuid()}" / f"memory-write-{digest}.lock"


@contextmanager
def memory_write_lock(beads: Any) -> Iterator[None]:
    """Hold the database's memory write lock for the ``with`` body; raises
    ``MemoryLockTimeout`` after waiting ``MEMORY_LOCK_TIMEOUT_S``."""
    path = memory_lock_path(beads)
    held: set[Path] = getattr(_held, "paths", None) or set()
    _held.paths = held
    if path is None or path in held:
        yield
        return
    _ensure_lock_dir(path)
    with open(path, "a") as handle:
        _acquire(handle, path, MEMORY_LOCK_TIMEOUT_S)
        held.add(path)
        try:
            yield
        finally:
            held.discard(path)


def _acquire(handle: Any, path: Path, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise MemoryLockTimeout(
                    f"memory write lock {path} still held after {timeout_s:g} s "
                    "(a suspended or hung Alloy memory writer?); nothing was written"
                ) from None
            time.sleep(_POLL_S)


def _ensure_lock_dir(path: Path) -> None:
    """Create the lock's directory; the checkout fallback directory gets a
    ``.gitignore`` ignoring everything in it."""
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    if path.name == MEMORY_LOCK_FILE.name and directory.parts[-2:] == MEMORY_LOCK_DIR.parts:
        ignore = directory / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n")
