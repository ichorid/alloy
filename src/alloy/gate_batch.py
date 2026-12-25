"""Gate batching: one landing gate per group of landings (docs/plans/gate-batching.md).

Off unless a recipe sets `gate_batching: {enabled: true}` (`mode: count`, a
group of `batch_size`) or `gate_batching: {mode: marked}` (groups by
judgement: alloy.gate_policy decides per landing; a gate-now landing with
pending landings before it is recorded with `gate_request`, and the scheduler
runs the group's gate right after it). Then:

- `landing_gate` defers a bead's gate (`defer_reason` is None) and the bead
  lands with the `Alloy-Gate: pending` trailer; the engine records a row here
  (`record_landing`).
- Between beads the scheduler asks `due()` and runs `run_batch_gate()`: the
  gate checks for the union of the pending landings' paths on a private
  checkout of the captured HEAD. Green clears the batch and moves `refs/alloy/gate-green`.
  Red reruns the red checks on private checkouts of recorded landings and
  their parents. A landing that introduced the tip's failure is reopened, and
  `holder()` holds every other bead until a batch gate is green again.
- `pending_reachable()` is the push guard (`alloy gate pending --fail-if-pending`);
  `request()` (`alloy gate request`) asks the scheduler for the group's gate
  before a push or a lane merge.

State lives in tables of `alloy.db`, created on first use:
`gate_batch_landings` (one row per landing), `gate_batch_status` (one row
per repository: idle / red / red-unattributed / bisecting, plus a pending
request), `gate_decisions` (every landing's gate decision and its reason) and
`gate_batch_runs` (every group gate: size, result, duration), which `alloy
stats gate` reports.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import cmp_to_key
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Iterable, Iterator

import yaml

from alloy import beads as bd
from alloy import check_stats
from alloy.config import CommandSpec, ConfigError, RecipeConfig, discover_recipes
from alloy.lanes import DEFAULT_LANE, root_lane
from alloy.models import CheckRequest, CheckResult, utcnow
from alloy.procs import pid_alive
from alloy.store import RUN_CLAIMING, RUN_RUNNING

log = logging.getLogger("alloy.gate_batch")

GATE_TRAILER = "Alloy-Gate: pending"
GREEN_REF = "refs/alloy/gate-green"
LANE_GREEN_REFS = "refs/alloy/gate-green-lanes"
LANE_BRANCH_REFS = "refs/alloy/gate-branches"
VERIFIED_REFS = "refs/alloy/gate-verified"
WAIVED_REFS = "refs/alloy/gate-waived"
RUN_TRAILER = "Alloy-Run"
META_GATE_STATE = "alloy_gate_state"
"""Bead metadata: pending / green / red. (`alloy_gate` is the here/defer/auto
mark, alloy.gate_policy.)"""
META_GATE_REOPENED = "alloy_gate_reopened"
STAGE_BATCH_GATE = "batch-gate"
EVENT_GATE_BATCH = "gate-batch"

PENDING, GREEN, RED = "pending", "green", "red"
IDLE, BISECTING, RED_UNATTRIBUTED = "idle", "bisecting", "red-unattributed"


class CheckoutBusy(RuntimeError):
    """Another Alloy operation owns the checkout."""


class CheckoutChanged(RuntimeError):
    """The checkout no longer matches the tree this gate set out to test."""


@contextmanager
def checkout_lock(repo: Path, *, gate: bool = False) -> Iterator[None]:
    """Serialize gates against each other and against every run in the checkout.

    Lock the directory itself, so all Alloy roots for this checkout contend on
    the same inode and runs in repositories without batching create no file.
    """
    fd = os.open(repo, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if gate else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            owner = "an Alloy run or batch gate" if gate else "a batch gate"
            raise CheckoutBusy(f"{repo}: the checkout is in use by {owner}") from exc
        yield
    finally:
        os.close(fd)


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS gate_batch_landings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repo TEXT NOT NULL,
        bead_id TEXT NOT NULL,
        run_id TEXT,
        sha TEXT NOT NULL,
        paths_json TEXT NOT NULL,
        recipe TEXT,
        batch_size INTEGER NOT NULL,
        state TEXT NOT NULL,
        created_at TEXT NOT NULL,
        resolved_at TEXT,
        note TEXT,
        gate_request INTEGER NOT NULL DEFAULT 0,
        epic TEXT,
        rule TEXT,
        reason TEXT,
        est_gate_s REAL
    )""",
    """CREATE TABLE IF NOT EXISTS gate_batch_status (
        repo TEXT PRIMARY KEY,
        state TEXT NOT NULL,
        culprit TEXT,
        red_after_id INTEGER,
        branch TEXT,
        head TEXT,
        updated_at TEXT NOT NULL,
        detail TEXT,
        request TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS gate_decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repo TEXT NOT NULL,
        run_id TEXT,
        bead_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        mark TEXT,
        action TEXT NOT NULL,
        rule TEXT NOT NULL,
        reason TEXT NOT NULL,
        files INTEGER,
        packages INTEGER,
        p_fail REAL,
        est_gate_s REAL,
        group_size INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS gate_batch_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repo TEXT NOT NULL,
        batch TEXT NOT NULL,
        reason TEXT,
        landings INTEGER NOT NULL,
        checks INTEGER NOT NULL,
        result TEXT NOT NULL,
        culprit TEXT,
        started_at TEXT NOT NULL,
        ended_at TEXT NOT NULL,
        duration_s REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS gate_batch_checks (
        landing_id INTEGER PRIMARY KEY,
        commands_json TEXT NOT NULL
    )""",
)


@contextmanager
def _conn(store) -> Iterator[Any]:
    with store.connect() as conn:
        for statement in _SCHEMA:
            conn.execute(statement)
        yield conn


def _has_tables(store) -> bool:
    """Read paths never create the tables: a repository whose recipes never
    batch keeps its alloy.db exactly as it was."""
    with store.connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name IN"
            " ('gate_batch_landings', 'gate_batch_status')"
        ).fetchone()
    return bool(row and row[0] == 2)


# -- state ------------------------------------------------------------------------


def status(store, repo: Path | str) -> dict[str, Any]:
    if not _has_tables(store):
        return {"repo": str(repo), "state": IDLE}
    with store.connect() as conn:
        row = conn.execute("SELECT * FROM gate_batch_status WHERE repo = ?", (str(repo),)).fetchone()
    return dict(row) if row else {"repo": str(repo), "state": IDLE}


def _set_status(store, repo: Path | str, state: str, *, red_landing_id: int | None = None, **fields: Any) -> None:
    """Replace the repository's status row; a pending `request` is kept
    unless `request=` is passed (None clears it)."""
    with _conn(store) as conn:
        if red_landing_id is not None:
            conn.execute(
                "UPDATE gate_batch_landings SET state = ?, note = ? WHERE id = ?",
                (RED, fields["detail"], red_landing_id),
            )
        _write_status(conn, repo, state, **fields)


def _write_status(conn, repo: Path | str, state: str, **fields: Any) -> None:
    conn.execute(
        "INSERT INTO gate_batch_status (repo, state, culprit, red_after_id, branch, head, updated_at, detail, request)"
        " VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(repo) DO UPDATE SET state = excluded.state,"
        " culprit = excluded.culprit, red_after_id = excluded.red_after_id, branch = excluded.branch,"
        " head = excluded.head, updated_at = excluded.updated_at, detail = excluded.detail,"
        " request = CASE WHEN ? THEN excluded.request ELSE gate_batch_status.request END",
        (
            str(repo),
            state,
            fields.get("culprit"),
            fields.get("red_after_id"),
            fields.get("branch"),
            fields.get("head"),
            utcnow().isoformat(),
            fields.get("detail"),
            fields.get("request"),
            "request" in fields,
        ),
    )


def request(store, repo: Path | str, why: str) -> int:
    """`alloy gate request`: run the group's gate at the next pick (before a
    push or a lane merge). Returns the number of open landings it covers."""
    with _conn(store) as conn:
        conn.execute(
            "INSERT INTO gate_batch_status (repo, state, updated_at, request) VALUES (?,?,?,?)"
            " ON CONFLICT(repo) DO UPDATE SET request = excluded.request",
            (str(repo), IDLE, utcnow().isoformat(), why),
        )
    return len(open_rows(store, repo))


