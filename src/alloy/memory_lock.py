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
database on a server is keyed by its project id and name under the user's
``~/.alloy/locks`` (from the password database, so the environment cannot
move it). When bd definitely names no database (no bd binary, no ``.beads``
directory) the lock is ``<repo>/.alloy/locks/memory-write.lock``, with a
``.gitignore`` of its own. A discovery that fails or times out is retried and
then raises ``MemoryLockUnavailable``; it is never cached and never falls
back to a different lock than a successful discovery would choose.

Acquisition waits at most ``MEMORY_LOCK_TIMEOUT_S`` (120 s) and then raises
``MemoryLockTimeout`` (a ``MemoryLockUnavailable``): a suspended holder cannot
block every writer forever.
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
import pwd
import subprocess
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
_CONTEXT_ATTEMPTS = 3
_CONTEXT_RETRY_S = 0.5
_NO_DATABASE = "no .beads directory found"

_held = threading.local()
_resolved: dict[tuple[str, str, tuple[tuple[str, str], ...]], Path] = {}
_resolved_guard = threading.Lock()


class MemoryLockUnavailable(RuntimeError):
    """The memory write lock cannot be taken (its database could not be
    discovered, or it stayed held too long); nothing was written."""


class MemoryLockTimeout(MemoryLockUnavailable, TimeoutError):
    """The memory write lock stayed held past the acquisition timeout."""


def memory_lock_path(beads: Any) -> Path | None:
    """The lock file for the Beads database ``beads`` is bound to (see the
    module docstring); None when it is bound to no repository directory.

    Raises ``MemoryLockUnavailable`` when ``bd context`` keeps failing (an
    error or a timeout, ``_CONTEXT_ATTEMPTS`` times): a writer that cannot
    tell which database it writes to must not guess a lock another writer,
    whose discovery succeeded, would not take. Only a definite answer is
    cached; a failure is asked again next time."""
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
    path = _resolve_lock_path(repo, binary, dict(env_items))
    with _resolved_guard:
        _resolved[cache_key] = path
    return path


class _Undiscovered(Exception):
    """One ``bd context`` attempt gave no definite answer."""


def _resolve_lock_path(repo: Path, binary: str, env: dict[str, str]) -> Path:
    last = "no attempt"
    for attempt in range(_CONTEXT_ATTEMPTS):
        try:
            return _lock_path_from_context(repo, _bd_context(repo, binary, env))
        except _Undiscovered as exc:
            last = str(exc)
        if attempt + 1 < _CONTEXT_ATTEMPTS:
            time.sleep(_CONTEXT_RETRY_S * (attempt + 1))
    raise MemoryLockUnavailable(
        f"could not discover the Beads database for {repo} ({last}, {_CONTEXT_ATTEMPTS} attempts); "
        "the memory write lock was not taken and nothing was written"
    )


def _bd_context(repo: Path, binary: str, env: dict[str, str]) -> dict[str, Any] | None:
    """``bd context --json`` for ``repo``; None for the definite "no
    database" answers (no ``bd`` at all, no ``.beads`` directory). Raises
    ``_Undiscovered`` for anything else."""
    try:
        proc = subprocess.run(
            [binary, "context", "--json"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=_CONTEXT_TIMEOUT_S,
            env={**os.environ, **env},
        )
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired:
        raise _Undiscovered(f"`{binary} context` timed out after {_CONTEXT_TIMEOUT_S:g} s") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise _Undiscovered(f"`{binary} context` failed: {exc}") from None
    try:
        context = json.loads(proc.stdout)
    except ValueError:
        context = None
    if not isinstance(context, dict):
        raise _Undiscovered(f"`{binary} context` exited {proc.returncode} without JSON")
    if proc.returncode != 0:
        if _NO_DATABASE in str(context.get("error") or ""):
            return None
        raise _Undiscovered(f"`{binary} context` exited {proc.returncode}: {context.get('error') or ''}".rstrip(": "))
    if not context.get("beads_dir"):
        raise _Undiscovered(f"`{binary} context` named no beads_dir")
    return context


def _lock_path_from_context(repo: Path, context: dict[str, Any] | None) -> Path:
    if context is None:
        return repo / MEMORY_LOCK_FILE
    if context.get("dolt_mode") in (None, "", "embedded"):
        return Path(str(context["beads_dir"])).resolve() / DATABASE_LOCK_NAME
    identity = f"{context.get('project_id') or context['beads_dir']}:{context.get('database') or ''}"
    digest = hashlib.sha256(identity.encode()).hexdigest()[:24]
    return user_lock_dir() / f"memory-write-{digest}.lock"


def user_lock_dir() -> Path:
    """``~/.alloy/locks`` of the user running this process, from the password
    database (not ``$HOME``, ``$XDG_RUNTIME_DIR`` or a temp dir), so every
    process of one user names the same file for one server database."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".alloy" / "locks"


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
