"""Pipelined dispatch: one speculative run beside the run that is landing.

Off by default (`alloy start --pipeline-depth 2` turns it on; docs/pipeline.md).
While the head run -- the one working in the primary checkout -- sits in its
landing gate, the scheduler starts the next ready bead in a *buffer*: a
detached `git worktree` under `<root>/pipeline/slot-N`. The speculative run
does only what needs no check: agent roles (refine, context, estimate, tests;
on fast-track the implementer). The first check it would run -- any check at
all -- is its transplant point: it waits there until the head has finished
and the primary checkout is clean, then its work moves into the primary
checkout as uncommitted changes (`transplant`) and the run carries on in place,
exactly like a run that started there. A transplant that cannot be done
cleanly gives the bead back (`book_abort`) instead of landing a stale tree.

What this module owns:

- `Registry`: the durable record (two tables in alloy.db, created on first
  write only) of every buffer (`pipeline_slots`) and every speculative run
  (`pipeline_runs`).
- `Buffers`: the bounded pool of buffer worktrees -- at most `depth - 1`,
  reused like double buffering, reset between beads, removed when oversized,
  idle too long, beyond the depth, or not registered (`sweep`).
- `transplant` / `undo_transplant`: buffer work -> primary checkout.
- `recover`: crash recovery, run at every scheduler start whatever the depth.
- `SpeculativeHandle`: the scheduler's side of one speculative run; its
  `before_check` is the transplant point `RunContext.run_check` awaits.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from alloy.models import utcnow
from alloy.worktree import FINGERPRINT_EXCLUDES, Worktree, junk_pathspecs

log = logging.getLogger("alloy.pipeline")

MAX_DEPTH = 2
"""Pipeline depth 1 is today's one-run-at-a-time scheduler; 2 adds one
speculative buffer. Deeper pipelines are refused: every extra run multiplies
worktrees, RAM and transplant conflicts for little more overlap."""

BUFFER_DIR = "pipeline"
STAGE_WAIT = "pipeline-wait"
"""`runs.stage` of a speculative run parked at its transplant point."""
REASON_PREFIX = "pipeline: "
"""Every outcome reason the pipeline books starts with this."""
ROLE_SPECULATIVE = "speculative"

SLOT_IDLE = "idle"
SLOT_SPECULATIVE = "speculative"
SLOT_TRANSPLANTING = "transplanting"
SLOT_QUARANTINED = "quarantined"
"""A released buffer whose work could not be saved: never reset, reused or
removed until a later sweep saves it (an attention event says so)."""

STATE_STARTING = "starting"
STATE_RUNNING = "running"
STATE_WAITING = "waiting"
STATE_PROMOTED = "promoted"
STATE_ABORTED = "aborted"

EVENT_PIPELINE = "pipeline"
"""Informational attention-feed record of a pipeline action (`action`:
speculate, promoted, refused, given-back, overlap-detected, buffer-created,
buffer-removed, recovered)."""
ACTION_REFUSED = "refused"
ACTION_GIVEN_BACK = "given-back"
ACTION_OVERLAP_DETECTED = "overlap-detected"

GIT_TIMEOUT_S = 300
DU_TIMEOUT_S = 20
"""Measuring a buffer for the size cap: past this the size is unknown and the
buffer is kept (the next release measures again)."""


class BufferBusy(RuntimeError):
    """Every buffer the depth allows is in use."""


class BackupFailed(RuntimeError):
    """A buffer's work could not be saved; it must not be reset."""


class BufferInUse(RuntimeError):
    """Another process (an old scheduler finishing its shutdown) is still
    releasing or preparing this buffer; leave it for a later sweep."""


@dataclass(frozen=True)
class PipelineSettings:
    depth: int = 1
    min_available_mib: int | None = None
    """Start no speculative run while MemAvailable is below this (None: no guard)."""
    slot_max_mib: int | None = 16384
    """A released buffer larger than this is removed (recreated on next use)."""
    slot_idle_hours: float = 12.0
    """An idle buffer unused this long is removed by the sweep."""
    overlap_guard: bool = True
    """Skip a candidate whose bead text names a path the head run changes."""

    def __post_init__(self) -> None:
        if not 1 <= self.depth <= MAX_DEPTH:
            raise ValueError(f"pipeline depth must be 1..{MAX_DEPTH}, got {self.depth}")

    @property
    def enabled(self) -> bool:
        return self.depth >= 2

    @property
    def slots(self) -> int:
        return self.depth - 1


def buffer_dir(root: Path) -> Path:
    return Path(root) / BUFFER_DIR


def is_buffer_path(root: Path, path: str | Path | None) -> bool:
    """True for a path inside `<root>/pipeline/` (a buffer, never the checkout)."""
    if not path:
        return False
    try:
        Path(path).resolve().relative_to(buffer_dir(root).resolve())
    except ValueError:
        return False
    return True


def transplant_patch(root: Path, run_id: str) -> Path:
    """Where a transplant's patch is kept until the run lands (crash undo)."""
    return buffer_dir(root) / f"transplant-{run_id}.patch"


# -- git helpers ----------------------------------------------------------------


def _git(
    args: list[str], cwd: Path, *, check: bool = False, read_only: bool = False
) -> subprocess.CompletedProcess[str]:
    prefix = ["git", "--no-optional-locks"] if read_only else ["git"]
    proc = subprocess.run([*prefix, *args], cwd=str(cwd), capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}: {proc.stderr.strip()[:300]}")
    return proc


def _own_excludes(exclude: Iterable[str] = ()) -> list[str]:
    return [
        *junk_pathspecs(FINGERPRINT_EXCLUDES),
        ":(exclude,glob)**/.beads.gate.lock*",
        *(f":(exclude,literal){d}" for d in exclude),
    ]


def _lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def _changed_names(args: list[str], cwd: Path, *, read_only: bool = False) -> list[str]:
    """`git diff --name-only -z <args>`: literal paths, never Git's quoted
    form (`"tests/test_\\303\\251.py"`), so every changed-set comparison
    sees one spelling of a name."""
    proc = _git(["diff", "--name-only", "-z", "--no-renames", *args], cwd, read_only=read_only)
    return [name for name in proc.stdout.split("\0") if name]


def checkout_changes(repo: Path, *, exclude: Iterable[str] = ()) -> list[str]:
    """Every path changed in `repo` against HEAD: tracked edits and deletions
    plus untracked, not-ignored files, Alloy's own state left out. Read-only:
    it never writes the index (the head run may be using it)."""
    excludes = _own_excludes(exclude)
    tracked = _changed_names(["HEAD", "--", ".", *excludes], repo, read_only=True)
    untracked = _git(["ls-files", "--others", "--exclude-standard", "-z", "--", ".", *excludes], repo, read_only=True)
    names = set(tracked) | {name for name in untracked.stdout.split("\0") if name}
    return sorted(names)


def _checked(args: list[str], cwd: Path, *, ok: tuple[int, ...] = (0,)) -> bytes:
    """A git command's raw stdout; BackupFailed unless its exit code is in `ok`."""
    try:
        proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BackupFailed(f"git {args[0]} failed in {cwd}: {exc}") from exc
    if proc.returncode not in ok:
        raise BackupFailed(
            f"git {' '.join(args[:3])} failed in {cwd} (exit {proc.returncode}): "
            f"{proc.stderr.decode(errors='replace').strip()[:200]}"
        )
    return proc.stdout


def _nul_names(data: bytes) -> list[str]:
    return [name for name in data.decode("utf-8", errors="surrogateescape").split("\0") if name]


def _status_changes(path: Path, exclude: Iterable[str] = ()) -> tuple[list[str], list[str]]:
    """(every changed path, the submodules among them) from
    `git status --porcelain=v2 --ignore-submodules=none`, Alloy's own state
    left out: tracked edits, staged changes, renames (both names), unmerged
    and untracked files, and modified or dirty submodules. BackupFailed when
    git fails."""
    out = _checked(
        [
            "status", "--porcelain=v2", "-z", "--untracked-files=all", "--ignore-submodules=none",
            "--", ".", *_own_excludes(exclude),
        ],
        path,
    )
    fields = _nul_names(out)
    names: set[str] = set()
    submodules: set[str] = set()
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        kind = entry[:1]
        if kind == "1":
            parts = entry.split(" ", 8)
        elif kind == "2":
            parts = entry.split(" ", 9)
            if i < len(fields):
                names.add(fields[i])  # the rename's original path
                i += 1
        elif kind == "u":
            parts = entry.split(" ", 10)
        elif kind == "?":
            names.add(entry[2:])
            continue
        else:
            continue  # "!" ignored, "#" headers
        name = parts[-1]
        names.add(name)
        if parts[2].startswith("S"):
            submodules.add(name)
    return sorted(names), sorted(submodules)