def open_rows(store, repo: Path | str) -> list[dict[str, Any]]:
    """Landings not yet covered by a green batch gate (pending or red), oldest first."""
    if not _has_tables(store):
        return []
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM gate_batch_landings WHERE repo = ? AND state IN (?, ?) ORDER BY id",
            (str(repo), PENDING, RED),
        ).fetchall()
        has_checks = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'gate_batch_checks'"
        ).fetchone()
        commands = (
            {
                row["landing_id"]: json.loads(row["commands_json"])
                for row in conn.execute(
                    "SELECT landing_id, commands_json FROM gate_batch_checks JOIN gate_batch_landings"
                    " ON id = landing_id WHERE repo = ? AND state IN (?, ?)",
                    (str(repo), PENDING, RED),
                )
            }
            if has_checks
            else {}
        )
    return [dict(row) | {"paths": json.loads(row["paths_json"]), "commands": commands.get(row["id"])} for row in rows]


def is_red(store, repo: Path | str) -> bool:
    return status(store, repo)["state"] in (RED, RED_UNATTRIBUTED, BISECTING)


def is_culprit(store, repo: Path | str, bead_id: str) -> bool:
    state = status(store, repo)
    return state["state"] == RED and state.get("culprit") == bead_id


def unsettled_landing_runs(store, repo: Path, rows=None) -> set[str]:
    """Runs that committed and recorded a landing but have yet to settle."""
    landings = {row["run_id"] for row in (open_rows(store, repo) if rows is None else rows)}
    if not landings:
        return set()
    return {run["run_id"] for run in store.active_runs(repo) if run["run_id"] in landings}


def recorded_landing(store, repo: Path, run_id: str) -> str | None:
    if not _has_tables(store):
        return None
    with store.connect() as conn:
        row = conn.execute(
            "SELECT sha FROM gate_batch_landings WHERE repo = ? AND run_id = ? ORDER BY id DESC LIMIT 1",
            (str(repo), run_id),
        ).fetchone()
    if row is None:
        return None
    sha = row["sha"]
    if not _is_ancestor(repo, sha, _head(repo)):
        raise CheckoutChanged(f"the recorded landing {sha[:12]} is missing from HEAD")
    return sha


# -- landing ----------------------------------------------------------------------


def _matches(paths: Iterable[str], globs: Iterable[str]) -> list[str]:
    from alloy.recipes.landing_gate import path_matches

    return sorted({path for path in paths for glob in globs if path_matches(path, glob)})


def defer_reason(
    recipe: RecipeConfig,
    changed: list[str],
    selected: list[CommandSpec],
    *,
    store,
    repo: Path | str,
    budget_landed: bool,
    trusted_command: str = "",
) -> tuple[bool, str]:
    """(defer?, why) for a bead about to run its landing gate. Never defers
    unless `gate_batching.enabled`; then not for a gate-always path, a red
    batch, an empty selection or a budget-landed stop."""
    spec = recipe.gate_batching
    if not spec.enabled:
        return False, "gate batching off"
    if not selected:
        return False, "no gate check selected"
    if budget_landed:
        return False, "a budget-landed stop runs its own gate"
    always = _matches(changed, spec.gate_always)
    if always:
        return False, f"touches gate_always paths ({', '.join(always[:3])})"
    if is_red(store, repo):
        return False, "the gate batch is red: every landing runs its own gate until it is green"
    if any(not can_batch(check, trusted_command, repo=repo) for check in selected):
        return False, "a selected command must run its own gate"
    rows = open_rows(store, repo)
    cap = min([spec.group_cap, *(row["batch_size"] for row in rows)])
    if len(rows) >= cap:
        return False, f"the gate batch is at its group cap ({cap}); this landing runs its own gate"
    return True, f"deferred to the batch gate ({len(selected)} check(s))"


def record_landing(
    store,
    beads,
    *,
    repo: Path | str,
    bead_id: str,
    run_id: str,
    sha: str,
    paths: list[str],
    recipe: str,
    batch_size: int,
    deferred: bool,
    gate_request: bool = False,
    epic: str | None = None,
    rule: str | None = None,
    reason: str | None = None,
    est_gate_s: float | None = None,
    commands: list[str] | None = None,
) -> int:
    """One `gate_batch_landings` row for a landed commit; the bead's
    `alloy_gate_state` metadata says it waits for a batch gate.
    `batch_size` is the group cap (`GateBatchSpec.group_cap`);
    `gate_request` asks for the group's gate right after this landing."""
    note = "deferred" if deferred else "own gate ran (batch red)"
    with _conn(store) as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT id FROM gate_batch_landings WHERE repo = ? AND run_id = ? AND sha = ?",
            (str(repo), run_id, sha),
        ).fetchone()
        if existing is not None:
            return int(existing["id"])
        repo_path = Path(repo)
        ref = green_ref(repo_path, store.path.parent)
        branch = _symbolic_ref(repo_path, _branch_binding(ref))
        if not branch:
            run = conn.execute("SELECT branch FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            recorded = _local_branch_ref(run["branch"]) if run is not None else _symbolic_ref(repo_path, "HEAD")
            tip = _ref_commit(repo_path, recorded)
            landing = _ref_commit(repo_path, sha)
            if tip and landing and _is_ancestor(repo_path, landing, tip):
                branch = _bind_lane_branch(conn, repo_path, ref, initial=recorded)
        if branch and not _ref_commit(repo_path, ref):
            published = _ref_commit(repo_path, _origin_ref(branch))
            if published:
                _seed_green(repo_path, ref, branch, published)
        cursor = conn.execute(
            "INSERT INTO gate_batch_landings (repo, bead_id, run_id, sha, paths_json, recipe, batch_size, state,"
            " created_at, note, gate_request, epic, rule, reason, est_gate_s) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(repo),
                bead_id,
                run_id,
                sha,
                json.dumps(sorted(set(paths))),
                recipe,
                batch_size,
                PENDING,
                utcnow().isoformat(),
                note,
                int(gate_request),
                epic,
                rule,
                reason,
                est_gate_s,
            ),
        )
        row_id = int(cursor.lastrowid)
        if commands is not None:
            conn.execute("INSERT INTO gate_batch_checks VALUES (?, ?)", (row_id, json.dumps(commands)))
    _bead_metadata(beads, bead_id, PENDING)
    return row_id


def record_decision(
    store,
    *,
    repo: Path | str,
    run_id: str | None,
    bead_id: str,
    mode: str,
    mark: str | None,
    action: str,
    rule: str,
    reason: str,
    files: int | None,
    packages: int | None,
    p_fail: float | None,
    est_gate_s: float | None,
    group_size: int,
) -> None:
    """A `gate_decisions` row (`alloy stats gate`). Never fatal."""
    try:
        with _conn(store) as conn:
            conn.execute(
                "INSERT INTO gate_decisions (repo, run_id, bead_id, mode, mark, action, rule, reason, files, packages,"
                " p_fail, est_gate_s, group_size, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(repo),
                    run_id,
                    bead_id,
                    mode,
                    mark,
                    action,
                    rule,
                    reason,
                    files,
                    packages,
                    p_fail,
                    est_gate_s,
                    group_size,
                    utcnow().isoformat(),
                ),
            )
    except Exception:
        log.warning("%s: could not record the gate decision", bead_id, exc_info=True)


def commit_message(bead, pending: dict[str, Any] | None, *, run_id: str | None = None) -> str:
    """Mark a batch member in Git before the ledger records it."""
    message = f"{bead.id}: {bead.title}"
    if pending and (pending.get("deferred") or run_id):
        message += f"\n\n{GATE_TRAILER}"
        if run_id:
            message += f"\n{RUN_TRAILER}: {run_id}"
    return message


def committed_landing(repo: Path, base: str, run_id: str, *, bead_id: str | None = None) -> str | None:
    """Find a commit left by this run before it recorded or settled its landing."""
    fmt = (
        f"--format=%H%x00%s%x00%(trailers:key={RUN_TRAILER},valueonly,separator=%x2C)"
        "%x00%(trailers:key=Alloy-Gate,valueonly,separator=%x2C)"
    )
    commits = _git(repo, "log", fmt, "--fixed-strings", f"--grep={RUN_TRAILER}: {run_id}", f"{base}..HEAD")
    for line in commits.stdout.splitlines():
        sha, subject, owner, gate = line.split("\0", 3)
        if owner == run_id and gate == PENDING and (bead_id is None or subject.startswith(f"{bead_id}: ")):
            return sha
    return None


