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
  gate checks for the union of the pending landings' paths, once, on HEAD of
  the primary checkout. Green clears the batch and moves `refs/alloy/gate-green`.
  Red reruns the red checks newest first on each older landing's tree
  (`git checkout --detach`, restored in a `finally`) until one is green; the
  landing after it is the culprit: its bead is reopened with the log, and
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

import json
import logging
import os
import subprocess
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

from alloy import check_stats
from alloy.config import CommandSpec, RecipeConfig
from alloy.models import CheckRequest, CheckResult, clip, utcnow

log = logging.getLogger("alloy.gate_batch")

GATE_TRAILER = "Alloy-Gate: pending"
GREEN_REF = "refs/alloy/gate-green"
META_GATE_STATE = "alloy_gate_state"
"""Bead metadata: pending / green / red. (`alloy_gate` is the here/defer/auto
mark, alloy.gate_policy.)"""
STAGE_BATCH_GATE = "batch-gate"
EVENT_GATE_BATCH = "gate-batch"

PENDING, GREEN, RED = "pending", "green", "red"
IDLE, BISECTING, RED_UNATTRIBUTED = "idle", "bisecting", "red-unattributed"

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
    try:
        with store.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name IN"
                " ('gate_batch_landings', 'gate_batch_status')"
            ).fetchone()
    except Exception:
        return False
    return bool(row and row[0] == 2)


# -- state ------------------------------------------------------------------------


def status(store, repo: Path | str) -> dict[str, Any]:
    if not _has_tables(store):
        return {"repo": str(repo), "state": IDLE}
    with store.connect() as conn:
        row = conn.execute("SELECT * FROM gate_batch_status WHERE repo = ?", (str(repo),)).fetchone()
    return dict(row) if row else {"repo": str(repo), "state": IDLE}


def _set_status(store, repo: Path | str, state: str, **fields: Any) -> None:
    """Replace the repository's status row; a pending `request` is kept
    unless `request=` is passed (None clears it)."""
    values = {
        "culprit": None,
        "red_after_id": None,
        "branch": None,
        "head": None,
        "detail": None,
        **fields,
    }
    if "request" not in fields:
        values["request"] = status(store, repo).get("request")
    with _conn(store) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO gate_batch_status (repo, state, culprit, red_after_id, branch, head, updated_at,"
            " detail, request) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                str(repo),
                state,
                values["culprit"],
                values["red_after_id"],
                values["branch"],
                values["head"],
                utcnow().isoformat(),
                values["detail"],
                values["request"],
            ),
        )


def request(store, repo: Path | str, why: str) -> int:
    """`alloy gate request`: run the group's gate at the next pick (before a
    push or a lane merge). Returns the number of open landings it covers."""
    current = status(store, repo)
    _set_status(store, repo, current["state"], **{k: current.get(k) for k in _STATUS_FIELDS}, request=why)
    return len(open_rows(store, repo))


_STATUS_FIELDS = ("culprit", "red_after_id", "branch", "head", "detail")


def open_rows(store, repo: Path | str) -> list[dict[str, Any]]:
    """Landings not yet covered by a green batch gate (pending or red), oldest first."""
    if not _has_tables(store):
        return []
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM gate_batch_landings WHERE repo = ? AND state IN (?, ?) ORDER BY id",
            (str(repo), PENDING, RED),
        ).fetchall()
    return [dict(row) | {"paths": json.loads(row["paths_json"])} for row in rows]


def is_red(store, repo: Path | str) -> bool:
    return status(store, repo)["state"] in (RED, RED_UNATTRIBUTED, BISECTING)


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
) -> int:
    """One `gate_batch_landings` row for a landed commit; the bead's
    `alloy_gate_state` metadata says it waits for a batch gate.
    `batch_size` is the group cap (`GateBatchSpec.group_cap`);
    `gate_request` asks for the group's gate right after this landing."""
    note = "deferred" if deferred else "own gate ran (batch red)"
    with _conn(store) as conn:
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


def commit_message(bead, pending: dict[str, Any] | None) -> str:
    """`<bead-id>: <title>`, plus the `Alloy-Gate: pending` trailer for a
    landing whose gate was deferred to the batch."""
    message = f"{bead.id}: {bead.title}"
    if pending and pending.get("deferred"):
        message += f"\n\n{GATE_TRAILER}"
    return message