def _checked_changes(path: Path) -> list[str]:
    """Every changed path in `path`; BackupFailed when git fails or a
    submodule changed (a patch holds only its gitlink, never the edits made
    inside it)."""
    names, submodules = _status_changes(path)
    if submodules:
        raise BackupFailed(
            f"submodule(s) {', '.join(submodules[:5])} changed; a patch holds only the gitlink, "
            "not the edits inside"
        )
    return names


def _backup_patch(path: Path) -> bytes:
    """Every uncommitted change in `path` (tracked edits against HEAD,
    untracked files as additions) as one binary patch; BackupFailed when any
    git command fails (an unreadable file, a full disk, a broken index)."""
    excludes = _own_excludes()
    parts = [_checked(["diff", "--binary", "--full-index", "--no-renames", "HEAD", "--", ".", *excludes], path)]
    untracked = _checked(["ls-files", "--others", "--exclude-standard", "-z", "--", ".", *excludes], path)
    for name in _nul_names(untracked):
        # `--no-index` exits 1 when the files differ, which they always do here.
        parts.append(_checked(["diff", "--no-index", "--binary", "--full-index", "--", "/dev/null", name], path, ok=(1,)))
    return b"".join(parts)


TEMPORARY_STALE_S = 3600  # a patch temporary older than this is a dead writer's, whatever its pid


def _write_once(target: Path, content: bytes) -> None:
    """Make `target` hold exactly `content`, durably, before anyone resets the
    work it saves. A complete file already there (same content-hash name) is
    kept; anything else there (a truncated leftover of a crash) is replaced.

    The bytes go to a temporary beside `target`, created 0600 (or with the
    mode of the file it replaces, never wider through the umask), written in
    full, synced, renamed over `target`; then the directory is synced so the
    rename survives a machine crash. Any failure is BackupFailed and removes
    the temporary. Stale temporaries of `target` go first, on every call."""
    _remove_stale_temporaries(target)
    try:
        try:
            if target.stat().st_size == len(content) and target.read_bytes() == content:
                _sync_directory(target.parent)  # its rename may never have been synced
                return
        except FileNotFoundError:
            pass
        try:
            mode = stat.S_IMODE(target.stat().st_mode)
        except FileNotFoundError:
            mode = 0o600
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
            try:
                os.fchmod(descriptor, mode)
                _write_all(descriptor, content)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.replace(temporary, target)
        finally:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
        _sync_directory(target.parent)
    except OSError as exc:
        raise BackupFailed(f"could not write {target} durably: {exc}") from exc


def _write_all(descriptor: int, content: bytes) -> None:
    view = memoryview(content)
    while view:
        view = view[os.write(descriptor, view) :]


def _sync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _remove_stale_temporaries(target: Path) -> None:
    """Remove temporaries of `target` left by a writer killed between its
    write and its rename: any older than TEMPORARY_STALE_S, whatever pid its
    name holds (a pid can be reused), and sooner when that pid is gone."""
    now = time.time()
    with contextlib.suppress(OSError):
        for leftover in target.parent.glob(f".{target.name}.*.tmp"):
            try:
                if now - leftover.stat().st_mtime > TEMPORARY_STALE_S:
                    leftover.unlink(missing_ok=True)
                    continue
                pid = int(leftover.name[len(target.name) + 2 :].split(".")[0])
            except (OSError, ValueError):
                continue
            if pid == os.getpid():
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                with contextlib.suppress(OSError):
                    leftover.unlink(missing_ok=True)
            except OSError:
                pass


def _tree_changes(path: Path) -> list[str]:
    """What a reset destroys in the working tree: paths whose content differs
    from HEAD, and untracked files (BackupFailed when git fails)."""
    excludes = _own_excludes()
    tracked = _checked(["diff", "--name-only", "-z", "--no-renames", "HEAD", "--", ".", *excludes], path)
    untracked = _checked(["ls-files", "--others", "--exclude-standard", "-z", "--", ".", *excludes], path)
    return sorted(set(_nul_names(tracked)) | set(_nul_names(untracked)))


def _staged_patch(path: Path) -> bytes:
    """The staged state (index against HEAD) when it holds work the working
    tree does not show -- a staged edit the agent then changed or restored in
    the tree. Empty when every staged change is also in the tree (the main
    patch already has it)."""
    excludes = _own_excludes()
    staged = set(_nul_names(_checked(["diff", "--cached", "--name-only", "-z", "--no-renames", "HEAD", "--", ".", *excludes], path)))
    unstaged = set(_nul_names(_checked(["diff", "--name-only", "-z", "--no-renames", "--", ".", *excludes], path)))
    if not staged & unstaged:
        return b""
    return _checked(["diff", "--cached", "--binary", "--full-index", "--no-renames", "HEAD", "--", ".", *excludes], path)


def _patch_files(path: Path, patch: Path) -> set[str]:
    """The files a patch touches (`git apply --numstat -z`)."""
    out = _checked(["apply", "--numstat", "-z", str(patch)], path)
    files: set[str] = set()
    for entry in _nul_names(out):
        fields = entry.split("\t", 2)
        if len(fields) == 3:
            files.add(fields[2])
    return files


def _common_dir(path: Path) -> Path | None:
    proc = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], path, read_only=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return Path(proc.stdout.strip()).resolve()


def _is_ancestor(repo: Path, commit: str, of: str) -> bool:
    return _git(["merge-base", "--is-ancestor", commit, of], repo, read_only=True).returncode == 0