def _bead_metadata(beads, bead_id: str, value: str) -> None:
    if beads is None:
        return
    try:
        beads.set_metadata(bead_id, {META_GATE_STATE: value})
    except Exception:
        log.warning("%s: could not set %s=%s", bead_id, META_GATE_STATE, value, exc_info=True)


# -- scheduling -------------------------------------------------------------------


def due(store, repo: Path | str, *, queue_empty: bool, beads=None) -> str | None:
    """Why the batch gate should run now, or None."""
    rows = open_rows(store, repo)
    state = status(store, repo)
    if state["state"] == BISECTING:
        return "restore an interrupted gate-batch bisect"
    requested = state.get("request")
    if not rows:
        _clear_request(store, repo, requested)
        return None
    if requested:
        return f"requested ({requested}) over {len(rows)} landing(s)"
    if state["state"] == RED_UNATTRIBUTED:
        return None  # Wait for an operator request after a fix by hand.
    if state["state"] == RED:
        return _red_due(state, rows, beads)
    asked = [row for row in rows if row.get("gate_request")]
    if asked:
        last = asked[-1]
        return f"gate requested by {last['bead_id']} ({last.get('rule') or 'here'}) over {len(rows)} landing(s)"
    size = min(int(row["batch_size"]) for row in rows)
    if len(rows) >= size:
        return f"{len(rows)} pending landing(s) >= group cap {size}"
    if queue_empty:
        return f"queue empty with {len(rows)} pending landing(s)"
    return None


def _clear_request(store, repo: Path | str, request: str | None) -> None:
    if request:
        with store.connect() as conn:
            conn.execute(
                "UPDATE gate_batch_status SET request = NULL WHERE repo = ? AND request = ?", (str(repo), request)
            )


def _red_due(state, rows, beads) -> str | None:
    if _culprit_landed_again(state, rows):
        return "the red batch's culprit landed again"
    if beads is not None and _reopened_culprit_closed(beads, state, rows):
        return "the red batch's reopened culprit closed"
    return None


def _culprit_landed_again(state, rows) -> bool:
    after = state.get("red_after_id") or 0
    return any(row["id"] > after and row["bead_id"] == state["culprit"] for row in rows)


def _reopened_culprit_closed(beads, state, rows) -> bool:
    culprit = state["culprit"]
    if not any(row["bead_id"] == culprit and row["note"] == f"reopened: {state['detail']}" for row in rows):
        return False
    try:
        return beads.show(culprit).status == bd.STATUS_DONE
    except (bd.BeadsError, OSError):
        log.warning("%s: could not read the gate-batch culprit; leaving the batch held", culprit, exc_info=True)
        return False


def holder(store, repo: Path | str, bead_id: str) -> tuple[str, str] | None:
    """(holder, why) while a batch is red and `bead_id` is not its culprit."""
    state = status(store, repo)
    if state["state"] == RED and state.get("culprit") and state["culprit"] != bead_id:
        return state["culprit"], f"gate batch red; {state['culprit']} must land its fix first: {state.get('detail')}"
    if state["state"] in (RED_UNATTRIBUTED, BISECTING):
        return "gate-batch", f"gate batch {state['state']}: {state.get('detail') or ''}".strip()
    return None


# -- git ------------------------------------------------------------------------


_GIT_CHECKOUT_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_NAMESPACE", "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE",
    "GIT_QUARANTINE_PATH", "GIT_IMPLICIT_WORK_TREE", "GIT_REPLACE_REF_BASE",
    "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
)


def _git(repo: Path, *args: str, check: bool = True, data: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--no-replace-objects", *args], cwd=repo,
        env={key: value for key, value in os.environ.items() if key not in _GIT_CHECKOUT_ENV},
        capture_output=True, text=True, check=check, timeout=120, input=data,
    )


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _branch(repo: Path) -> str | None:
    proc = _git(repo, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    return proc.stdout.strip() or None


def _is_ancestor(repo: Path, sha: str, tip: str) -> bool:
    proc = _git(repo, "merge-base", "--is-ancestor", sha, tip, check=False)
    if proc.returncode not in (0, 1):
        proc.check_returncode()
    return proc.returncode == 0


def _require_checkout(engine, head: str, branch: str | None) -> None:
    if not branch or not branch.startswith("refs/heads/"):
        raise CheckoutChanged("batch gate requires HEAD on its local landing branch")
    if _head(engine.repo) != head:
        raise CheckoutChanged(f"HEAD changed during the batch gate (expected {head[:12]})")
    if _symbolic_ref(engine.repo, "HEAD") != branch or _ref_commit(engine.repo, branch) != head:
        raise CheckoutChanged(f"batch gate requires HEAD on its landing branch {branch}")
    if dirty := engine.primary_checkout_dirty():
        raise CheckoutChanged(dirty)


def green_ref(repo: Path, root: Path) -> str:
    """The main checkout keeps the original ref. Other lane roots get their own."""
    git_dir = _git(repo, "rev-parse", "--absolute-git-dir").stdout.strip()
    common_dir = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    if Path(git_dir).resolve() == Path(common_dir).resolve() and root_lane(root) == DEFAULT_LANE:
        return GREEN_REF
    lane_key = hashlib.sha256(f"{repo.resolve()}\0{root.resolve()}".encode()).hexdigest()[:24]
    return f"{LANE_GREEN_REFS}/{lane_key}"


def _branch_binding(ref: str) -> str:
    return f"{LANE_BRANCH_REFS}/{ref.rsplit('/', 1)[-1]}"


def _symbolic_ref(repo: Path, ref: str) -> str | None:
    return _git(repo, "symbolic-ref", "--no-recurse", "-q", ref, check=False).stdout.strip() or None


def _local_branch_ref(branch: str | None) -> str | None:
    return f"refs/heads/{branch}" if branch and branch != "HEAD" else None


def _ref_commit(repo: Path, ref: str | None) -> str | None:
    if ref is None:
        return None
    result = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}", check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def require_landing_branch(store, repo: Path) -> None:
    current = _symbolic_ref(repo, "HEAD")
    branch = _symbolic_ref(repo, _branch_binding(green_ref(repo, store.path.parent)))
    if branch and current != branch:
        raise CheckoutChanged(f"batch landing requires HEAD on its landing branch {branch}")
    if not current or not current.startswith("refs/heads/"):
        raise CheckoutChanged("batch landing requires HEAD on a local branch")


def _bind_lane_branch(
    conn, repo: Path, ref: str, *, initial: str | None = None, legacy: str | None = None
) -> str | None:
    binding = _branch_binding(ref)
    if branch := _symbolic_ref(repo, binding):
        return branch
    # Prefer the run ledger's recorded branch. Older in-place runs stored
    # an empty string, so use the attached checkout after validating the batch history.
    history = conn.execute(
        "SELECT DISTINCT runs.branch FROM gate_batch_landings "
        "LEFT JOIN runs ON gate_batch_landings.run_id = runs.run_id WHERE gate_batch_landings.repo = ?",
        (str(repo),),
    ).fetchall()
    branches = {row["branch"] for row in history} - {""}
    if not history:
        branch = initial
    elif not branches:
        branch = legacy
    elif len(branches) == 1:
        branch = _local_branch_ref(next(iter(branches)))
    else:
        return None
    if branch:
        _git(repo, "update-ref", "--stdin", data=f"symref-create {binding} {branch}\n", check=False)
    return _symbolic_ref(repo, binding)


def _publish_refs(repo: Path, updates: dict[str, str], *, branch_tip: tuple[str, str] | None = None) -> None:
    commands = "".join(f"option no-deref\nupdate {ref} {sha}\n" for ref, sha in updates.items())
    if branch_tip is not None:
        branch, head = branch_tip
        commands = f"option no-deref\nverify {branch} {head}\n" + commands
    _git(repo, "update-ref", "--stdin", data=commands)