def _bead_metadata(beads, bead_id: str, value: str) -> None:
    if beads is None:
        return
    try:
        beads.set_metadata(bead_id, {META_GATE_STATE: value})
    except Exception:
        log.warning("%s: could not set %s=%s", bead_id, META_GATE_STATE, value, exc_info=True)


# -- scheduling -------------------------------------------------------------------


def due(store, repo: Path | str, *, queue_empty: bool) -> str | None:
    """Why the batch gate should run now, or None."""
    rows = open_rows(store, repo)
    state = status(store, repo)
    if not rows:
        if state.get("request"):
            _set_status(store, repo, state["state"], **{k: state.get(k) for k in _STATUS_FIELDS}, request=None)
        return None
    if state["state"] == RED_UNATTRIBUTED:
        return None  # a human decides (`alloy gate clear` or a fix by hand)
    if state["state"] == RED:
        after = state.get("red_after_id") or 0
        return "the red batch's culprit landed again" if any(row["id"] > after for row in rows) else None
    asked = [row for row in rows if row.get("gate_request")]
    if asked:
        last = asked[-1]
        return f"gate requested by {last['bead_id']} ({last.get('rule') or 'here'}) over {len(rows)} landing(s)"
    if state.get("request"):
        return f"requested ({state['request']}) over {len(rows)} landing(s)"
    size = min(int(row["batch_size"]) for row in rows)
    if len(rows) >= size:
        return f"{len(rows)} pending landing(s) >= group cap {size}"
    if queue_empty:
        return f"queue empty with {len(rows)} pending landing(s)"
    return None


def holder(store, repo: Path | str, bead_id: str) -> tuple[str, str] | None:
    """(holder, why) while a batch is red and `bead_id` is not its culprit."""
    state = status(store, repo)
    if state["state"] == RED and state.get("culprit") and state["culprit"] != bead_id:
        return state["culprit"], f"gate batch red; {state['culprit']} must land its fix first: {state.get('detail')}"
    if state["state"] in (RED_UNATTRIBUTED, BISECTING):
        return "gate-batch", f"gate batch {state['state']}: {state.get('detail') or ''}".strip()
    return None