def _dir_mib(path: Path) -> int | None:
    try:
        proc = subprocess.run(["du", "-sm", str(path)], capture_output=True, text=True, timeout=DU_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        return int(proc.stdout.split()[0])
    except (IndexError, ValueError):
        return None


# -- the suite guard -----------------------------------------------------------------
#
# The scheduler never runs a check of a speculative run in its buffer. Its
# agents' own tool calls are another matter: a tests writer may run its test
# file, an implementer may build. While pipelining is on, every check the
# scheduler process runs holds the *suite lock* (`holding_suite_lock`), and
# the harness of a speculative run gets an environment (`guard_env`) in which
# the usual suite runners wait for that same lock before they start. So an
# agent's raw `flutter test` in the buffer never runs beside the head's
# landing gate. docs/pipeline.md (rule 3) lists what this does not cover.

SUITE_LOCK_ENV = "ALLOY_PIPELINE_SUITE_LOCK"
"""The lock file the guarded commands wait for (also an override of the
default `<alloy root>/pipeline-suites.lock`, e.g. one machine-wide file)."""
SUITE_LOCK_HELD_ENV = "ALLOY_PIPELINE_SUITE_LOCK_HELD"
"""Set in a process that holds the suite lock: its children (xdist workers, a
wrapper script's own `flutter`) run without waiting for their own parent."""
GUARD_PLUGIN = "alloy_pipeline_guard"
NESTED_WAIT_ENV = "ALLOY_PIPELINE_NESTED_WAIT_S"
NESTED_WAIT_S = 2.0
"""Inside a project test wrapper that holds its own test lock (an environment
variable `*_TEST_LOCK_HELD`, e.g. Tentura's `TENTURA_TEST_LOCK_HELD`), a
guarded command waits at most this long for the suite lock and then refuses
(exit 75). Waiting longer could close a cycle: the head holds the suite lock
while its own wrapper waits for the lock this wrapper holds."""
REFUSED_EXIT = 75
GUARDED_COMMANDS: dict[str, frozenset[str] | None] = {
    "flutter": frozenset({"test", "drive", "build", "analyze", "run"}),
    "dart": frozenset({"test", "analyze", "run", "compile"}),
    "pytest": None,
    "py.test": None,
}
"""Command -> the subcommands that wait for the suite lock (None: every
invocation). Anything else (`flutter --version`, `dart format`) runs at once."""

_SHIM = """#!{python} -I
# Alloy pipeline guard (docs/pipeline.md, rule 3): {name} in a speculative
# run's buffer waits for the suite lock before a suite or build starts.
import fcntl, os, sys
NAME = {name!r}
SUBCOMMANDS = {subcommands!r}
HERE = os.path.dirname(os.path.abspath(__file__))

def real():
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or os.path.abspath(entry) == HERE:
            continue
        candidate = os.path.join(entry, NAME)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    sys.exit("alloy pipeline guard: no " + NAME + " on PATH")

def take(fd, name):
    # The suite lock, exclusively. Inside a project wrapper that holds its
    # own test lock, wait only briefly, then refuse: a longer wait could close
    # a cycle with the head, whose check holds the suite lock while its own
    # wrapper waits for the lock this wrapper holds.
    import time
    nested = sorted(k for k, v in os.environ.items() if k.endswith("_TEST_LOCK_HELD") and v)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    except BlockingIOError:
        pass
    if not nested:
        sys.stderr.write("alloy: this run works in a pipeline buffer; " + name + " waits until the "
                         "landing gate of the run in the primary checkout frees the test lock\\n")
        sys.stderr.flush()
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    try:
        grace = float(os.environ.get({nested_env!r}) or {nested_wait!r})
    except ValueError:
        grace = {nested_wait!r}
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        time.sleep(0.05)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            pass
    sys.stderr.write("alloy: this run works in a pipeline buffer and the landing gate of the run in "
                     "the primary checkout is running a check; " + name + " is refused here (it runs "
                     "inside a test wrapper that holds " + ", ".join(nested) + ", and waiting could "
                     "deadlock with the gate). Do not retry: Alloy runs the checks itself once this "
                     "work has moved into the primary checkout.\\n")
    sys.stderr.flush()
    os._exit({refused})

args = sys.argv[1:]
first = next((arg for arg in args if not arg.startswith("-")), None)
lock = os.environ.get({lock_env!r})
if lock and not os.environ.get({held_env!r}) and (SUBCOMMANDS is None or first in SUBCOMMANDS):
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as exc:
        sys.exit("alloy pipeline guard: cannot open the suite lock " + lock + ": " + str(exc))
    take(fd, NAME)
    os.set_inheritable(fd, True)
    os.environ[{held_env!r}] = lock
path = real()
os.execv(path, [path, *args])
"""

_PLUGIN = """# Alloy pipeline guard (docs/pipeline.md, rule 3): pytest in a speculative
# run's buffer -- however started: pytest, python -m pytest, uv run, a venv's
# bin/pytest -- waits for the suite lock before it collects anything.
import fcntl, os, sys

_held = None


def take(fd, name):
    # The suite lock, exclusively. Inside a project wrapper that holds its
    # own test lock, wait only briefly, then refuse: a longer wait could close
    # a cycle with the head, whose check holds the suite lock while its own
    # wrapper waits for the lock this wrapper holds.
    import time
    nested = sorted(k for k, v in os.environ.items() if k.endswith("_TEST_LOCK_HELD") and v)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    except BlockingIOError:
        pass
    if not nested:
        sys.stderr.write("alloy: this run works in a pipeline buffer; " + name + " waits until the "
                         "landing gate of the run in the primary checkout frees the test lock\\n")
        sys.stderr.flush()
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    try:
        grace = float(os.environ.get({nested_env!r}) or {nested_wait!r})
    except ValueError:
        grace = {nested_wait!r}
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        time.sleep(0.05)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            pass
    sys.stderr.write("alloy: this run works in a pipeline buffer and the landing gate of the run in "
                     "the primary checkout is running a check; " + name + " is refused here (it runs "
                     "inside a test wrapper that holds " + ", ".join(nested) + ", and waiting could "
                     "deadlock with the gate). Do not retry: Alloy runs the checks itself once this "
                     "work has moved into the primary checkout.\\n")
    sys.stderr.flush()
    os._exit({refused})


def _acquire():
    global _held
    lock = os.environ.get({lock_env!r})
    if not lock or os.environ.get({held_env!r}):
        return
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
    take(fd, "pytest")
    os.set_inheritable(fd, True)
    os.environ[{held_env!r}] = lock
    _held = fd


_acquire()
"""


def suite_lock_path(root: Path) -> Path:
    """The suite lock of a pipelined Alloy root (`ALLOY_PIPELINE_SUITE_LOCK`
    overrides it, e.g. with one machine-wide file for several roots)."""
    override = os.environ.get(SUITE_LOCK_ENV, "").strip()
    return Path(override).expanduser() if override else Path(root) / "pipeline-suites.lock"


def write_guard(directory: Path) -> Path:
    """Write the guard (command shims and the pytest plugin) into
    `directory`, idempotently; returns it."""
    import sys

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    files = {
        name: _SHIM.format(
            python=sys.executable,
            name=name,
            subcommands=None if subs is None else sorted(subs),
            lock_env=SUITE_LOCK_ENV,
            held_env=SUITE_LOCK_HELD_ENV,
            nested_env=NESTED_WAIT_ENV,
            nested_wait=NESTED_WAIT_S,
            refused=REFUSED_EXIT,
        )
        for name, subs in GUARDED_COMMANDS.items()
    }
    files[f"{GUARD_PLUGIN}.py"] = _PLUGIN.format(
        lock_env=SUITE_LOCK_ENV,
        held_env=SUITE_LOCK_HELD_ENV,
        nested_env=NESTED_WAIT_ENV,
        nested_wait=NESTED_WAIT_S,
        refused=REFUSED_EXIT,
    )
    for name, text in files.items():
        target = directory / name
        try:
            if target.read_text(encoding="utf-8") == text:
                continue
        except OSError:
            pass
        tmp = directory / f".{name}.{os.getpid()}.tmp"
        tmp.write_text(text, encoding="utf-8")
        tmp.chmod(0o755 if not name.endswith(".py") else 0o644)
        tmp.replace(target)
    return directory


def guard_env(directory: Path, lock: Path, *, base_env: dict[str, str] | Any) -> dict[str, str]:
    """The variables a speculative run's harness gets over `base_env`: the
    shims first on PATH, the plugin on PYTHONPATH and in PYTEST_ADDOPTS, and
    the lock to wait for."""
    directory = str(directory)

    def prepend(name: str) -> str:
        current = base_env.get(name, "")
        return f"{directory}{os.pathsep}{current}" if current else directory

    addopts = base_env.get("PYTEST_ADDOPTS", "")
    return {
        "PATH": prepend("PATH"),
        "PYTHONPATH": prepend("PYTHONPATH"),
        "PYTEST_ADDOPTS": f"-p {GUARD_PLUGIN} {addopts}".strip(),
        SUITE_LOCK_ENV: str(lock),
    }


@contextlib.asynccontextmanager
async def holding_suite_lock(lock: Path | None, *, poll_s: float = 0.2):
    """Hold the suite lock around one check the scheduler process runs; a
    no-op without a lock (depth 1) or inside a process that holds it."""
    import fcntl

    if lock is None or os.environ.get(SUITE_LOCK_HELD_ENV):
        yield
        return
    Path(lock).parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    try:
        waited = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not waited:
                    log.info("pipeline: a check waits for the suite lock %s (an agent's suite in a buffer holds it)", lock)
                    waited = True
                await asyncio.sleep(poll_s)
        yield
    finally:
        os.close(fd)


# -- the durable record -----------------------------------------------------------

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS pipeline_slots (
        slot INTEGER PRIMARY KEY,
        path TEXT NOT NULL,
        state TEXT NOT NULL,
        role TEXT,
        bead_id TEXT,
        run_id TEXT,
        base_commit TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        last_used_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS pipeline_runs (
        run_id TEXT PRIMARY KEY,
        bead_id TEXT NOT NULL,
        slot INTEGER,
        head_run_id TEXT,
        head_bead_id TEXT,
        base_commit TEXT,
        started_at TEXT NOT NULL,
        waiting_since TEXT,
        wait_s REAL NOT NULL DEFAULT 0,
        sessions_json TEXT NOT NULL DEFAULT '[]',
        promoted_at TEXT,
        promoted_base TEXT,
        ended_at TEXT,
        outcome TEXT,
        reason TEXT,
        parked_patch TEXT,
        parked_base TEXT
    )""",
)
_TABLES = ("pipeline_slots", "pipeline_runs")
_ADDED_COLUMNS = {
    "pipeline_runs": {
        "parked_patch": "TEXT",
        "parked_base": "TEXT",
    },
}
"""Columns added after the tables first shipped: a database created by an
older Alloy gains them in place on its first pipeline write (`ALTER TABLE ...
ADD COLUMN`, additive only). Reads never migrate."""


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    for table, columns in _ADDED_COLUMNS.items():
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for column, declaration in columns.items():
            if column in existing:
                continue
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise  # another process added it meanwhile: fine; anything else is not


@dataclass
class Registry:
    """Every buffer worktree and every speculative run, in alloy.db. Reads
    never create the tables: a root that never pipelined keeps its database
    exactly as it was."""

    store: Any

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self.store.connect() as conn:
            for statement in _SCHEMA:
                conn.execute(statement)
            _add_missing_columns(conn)
            yield conn

    def exists(self) -> bool:
        with self.store.connect() as conn:
            marks = ",".join("?" for _ in _TABLES)
            row = conn.execute(
                f"SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name IN ({marks})", _TABLES
            ).fetchone()
        return bool(row and row[0] == len(_TABLES))

    def _read(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        if not self.exists():
            return []
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    # -- slots

    def slots(self) -> list[dict[str, Any]]:
        return self._read("SELECT * FROM pipeline_slots ORDER BY slot")

    def slot(self, index: int) -> dict[str, Any] | None:
        rows = self._read("SELECT * FROM pipeline_slots WHERE slot = ?", (index,))
        return rows[0] if rows else None

    def slot_of_run(self, run_id: str) -> dict[str, Any] | None:
        rows = self._read("SELECT * FROM pipeline_slots WHERE run_id = ?", (run_id,))
        return rows[0] if rows else None

    def reserve(self, *, slots: int, bead_id: str, path_for: Callable[[int], Path]) -> int:
        """Book the lowest free slot for `bead_id`; BufferBusy when `slots`
        buffers are already in use. One transaction: two callers can never
        both get the last slot."""
        now = utcnow().isoformat()
        with self._write() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = {row["slot"]: dict(row) for row in conn.execute("SELECT * FROM pipeline_slots").fetchall()}
            busy = [row for row in rows.values() if row["state"] != SLOT_IDLE]
            if len(busy) >= slots:
                raise BufferBusy(
                    f"all {slots} pipeline buffer(s) in use: "
                    + ", ".join(f"slot-{row['slot']} ({row['bead_id']})" for row in busy)
                )
            index = next(i for i in range(1, slots + 1) if i not in rows or rows[i]["state"] == SLOT_IDLE)
            path = str(path_for(index))
            if index in rows:
                conn.execute(
                    "UPDATE pipeline_slots SET path = ?, state = ?, role = ?, bead_id = ?, run_id = NULL, "
                    "updated_at = ? WHERE slot = ?",
                    (path, SLOT_SPECULATIVE, ROLE_SPECULATIVE, bead_id, now, index),
                )
            else:
                conn.execute(
                    "INSERT INTO pipeline_slots (slot, path, state, role, bead_id, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (index, path, SLOT_SPECULATIVE, ROLE_SPECULATIVE, bead_id, now, now),
                )
        return index

    def update_slot(self, index: int, **fields: Any) -> None:
        fields["updated_at"] = utcnow().isoformat()
        columns = ", ".join(f"{key} = ?" for key in fields)
        with self._write() as conn:
            conn.execute(f"UPDATE pipeline_slots SET {columns} WHERE slot = ?", (*fields.values(), index))

    def drop_slot(self, index: int) -> None:
        if not self.exists():
            return
        with self._write() as conn:
            conn.execute("DELETE FROM pipeline_slots WHERE slot = ?", (index,))

    # -- speculative runs

    def start_run(self, run_id: str, *, bead_id: str, slot: int | None, head_run_id, head_bead_id, base: str) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO pipeline_runs (run_id, bead_id, slot, head_run_id, head_bead_id, "
                "base_commit, started_at) VALUES (?,?,?,?,?,?,?)",
                (run_id, bead_id, slot, head_run_id, head_bead_id, base, utcnow().isoformat()),
            )

    def run(self, run_id: str) -> dict[str, Any] | None:
        rows = self._read("SELECT * FROM pipeline_runs WHERE run_id = ?", (run_id,))
        return rows[0] if rows else None

    def runs(self, since: str | None = None) -> list[dict[str, Any]]:
        if since:
            return self._read("SELECT * FROM pipeline_runs WHERE started_at >= ? ORDER BY started_at", (since,))
        return self._read("SELECT * FROM pipeline_runs ORDER BY started_at")

    def update_run(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        columns = ", ".join(f"{key} = ?" for key in fields)
        with self._write() as conn:
            conn.execute(f"UPDATE pipeline_runs SET {columns} WHERE run_id = ?", (*fields.values(), run_id))

    def end_wait(self, run_id: str) -> None:
        """Bank the time since `waiting_since` into `wait_s`."""
        row = self.run(run_id)
        if not row or not row.get("waiting_since"):
            return
        try:
            since = datetime.fromisoformat(row["waiting_since"])
        except ValueError:
            since = utcnow()
        waited = max(0.0, (utcnow() - since).total_seconds())
        self.update_run(run_id, waiting_since=None, wait_s=float(row.get("wait_s") or 0) + waited)

    def add_session(self, run_id: str, session_id: str) -> None:
        row = self.run(run_id)
        if row is None:
            return
        sessions = set(json.loads(row.get("sessions_json") or "[]"))
        if session_id in sessions:
            return
        sessions.add(session_id)
        self.update_run(run_id, sessions_json=json.dumps(sorted(sessions)))

    def sessions(self, run_id: str) -> frozenset[str]:
        row = self.run(run_id)
        if row is None:
            return frozenset()
        try:
            return frozenset(json.loads(row.get("sessions_json") or "[]"))
        except ValueError:
            return frozenset()

    def record_parked(self, run_id: str, patch: str | None, base: str | None) -> None:
        """Where a given-back run's work was saved, and the commit it applies to."""
        if patch and self.run(run_id) is not None:
            self.update_run(run_id, parked_patch=str(patch), parked_base=base or None)

    def finish_run(self, run_id: str, *, outcome: str, reason: str = "") -> None:
        row = self.run(run_id)
        if row is None or row.get("ended_at"):
            return
        if row.get("waiting_since"):
            self.end_wait(run_id)
        self.update_run(run_id, ended_at=utcnow().isoformat(), outcome=outcome, reason=reason)


def close_promoted(store: Any, run_id: str, *, outcome: str, reason: str = "") -> bool:
    """Close the open `pipeline_runs` row of a promoted run that has just
    ended (`Store.finish_run`); True when it did. An unpromoted row is left
    to the pipeline's own booking (`book_abort`, recovery), and a root that
    never pipelined is not touched."""
    registry = Registry(store)
    row = registry.run(run_id)
    if row is None or row.get("ended_at") or not row.get("promoted_at"):
        return False
    registry.finish_run(run_id, outcome=outcome, reason=reason)
    return True


# -- buffers --------------------------------------------------------------------

LOCK_DIR = "pipeline-locks"
"""`<root>/pipeline-locks/slot-N.lock`: one `flock` per buffer, outside the
buffer directory (which a release may remove) and outside `pipeline/` (which
the sweep keeps free of anything unregistered)."""


@dataclass
class _Guard:
    rlock: threading.RLock = field(default_factory=threading.RLock)
    depth: int = 0
    fd: int | None = None


_GUARDS: dict[tuple[str, int], _Guard] = {}
_GUARDS_LOCK = threading.Lock()


def buffer_lock_path(root: Path, index: int) -> Path:
    return Path(root) / LOCK_DIR / f"slot-{index}.lock"


@contextlib.contextmanager
def _buffer_guard(root: Path, index: int, *, wait: bool = True) -> Iterator[None]:
    """Exclusive use of one buffer, across threads and processes: a release
    (save, reset, mark idle), a sweep and a preparation never work on the same
    buffer at once. Within this process the guard is reentrant and `wait`
    decides whether to wait for another thread; another process's holder is
    never waited for (BufferInUse). A process that dies drops its `flock`, so
    a stale holder never blocks recovery."""
    import fcntl

    key = (str(Path(root).resolve()), index)
    with _GUARDS_LOCK:
        guard = _GUARDS.setdefault(key, _Guard())
    if not guard.rlock.acquire(blocking=wait):
        raise BufferInUse(f"slot-{index}: another thread of this process is working on it")
    try:
        if guard.depth == 0:
            path = buffer_lock_path(root, index)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise BufferInUse(f"slot-{index}: another process is still releasing or preparing it") from None
            except BaseException:
                os.close(fd)  # ENOLCK, EOPNOTSUPP, an interrupt: never leak the descriptor
                raise
            guard.fd = fd
        guard.depth += 1
        try:
            yield
        finally:
            guard.depth -= 1
            if guard.depth == 0 and guard.fd is not None:
                os.close(guard.fd)
                guard.fd = None
    finally:
        guard.rlock.release()


@dataclass
class Buffers:
    """The bounded pool of speculative worktrees under `<root>/pipeline/`."""

    repo: Path
    root: Path
    store: Any
    settings: PipelineSettings = field(default_factory=PipelineSettings)

    def __post_init__(self) -> None:
        self.repo = Path(self.repo).resolve()
        self.root = Path(self.root).resolve()
        self.registry = Registry(self.store)

    @property
    def dir(self) -> Path:
        return buffer_dir(self.root)

    def path_for(self, index: int) -> Path:
        return self.dir / f"slot-{index}"

    def _emit(self, action: str, reason: str, *, bead: str = "-", run: str | None = None, **extra: Any) -> None:
        try:
            self.store.events.emit(EVENT_PIPELINE, bead=bead, run=run, reason=reason, action=action, **extra)
        except Exception:
            log.warning("could not record pipeline event %s", action, exc_info=True)

    # -- acquire / release

    def acquire(self, bead_id: str, base: str) -> tuple[int, Path]:
        """A clean buffer detached at `base`, booked for `bead_id`."""
        index = self.registry.reserve(slots=self.settings.slots, bead_id=bead_id, path_for=self.path_for)
        path = self.path_for(index)
        try:
            with _buffer_guard(self.root, index, wait=False):
                try:
                    created = self._prepare(path, base)
                except Exception:
                    log.exception("pipeline buffer %s could not be prepared; removing it", path)
                    self.remove(index, "could not be prepared")
                    raise
        except BufferInUse as exc:
            self.registry.update_slot(index, state=SLOT_IDLE, bead_id=None, run_id=None)
            raise BufferBusy(str(exc)) from exc
        now = utcnow().isoformat()
        self.registry.update_slot(index, base_commit=base, last_used_at=now)
        if created:
            self._emit("buffer-created", f"created pipeline buffer {path} at {base[:12]}", bead=bead_id, slot=index)
        return index, path

    def bind(self, index: int, run_id: str) -> None:
        self.registry.update_slot(index, run_id=run_id)

    def _valid(self, path: Path) -> bool:
        if not (path / ".git").exists():
            return False
        return _common_dir(path) == _common_dir(self.repo)

    def _prepare(self, path: Path, base: str) -> bool:
        """Create the worktree, or reset an existing one, at `base`. True when created."""
        if self._valid(path):
            if self._reset(path, base):
                return False
            log.warning("pipeline buffer %s did not reset cleanly; recreating it", path)
        self._remove_worktree(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        _git(["worktree", "add", "--detach", "--force", str(path), base], self.repo, check=True)
        log.info("pipeline: created buffer %s at %s", path, base[:12])
        return True

    def _reset(self, path: Path, base: str) -> bool:
        """Back to a clean detached `base`; ignored build output is kept (the
        double-buffering point: the next bead reuses the warm caches)."""
        steps = (
            ["checkout", "-q", "--detach", "--force", base],
            ["clean", "-fdq"],
            ["reset", "-q", "--hard"],
        )
        for args in steps:
            if _git(args, path).returncode != 0:
                return False
        head = _git(["rev-parse", "HEAD"], path).stdout.strip()
        return head == base and not _git(["status", "--porcelain"], path).stdout.strip()

    def release(self, index: int, *, save: bool = True) -> str | None:
        """Save the buffer's uncommitted work as a patch under `<root>/parked/`
        (None when there was none, or `save` is off because the work already
        moved into the checkout), reset it clean and mark it idle -- or
        remove it when it outgrew `slot_max_mib`.

        Work that cannot be saved is never reset away: the buffer is
        quarantined instead (`SLOT_QUARANTINED`, a `stalled` attention event)
        and every later sweep tries again. Slow (git, `du`): call it off the
        event loop. BufferInUse while another process holds the buffer."""
        with _buffer_guard(self.root, index):
            return self._release(index, save=save)

    def _release(self, index: int, *, save: bool) -> str | None:
        row = self.registry.slot(index)
        path = Path(row["path"]) if row else self.path_for(index)
        patch: str | None = None
        if self._valid(path):
            if save:
                try:
                    patch = self._save(path, (row or {}).get("bead_id") or "unknown")
                except BackupFailed as exc:
                    self._quarantine(index, row or {}, path, str(exc))
                    return None
            head = _git(["rev-parse", "HEAD"], path).stdout.strip()
            if not head or not self._reset(path, head):
                self.remove(index, "did not reset cleanly")
                return patch
        else:
            self.remove(index, "not a worktree of this repository")
            return patch
        size = _dir_mib(path) if self.settings.slot_max_mib is not None else None
        if size is not None and size > self.settings.slot_max_mib:
            self.remove(index, f"{size} MiB is over the {self.settings.slot_max_mib} MiB cap")
            return patch
        self.registry.update_slot(index, state=SLOT_IDLE, bead_id=None, run_id=None, last_used_at=utcnow().isoformat())
        return patch

    def _save(self, path: Path, bead_id: str) -> str | None:
        """Save the buffer's work under `<root>/parked/`: the working tree
        against HEAD (`<bead>-pipeline-<hash>.patch`) and, when the index
        holds work the tree does not show, the staged state as well
        (`<bead>-pipeline-<hash>.staged.patch`). None when there is no work.

        BackupFailed (nothing written is kept) unless the backup provably
        holds all of it: every git command succeeded; the tree patch covers
        exactly the paths whose content differs from HEAD plus the untracked
        files, and reverse-applies to the tree; the staged patch
        reverse-applies to the index; and every path `git status` lists is in
        one of the two. Files are named by content: retrying the same state
        never writes another copy."""
        listed = _checked_changes(path)  # also refuses changed submodules
        if not listed:
            return None
        tree = _tree_changes(path)
        data = _backup_patch(path) if tree else b""
        staged = _staged_patch(path)
        digest = hashlib.sha256(data + b"\0" + staged).hexdigest()[:12]
        parked = self.root / "parked"
        main = parked / f"{bead_id}-pipeline-{digest}.patch"
        cached = parked / f"{bead_id}-pipeline-{digest}.staged.patch"
        written: list[Path] = []
        try:
            for target, content in ((main, data), (cached, staged)):
                if content:
                    _write_once(target, content)
                    written.append(target)
            covered = _patch_files(path, main) if data else set()
            if covered != set(tree):
                raise BackupFailed(f"the saved patch {main} leaves out {sorted(set(tree) ^ covered)[:5]}")
            if data:
                check = _git(["apply", "-R", "--check", "--binary", str(main)], path)
                if check.returncode != 0:
                    raise BackupFailed(f"the saved patch {main} does not match the tree: {check.stderr.strip()[:200]}")
            staged_files: set[str] = set()
            if staged:
                staged_files = _patch_files(path, cached)
                check = _git(["apply", "--cached", "-R", "--check", "--binary", str(cached)], path)
                if check.returncode != 0:
                    raise BackupFailed(f"the staged patch {cached} does not match the index: {check.stderr.strip()[:200]}")
            missing = sorted(set(listed) - covered - staged_files)
            if missing:
                raise BackupFailed(f"changed paths in no saved patch: {missing[:5]}")
        except BaseException:
            for target in written:
                target.unlink(missing_ok=True)
            raise
        saved = main if data else cached
        log.info(
            "pipeline: saved the work of %s in %s to %s (%d bytes%s)",
            bead_id,
            path,
            saved,
            len(data) or len(staged),
            f", staged state in {cached}" if staged and data else "",
        )
        return str(saved)

    def _quarantine(self, index: int, row: dict[str, Any], path: Path, why: str) -> None:
        """Keep a buffer whose work could not be saved exactly as it is."""
        from alloy.events import EVENT_STALLED

        bead = row.get("bead_id") or "-"
        first = row.get("state") != SLOT_QUARANTINED
        if self.registry.slot(index) is not None:
            self.registry.update_slot(index, state=SLOT_QUARANTINED)
        reason = (
            f"pipeline: the work of {bead} in buffer {path} could not be saved ({why}); the buffer is kept "
            "untouched and no speculative run starts until it is freed. Free space under "
            f"{self.root / 'parked'} (the sweep retries every few minutes) or copy the work out and "
            "remove the buffer by hand"
        )
        log.error("%s", reason)
        if first:
            try:
                self.store.events.emit(
                    EVENT_STALLED, bead=bead, run=row.get("run_id"), reason=reason, stage="pipeline", slot=index
                )
            except Exception:
                log.warning("could not record the quarantine of %s", path, exc_info=True)

    # -- removal

    def remove(self, index: int, why: str) -> None:
        row = self.registry.slot(index)
        path = Path(row["path"]) if row else self.path_for(index)
        self._remove_worktree(path)
        self.registry.drop_slot(index)
        log.info("pipeline: removed buffer %s (%s)", path, why)
        self._emit("buffer-removed", f"removed pipeline buffer {path}: {why}", slot=index)

    def _remove_worktree(self, path: Path) -> None:
        if not is_buffer_path(self.root, path) or path.resolve() == self.dir.resolve():
            # Never delete anything outside <root>/pipeline/ (or the directory itself).
            raise RuntimeError(f"refusing to remove {path}: not a pipeline buffer")
        if path.exists() or path.is_symlink():
            _git(["worktree", "remove", "--force", "--force", str(path)], self.repo)
        if path.exists() or path.is_symlink():
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        _git(["worktree", "prune"], self.repo)

    def git_worktrees(self) -> list[Path]:
        """`git worktree list` entries inside `<root>/pipeline/`."""
        proc = _git(["worktree", "list", "--porcelain"], self.repo, read_only=True)
        paths = [Path(line.split(" ", 1)[1]) for line in proc.stdout.splitlines() if line.startswith("worktree ")]
        return [path for path in paths if is_buffer_path(self.root, path)]

    # -- garbage collection

    def sweep(self, *, live_run_ids: set[str] | frozenset[str], now: datetime | None = None) -> list[str]:
        """Bring `<root>/pipeline/` back to what the registry and the depth
        allow. A buffer whose run is live is never touched. Returns what it did."""
        if not self.registry.exists() and not self.dir.exists():
            return []
        now = now or utcnow()
        actions: list[str] = []
        for row in self.registry.slots():
            if not (row.get("run_id") and row["run_id"] in live_run_ids):
                actions += self._sweep_slot(row, now)
        registered = {Path(row["path"]).resolve() for row in self.registry.slots()}
        actions += self._sweep_strays(registered, live_run_ids)
        _git(["worktree", "prune"], self.repo)
        if not self.settings.enabled and self.dir.exists() and not any(self.dir.iterdir()):
            self.dir.rmdir()
        return actions

    def _sweep_slot(self, row: dict[str, Any], now: datetime) -> list[str]:
        """One registered buffer whose run is not live; skipped while a
        release of it is still at work."""
        try:
            with _buffer_guard(self.root, row["slot"], wait=False):
                current = self.registry.slot(row["slot"])
                return self._sweep_idle_or_ended(dict(current), now) if current else []
        except BufferInUse as exc:
            log.info("pipeline: sweep skips %s", exc)
            return [f"skipped slot-{row['slot']}: its release is still at work"]

    def _sweep_idle_or_ended(self, row: dict[str, Any], now: datetime) -> list[str]:
        index, path = row["slot"], Path(row["path"])
        actions: list[str] = []
        if row["state"] != SLOT_IDLE:
            # A run that ended without releasing its buffer: keep its work.
            patch = self.release(index)
            row = self.registry.slot(index)
            if row is None:
                return actions + [f"released slot-{index}"]
            if row["state"] == SLOT_QUARANTINED:
                # Its work could not be saved: never removed, whatever the depth.
                return actions + [f"kept quarantined slot-{index} of {row.get('bead_id')}"]
            actions.append(f"released slot-{index} of {row.get('bead_id')}" + (f" (work in {patch})" if patch else ""))
        why = None
        if index > self.settings.slots:
            why = f"beyond pipeline depth {self.settings.depth}"
        elif not self._valid(path):
            why = "missing or broken"
        elif _older(
            row.get("last_used_at") or row.get("updated_at"), now, timedelta(hours=self.settings.slot_idle_hours)
        ):
            why = f"idle for over {self.settings.slot_idle_hours:g} h"
        if why is not None:
            self.remove(index, why)
            actions.append(f"removed slot-{index}: {why}")
        return actions

    def _sweep_strays(self, registered: set[Path], live_run_ids: set[str] | frozenset[str]) -> list[str]:
        """Directories under `<root>/pipeline/` and git worktrees there that
        the registry does not know, and transplant patches of dead runs."""
        actions: list[str] = []
        for child in sorted(self.dir.iterdir()) if self.dir.exists() else []:
            if child.is_file() and child.name.startswith("transplant-") and child.suffix == ".patch":
                if child.name[len("transplant-") : -len(".patch")] not in live_run_ids:
                    child.unlink(missing_ok=True)
                continue
            if child.resolve() in registered:
                continue
            self._remove_worktree(child)
            log.warning("pipeline: removed unregistered %s", child)
            self._emit("buffer-removed", f"removed unregistered {child}")
            actions.append(f"removed unregistered {child.name}")
        for path in self.git_worktrees():
            if path.resolve() not in registered:
                self._remove_worktree(path)
                actions.append(f"removed unregistered worktree {path}")
        return actions


def _older(stamp: str | None, now: datetime, age: timedelta) -> bool:
    if not stamp:
        return True
    try:
        then = datetime.fromisoformat(stamp)
    except ValueError:
        return True
    return now - then >= age


# -- transplant ------------------------------------------------------------------


REFUSED_OVERLAP = "overlap"
"""A commit since the base changed a file the buffer changed too."""
REFUSED_APPLY = "apply"
"""The buffer's patch does not apply to the checkout."""
REFUSED_CHANGED_SET = "changed-set"
"""After applying, the checkout's changed set differed from the buffer's (undone)."""
REFUSED_SUBMODULE = "submodule"
REFUSED_DIRTY = "dirty"
"""The primary checkout was not clean."""
REFUSED_NOT_ANCESTOR = "not-ancestor"
"""The buffer's base is no longer an ancestor of HEAD."""
REFUSED_ROW_MOVED = "row-moved"
"""The run row moved on (cancelled or taken over) before the commit point."""
REFUSED_ABORTED = "aborted"
"""An abort (operator cancel, stop) arrived while the patch was being applied."""
REFUSED_ERROR = "error"
"""Anything else: git failed, the checkout could not be read, an exception."""


@dataclass
class TransplantResult:
    ok: bool
    reason: str = ""
    base: str = ""
    files: list[str] = field(default_factory=list)
    """Moved: every file moved into the checkout. Refused as `overlap`: the
    overlapping files."""
    patch: Path | None = None
    kind: str = ""
    """Why it was refused (`REFUSED_*`); empty when it went through."""
    buffer_files: list[str] = field(default_factory=list)
    """Every file the buffer changed, as far as it was read."""


def transplant(
    repo: Path,
    buffer: Path,
    base: str,
    patch_path: Path,
    *,
    before_apply: Callable[[], None] | None = None,
    exclude: Iterable[str] = (),
) -> TransplantResult:
    """Apply everything the buffer changed since `base` to the primary
    checkout `repo` as uncommitted changes, on whatever HEAD it has now.

    Refuses (and leaves `repo` untouched) when the checkout is not clean,
    when `base` is no longer an ancestor of HEAD, when a commit since `base`
    touched a file the buffer changed (the stricter of the two possible
    rules: even a clean textual merge is refused), or when the patch does not
    apply. `before_apply` runs right before the checkout is touched (the
    caller records the durable 'transplanting' mark there)."""
    repo, buffer = Path(repo), Path(buffer)
    exclude = tuple(exclude)
    # What the buffer changed, read-only, so a refusal says what it threw away.
    # Never a reason to fail: a missing buffer is refused below, as before.
    try:
        seen = checkout_changes(buffer, exclude=exclude)
    except (OSError, subprocess.SubprocessError):
        seen = []

    def refuse(kind: str, why: str, **extra: Any) -> TransplantResult:
        return TransplantResult(False, why, kind=kind, buffer_files=extra.pop("buffer_files", seen), **extra)

    head = _transplant_precheck(repo, buffer, base, exclude)
    if isinstance(head, TransplantResult):
        head.buffer_files = seen
        return head
    snapshot = _snapshot(buffer, base, exclude)
    if isinstance(snapshot, TransplantResult):
        snapshot.buffer_files = seen
        return snapshot
    tree_id, mine = snapshot
    if not mine:
        return TransplantResult(True, "nothing to transplant", base=head)
    mine = sorted(mine)
    moved = set(_changed_names([base, head], repo)) if base != head else set()
    overlap = sorted(set(mine) & moved)
    if overlap:
        why = f"commits since its base {base[:12]} changed files this bead also changed: {', '.join(overlap[:10])}"
        return refuse(REFUSED_OVERLAP, why, base=head, files=overlap, buffer_files=mine)
    refused = _write_patch(repo, buffer, base, tree_id, patch_path)
    if refused is not None:
        return refuse(refused[0], refused[1], base=head, buffer_files=mine)
    if before_apply is not None:
        before_apply()
    applied = _git(["apply", "--binary", str(patch_path)], repo)
    if applied.returncode != 0:
        # `git apply` is all-or-nothing: a failure left the checkout as it was.
        why = f"applying the buffer's patch failed: {applied.stderr.strip()[:300]}"
        return refuse(REFUSED_APPLY, why, base=head, buffer_files=mine)
    now = checkout_changes(repo, exclude=exclude)
    if set(now) != set(mine):
        undo_transplant(repo, patch_path)
        unexpected = sorted(set(now) ^ set(mine))[:10]
        why = f"after the transplant the checkout changed {unexpected} unexpectedly; undone"
        return refuse(REFUSED_CHANGED_SET, why, buffer_files=mine)
    return TransplantResult(True, base=head, files=mine, patch=patch_path, buffer_files=mine)


def _transplant_precheck(repo: Path, buffer: Path, base: str, exclude: tuple[str, ...]) -> str | TransplantResult:
    """HEAD when the transplant may go on to snapshot the buffer; else its
    refusal: a dirty checkout, a rewritten base, an unreadable buffer or a
    changed submodule."""
    dirty = checkout_changes(repo, exclude=exclude)
    if dirty:
        why = f"the primary checkout is not clean ({', '.join(dirty[:5])})"
        return TransplantResult(False, why, kind=REFUSED_DIRTY)
    head = _git(["rev-parse", "HEAD"], repo).stdout.strip()
    if base != head and not _is_ancestor(repo, base, head):
        why = f"the buffer's base {base[:12]} is not an ancestor of HEAD {head[:12]}"
        return TransplantResult(False, why, kind=REFUSED_NOT_ANCESTOR)
    try:
        _changed, submodules = _status_changes(buffer, exclude)
    except BackupFailed as exc:
        return TransplantResult(False, f"could not read the buffer's changes: {exc}", kind=REFUSED_ERROR)
    if submodules:
        why = (
            f"the buffer changed submodule(s) {', '.join(submodules[:5])}; a transplant carries only the "
            "gitlink, never the edits inside"
        )
        return TransplantResult(False, why, kind=REFUSED_SUBMODULE)
    return head


def _snapshot(buffer: Path, base: str, exclude: tuple[str, ...]) -> tuple[str, list[str]] | TransplantResult:
    """Stage the buffer's work in its own index and write it as a tree (no
    commit, no ref): (tree id, paths changed since `base`)."""
    if _git(["add", "-A", "--", ".", *_own_excludes(exclude)], buffer).returncode != 0:
        return TransplantResult(False, f"could not stage the buffer's work in {buffer}", kind=REFUSED_ERROR)
    tree = _git(["write-tree"], buffer)
    if tree.returncode != 0:
        why = f"could not snapshot the buffer: {tree.stderr.strip()[:200]}"
        return TransplantResult(False, why, kind=REFUSED_ERROR)
    tree_id = tree.stdout.strip()
    return tree_id, _changed_names([base, tree_id], buffer)


def _write_patch(repo: Path, buffer: Path, base: str, tree_id: str, patch_path: Path) -> tuple[str, str] | None:
    """Write the buffer's binary patch and check it applies to `repo`; (refusal
    class, why) when not, or None."""
    diff = subprocess.run(
        ["git", "diff", "--binary", "--full-index", "--no-renames", base, tree_id],
        cwd=str(buffer),
        capture_output=True,
        timeout=GIT_TIMEOUT_S,
    )
    if diff.returncode != 0:
        return REFUSED_ERROR, f"could not diff the buffer: {diff.stderr.decode(errors='replace')[:200]}"
    patch_path.parent.mkdir(parents=True, exist_ok=True)
    patch_path.write_bytes(diff.stdout)
    check = _git(["apply", "--check", "--binary", str(patch_path)], repo)
    if check.returncode != 0:
        return REFUSED_APPLY, f"the buffer's patch does not apply: {check.stderr.strip()[:300]}"
    return None


def undo_transplant(repo: Path, patch_path: Path) -> bool:
    """Reverse a transplant's patch in `repo`; True when the checkout is back."""
    if not Path(patch_path).is_file():
        return False
    if _git(["apply", "-R", "--check", "--binary", str(patch_path)], repo).returncode != 0:
        return False
    return _git(["apply", "-R", "--binary", str(patch_path)], repo).returncode == 0


# -- bookkeeping ------------------------------------------------------------------


def book_abort(engine: Any, run_id: str, bead_id: str, reason: str, *, expect: dict[str, Any] | None) -> bool:
    """Book a speculative run cancelled and hand its bead back (`ready`,
    unless a human moved it meanwhile): the bead runs again in place later.
    `expect` is the (status, pid) CAS of `Store.update_run`."""
    from alloy import beads as bd
    from alloy.models import Outcome
    from alloy.outbox import deliver_pending
    from alloy.procs import pid_alive, terminate_group
    from alloy.store import RUN_CANCELLED

    store = engine.store
    for call in store.active_calls(run_id):
        harness_pid = call.get("pid")
        if harness_pid and pid_alive(harness_pid):
            terminate_group(int(harness_pid), grace_s=5.0)
        store.discard_call(call["call_id"])
    reason = reason if reason.startswith(REASON_PREFIX) else REASON_PREFIX + reason
    booked = store.finish_run(
        run_id,
        status=RUN_CANCELLED,
        outcome=Outcome.CANCELLED.value,
        reason=reason,
        bead_id=bead_id,
        outbox=[
            ("status", {"status": bd.STATUS_READY, "if_status_in": [bd.STATUS_IMPLEMENTING, bd.STATUS_WAITING_HUMAN]}),
            ("note", {"text": f"alloy: {reason}"}),
        ],
        expect=expect,
    )
    if booked:
        try:
            deliver_pending(store, engine.beads, bead_id=bead_id)
        except Exception:
            log.warning("%s: bd delivery after the pipeline abort failed; the outbox retries", bead_id, exc_info=True)
        log.warning("%s: run %s %s", bead_id, run_id, reason)
    Registry(store).finish_run(run_id, outcome=STATE_ABORTED, reason=reason)
    return booked


def recover(engine: Any, settings: PipelineSettings, *, live_run_ids: Iterable[str] = ()) -> list[str]:
    """Crash recovery and garbage collection, whatever the depth: a
    speculative run whose process is gone and that never moved into the
    checkout is booked cancelled (bead back to ready, work saved under
    `<root>/parked/`), a half-done transplant is undone, and then `sweep`.
    A promoted run (its row names the primary checkout) is left to the
    ordinary orphan adoption. A root that never pipelined is not touched."""
    buffers = Buffers(repo=engine.repo, root=engine.paths.root, store=engine.store, settings=settings)
    live = set(live_run_ids)
    if not buffers.registry.exists() and not buffers.dir.exists():
        return []
    actions: list[str] = []
    for run_id in sorted(_recovery_candidates(engine, buffers.registry) - live):
        actions += _recover_run(engine, buffers, run_id)
    actions += buffers.sweep(live_run_ids=live)
    for action in actions:
        log.info("pipeline recovery: %s", action)
    return actions


def _recovery_candidates(engine: Any, registry: Registry) -> set[str]:
    """Every run a buffer, an open speculative record or a run row ties to a buffer."""
    ids = {row["run_id"] for row in registry.slots() if row.get("run_id")}
    ids |= {row["run_id"] for row in registry.runs() if not row.get("ended_at")}
    ids |= {r["run_id"] for r in engine.store.active_runs() if is_buffer_path(engine.paths.root, r.get("worktree"))}
    return ids


def _recover_run(engine: Any, buffers: Buffers, run_id: str) -> list[str]:
    from alloy.procs import pid_alive
    from alloy.store import RUN_CLAIMING, RUN_RUNNING, RUN_WAITING_HUMAN

    store, repo, registry = engine.store, Path(engine.repo).resolve(), buffers.registry
    record = store.get_run(run_id)
    pid = (record or {}).get("pid")
    if pid and pid_alive(pid) and pid != os.getpid():
        log.warning("pipeline: run %s of %s is live in pid %s; leaving it", run_id, record["bead_id"], pid)
        return []
    worktree = (record or {}).get("worktree")
    promoted = bool(worktree) and Path(worktree).resolve() == repo
    slot = registry.slot_of_run(run_id)
    actions: list[str] = []
    if not promoted and slot is not None and slot["state"] == SLOT_TRANSPLANTING:
        actions += _undo_interrupted(engine, buffers, run_id, slot)
    patch_file = None
    if slot is not None:
        try:
            patch_file = buffers.release(slot["slot"], save=not promoted)
        except BufferInUse as exc:
            log.warning("pipeline: recovery leaves slot-%s for a later sweep: %s", slot["slot"], exc)
        except Exception:
            log.exception("pipeline: could not release slot-%s", slot["slot"])
    _record_recovered_park(registry, run_id, patch_file, slot)
    status = (record or {}).get("status")
    if record is None:
        registry.finish_run(run_id, outcome="missing", reason="no run row")
    elif not promoted and status in (RUN_RUNNING, RUN_CLAIMING, RUN_WAITING_HUMAN):
        saved = f"; its work is saved to {patch_file}" if patch_file else ""
        reason = (
            f"{REASON_PREFIX}speculative run interrupted before it moved into the checkout "
            f"(scheduler restart or crash){saved}; the bead runs again in place"
        )
        if book_abort(engine, run_id, record["bead_id"], reason, expect={"status": status, "pid": pid}):
            actions.append(f"booked {run_id} ({record['bead_id']}) cancelled")
            buffers._emit("recovered", reason, bead=record["bead_id"], run=run_id)
    elif status in ("done", "failed", "cancelled"):
        registry.finish_run(run_id, outcome=status, reason=record.get("outcome_reason") or "")
    return actions


def _record_recovered_park(registry: Registry, run_id: str, patch: str | None, slot: dict[str, Any] | None) -> None:
    if not patch:
        return
    try:
        registry.record_parked(run_id, patch, (slot or {}).get("base_commit"))
    except Exception:
        log.warning("pipeline: could not record where %s's work was parked", run_id, exc_info=True)


def _undo_interrupted(engine: Any, buffers: Buffers, run_id: str, slot: dict[str, Any]) -> list[str]:
    """A crash between applying a transplant and the run row's update."""
    repo = Path(engine.repo).resolve()
    if undo_transplant(repo, transplant_patch(engine.paths.root, run_id)):
        buffers._emit("recovered", f"undid an interrupted transplant of run {run_id}", run=run_id)
        return [f"undid the interrupted transplant of {run_id}"]
    if checkout_changes(repo):
        from alloy.events import EVENT_STALLED

        why = (
            f"pipeline: an interrupted transplant of run {run_id} could not be undone; the primary "
            f"checkout {repo} has changes nobody owns -- inspect, then commit, stash or remove them"
        )
        log.error("%s", why)
        engine.store.events.emit(
            EVENT_STALLED, bead=slot.get("bead_id") or "-", run=run_id, reason=why, stage="pipeline"
        )
    return []


def status(engine: Any) -> dict[str, Any] | None:
    """`alloy status`'s pipeline section; None for a root that never pipelined."""
    registry = Registry(engine.store)
    if not registry.exists():
        return None
    slots = [
        {
            "slot": row["slot"],
            "path": row["path"],
            "state": row["state"],
            "bead": row.get("bead_id"),
            "run": row.get("run_id"),
            "base": row.get("base_commit"),
            "since": row.get("updated_at"),
        }
        for row in registry.slots()
    ]
    open_runs = [
        {
            "run": row["run_id"],
            "bead": row["bead_id"],
            "head_bead": row.get("head_bead_id"),
            "started_at": row["started_at"],
            "waiting_since": row.get("waiting_since"),
        }
        for row in registry.runs()
        if not row.get("ended_at") and not row.get("promoted_at")
    ]
    return {"slots": slots, "speculative": open_runs}


# -- selection helpers ----------------------------------------------------------------

_PATH_TOKEN = re.compile(r"(?<![\w./-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z][\w]{0,7})(?![\w/])")


def predicted_paths(text: str) -> set[str]:
    """Repository paths the bead text names: tokens with at least one `/`
    and a file extension (`packages/x/lib/a.dart`, `docs/plan.md`). Cheap
    and deterministic; it only ever makes speculation more conservative."""
    found = set()
    for match in _PATH_TOKEN.finditer(text or ""):
        token = match.group(1).strip("./")
        if "/" in token and not token.startswith(("http:", "https:")):
            found.add(token)
    return found


def overlapping(predicted: Iterable[str], changed: Iterable[str]) -> list[str]:
    """Predicted paths that are, or contain, a changed path."""
    changed = list(changed)
    hits = []
    for path in sorted(set(predicted)):
        prefix = path.rstrip("/") + "/"
        if any(item == path or item.startswith(prefix) for item in changed):
            hits.append(path)
    return hits


def available_mib(meminfo: Path = Path("/proc/meminfo")) -> int | None:
    """MemAvailable in MiB, or None when unknown."""
    try:
        for line in Path(meminfo).read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _usage(call: dict[str, Any]) -> dict[str, Any]:
    try:
        usage = json.loads(call.get("usage_json") or "{}")
    except ValueError:
        return {}
    return usage if isinstance(usage, dict) else {}


def _first(usage: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = usage.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return None


def call_spend(calls: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """What `agent_calls` rows cost: `pre_calls`, `pre_agent_s`,
    `pre_cost_usd` (notional for subscription runners), `pre_uncached_in`
    and `pre_out` tokens. Uncached input is the input count less the cached
    count where the runner reports one (OpenAI-style counts include the
    cached tokens; Claude's `input_tokens` already leaves them out)."""
    calls = list(calls)
    cost = uncached = out = 0.0
    for call in calls:
        usage = _usage(call)
        cost += _first(usage, "cost_usd", "total_cost_usd") or 0.0
        given = _first(usage, "input_tokens", "inputTokens", "prompt_tokens") or 0
        cached = _first(usage, "cached_input_tokens", "cached_tokens") or 0
        uncached += max(0, given - cached)
        out += _first(usage, "output_tokens", "outputTokens", "completion_tokens") or 0
    return {
        "pre_calls": len(calls),
        "pre_agent_s": round(sum(float(c.get("duration_s") or 0) for c in calls), 1),
        "pre_cost_usd": round(cost, 4),
        "pre_uncached_in": int(uncached),
        "pre_out": int(out),
    }


def red_gate_checks(store: Any, run_id: str | None, since: datetime) -> int:
    """Landing-gate checks of `run_id` that ended at or after `since` (a check
    already running when the speculation started counts) and did not pass
    (exit code other than 0, or timed out)."""
    from alloy.check_stats import STAGE_GATE

    if not run_id:
        return 0
    with store.connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM check_runs WHERE run_id = ? AND stage = ? AND COALESCE(ended_at, started_at) >= ? "
            "AND ((exit_code IS NOT NULL AND exit_code != 0) OR timed_out = 1)",
            (run_id, STAGE_GATE, since.isoformat()),
        ).fetchone()
    return int(row[0] if row else 0)


# -- the scheduler's handle on one speculative run ----------------------------------------


@dataclass(eq=False)
class SpeculativeHandle:
    """One speculative run, from the scheduler's side. The engine stores it
    on the RunContext as `ctx.pipeline`; `RunContext.run_check` awaits
    `before_check`, which parks the run until the scheduler `promote`s it
    (its work then lives in the primary checkout) or `abort`s it."""

    bead_id: str
    recipe: str
    store: Any
    head_bead_id: str | None = None
    head_run_id: str | None = None
    slot: int | None = None
    path: Path | None = None
    base: str = ""
    run_id: str | None = None
    task: asyncio.Task | None = None
    state: str = STATE_STARTING
    abort_reason: str | None = None
    operator_cancel: bool = False
    promoted: Worktree | None = None
    checkout_note: str = ""
    transplanting: bool = False
    """The scheduler is moving the work into the checkout (a thread is
    applying the patch): an abort is recorded but waits for it (`abort`)."""
    started_at: datetime = field(default_factory=utcnow)
    locks: contextlib.ExitStack = field(default_factory=contextlib.ExitStack)
    discovered_from_head: bool = False
    """The bead is a bug an Alloy run of the head bead filed
    (`alloy_discovered_in_run`), for the refusal events."""
    refusal: dict[str, Any] | None = None
    """Set when the transplant was refused: `class`, `files`, `buffer_files`
    (`_speculate` emits the `refused` event once the work is parked)."""
    given_back: dict[str, Any] | None = None
    """Set when the run ended before its first check: `class` (the graph's
    outcome) and `buffer_files` (`given-back` event)."""
    head_left_gate: bool = False
    """The head left its landing gate since this run started (its gate went
    red): the watcher compares their changes (`overlap-detected`)."""
    overlap_checked_at: float | None = None
    overlap_reported: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.registry = Registry(self.store)
        self._boundary = asyncio.Event()
        self._wake = asyncio.Event()

    @property
    def at_boundary(self) -> bool:
        return self._boundary.is_set() and self.promoted is None and self.abort_reason is None

    def note_session(self, session_id: str | None) -> None:
        """A harness session opened in the buffer: it cannot be continued
        after the transplant (its history names buffer paths)."""
        if session_id and self.promoted is None and self.run_id:
            try:
                self.registry.add_session(self.run_id, session_id)
            except Exception:
                log.warning("could not record session %s", session_id, exc_info=True)

    async def before_check(self, ctx: Any) -> None:
        """The transplant point: no check of a speculative run ever starts
        in the buffer. Parks the run (stage `pipeline-wait`, the wait banked
        as paused time) until the scheduler promotes it -- then returns with
        `ctx` moved onto the primary checkout -- or aborts it, which cancels
        the run's task. Returns at once after promotion."""
        if self.promoted is not None:
            return
        if self.abort_reason is not None:
            raise asyncio.CancelledError(self.abort_reason)
        previous = getattr(ctx, "_stage", None)
        self.state = STATE_WAITING
        ctx.set_stage(STAGE_WAIT)
        if self.run_id:
            self.store.mark_paused(self.run_id)
            self.registry.update_run(self.run_id, waiting_since=utcnow().isoformat())
        log.info("%s: speculative run %s waits at its transplant point", self.bead_id, self.run_id)
        self._boundary.set()
        try:
            await self._wake.wait()
        finally:
            if self.run_id:
                self.store.mark_resumed(self.run_id)
                self.registry.end_wait(self.run_id)
        if self.promoted is None:
            raise asyncio.CancelledError(self.abort_reason or f"{REASON_PREFIX}woken without a transplant")
        ctx.worktree = self.promoted
        if self.checkout_note:
            ctx.checkout_note = self.checkout_note
        if self.run_id:
            ctx.foreign_sessions = frozenset(ctx.foreign_sessions) | self.registry.sessions(self.run_id)
        self.state = STATE_PROMOTED
        if previous:
            ctx.set_stage(previous)

    async def wait_boundary_or_done(self) -> None:
        if self.task is None or self.task.done() or self._boundary.is_set():
            return
        waiter = asyncio.ensure_future(self._boundary.wait())
        try:
            await asyncio.wait({self.task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()

    def promote(self, worktree: Worktree, note: str) -> None:
        self.promoted = worktree
        self.checkout_note = note
        self._wake.set()

    def abort(self, reason: str) -> None:
        """Give the bead back: cancel the run's task wherever it is (its
        harness dies with it); `Engine.run_speculative` books the run
        cancelled and the bead ready, and the buffer is released.

        During a transplant only the reason is recorded: tearing the run
        down would drop the checkout lock and reset the buffer while the
        patch is being applied. The scheduler's `_promote` sees the reason
        once the apply is over, undoes it and aborts the run then."""
        if self.promoted is not None:
            return
        if self.abort_reason is None:
            self.abort_reason = reason if reason.startswith(REASON_PREFIX) else REASON_PREFIX + reason
            self.state = STATE_ABORTED
        if self.transplanting:
            return
        if self.task is not None and not self.task.done():
            self.task.cancel()

    def describe(self) -> dict[str, Any]:
        return {
            "bead": self.bead_id,
            "run": self.run_id,
            "recipe": self.recipe,
            "slot": self.slot,
            "path": str(self.path) if self.path else None,
            "base": self.base,
            "state": self.state,
            "head_bead": self.head_bead_id,
            "started_at": self.started_at.isoformat(),
        }