def _origin_ref(branch: str | None) -> str | None:
    if branch and branch.startswith("refs/heads/"):
        return f"refs/remotes/origin/{branch.removeprefix('refs/heads/')}"
    return None


def _seed_green(repo: Path, ref: str, branch: str, published: str) -> str:
    tip = _ref_commit(repo, branch)
    if not tip or not _is_ancestor(repo, published, tip):
        raise CheckoutChanged(f"cannot seed {ref}: {_origin_ref(branch)} is not an ancestor of {branch}")
    # Create once. The seed is a verification base, with no exact-tip push proof.
    result = _git(repo, "update-ref", "--stdin", check=False, data=(
        f"verify {branch} {tip}\noption no-deref\ncreate {ref} {published}\n"
    ))
    if green := _ref_commit(repo, ref):
        return green
    raise CheckoutChanged(f"could not seed {ref}: {result.stderr.strip()}")


def _seed_lane_base(store, repo: Path, ref: str, *, enabled: Callable[[], bool]) -> str | None:
    if green := _ref_commit(repo, ref):
        return green
    current = _symbolic_ref(repo, "HEAD")
    bound = _symbolic_ref(repo, _branch_binding(ref))
    branch = bound or current
    published = _ref_commit(repo, _origin_ref(branch))
    if not branch or not published or (bound is None and not enabled()):
        return None
    if current != branch:
        raise CheckoutChanged(f"cannot seed {ref}: check out its landing branch {branch}")
    if bound is None:
        with _conn(store) as conn:
            bound = _bind_lane_branch(conn, repo, ref, initial=branch, legacy=branch)
        if bound != branch:
            raise CheckoutChanged(f"cannot bind {ref} to its landing branch {branch}")
    return _seed_green(repo, ref, branch, published)


def _batching_enabled(engine) -> bool:
    recipes = discover_recipes(engine.paths.shared_root, engine.repo)
    return any(_load_gate_recipe(engine, name).gate_batching.enabled for name in recipes)


def seed_push_base(engine, remote_sha: str | None) -> None:
    repo = engine.repo
    ref = green_ref(repo, engine.paths.root)
    green = _seed_lane_base(engine.store, repo, ref, enabled=lambda: _batching_enabled(engine))
    if not green and remote_sha and remote_sha.strip("0") and _batching_enabled(engine):
        raise CheckoutChanged(
            f"cannot seed {ref}: check out the landing branch and fetch its published tip from origin"
        )


def _proof_on_landing_branch(
    repo: Path, name: str, sha: str, *, required_branch: str | None = None, allow_deleted: bool = False
) -> bool:
    lane, sep, _ = name.removeprefix(f"{VERIFIED_REFS}/").partition("/")
    if not sep:
        return False
    branch = _symbolic_ref(repo, f"{LANE_BRANCH_REFS}/{lane}")
    if not branch or not branch.startswith("refs/heads/"):
        return False
    if required_branch is not None and branch != required_branch:
        return False
    if branch_tip := _ref_commit(repo, branch):
        return _is_ancestor(repo, sha, branch_tip)
    # Merged history retains its landing evidence after source branch cleanup.
    # Only a live landing branch can authorize an exact-tip push.
    return allow_deleted and _git(repo, "show-ref", "--exists", branch, check=False).returncode == 2


def _require_exact_push_proof(repo: Path, tip: str, branch: str | None, destination: str | None) -> None:
    refs = _git(
        repo, "for-each-ref", f"--merged={tip}", "--format=%(refname) %(objectname)",
        GREEN_REF, LANE_GREEN_REFS, VERIFIED_REFS, WAIVED_REFS,
    ).stdout.splitlines()
    if branch and branch.startswith("refs/heads/") and destination in (None, branch):
        for line in refs:
            name, sha = line.split()
            if sha == tip and name.startswith(f"{VERIFIED_REFS}/") and _proof_on_landing_branch(
                repo, name, sha, required_branch=branch
            ):
                return
    # A proof pins the checked tree. It cannot cover a commit after it.
    pushed_branches = {branch, destination} - {None}
    green_refs = _git(repo, "for-each-ref", "--format=%(refname)", GREEN_REF, LANE_GREEN_REFS).stdout.splitlines()
    if refs or any(_symbolic_ref(repo, _branch_binding(ref)) in pushed_branches for ref in green_refs):
        raise CheckoutChanged(
            f"no batch gate proof on its landing branch covers pushed tip {tip[:12]}; "
            "run `alloy gate run` on the lane's landing branch"
        )


def _unverified_trailers(repo: Path, tip: str, *, validate_branches: bool = False) -> Iterator[dict[str, Any]]:
    # Inspect the pushed history itself, including commits made in other
    # worktrees and commits that never made it into a ledger.
    fmt = "--format=%H%x00%s%x00%ct%x00%(trailers:key=Alloy-Gate,valueonly,separator=%x2C)"
    history = _git(repo, "log", fmt, "--fixed-strings", f"--grep={GATE_TRAILER}", tip)
    if not history.stdout:
        return
    pending = {}
    for line in reversed(history.stdout.splitlines()):
        sha, subject, timestamp, trailer = line.split("\0", 3)
        if "pending" in trailer.split(","):
            pending[sha] = (subject, timestamp)
    proofs = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)", VERIFIED_REFS, WAIVED_REFS)
    covered = set()
    for line in proofs.stdout.splitlines():
        name, proof = line.split()
        landing = name.rsplit("/", 1)[-1]
        # A pushed prefix can contain the broken landing and omit the fix.
        # Both endpoints of the proof must be in the history being published.
        if landing not in pending or not _is_ancestor(repo, landing, proof) or not _is_ancestor(repo, proof, tip):
            continue
        if (
            validate_branches and name.startswith(f"{VERIFIED_REFS}/")
            and not _proof_on_landing_branch(repo, name, proof, allow_deleted=True)
        ):
            continue
        covered.add(landing)
    for sha, (subject, timestamp) in pending.items():
        if sha in covered:
            continue
        yield {
            "sha": sha,
            "bead_id": subject.partition(":")[0],
            "state": PENDING,
            "created_at": datetime.fromtimestamp(int(timestamp), tz=timezone.utc).isoformat(),
        }


def interrupted_landings(
    store, repo: Path, orphans: list[dict[str, Any]], *, report_unregistered: bool = False
) -> set[str]:
    """Find orphaned owners of both recorded and trailer-only batch commits."""
    rows = open_rows(store, repo)
    runs = unsettled_landing_runs(store, repo, rows)
    known = {row["sha"] for row in rows}
    unregistered = {row["sha"] for row in _unverified_trailers(repo, _head(repo)) if row["sha"] not in known}
    for record in orphans:
        base = record.get("base_commit")
        if not unregistered or not base or record.get("repo") != str(repo) or record["run_id"] in runs:
            continue
        sha = committed_landing(repo, base, record["run_id"], bead_id=record["bead_id"])
        if sha in unregistered and _is_ancestor(repo, base, sha):
            runs.add(record["run_id"])
            unregistered.remove(sha)
    if report_unregistered and unregistered:
        log.warning("cannot recover batch commits without an orphaned owner: %s", ", ".join(sorted(unregistered)))
    return runs


def restore_checkout(store, repo: Path) -> str | None:
    """After a crash mid-bisect: check the recorded branch out again. Returns
    what it did, or None when nothing was needed."""
    if status(store, repo)["state"] != BISECTING:
        return None
    with checkout_lock(repo, gate=True):
        return _restore_interrupted(store, repo)


def _restore_interrupted(store, repo: Path) -> str | None:
    state = status(store, repo)
    if state["state"] != BISECTING:
        return None
    head, branch = state["head"], state["branch"]
    _restore_saved_head(repo, head, branch)
    _set_status(store, repo, IDLE, detail="restored after an interrupted bisect", request="rerun interrupted bisect")
    return f"checked out {branch or head} again after an interrupted gate-batch bisect"