# -- git ------------------------------------------------------------------------


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=check, timeout=120)


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _branch(repo: Path) -> str | None:
    proc = _git(repo, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    return proc.stdout.strip() or None


def restore_checkout(store, repo: Path) -> str | None:
    """After a crash mid-bisect: check the recorded branch out again. Returns
    what it did, or None when nothing was needed."""
    state = status(store, repo)
    if state["state"] != BISECTING or not state.get("branch"):
        return None
    if _branch(repo) != state["branch"]:
        _git(repo, "checkout", "-q", state["branch"])
    _set_status(store, repo, IDLE, detail="restored after an interrupted bisect; the next batch gate reruns")
    return f"checked out {state['branch']} again after an interrupted gate-batch bisect"


def pending_reachable(store, repo: Path, ref: str = "HEAD") -> list[dict[str, Any]]:
    """Open (pending or red) landings whose commit is reachable from `ref`:
    the commits a push of `ref` would publish unverified."""
    out = []
    for row in open_rows(store, repo):
        proc = _git(repo, "merge-base", "--is-ancestor", row["sha"], ref, check=False)
        if proc.returncode == 0:
            out.append(row)
    return out


# -- the batch gate ---------------------------------------------------------------


def _selected(engine, rows: list[dict[str, Any]]) -> list[tuple[CommandSpec, RecipeConfig]]:
    from alloy.recipes.landing_gate import gate_checks

    selected: dict[str, tuple[CommandSpec, RecipeConfig]] = {}
    by_recipe: dict[str, list[str]] = {}
    for row in rows:
        by_recipe.setdefault(row.get("recipe") or "", []).extend(row["paths"])
    for name, paths in by_recipe.items():
        config = engine.load_config(name) if name else None
        if config is None:
            continue
        for spec in gate_checks(config.landing_gate, paths):
            selected.setdefault(spec.cmd, (spec, config))
    return list(selected.values())


async def _run(
    engine, spec: CommandSpec, config: RecipeConfig, *, base: str, log_dir: Path, index: int, batch: str, bead: str
) -> CheckResult:
    from alloy.verify import run_check

    env_name = config.gate_batching.base_env
    command = spec.cmd.replace("{base}", base)
    request = CheckRequest(command=command, purpose=spec.purpose or "batch gate", kind="regression")
    timeout_s = (spec.timeout_minutes or config.verification.max_command_timeout_minutes) * 60
    saved = {key: os.environ.get(key) for key in (env_name, "ALLOY_GATE_HEAD")}
    os.environ[env_name] = base
    os.environ["ALLOY_GATE_HEAD"] = _head(engine.repo)
    started = utcnow()
    try:
        result = await run_check(request, engine.repo, timeout_s=timeout_s, log_dir=log_dir, index=index)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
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


async def _run_all(engine, checks, *, base: str, log_dir: Path, batch: str, bead: str, counter: list[int]):
    """Run each check; (all results, the red ones)."""
    results, red = [], []
    for spec, config in checks:
        result = await _run(engine, spec, config, base=base, log_dir=log_dir, index=counter[0], batch=batch, bead=bead)
        counter[0] += 1
        results.append(result)
        if not result.ok:
            red.append((spec, config, result))
    return results, red


async def run_batch_gate(engine, *, reason: str = "") -> dict[str, Any]:
    """Run the batch gate for the open landings of `engine.repo` on HEAD.
    Returns a summary: {result: green|red|red-unattributed|skipped, ...}."""
    store, repo = engine.store, engine.repo
    rows = open_rows(store, repo)
    if not rows:
        return {"result": "skipped", "why": "no pending landings"}
    dirty = engine.primary_checkout_dirty()
    if dirty is not None:
        return {"result": "skipped", "why": dirty}
    checks = _selected(engine, rows)
    batch = f"gate-batch-{uuid.uuid4().hex[:12]}"
    log_dir = engine.paths.logs / batch
    base = _git(repo, "rev-parse", f"{rows[0]['sha']}^").stdout.strip()
    newest = rows[-1]["bead_id"]
    counter = [0]
    log.info("%s: batch gate over %d landing(s), %d check(s) (%s)", batch, len(rows), len(checks), reason)
    started = utcnow()
    _, red = await _run_all(engine, checks, base=base, log_dir=log_dir, batch=batch, bead=newest, counter=counter)
    if not red:
        _green(engine, rows, batch)
        summary = {"result": GREEN, "batch": batch, "landings": [r["bead_id"] for r in rows], "checks": len(checks)}
    else:
        summary = await _bisect(engine, rows, red, base=base, batch=batch, log_dir=log_dir, counter=counter)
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


def _green(engine, rows: list[dict[str, Any]], batch: str) -> None:
    store, repo = engine.store, engine.repo
    head = _head(repo)
    now = utcnow().isoformat()
    with _conn(store) as conn:
        conn.executemany(
            "UPDATE gate_batch_landings SET state = ?, resolved_at = ?, note = ? WHERE id = ?",
            [(GREEN, now, f"green in {batch}", row["id"]) for row in rows],
        )
    _set_status(store, repo, IDLE, detail=f"green in {batch} at {head[:12]}", request=None)
    _git(repo, "update-ref", GREEN_REF, head, check=False)
    for row in rows:
        _bead_metadata(engine.beads, row["bead_id"], GREEN)
    store.events.emit(
        EVENT_GATE_BATCH,
        bead=rows[-1]["bead_id"],
        reason=f"batch gate green over {len(rows)} landing(s)",
        result=GREEN,
        batch=batch,
        landings=[row["bead_id"] for row in rows],
    )
    log.info("%s: batch gate green; %s -> %s", batch, GREEN_REF, head[:12])


async def _bisect(engine, rows, red, *, base: str, batch: str, log_dir: Path, counter: list[int]) -> dict[str, Any]:
    """Newest first: rerun the red checks on each older landing's tree (then
    the base) until one is green; the landing after it is the culprit."""
    store, repo = engine.store, engine.repo
    branch, head = _branch(repo), _head(repo)
    red_checks = [(spec, config) for spec, config, _ in red]
    first_red = red[0][2]
    _set_status(store, repo, BISECTING, branch=branch, head=head, detail=f"{batch}: {_label(red[0][0])} red")
    culprit_index: int | None = None
    try:
        trees = [row["sha"] for row in rows[:-1]][::-1] + [base]  # newest-but-one ... oldest, then the base
        for step, sha in enumerate(trees):
            _git(repo, "checkout", "-q", "--detach", sha)
            _, still_red = await _run_all(
                engine, red_checks, base=base, log_dir=log_dir, batch=batch, bead=rows[-1]["bead_id"], counter=counter
            )
            if not still_red:
                culprit_index = len(rows) - 1 - step
                break
    finally:
        if branch:
            _git(repo, "checkout", "-q", branch, check=False)
        else:
            _git(repo, "checkout", "-q", "--detach", head, check=False)
        if _head(repo) != head:
            log.error("%s: HEAD is %s after the bisect, expected %s", batch, _head(repo), head)
    if culprit_index is None:
        detail = (
            f"{batch}: {_label(red[0][0])} is red on the last gate-green tree {base[:12]} too "
            f"(flaky, environment or a red base); log {first_red.log_path}"
        )
        _set_status(store, repo, RED_UNATTRIBUTED, detail=detail)
        store.events.emit(
            "stalled",
            bead=rows[-1]["bead_id"],
            reason=f"gate batch red, not caused by its landings: {detail}; `alloy gate clear --why ...` after a look",
            stage="gate-batch",
            result=RED_UNATTRIBUTED,
            batch=batch,
        )
        return {"result": RED_UNATTRIBUTED, "batch": batch, "detail": detail}
    culprit = rows[culprit_index]
    detail = f"{_label(red[0][0])} red since {culprit['sha'][:12]} ({culprit['bead_id']}); log {first_red.log_path}"
    with _conn(store) as conn:
        conn.execute("UPDATE gate_batch_landings SET state = ?, note = ? WHERE id = ?", (RED, detail, culprit["id"]))
        newest_id = conn.execute("SELECT MAX(id) FROM gate_batch_landings WHERE repo = ?", (str(repo),)).fetchone()[0]
    _set_status(store, repo, RED, culprit=culprit["bead_id"], red_after_id=newest_id, detail=detail)
    _reopen(engine, culprit, first_red, detail)
    store.events.emit(
        "stalled",
        bead=culprit["bead_id"],
        reason=f"gate batch red: {detail}; the bead is reopened, other dispatch holds until a batch gate is green",
        stage="gate-batch",
        result=RED,
        batch=batch,
    )
    return {"result": RED, "batch": batch, "culprit": culprit["bead_id"], "detail": detail}


def _reopen(engine, culprit: dict[str, Any], result: CheckResult, detail: str) -> None:
    beads = engine.beads
    try:
        beads.set_status(culprit["bead_id"], "open")
        beads.set_metadata(culprit["bead_id"], {META_GATE_STATE: RED})
        beads.note(
            culprit["bead_id"],
            f"alloy: the batch landing gate is red and bisects to this bead's commit {culprit['sha'][:12]}: "
            f"{detail}. Fix it forward (the commit stays on the branch).\n{clip(result.output_tail, 2000)}",
        )
    except Exception:
        log.exception("%s: could not reopen the gate-batch culprit", culprit["bead_id"])


def _label(spec: CommandSpec) -> str:
    return f"`{spec.cmd}`"


def clear(store, beads, repo: Path, why: str) -> list[str]:
    """`alloy gate clear`: a human marks every open landing green (after a
    flaky or environmental red). Returns the bead ids."""
    rows = open_rows(store, repo)
    now = utcnow().isoformat()
    with _conn(store) as conn:
        conn.executemany(
            "UPDATE gate_batch_landings SET state = ?, resolved_at = ?, note = ? WHERE id = ?",
            [(GREEN, now, f"cleared by hand: {why}", row["id"]) for row in rows],
        )
    _set_status(store, repo, IDLE, detail=f"cleared by hand: {why}", request=None)
    for row in rows:
        _bead_metadata(beads, row["bead_id"], GREEN)
    return [row["bead_id"] for row in rows]


def landed_at(row: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(row["created_at"])
