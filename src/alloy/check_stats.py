"""Statistics on check commands: the `check_runs` table (docs/stats.md).

Recording is best effort and never changes what a check does or returns: the
row is written after the check finished, and any failure to write it is
logged and swallowed. Classification is by regular expression over the exact
command text, so it is cheap and needs no project configuration; a project
whose commands match nothing gets `other`.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

log = logging.getLogger("alloy.check_stats")


def _git_env() -> dict[str, str]:
    """Read-only git: never take the index lock for an opportunistic refresh."""
    return {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}


# -- stages ------------------------------------------------------------------

STAGE_LOOP = "loop"
"""A check run by the implement loop itself (fast-track, script recipes)."""
STAGE_VERIFIER = "verifier"
"""A check the verifier proposed (tdd-loop verify stage)."""
STAGE_GATE = "landing-gate"
STAGE_BASELINE = "baseline"
STAGE_HANDOFF = "handoff"
"""A quick check between implement and the verifier (alloy.recipes.handoff)."""
STAGE_KNOWN_RED = "known-red"
"""A rerun of failing tests (isolated, or on the base commit) to excuse them."""
STAGES = (STAGE_LOOP, STAGE_VERIFIER, STAGE_GATE, STAGE_BASELINE, STAGE_HANDOFF, STAGE_KNOWN_RED)


def check_stage(origin: str, run_stage: str | None) -> str:
    """The `check_runs.stage` of a check executed with `origin` while the run
    was in `run_stage` (RunContext._stage)."""
    if origin == "gate":
        return STAGE_GATE
    if origin == "handoff":
        return STAGE_HANDOFF
    if run_stage == "baseline":
        return STAGE_BASELINE
    if run_stage == "verify":
        return STAGE_VERIFIER
    return STAGE_LOOP


# -- outcomes ----------------------------------------------------------------

OUTCOME_PASS = "pass"
OUTCOME_FAIL = "fail"
OUTCOME_TIMEOUT = "timeout"
OUTCOME_NOT_A_CHECK = "not-a-check"
OUTCOME_CACHED = "skipped-cached"
OUTCOME_INTERRUPTED = "interrupted"
"""The check was cancelled (operator stop/cancel) before it finished."""
EXECUTED_OUTCOMES = (OUTCOME_PASS, OUTCOME_FAIL, OUTCOME_TIMEOUT)


def check_outcome(result: Any) -> str:
    if getattr(result, "cached", False):
        return OUTCOME_CACHED
    if getattr(result, "refused", ""):
        return OUTCOME_NOT_A_CHECK
    if getattr(result, "timed_out", False):
        return OUTCOME_TIMEOUT
    return OUTCOME_PASS if getattr(result, "exit_code", 1) == 0 else OUTCOME_FAIL


# -- command kinds -----------------------------------------------------------

KIND_TARGETED = "targeted-test"
KIND_AFFECTED = "affected-suite"
KIND_UNIT = "unit-suite"
KIND_ALL = "all-suite"
KIND_PG = "pg"
KIND_ANALYZE = "analyze"
KIND_GATES = "gates"
KIND_OTHER = "other"
KINDS = (KIND_TARGETED, KIND_AFFECTED, KIND_UNIT, KIND_ALL, KIND_PG, KIND_ANALYZE, KIND_GATES, KIND_OTHER)

_TEST_RUNNER = re.compile(
    r"\b(?:flutter test|dart test|pytest|py\.test|cargo test|go test|npm (?:run )?test|yarn test|pnpm test"
    r"|jest|vitest|mvn test|gradle test|run_tests\.sh)\b"
)
_TEST_FILE = re.compile(
    r"(?:\S+_test\.(?:dart|py|go)|\S*test_\w+\.py|\S+\.(?:test|spec)\.[jt]sx?|::\w|\s-k\s|--plain-name|--name[ =])"
)
# (kind, pattern), first match wins.
_KIND_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (KIND_GATES, re.compile(r"run_tests\.sh\s+\S*gates\b|\bgates?\b(?!\S)")),
    (
        KIND_ANALYZE,
        re.compile(
            r"\banalyze\b|analy[sz]e[-_]baseline|\blints?\b|check-custom-lints|\bruff\b|\bmypy\b|\bflake8\b"
            r"|\beslint\b|\btsc\b|\btypecheck\b|\bclippy\b|format --set-exit-if-changed|\bpyright\b"
        ),
    ),
    (
        KIND_PG,
        re.compile(r"--tags[ =]pg\b|PG_TESTS_REQUIRED=1|_pg_test\.|run_tests\.sh\s+\S*-(?:pg|mr)\b|\bpg_test\b"),
    ),
    (KIND_AFFECTED, re.compile(r"run_tests\.sh\s+\S*-affected\b|--affected\b")),
    (KIND_UNIT, re.compile(r"run_tests\.sh\s+\S*-unit\b")),
    (KIND_TARGETED, re.compile(r"run_tests\.sh\s+\S*-files\b")),
    (KIND_ALL, re.compile(r"run_tests\.sh\s+\S*-all\b")),
)


def classify_command(command: str) -> str:
    """One of KINDS for the exact command text."""
    text = " ".join((command or "").split())
    for kind, pattern in _KIND_RULES:
        if pattern.search(text):
            return kind
    if _TEST_RUNNER.search(text):
        if _TEST_FILE.search(text):
            return KIND_TARGETED
        if re.search(r"--exclude-tags[ =]pg\b", text):
            return KIND_UNIT
        return KIND_ALL
    return KIND_OTHER


# -- change areas ------------------------------------------------------------

AREA_MIGRATIONS = "migrations"
AREA_BOTH = "both"
AREA_CLIENT = "client"
AREA_SERVER = "server"
AREA_OTHER = "other"
AREA_NONE = "none"
"""No file changed since the base commit."""
AREAS = (AREA_MIGRATIONS, AREA_BOTH, AREA_CLIENT, AREA_SERVER, AREA_OTHER, AREA_NONE)

_MIGRATION = re.compile(r"(?:^|/)migrations?/|(?:^|/)migration/|/m\d{4}\.dart$|\.sql$")
_CLIENT = re.compile(r"^(?:packages/)?(?:client|app|web|frontend|mobile)/")
_SERVER = re.compile(r"^(?:packages/)?(?:server|backend|api)/")


def classify_area(paths: Iterable[str]) -> str:
    """The change area of a diff: `migrations` when any migration file
    changed, else `client` / `server` / `both` by top-level package (paths
    outside both are ignored unless nothing else changed: `other`), `none`
    for an empty diff."""
    paths = [p for p in paths if p]
    if not paths:
        return AREA_NONE
    if any(_MIGRATION.search(p) for p in paths):
        return AREA_MIGRATIONS
    client = any(_CLIENT.search(p) for p in paths)
    server = any(_SERVER.search(p) for p in paths)
    if client and server:
        return AREA_BOTH
    if client:
        return AREA_CLIENT
    if server:
        return AREA_SERVER
    return AREA_OTHER


def changed_paths(path: Path | str, base: str | None) -> list[str] | None:
    """Files changed in the checkout since `base` (tracked diff plus
    untracked, not ignored files). Read-only: never touches the index. None
    when it cannot be told."""
    if not base:
        return None
    try:
        diff = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", base, "--"],
            cwd=str(path),
            capture_output=True,
            text=True,
            timeout=60,
            env=_git_env(),
        )
        untracked = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=str(path),
            capture_output=True,
            text=True,
            timeout=60,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if diff.returncode != 0:
        return None
    names = diff.stdout.splitlines()
    if untracked.returncode == 0:
        names += [n for n in untracked.stdout.splitlines() if not n.startswith((".alloy/", ".beads/"))]
    return sorted({n.strip() for n in names if n.strip()})


def committed_paths(repo: Path | str, base: str | None, head: str | None) -> list[str] | None:
    """Files changed between two commits (backfill); None when unknown."""
    if not base or not head or head == "none":
        return None
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", base, head, "--"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=60,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


# -- recording ---------------------------------------------------------------

_COLUMNS = (
    "run_id",
    "bead_id",
    "iteration",
    "stage",
    "run_stage",
    "origin",
    "command",
    "purpose",
    "request_kind",
    "kind",
    "area",
    "required",
    "started_at",
    "ended_at",
    "duration_ms",
    "exit_code",
    "timed_out",
    "outcome",
    "passed",
    "failed",
    "fingerprint",
    "fingerprint_after",
    "log_path",
    "source",
    "estimated",
)


def check_row(
    result: Any,
    *,
    run_id: str,
    bead_id: str | None,
    iteration: int | None,
    stage: str,
    run_stage: str | None,
    started_at: datetime,
    ended_at: datetime,
    fingerprint: str | None = None,
    area: str | None = None,
    outcome: str | None = None,
) -> dict[str, Any]:
    """A `check_runs` row for a CheckResult (or anything shaped like one)."""
    outcome = outcome or check_outcome(result)
    executed = outcome in EXECUTED_OUTCOMES or outcome == OUTCOME_INTERRUPTED
    if outcome == OUTCOME_INTERRUPTED:
        duration_ms = int(max(0.0, (ended_at - started_at).total_seconds()) * 1000)
    elif executed:
        duration_ms = int(round(float(getattr(result, "duration_s", 0.0) or 0.0) * 1000))
    else:
        duration_ms = 0
    exit_code = getattr(result, "exit_code", None) if outcome != OUTCOME_INTERRUPTED else None
    return {
        "run_id": run_id,
        "bead_id": bead_id,
        "iteration": iteration,
        "stage": stage,
        "run_stage": run_stage,
        "origin": getattr(result, "origin", None),
        "command": getattr(result, "command", ""),
        "purpose": getattr(result, "purpose", None),
        "request_kind": getattr(result, "kind", None),
        "kind": classify_command(getattr(result, "command", "")),
        "area": area,
        "required": int(bool(getattr(result, "required", True))),
        "started_at": started_at.isoformat(),
        "ended_at": ended_at.isoformat(),
        "duration_ms": duration_ms,
        "exit_code": exit_code,
        "timed_out": int(bool(getattr(result, "timed_out", False))),
        "outcome": outcome,
        "passed": getattr(result, "passed", None),
        "failed": getattr(result, "failed", None),
        "fingerprint": fingerprint or None,
        "fingerprint_after": getattr(result, "fingerprint", None) or None,
        "log_path": getattr(result, "log_path", None),
        "source": "live",
        "estimated": 0,
    }


def insert_check_rows(conn, rows: Iterable[dict[str, Any]]) -> int:
    count = 0
    sql = f"INSERT INTO check_runs ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' for _ in _COLUMNS)})"
    for row in rows:
        conn.execute(sql, tuple(row.get(column) for column in _COLUMNS))
        count += 1
    return count


def record_disposition(
    store: Any,
    *,
    run_id: str,
    bead_id: str | None,
    iteration: int | None,
    command: str,
    disposition: str,
    detail: str | None = None,
) -> None:
    """What the landing gate did with a red check: 'excused', 'returned' or 'timeout'. Never raises."""
    try:
        with store.connect() as conn:
            conn.execute(
                "INSERT INTO gate_dispositions (run_id, bead_id, iteration, command, disposition, detail, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    bead_id,
                    iteration,
                    command,
                    disposition,
                    (detail or "")[:500],
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
    except Exception:
        log.warning("could not record the gate disposition for %s", command, exc_info=True)


def record_check(store: Any, row: dict[str, Any]) -> None:
    """Write one row; never raises."""
    try:
        with store.connect() as conn:
            insert_check_rows(conn, [row])
    except Exception:
        log.warning("could not record check statistics for %s", row.get("command"), exc_info=True)