def _restore_saved_head(repo: Path, head: str, branch: str | None) -> None:
    if branch:
        target = _git(repo, "rev-parse", "--verify", f"refs/heads/{branch}", check=False).stdout.strip()
        if target != head:
            raise CheckoutChanged(f"saved branch {branch} moved during the bisect (expected {head[:12]})")
    if _branch(repo) != branch or _head(repo) != head:
        args = (branch,) if branch else ("--detach", head)
        proc = _git(repo, "checkout", "-q", *args, check=False)
        if proc.returncode:
            raise CheckoutChanged(f"could not restore {branch or head} after the bisect: {proc.stderr.strip()}")
    if _branch(repo) != branch or _head(repo) != head:
        raise CheckoutChanged(f"could not restore {branch or head} at {head[:12]} after the bisect")
    if _git(repo, "status", "--porcelain", "--untracked-files=no").stdout:
        raise CheckoutChanged("the checkout has tracked modifications after the bisect")


def pending_reachable(
    store, repo: Path, ref: str = "HEAD", *, verify_green_ref: bool = False,
    local_ref: str | None = None, remote_ref: str | None = None,
) -> list[dict[str, Any]]:
    """Open (pending or red) landings whose commit is reachable from `ref`:
    the commits a push of `ref` would publish unverified."""
    tip = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").stdout.strip()
    rows = {row["sha"]: row for row in open_rows(store, repo) if _is_ancestor(repo, row["sha"], tip)}
    for row in _unverified_trailers(repo, tip, validate_branches=verify_green_ref):
        rows.setdefault(row["sha"], row)
    if verify_green_ref and not rows:
        if local_ref is None:
            # Interactive SHA checks use the current branch; hooks supply the actual ref.
            named = _git(repo, "rev-parse", "--symbolic-full-name", "--verify", "--end-of-options", ref).stdout.strip()
            local_ref = named if named.startswith("refs/heads/") else "HEAD"
        branch = _symbolic_ref(repo, "HEAD") if local_ref == "HEAD" else local_ref
        _require_exact_push_proof(repo, tip, branch, remote_ref)
    return list(rows.values())


# -- the batch gate ---------------------------------------------------------------


class MissingChecks(RuntimeError):
    """The recipe no longer supplies the checks a landing deferred."""


_PREVIEW_FLAGS = {
    "--co", "--collect-only", "--collectonly", "--dry-run", "--dryrun", "--list-tests", "--setup-only",
    "--setup-plan", "--fixtures", "--fixtures-per-test", "--help", "--version", "-h", "-list", "-test.list",
}


def _external_runner(program: str, repo: Path) -> bool:
    # Resolve relative and empty PATH entries from the check's working directory.
    search_path = os.pathsep.join(str(repo / entry) for entry in os.get_exec_path())
    executable = shutil.which(program, path=search_path)
    if executable is None:
        return False
    root = repo.resolve()
    path = Path(executable)
    return not (path.is_relative_to(root) or path.resolve().is_relative_to(root))


def _batch_runner(command: str, trusted_command: str, *, repo: Path) -> str | None:
    # Compound commands can mask failures. Requoting shell patterns and
    # expansions would change their meaning, so keep them in the ordinary gate.
    if any(char in command.replace("{base}", "") for char in "|&;<>$`\r\n*?[]{}~#\\"):
        return None
    try:
        args = shlex.split(command)
    except ValueError:
        return None
    if not args or any(arg.split("=", 1)[0] in _PREVIEW_FLAGS for arg in args[1:]):
        return None
    program = args[0]
    if program.startswith("./"):
        program = program[2:]  # `./scripts/run_tests.sh` is the same tracked wrapper
    if program == "scripts/run_tests.sh":
        profile = r"[a-zA-Z0-9][a-zA-Z0-9_-]*"
        # One or more profile names, nothing else (no flags, paths or redirections).
        return "wrapper" if len(args) >= 2 and all(re.fullmatch(profile, arg) for arg in args[1:]) else None
    if args in (["python3", _TAGCHECK_SCRIPT], ["python", _TAGCHECK_SCRIPT]):
        return "tagcheck"  # one tracked repo guard with its own positive summary line
    if program == "pytest" or (program == "python" and args[1:3] == ["-m", "pytest"]):
        return "pytest" if _external_runner(program, repo) else None
    if command == trusted_command:
        return "custom"
    return None


def can_batch(spec: CommandSpec, trusted_command: str = "", *, repo: Path | str) -> bool:
    return _batch_runner(spec.cmd, trusted_command, repo=Path(repo).resolve()) is not None


def _require_batch_commands(engine, bead_id: str, specs: list[CommandSpec]) -> None:
    if all(can_batch(spec, repo=engine.repo) for spec in specs):
        return
    try:
        trusted = engine.beads.show(bead_id).metadata.get(bd.META_TEST_CMD, "")
    except bd.BeadsError as exc:
        raise MissingChecks(f"{bead_id}: could not read trusted batch command metadata: {exc}") from exc
    for spec in specs:
        if not can_batch(spec, trusted, repo=engine.repo):
            raise MissingChecks(f"{bead_id}: command is ineligible for a batch gate: {spec.cmd}")


def _load_gate_recipe(engine, name: str) -> RecipeConfig:
    try:
        return engine.load_config(name)
    except (ConfigError, OSError, yaml.YAMLError) as exc:
        raise MissingChecks(f"cannot determine batch checks from recipe {name}: {exc}") from exc


def _selected(engine, rows: list[dict[str, Any]]) -> list[tuple[CommandSpec, RecipeConfig]]:
    from alloy.recipes.landing_gate import gate_checks

    selected: dict[tuple[str, str], tuple[CommandSpec, RecipeConfig]] = {}
    configs: dict[str, RecipeConfig] = {}
    for row in rows:
        expected = row["commands"]
        if expected == []:
            continue  # This landing deferred no checks of its own.
        name = row["recipe"]
        if not name:
            raise MissingChecks(f"{row['bead_id']}: the landing has no gate recipe")
        if name not in configs:
            configs[name] = _load_gate_recipe(engine, name)
        config = configs[name]
        specs = gate_checks(config.landing_gate, row["paths"])
        if expected is not None:
            if set(expected) - {spec.cmd for spec in specs}:
                raise MissingChecks(f"{row['bead_id']}: the recipe is missing deferred gate checks")
            specs = [spec for spec in specs if spec.cmd in expected]
        if not specs and row["note"] != "own gate ran (batch red)":
            raise MissingChecks(f"{row['bead_id']}: the recipe selects no gate checks")
        _require_batch_commands(engine, row["bead_id"], specs)
        for spec in specs:
            selected.setdefault((spec.cmd, config.gate_batching.base_env), (spec, config))
    if not selected:
        raise MissingChecks("the batch selects no gate checks")
    return list(selected.values())


def _manual_checks(
    engine, base: str, head: str, *, landing_recipes: Iterable[str] = (),
) -> list[tuple[CommandSpec, RecipeConfig]]:
    from alloy.recipes.landing_gate import gate_checks

    diff = _git(engine.repo, "diff", "--name-only", "--no-renames", "-z", base, head, "--", check=False)
    if diff.returncode:
        raise MissingChecks(f"cannot determine the whole batch diff: {diff.stderr.strip()}")
    paths = diff.stdout.split("\0")[:-1]
    matching: dict[tuple[str, str], tuple[CommandSpec, RecipeConfig]] = {}
    fallback: dict[tuple[str, str], tuple[CommandSpec, RecipeConfig]] = {}
    recipes = discover_recipes(engine.paths.shared_root, engine.repo)
    landing_recipes = set(landing_recipes)
    for name in dict.fromkeys([*recipes, *sorted(landing_recipes)]):
        config = _load_gate_recipe(engine, name)
        if not config.gate_batching.enabled and name not in landing_recipes:
            continue
        for spec in gate_checks(config.landing_gate, paths):
            matching.setdefault((spec.cmd, config.gate_batching.base_env), (spec, config))
        for entry in config.landing_gate:
            for spec in entry.checks:
                fallback.setdefault((spec.cmd, config.gate_batching.base_env), (spec, config))
    checks = matching or fallback
    if not checks:
        raise MissingChecks("the manual batch selects no landing gate checks from batching-enabled recipes")
    return list(checks.values())


def _batch_checks(
    engine, rows, known: set[str], base: str, head: str, *, whole_diff: bool
) -> list[tuple[CommandSpec, RecipeConfig]]:
    checks = _selected(engine, rows) if rows else []
    if rows and not whole_diff:
        history = _git(engine.repo, "rev-list", f"{base}..{head}", check=False)
        if history.returncode:
            raise MissingChecks(f"cannot determine which commits the batch covers: {history.stderr.strip()}")
        if set(history.stdout.splitlines()) <= known:
            return checks

    # The ledger covers only its own commits. Select direct-landing checks
    # against the same whole diff the batch commands will see.
    selected = {(spec.cmd, config.gate_batching.base_env): (spec, config) for spec, config in checks}
    # A repair that already ran its own gate can join the batch with no deferred checks.
    landing_recipes = {row["recipe"] for row in rows if row["recipe"] and row["commands"] != []}
    for spec, config in _manual_checks(engine, base, head, landing_recipes=landing_recipes):
        key = (spec.cmd, config.gate_batching.base_env)
        if key not in selected:
            if not can_batch(spec, repo=engine.repo):
                raise MissingChecks(f"command is ineligible for a manual batch gate: {spec.cmd}")
            selected[key] = (spec, config)
    return list(selected.values())


_NO_TESTS = re.compile(
    r"\b(?:no tests (?:ran|collected|to run)|no affected (?:client |server )?tests|no server test files)\b",
    re.IGNORECASE,
)
_TAGCHECK_SCRIPT = "scripts/check_repo_files_tags.py"
_TAGCHECK_SUMMARY = re.compile(r"check_repo_files_tags: [1-9]\d* repo-files tests, all tagged")
_CHECK_COUNT = re.compile(r"ALLOY_GATE_CHECKS=(\d+)")
_PYTEST_COUNTS = r"\d+ (?:passed|failed|errors?|skipped|deselected|warnings?|xfailed|xpassed|reruns?)"
_PYTEST_SUMMARY = re.compile(
    rf"(?:=+ )?({_PYTEST_COUNTS}(?:, {_PYTEST_COUNTS})*) in \d+(?:\.\d+)?s(?: \([\d:]+\))?(?: =+)?"
)
_PYTEST_COLLECTION = re.compile(r"(?:=+ )?\d+ tests? collected(?: / \d+ deselected)?(?: in [\d.]+s)?(?: =+)?")
_DART_SUMMARY = re.compile(r"\d+:\d{2} \+([0-9]+)(?: ~\d+)?(?: -(\d+))?: (All tests passed!|Some tests failed\.)")
_PASSED_TEST = re.compile(r"^(?:ALLOY_GATE_PASSED=(\S+::\S+)$|(\S+::\S+) PASSED(?:\s|$))", re.MULTILINE)
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _check_output(result: CheckResult) -> str:
    if not result.log_path:
        return _ANSI.sub("", result.output_tail)
    text = Path(result.log_path).read_text(encoding="utf-8")
    header = f"\npurpose={result.purpose}\nkind={result.kind}\nexit={result.exit_code}\n\n"
    return _ANSI.sub("", text.partition(header)[2])


def _summary_verdict(line: str, runner: str) -> bool | None:
    if runner in ("pytest", "wrapper") and _PYTEST_COLLECTION.fullmatch(line):
        return False
    if runner in ("pytest", "wrapper") and (match := _PYTEST_SUMMARY.fullmatch(line)):
        counts = {label: int(count) for count, label in (item.split() for item in match[1].split(", "))}
        return bool(counts.get("passed")) and not any(counts.get(key) for key in ("failed", "error", "errors"))
    if runner == "wrapper" and (match := _DART_SUMMARY.fullmatch(line)):
        return int(match[1]) > 0 and not int(match[2] or 0) and match[3] == "All tests passed!"
    if runner in ("wrapper", "custom") and (match := _CHECK_COUNT.fullmatch(line)):
        return int(match[1]) > 0
    return None


def _executed_checks(result: CheckResult, runner: str) -> bool:
    output = _check_output(result)
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not result.ok or not lines or _NO_TESTS.search(output):
        return False
    if runner == "tagcheck":
        return _TAGCHECK_SUMMARY.fullmatch(lines[-1]) is not None
    if runner != "wrapper":
        return _summary_verdict(lines[-1], runner) is True
    # A project profile can run several suites and print cleanup logs after
    # their summaries. A failed or empty suite's summary vetoes positive evidence.
    summaries = [_summary_verdict(line, runner) for line in lines]
    return True in summaries and False not in summaries


@contextmanager
def _pinned_checkout(repo: Path, head: str, log_dir: Path) -> Iterator[Path]:
    """Share immutable objects while keeping HEAD, the index and files private."""
    log_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="tree-", dir=log_dir) as directory:
        tree = Path(directory)
        _git(
            repo, "clone", "--quiet", "--shared", "--no-checkout",
            "--config", "core.logAllRefUpdates=always", "--", str(repo), str(tree),
        )
        _git(tree, "-c", "core.hooksPath=/dev/null", "checkout", "-q", "--detach", head)
        yield tree


def _head_stamp(tree: Path) -> tuple[tuple[int, int, int, int], ...]:
    # A checkout and restoration leaves the same SHA, but rewrites HEAD and
    # appends to its reflog. ctime also detects replacing or truncating those
    # files back to their original contents.
    stamps = []
    try:
        for path in (tree / ".git/HEAD", tree / ".git/logs/HEAD"):
            info = path.stat()
            stamps.append((info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size))
    except OSError as exc:
        raise CheckoutChanged("the batch check's private HEAD or reflog is unavailable") from exc
    return tuple(stamps)


def _require_test_tree(
    tree: Path, head: str, tree_hash: str, stamp: tuple[tuple[int, int, int, int], ...]
) -> None:
    if _head_stamp(tree) != stamp or _head(tree) != head or _branch(tree) is not None:
        raise CheckoutChanged(f"HEAD moved in the batch check's pinned checkout at {head[:12]}")
    # Reject index flags Git would otherwise use to hide tracked changes.
    tracked = _git(tree, "-c", "core.quotePath=true", "ls-files", "-v").stdout.splitlines()
    if (
        any(not entry.startswith("H ") for entry in tracked)
        or _git(tree, "rev-parse", "HEAD^{tree}").stdout.strip() != tree_hash
        or _git(
            tree, "-c", "core.fsmonitor=false", "status", "--porcelain",
            "--untracked-files=all", "--ignore-submodules=none",
        ).stdout
        or _git(
            tree, "diff", "--quiet", "--no-ext-diff", "--ignore-submodules=none", "HEAD", "--", check=False
        ).returncode
    ):
        raise CheckoutChanged(f"the batch check modified its pinned checkout at {head[:12]}")


async def _run(
    engine,
    spec: CommandSpec,
    config: RecipeConfig,
    *,
    tree: Path,
    base: str,
    head: str,
    tree_hash: str,
    stamp: tuple[tuple[int, int, int, int], ...],
    log_dir: Path,
    index: int,
    batch: str,
    bead: str | None,
) -> CheckResult:
    from alloy.verify import run_check

    command = spec.cmd.replace("{base}", base)
    runner = _batch_runner(command, command, repo=tree)
    if runner is None:
        raise MissingChecks(f"command is ineligible for a batch gate: {spec.cmd}")
    if runner == "wrapper" and (
        (tree / "scripts/run_tests.sh").is_symlink()
        or _git(tree, "ls-files", "--error-unmatch", "--", "scripts/run_tests.sh", check=False).returncode
    ):
        raise MissingChecks("the batch profile requires a tracked scripts/run_tests.sh in the pinned checkout")
    if runner == "tagcheck" and (
        (tree / _TAGCHECK_SCRIPT).is_symlink()
        or _git(tree, "ls-files", "--error-unmatch", "--", _TAGCHECK_SCRIPT, check=False).returncode
    ):
        raise MissingChecks("the batch tag check requires a tracked " + _TAGCHECK_SCRIPT + " in the pinned checkout")
    command = shlex.join(shlex.split(command))
    request = CheckRequest(command=command, purpose=spec.purpose or "batch gate", kind="regression")
    timeout_s = (spec.timeout_minutes or config.verification.max_command_timeout_minutes) * 60
    env = {config.gate_batching.base_env: base, "ALLOY_GATE_HEAD": head, "GIT_NO_REPLACE_OBJECTS": "1"}
    started = utcnow()
    from alloy.pipeline import holding_suite_lock

    async with holding_suite_lock(getattr(engine, "suite_lock", None)):
        result = await run_check(
            request,
            tree,
            timeout_s=timeout_s,
            log_dir=log_dir,
            index=index,
            env=env,
            unset_env=_GIT_CHECKOUT_ENV,
            queue_wait=config.verification.queue_wait,
        )
    _require_test_tree(tree, head, tree_hash, stamp)
    if result.ok and not _executed_checks(result, runner):
        result.refused = "the command supplied no positive evidence of executed checks"
    result.origin = "gate"
    check_stats.record_check(
        engine.store,
        check_stats.check_row(
            result,
            run_id=batch,
            bead_id=bead,
            iteration=None,
            stage=STAGE_BATCH_GATE,
            run_stage=STAGE_BATCH_GATE,
            started_at=started,
            ended_at=utcnow(),
        ),
    )
    return result


async def _run_all(
    engine, checks, *, base: str, head: str, log_dir: Path, batch: str, bead: str | None, counter: list[int]
):
    """Run each check; (all results, the red ones)."""
    results, red = [], []
    tree_hash = _git(engine.repo, "rev-parse", f"{head}^{{tree}}").stdout.strip()
    with _pinned_checkout(engine.repo, head, log_dir) as tree:
        stamp = _head_stamp(tree)
        _require_test_tree(tree, head, tree_hash, stamp)
        for spec, config in checks:
            result = await _run(
                engine, spec, config, tree=tree, base=base, head=head, tree_hash=tree_hash, stamp=stamp,
                log_dir=log_dir, index=counter[0], batch=batch, bead=bead,
            )
            counter[0] += 1
            results.append(result)
            if not result.ok:
                red.append((spec, config, result))
    return results, red


async def run_batch_gate(engine, *, reason: str = "") -> dict[str, Any]:
    """Test open landings or the lane's commits after its last green tip.
    Returns a summary: {result: green|red|red-unattributed|skipped, ...}."""
    try:
        with checkout_lock(engine.repo, gate=True):
            return await _run_batch_gate(engine, reason)
    except (CheckoutBusy, CheckoutChanged, ConfigError, MissingChecks) as exc:
        return {"result": "skipped", "why": str(exc)}


def _batch_history(store, repo: Path, rows: list[dict[str, Any]], head: str) -> list[dict[str, Any]]:
    for row in rows:
        sha = row["sha"]
        if _ref_commit(repo, sha) != sha or not _is_ancestor(repo, sha, head):
            raise CheckoutChanged(f"pending landings are missing from HEAD: {sha[:12]}")
        run = store.get_run(row["run_id"])
        if run and (recorded_base := run["base_commit"]):
            if recorded_base == sha or _ref_commit(repo, recorded_base) != recorded_base or not _is_ancestor(
                repo, recorded_base, sha
            ):
                raise CheckoutChanged(f"pending landing {sha[:12]} does not descend from its recorded base")

    def compare(left, right) -> int:
        a, b = left["sha"], right["sha"]
        if a == b:
            return 0
        if _is_ancestor(repo, a, b):
            return -1
        if _is_ancestor(repo, b, a):
            return 1
        raise CheckoutChanged(f"pending landings {a[:12]} and {b[:12]} do not form an ancestry chain")

    # A recovered landing can be recorded after its descendants.
    return sorted(rows, key=cmp_to_key(compare))


def _fallback_batch_base(repo: Path, head: str) -> str:
    default_ref = _symbolic_ref(repo, "refs/remotes/origin/HEAD")
    default = _ref_commit(repo, default_ref)
    if default is None:
        configured = _git(repo, "config", "--get", "init.defaultBranch", check=False).stdout.strip()
        default = _ref_commit(repo, _local_branch_ref(configured))
        default = default or _ref_commit(repo, "refs/heads/main") or _ref_commit(repo, "refs/heads/master")
    if default and default != head:
        common = _git(repo, "merge-base", default, head, check=False)
        if common.returncode not in (0, 1):
            common.check_returncode()
        if common.returncode == 0 and (base := common.stdout.strip()) != head:
            return base

    if _git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() == "true":
        raise MissingChecks("cannot determine the root of shallow batch history")
    root = _git(repo, "rev-list", "--first-parent", "--max-parents=0", head).stdout.strip()
    # A root tip has no predecessor. Compare its entire tree to the empty tree.
    return root if root != head else _git(repo, "hash-object", "-t", "tree", "--stdin", data="").stdout.strip()


async def _run_batch_gate(engine, reason: str) -> dict[str, Any]:
    store, repo = engine.store, engine.repo
    if any(run["status"] in (RUN_RUNNING, RUN_CLAIMING) and pid_alive(run["pid"]) for run in store.active_runs(repo)):
        return {"result": "skipped", "why": "an Alloy run has an active claim on the checkout"}
    _restore_interrupted(store, repo)
    asked = status(store, repo).get("request")
    rows = open_rows(store, repo)
    if unsettled_landing_runs(store, repo, rows):
        return {"result": "skipped", "why": "a recorded batch landing has yet to settle"}
    head = _head(repo)
    ref = green_ref(repo, engine.paths.root)
    if rows:
        rows = _batch_history(store, repo, rows, head)
    green = _seed_lane_base(store, repo, ref, enabled=lambda: bool(rows) or _batching_enabled(engine))
    current = _symbolic_ref(repo, "HEAD")
    branch = _symbolic_ref(repo, _branch_binding(ref))
    verified_base = green if green and _is_ancestor(repo, green, head) else None
    if not rows and (
        verified_base == head
        or not (green or _git(repo, "for-each-ref", f"--merged={head}", VERIFIED_REFS, WAIVED_REFS).stdout)
    ):
        return {"result": "skipped", "why": "no pending landings"}
    _require_checkout(engine, head, branch or current)
    if branch is None:
        with _conn(store) as conn:
            branch = _bind_lane_branch(conn, repo, ref, initial=current, legacy=current)
        if branch is None:
            raise CheckoutChanged(f"cannot identify the landing branch for {ref}")
        _require_checkout(engine, head, branch)
    known = {row["sha"] for row in rows}
    uncovered = [
        row["sha"][:12] for row in _unverified_trailers(repo, head, validate_branches=True) if row["sha"] not in known
    ]
    if uncovered:
        return {"result": "skipped", "why": f"HEAD has unverified landings outside this batch: {', '.join(uncovered)}"}
    base = verified_base or _fallback_batch_base(repo, head)
    checks = _batch_checks(engine, rows, known, base, head, whole_diff=verified_base is None)
    batch = f"gate-batch-{uuid.uuid4().hex[:12]}"
    log_dir = engine.paths.logs / batch
    newest = rows[-1]["bead_id"] if rows else None
    counter = [0]
    log.info("%s: batch gate over %d landing(s), %d check(s) (%s)", batch, len(rows), len(checks), reason)
    started = utcnow()
    _, red = await _run_all(
        engine, checks, base=base, head=head, log_dir=log_dir, batch=batch, bead=newest, counter=counter
    )
    _require_checkout(engine, head, branch)
    if not red:
        _green(engine, rows, batch, head, ref, branch)
        summary = {"result": GREEN, "batch": batch, "landings": [r["bead_id"] for r in rows], "checks": len(checks)}
    else:
        summary = await _bisect(
            engine, rows, red, head=head, branch=branch, batch=batch, log_dir=log_dir, counter=counter
        )
        # The request got its verdict. Keep the red hold and leave any
        # different request submitted during the gate for the next pick.
        _clear_request(store, repo, asked)
    _record_run(
        store, repo, batch=batch, reason=reason, rows=rows, checks=len(checks), summary=summary, started=started
    )
    return summary


def _record_run(store, repo, *, batch: str, reason: str, rows, checks: int, summary, started: datetime) -> None:
    ended = utcnow()
    try:
        with _conn(store) as conn:
            conn.execute(
                "INSERT INTO gate_batch_runs (repo, batch, reason, landings, checks, result, culprit, started_at,"
                " ended_at, duration_s) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    str(repo),
                    batch,
                    reason,
                    len(rows),
                    checks,
                    summary["result"],
                    summary.get("culprit"),
                    started.isoformat(),
                    ended.isoformat(),
                    (ended - started).total_seconds(),
                ),
            )
    except Exception:
        log.warning("%s: could not record the batch gate run", batch, exc_info=True)


def _green(engine, rows: list[dict[str, Any]], batch: str, head: str, ref: str, branch: str) -> None:
    store, repo = engine.store, engine.repo
    lane = ref.rsplit("/", 1)[-1]
    # Prove exactly the landings selected for this lane's gate. An unrelated
    # pending trailer merged into this tree needs proof from its own gate.
    updates = {ref: head, **{f"{VERIFIED_REFS}/{lane}/{row['sha']}": head for row in rows}}
    if not rows:
        updates[f"{VERIFIED_REFS}/{lane}/tip-{head}"] = head
    try:
        _publish_refs(repo, updates, branch_tip=(branch, head))
    except subprocess.CalledProcessError as exc:
        raise CheckoutChanged(f"could not publish the green batch on {branch}: {exc.stderr.strip()}") from exc
    now = utcnow().isoformat()
    with _conn(store) as conn:
        conn.executemany(
            "UPDATE gate_batch_landings SET state = ?, resolved_at = ?, note = ? WHERE id = ?",
            [(GREEN, now, f"green in {batch}", row["id"]) for row in rows],
        )
        _write_status(conn, repo, IDLE, detail=f"green in {batch} at {head[:12]}", request=None)
    for row in rows:
        _bead_metadata(engine.beads, row["bead_id"], GREEN)
    store.events.emit(
        EVENT_GATE_BATCH,
        bead=rows[-1]["bead_id"] if rows else "",
        reason=f"batch gate green over {len(rows)} landing(s)",
        result=GREEN,
        batch=batch,
        landings=[row["bead_id"] for row in rows],
    )
    log.info("%s: batch gate green; %s -> %s", batch, ref, head[:12])


async def _bisect(
    engine, rows, red, *, head: str, branch: str, batch: str, log_dir: Path, counter: list[int]
) -> dict[str, Any]:
    """Attribute red only across an adjacent failing commit and green parent."""
    store, repo = engine.store, engine.repo
    first_red = red[0][2]
    culprit = None
    why = first_red.refused or "red on the base or between recorded landings"
    if not rows:
        why = first_red.refused or "the manual batch has no recorded landings"
    elif not any(result.refused for _, _, result in red):
        culprit, why = await _find_culprit(engine, rows, red, head, batch, log_dir, counter)
        _require_checkout(engine, head, branch)
    if culprit is None:
        detail = f"{batch}: {_label(red[0][0])} could not be attributed ({why}); log {first_red.log_path}"
        _set_status(store, repo, RED_UNATTRIBUTED, detail=detail)
        store.events.emit(
            "stalled",
            bead=rows[-1]["bead_id"] if rows else "",
            reason=f"gate batch red, not caused by its landings: {detail}; `alloy gate clear --why ...` after a look"
            if rows else f"manual batch gate red: {detail}; run `alloy gate run` again after repairing the tip",
            stage="gate-batch",
            result=RED_UNATTRIBUTED,
            batch=batch,
        )
        return {"result": RED_UNATTRIBUTED, "batch": batch, "detail": detail}
    detail = f"{_label(red[0][0])} red since {culprit['sha'][:12]} ({culprit['bead_id']}); log {first_red.log_path}"
    _set_status(
        store,
        repo,
        RED,
        culprit=culprit["bead_id"],
        red_after_id=max(row["id"] for row in rows),
        detail=detail,
        red_landing_id=culprit["id"],
    )
    retry_reopen(engine)
    store.events.emit(
        "stalled",
        bead=culprit["bead_id"],
        reason=f"gate batch red: {detail}; other dispatch holds until a batch gate is green",
        stage="gate-batch",
        result=RED,
        batch=batch,
    )
    return {"result": RED, "batch": batch, "culprit": culprit["bead_id"], "detail": detail}


def _failure_ids(result: CheckResult) -> set[str]:
    from alloy.recipes.known_red import LOAD_FAILURE, failing_tests, failure_key

    if not result.runnable or result.ok:
        return set()
    tests = failing_tests(_check_output(result))
    if not tests or any(not file or name == LOAD_FAILURE for file, name in tests):
        return set()
    if result.failed is not None and result.failed != len(tests):
        return set()
    return {failure_key(test) for test in tests}


async def _find_culprit(engine, rows, red, head: str, batch: str, log_dir: Path, counter: list[int]):
    checks = [(spec, config) for spec, config, _ in red]
    expected = [_failure_ids(result) for _, _, result in red]
    if not all(expected):
        return None, "the failing checks did not identify every failing test"

    current = head
    for row in reversed(rows):
        if row["sha"] != current:
            return None, f"a commit outside the batch at {current[:12]} could have contributed to the failure"
        parent = _ref_commit(engine.repo, f"{current}^")
        if parent is None:
            return None, f"no predecessor is available for {current[:12]}"
        # Comparing the predecessor to itself can make an affected suite skip
        # the very tests we need evidence about. Compare it to the failing tip.
        results, red_on_parent = await _run_all(
            engine, checks, base=head, head=parent, log_dir=log_dir, batch=batch,
            bead=rows[-1]["bead_id"], counter=counter,
        )
        if not red_on_parent:
            passed = [{a or b for a, b in _PASSED_TEST.findall(_check_output(result))} for result in results]
            if all(tests <= good for tests, good in zip(expected, passed, strict=True)):
                return row, ""
            return None, f"predecessor {parent[:12]} did not report passing the same tests"
        if [_failure_ids(result) for result in results] != expected:
            return None, f"the failures differ on predecessor {parent[:12]}"
        current = parent
    return None, "red on the base too"


def retry_reopen(engine) -> None:
    """Deliver the reopening recorded in the ledger, including after a crash."""
    store, repo, beads = engine.store, engine.repo, engine.beads
    state = status(store, repo)
    if state["state"] != RED:
        return
    rows = open_rows(store, repo)
    if _culprit_landed_again(state, rows):
        return
    bead_id = state["culprit"]
    detail = state["detail"]
    culprit = next((row for row in rows if row["bead_id"] == bead_id and row["note"] == detail), None)
    if culprit is None:
        return
    marker = f"{culprit['sha']}:{state['updated_at']}"
    try:
        bead = beads.show(bead_id)
        if bead.metadata.get(META_GATE_REOPENED) != marker:
            if bead.status != bd.STATUS_DONE:
                return
            note = f"alloy: the batch landing gate is {detail}. Fix it forward (the commit stays on the branch)."
            if not beads.reopen_with_note(bead_id, note, {META_GATE_STATE: RED, META_GATE_REOPENED: marker}):
                return
        with _conn(store) as conn:
            conn.execute(
                "UPDATE gate_batch_landings SET note = ? WHERE id = ? AND note = ?",
                (f"reopened: {detail}", culprit["id"], detail),
            )
    except (bd.BeadsError, OSError):
        log.exception("%s: could not reopen the gate-batch culprit; will retry", bead_id)


def _label(spec: CommandSpec) -> str:
    return f"`{spec.cmd}`"


def clear(store, beads, repo: Path, why: str) -> list[str]:
    """`alloy gate clear`: a human marks every open landing green (after a
    flaky or environmental red). Returns the bead ids."""
    with checkout_lock(repo, gate=True):
        return _clear(store, beads, repo, why)


def _clear(store, beads, repo: Path, why: str) -> list[str]:
    if status(store, repo)["state"] == BISECTING:
        raise CheckoutChanged("restore the interrupted bisect before clearing the batch")
    rows = open_rows(store, repo)
    if rows:
        _seed_lane_base(store, repo, green_ref(repo, store.path.parent), enabled=lambda: True)
        _publish_refs(repo, {f"{WAIVED_REFS}/{row['sha']}": row["sha"] for row in rows})
    now = utcnow().isoformat()
    with _conn(store) as conn:
        conn.executemany(
            "UPDATE gate_batch_landings SET state = ?, resolved_at = ?, note = ? WHERE id = ?",
            [(GREEN, now, f"cleared by hand: {why}", row["id"]) for row in rows],
        )
        _write_status(conn, repo, IDLE, detail=f"cleared by hand: {why}", request=None)
    for row in rows:
        _bead_metadata(beads, row["bead_id"], GREEN)
    return [row["bead_id"] for row in rows]


def landed_at(row: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(row["created_at"])
