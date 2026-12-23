"""Alloy's own metadata: which run belongs to which bead, and what every agent
call cost.

This is the table that makes the later questions answerable -- "can this resume
after a reboot?", and eventually "which harness is actually better at this role?"
LangGraph owns graph state; this owns the index over runs.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from alloy.events import (
    EVENT_CANCELLED,
    EVENT_DONE,
    EVENT_FAILED,
    EVENT_NEEDS_HUMAN,
    EVENT_RESUMED,
    EventLog,
)
from alloy.limits import harness_for_runner
from alloy.models import UNAVAILABLE_KEY, AgentCallRecord, AgentResult, utcnow
from alloy.usage import normalize

CHEAP_KEY = "cheap"
"""Set in `usage` on a call of one of `limits.cheap_roles` (verifier,
acceptance, judge, ...): it spends `max_cheap_agent_calls`, never
`max_agent_calls`."""

CHAIN_FREE_KEY = "chain_free"
"""Set in `usage` on a fallback attempt after the call chain (primary plus
fallbacks) already spent one unit of the run's agent-call budget. The row stays
in the ledger but is not counted again."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id         TEXT PRIMARY KEY,
    bead_id        TEXT NOT NULL,
    thread_id      TEXT NOT NULL,
    recipe         TEXT NOT NULL,
    repo           TEXT NOT NULL,
    worktree       TEXT,
    branch         TEXT,
    status         TEXT NOT NULL,
    stage          TEXT,
    iteration      INTEGER NOT NULL DEFAULT 0,
    consiliums     INTEGER NOT NULL DEFAULT 0,
    agent_calls    INTEGER NOT NULL DEFAULT 0,
    tests_summary  TEXT,
    started_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    ended_at       TEXT,
    outcome        TEXT,
    outcome_reason TEXT,
    log_dir        TEXT,
    pid            INTEGER
);
CREATE INDEX IF NOT EXISTS runs_bead_idx ON runs(bead_id);
CREATE INDEX IF NOT EXISTS runs_status_idx ON runs(status);

CREATE TABLE IF NOT EXISTS agent_calls (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL,
    bead_id      TEXT NOT NULL,
    role         TEXT NOT NULL,
    runner       TEXT NOT NULL,
    model        TEXT,
    prompt_hash  TEXT NOT NULL,
    prefix_hash  TEXT,
    started_at   TEXT NOT NULL,
    ended_at     TEXT NOT NULL,
    duration_s   REAL NOT NULL,
    exit_code    INTEGER NOT NULL,
    ok           INTEGER NOT NULL,
    usage_json   TEXT NOT NULL DEFAULT '{}',
    structured_json TEXT,
    log_path     TEXT,
    iteration    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS agent_calls_run_idx ON agent_calls(run_id);

CREATE TABLE IF NOT EXISTS inflight_calls (
    call_id      TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL,
    bead_id      TEXT NOT NULL,
    role         TEXT NOT NULL,
    runner       TEXT NOT NULL,
    model        TEXT,
    started_at   TEXT NOT NULL,
    pid          INTEGER
);
CREATE INDEX IF NOT EXISTS inflight_calls_run_idx ON inflight_calls(run_id);

CREATE TABLE IF NOT EXISTS scheduler_meta (
    key          TEXT PRIMARY KEY,
    value        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bd_outbox (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    bead_id      TEXT NOT NULL,
    run_id       TEXT,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    delivered_at TEXT,
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT
);
CREATE INDEX IF NOT EXISTS bd_outbox_pending_idx ON bd_outbox(bead_id, id) WHERE delivered_at IS NULL;

-- Runner circuit breaker: a harness (or one model of it, model <> '') that
-- reported a usage/spend/rate limit stays out of rotation until `until`.
CREATE TABLE IF NOT EXISTS runner_breaker (
    harness      TEXT NOT NULL,
    model        TEXT NOT NULL DEFAULT '',
    until        TEXT NOT NULL,
    reason       TEXT NOT NULL DEFAULT '',
    parsed       INTEGER NOT NULL DEFAULT 0,
    marked_at    TEXT NOT NULL,
    PRIMARY KEY (harness, model)
);

-- Passing checks this run already ran, keyed by the exact command and the
-- worktree fingerprint they ran against (see RunContext.run_check).
CREATE TABLE IF NOT EXISTS check_cache (
    run_id       TEXT NOT NULL,
    command      TEXT NOT NULL,
    fingerprint  TEXT NOT NULL,
    result_json  TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (run_id, command, fingerprint)
);

-- `alloy manager land` (alloy-cgf.4): one durable hand-landing per bead,
-- started -> decided -> closed -> reconciled; see alloy.hand_land.
CREATE TABLE IF NOT EXISTS landing_operations (
    op_id        TEXT PRIMARY KEY,
    bead_id      TEXT NOT NULL,
    sha          TEXT NOT NULL,
    run_id       TEXT,
    owner_run_id TEXT,
    state        TEXT NOT NULL,
    why          TEXT NOT NULL,
    decision_json TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    allow_assigned TEXT,
    blocked_assignee TEXT
);
CREATE INDEX IF NOT EXISTS landing_operations_bead_idx ON landing_operations(bead_id);

-- memory.retrieval (alloy-cgf.11): the run's lesson selection, written once
-- before any agent is dispatched; see alloy.memory_retrieval.
CREATE TABLE IF NOT EXISTS handovers (
    bead_id     TEXT PRIMARY KEY,
    note        TEXT NOT NULL,
    run_id      TEXT NOT NULL,
    role        TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_retrievals (
    run_id        TEXT PRIMARY KEY,
    snapshot_json TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- Statistics (docs/stats.md): one row per check command execution, written
-- by RunContext.run_check (and known_red's direct reruns) after it returns.
CREATE TABLE IF NOT EXISTS check_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        TEXT NOT NULL,
    bead_id       TEXT,
    iteration     INTEGER,
    stage         TEXT NOT NULL,
    run_stage     TEXT,
    origin        TEXT,
    command       TEXT NOT NULL,
    purpose       TEXT,
    request_kind  TEXT,
    kind          TEXT NOT NULL,
    area          TEXT,
    required      INTEGER,
    started_at    TEXT NOT NULL,
    ended_at      TEXT,
    duration_ms   INTEGER,
    exit_code     INTEGER,
    timed_out     INTEGER NOT NULL DEFAULT 0,
    outcome       TEXT NOT NULL,
    passed        INTEGER,
    failed        INTEGER,
    fingerprint   TEXT,
    fingerprint_after TEXT,
    log_path      TEXT,
    source        TEXT NOT NULL DEFAULT 'live',
    estimated     INTEGER NOT NULL DEFAULT 0
);
-- What the landing gate DID with a red check (gate analysis, 2026-12-11): `check_runs.outcome` says the
-- command failed; this says whether it excused the failure (pre-existing or flaky), sent the bead back to
-- implement ('returned'), or hit a timeout. Without it the failure rate counts excused failures as failures.
CREATE TABLE IF NOT EXISTS gate_dispositions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    bead_id     TEXT,
    iteration   INTEGER,
    command     TEXT NOT NULL,
    disposition TEXT NOT NULL,
    detail      TEXT,
    at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS gate_dispositions_run_idx ON gate_dispositions(run_id);
CREATE INDEX IF NOT EXISTS gate_dispositions_at_idx ON gate_dispositions(at);
CREATE INDEX IF NOT EXISTS check_runs_run_idx ON check_runs(run_id);
CREATE INDEX IF NOT EXISTS check_runs_started_idx ON check_runs(started_at);
CREATE INDEX IF NOT EXISTS check_runs_cmd_fp_idx ON check_runs(command, fingerprint);

-- Scheduler lifecycle point events: start, stop-requested, signal, stop,
-- crash-detected (see alloy.lifecycle).
CREATE TABLE IF NOT EXISTS scheduler_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    at            TEXT NOT NULL,
    event         TEXT NOT NULL,
    pid           INTEGER,
    repo          TEXT,
    reason        TEXT NOT NULL DEFAULT 'unknown',
    actor         TEXT,
    detail_json   TEXT,
    source        TEXT NOT NULL DEFAULT 'live',
    estimated     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS scheduler_events_at_idx ON scheduler_events(at);

-- Intervals in which a live scheduler did not dispatch: a dispatch hold (who
-- holds it and why), no ready work, bd unavailable, ... (see alloy.lifecycle).
CREATE TABLE IF NOT EXISTS scheduler_idle (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    pid           INTEGER,
    repo          TEXT,
    kind          TEXT NOT NULL,
    hold_kind     TEXT,
    holder        TEXT,
    reason        TEXT,
    started_at    TEXT NOT NULL,
    ended_at      TEXT,
    source        TEXT NOT NULL DEFAULT 'live',
    estimated     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS scheduler_idle_started_idx ON scheduler_idle(started_at);
"""

# Kept in sync on open by `_ensure_views`: recreated only when the stored
# definition differs, so a normal open takes no schema write lock.
VIEWS: dict[str, str] = {
    "model_quality": """CREATE VIEW model_quality AS
WITH calls AS (
    SELECT role,
           COALESCE(model, model_alias, '') AS model,
           COALESCE(effort, '') AS effort,
           duration_s,
           COALESCE(json_extract(usage_json, '$.input_tokens'), json_extract(usage_json, '$.inputTokens'),
                    json_extract(usage_json, '$.prompt_tokens')) AS input_tokens,
           COALESCE(json_extract(usage_json, '$.output_tokens'), json_extract(usage_json, '$.outputTokens'),
                    json_extract(usage_json, '$.completion_tokens')) AS output_tokens,
           json_extract(usage_json, '$.total_cost_usd') AS cost_usd,
           bounced, rework, ok
    FROM agent_calls
    WHERE COALESCE(json_extract(usage_json, '$.unavailable'), 0) = 0
),
ranked AS (
    SELECT *,
           ROW_NUMBER() OVER (PARTITION BY role, model, effort ORDER BY duration_s) AS rn,
           COUNT(*) OVER (PARTITION BY role, model, effort) AS n
    FROM calls
)
SELECT role, model, effort,
       COUNT(*) AS calls,
       SUM(CASE WHEN ok THEN 0 ELSE 1 END) AS failed_calls,
       MAX(CASE WHEN rn = (n + 1) / 2 THEN duration_s END) AS median_s,
       MAX(CASE WHEN rn = MAX(1, CAST(0.9 * n + 0.999999 AS INTEGER)) THEN duration_s END) AS p90_s,
       SUM(duration_s) AS total_s,
       SUM(input_tokens) AS input_tokens,
       SUM(output_tokens) AS output_tokens,
       SUM(cost_usd) AS cost_usd,
       COUNT(bounced) AS bounce_known,
       AVG(bounced) AS bounce_rate,
       COUNT(rework) AS rework_known,
       AVG(rework) AS rework_rate
FROM ranked
GROUP BY role, model, effort""",
}

ARM_HOLDOUT = "holdout"
ARM_TREATED = "treated"
ARM_UNKNOWN = "unknown"
"""A run's memory-holdout arm (alloy-cgf.10). `runs.arm` stores only the two
known arms; NULL is `unknown` (every run before the column, and every run
while no holdout assigns one)."""
RUN_ARMS = (ARM_HOLDOUT, ARM_TREATED)

# scheduler_meta keys (alloy-4ef.19)
META_FINISHED_RUNS_SINCE_REVIEW = "finished_runs_since_last_review"
META_LAST_MEMORY_REVIEW_DAY = "last_memory_review_day"

RUN_CLAIMING = "claiming"
"""The run row exists, but the bd claim (open -> implementing) has not been
confirmed yet. A crash in this narrow window is what `Store.stuck_claiming_runs`
recovers -- distinct from `RUN_RUNNING`, where the claim is already settled."""
RUN_RUNNING = "running"
RUN_WAITING_HUMAN = "waiting-human"
RUN_DONE = "done"
RUN_FAILED = "failed"
RUN_CANCELLED = "cancelled"

# A run entering one of these statuses is announced on the events feed.
_STATUS_EVENTS = {
    RUN_WAITING_HUMAN: EVENT_NEEDS_HUMAN,
    RUN_FAILED: EVENT_FAILED,
    RUN_DONE: EVENT_DONE,
    RUN_CANCELLED: EVENT_CANCELLED,
}

TERMINAL_RUN_STATUSES = {RUN_DONE, RUN_FAILED, RUN_CANCELLED}

# `landing_operations.state`, in order (alloy-cgf.4).
LANDING_STARTED = "started"
LANDING_DECIDED = "decided"
LANDING_CLOSED = "closed"
LANDING_RECONCILED = "reconciled"


class ActiveRunExists(RuntimeError):
    """`create_claiming_run(exclusive=True)` found a row that still owns the
    bead locally -- a live `claiming`/`running` row, or a dead `claiming` row
    whose claim has not been resolved yet. `record` is that row."""

    def __init__(self, record: dict[str, Any]) -> None:
        super().__init__(
            f"run {record['run_id']} ({record['status']}, pid {record.get('pid')}) already owns {record['bead_id']}"
        )
        self.record = record


class LandingInProgress(RuntimeError):
    """`create_claiming_run(exclusive=True)` found an unfinished hand landing
    of the bead: claims and landings are mutually exclusive."""

    def __init__(self, op: dict[str, Any]) -> None:
        super().__init__(f"hand-landing {op['op_id']} ({op['state']}) of {op['bead_id']} is unfinished")
        self.op = op


class LandingRaced(RuntimeError):
    """`start_landing`/`close_landing` found a run that claimed the bead after
    the landing's validation read: the landing must not close it."""


# Columns added after the first release. `CREATE TABLE IF NOT EXISTS` never
# alters an existing table, so each is added on open when missing. Keep this
# additive: a column is never renamed or dropped here.
MIGRATIONS: dict[str, dict[str, str]] = {
    "runs": {
        "complexity": "TEXT",
        "paused_at": "TEXT",  # set while waiting for a human
        "paused_s": "REAL NOT NULL DEFAULT 0",  # total time spent paused
        "parent_run_id": "TEXT",  # set on a remediation child run (alloy-0uc.8)
        "dispatch_tier": "TEXT",  # tier used by live routing (alloy-0uc.3); None in shadow
        "escalations": "INTEGER DEFAULT 0",
        "retry_at": "TEXT",  # when a parked run may resume on its own (alloy-5wb.4)
        "base_commit": "TEXT",  # where this run's diff starts (alloy-vrh.4)
        "committed_sha": "TEXT",  # set only once commit_wip has actually run; "none" means nothing to commit
        "cheap_agent_calls": "INTEGER NOT NULL DEFAULT 0",  # counted calls of limits.cheap_roles
        "arm": "TEXT",  # memory holdout arm, holdout|treated; NULL = unknown (alloy-cgf.10)
    },
    "agent_calls": {
        "structured_json": "TEXT",  # the raw structured output, e.g. the judge's verdict
        "prefix_hash": "TEXT",  # sha256 of the prompt's stable layers (alloy-4ef.6)
        # alloy-cgf.10: JSON list of the lesson keys the prompt carried; NULL =
        # unknown (legacy row, or no retrieval), '[]' = known to carry none.
        "retrieved_keys": "TEXT",
        # One logical call (primary, fallbacks, timeout resumes, and a resume's
        # replay of it) shares this id, so exposure counts it once. NULL on
        # rows from before the column: each such row is its own attempt.
        "attempt_id": "TEXT",
        # Statistics (docs/stats.md): what the call was dispatched with, and
        # the downstream verdict on it (alloy.call_outcomes). NULL = unknown.
        "effort": "TEXT",  # RoleSpec.effort of the entry that ran
        "model_alias": "TEXT",  # RoleSpec.model as configured (result.model may differ)
        "harness": "TEXT",  # limits.harness_for_runner(runner)
        "tier": "TEXT",  # live-routing tier of the run when the call ran
        "outcome": "TEXT",  # role-specific downstream verdict, e.g. revise / check-failed / verify_more / done
        "bounced": "INTEGER",  # 1 = the next step sent the work back, 0 = it went forward
        "rework": "INTEGER",  # 1 = the bead needed rework after this call (judge/implement), 0 = landed
        "outcome_at": "TEXT",  # when outcome/bounced/rework were last derived
    },
    "landing_operations": {
        # The foreign (non-Alloy) assignee the operator allowed the landing to
        # close with `--allow-assigned`; NULL = none (review7 cluster G).
        "allow_assigned": "TEXT",
        # The foreign assignee delivery found on the bead after the landing
        # validated it: the close stays queued until the operator allows that
        # assignee or the bead is reassigned (review8 cluster H).
        "blocked_assignee": "TEXT",
    },
    "runner_breaker": {
        # Which window blocks the harness (5h/weekly/month/unknown) and where
        # `until` came from (window/message/default); '' on rows older than
        # these columns (`runners_unavailable` derives them).
        "window": "TEXT NOT NULL DEFAULT ''",
        "source": "TEXT NOT NULL DEFAULT ''",
        "window_keys": "TEXT NOT NULL DEFAULT ''",  # comma-separated state keys (codex primary/secondary)
        "checked_at": "TEXT",  # last re-read of the harness's rate-limit state
        "next_probe_at": "TEXT",  # when a skipped call may next probe the runner
    },
    "inflight_calls": {
        "pid": "INTEGER",  # the harness process group, so a dead run's orphan can be killed
    },
}


@dataclass
class Store:
    path: Path

    def __post_init__(self) -> None:
        self.path = Path(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            _ensure_columns(conn, MIGRATIONS)
            _ensure_views(conn, VIEWS)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            yield conn
            conn.commit()
        finally:
            conn.close()

    # -- runs -------------------------------------------------------------

    def create_run(
        self,
        *,
        run_id: str,
        bead_id: str,
        thread_id: str,
        recipe: str,
        repo: Path,
        worktree: Path | None,
        branch: str | None,
        log_dir: Path | None,
        parent_run_id: str | None = None,
        base_commit: str | None = None,
        arm: str | None = None,
    ) -> None:
        """`arm` defaults to the one the bead's earlier run (or the remediation
        parent) already has, so a reroute or child keeps its arm; see
        `_inherited_arm`."""
        arm = _arm_value(arm)
        now = utcnow().isoformat()
        with self.connect() as conn:
            arm = arm or _inherited_arm(conn, bead_id, parent_run_id)
            conn.execute(
                "INSERT INTO runs (run_id, bead_id, thread_id, recipe, repo, worktree, branch,"
                " status, stage, started_at, updated_at, log_dir, pid, parent_run_id, base_commit, arm)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    bead_id,
                    thread_id,
                    recipe,
                    str(repo),
                    str(worktree) if worktree else None,
                    branch,
                    RUN_RUNNING,
                    "starting",
                    now,
                    now,
                    str(log_dir) if log_dir else None,
                    os.getpid(),
                    parent_run_id,
                    base_commit,
                    arm,
                ),
            )

    def create_claiming_run(
        self,
        *,
        run_id: str,
        bead_id: str,
        thread_id: str,
        recipe: str,
        repo: Path,
        worktree: Path | None,
        branch: str | None,
        log_dir: Path | None,
        parent_run_id: str | None = None,
        base_commit: str | None = None,
        exclusive: bool = False,
        arm: str | None = None,
    ) -> None:
        """A run row that exists before bd has been asked to claim the bead.

        A crash between this and the bd claim leaves a `claiming` row with
        nothing in bd yet (`stuck_claiming_runs` discards it, the bead is
        retried fresh); a crash between the bd claim and `update_run(...,
        status=RUN_RUNNING)` leaves a `claiming` row bd already agreed to
        (`stuck_claiming_runs` promotes and adopts it). Either way there is
        always a row to recover from -- unlike claiming bd first.

        `exclusive=True` makes this store the local arbiter of who may claim
        the bead: under one `BEGIN IMMEDIATE` (every other writer of this
        database waits), it refuses with `ActiveRunExists` if any row already
        owns the bead -- a `claiming` row (live, or dead and not yet resolved:
        its claim may have landed) or a `running` row with a live pid other
        than ours. bd's own status CAS cannot do this: two claimants of an
        already-`implementing` bead (a takeover) both pass
        `--if-status implementing`, so only a local check-and-insert in one
        transaction can stop the second from executing beside the first.

        `arm` is inherited as in `create_run`: a reroute's fresh claim keeps
        the bead's arm.

        Under the same lock, `exclusive=True` also refuses with
        `LandingInProgress` while the bead has a hand landing short of
        `reconciled` (`start_landing` refuses the other order).
        """
        arm = _arm_value(arm)
        now = utcnow().isoformat()
        with self.connect() as conn:
            if exclusive:
                conn.execute("BEGIN IMMEDIATE")
                landing = _latest_landing(conn, bead_id)
                if landing is not None and landing["state"] != LANDING_RECONCILED:
                    raise LandingInProgress(landing)
                for row in conn.execute(
                    "SELECT * FROM runs WHERE bead_id = ? AND status IN (?, ?) ORDER BY started_at",
                    (bead_id, RUN_CLAIMING, RUN_RUNNING),
                ).fetchall():
                    live = _pid_alive(row["pid"]) and row["pid"] != os.getpid()
                    if row["status"] == RUN_CLAIMING or live:
                        raise ActiveRunExists(dict(row))
            arm = arm or _inherited_arm(conn, bead_id, parent_run_id)
            conn.execute(
                "INSERT INTO runs (run_id, bead_id, thread_id, recipe, repo, worktree, branch,"
                " status, stage, started_at, updated_at, log_dir, pid, parent_run_id, base_commit, arm)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    bead_id,
                    thread_id,
                    recipe,
                    str(repo),
                    str(worktree) if worktree else None,
                    branch,
                    RUN_CLAIMING,
                    "claiming",
                    now,
                    now,
                    str(log_dir) if log_dir else None,
                    os.getpid(),
                    parent_run_id,
                    base_commit,
                    arm,
                ),
            )

    def set_run_arm(self, run_id: str, arm: str | None) -> str | None:
        """Assign the run's memory-holdout arm once; the arm it ends up with.

        Write-once: a run that already has an arm keeps it, so a resume (same
        row) or a repeated assignment never moves it to the other arm.
        `unknown`/None writes nothing."""
        value = _arm_value(arm)
        with self.connect() as conn:
            if value is not None:
                conn.execute("UPDATE runs SET arm = ? WHERE run_id = ? AND arm IS NULL", (value, run_id))
            row = conn.execute("SELECT arm FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return row["arm"] if row else None

    def discard_claiming_run(self, run_id: str) -> None:
        """The bd claim was lost: nothing else can reference this row yet."""
        with self.connect() as conn:
            conn.execute("DELETE FROM runs WHERE run_id = ? AND status = ?", (run_id, RUN_CLAIMING))

    def promote_claiming_run(self, run_id: str, **fields: Any) -> bool:
        """`claiming` -> `running`, but only if the row is still `claiming`.

        A concurrent `cancel()` of this same run_id (the narrow window is real:
        bd's claim already landed, but this row hasn't been promoted yet) can
        race in and book the row `cancelled` first. An unconditional promotion
        would silently revive that cancellation back to a live `running` row.
        This CAS-style update loses that race instead: False means someone
        already moved the row on, so the caller must not proceed as if it
        still owns a running slot.

        `fields` are written in the same guarded UPDATE -- crash recovery's
        promotion backfills worktree/branch/log_dir/base_commit with it, so
        that path is fenced by exactly the same CAS as the claim-time one.
        """
        return self.update_run(run_id, expect={"status": RUN_CLAIMING}, status=RUN_RUNNING, **fields)

    def stuck_claiming_runs(self) -> list[dict[str, Any]]:
        """`claiming` rows whose owning process is gone -- the narrow window
        between creating the row and confirming bd's claim survived a crash."""
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM runs WHERE status = ?", (RUN_CLAIMING,)).fetchall()
        return [dict(row) for row in rows if not _pid_alive(row["pid"])]

    # -- bd outbox ----------------------------------------------------------
    #
    # A local SQLite commit is the one authoritative write; delivering it to
    # bd (an external process, no shared transaction) is a replayable side
    # effect, not a second authoritative write that can half-land. See
    # `alloy.outbox.deliver_pending`.

    def _enqueue_bd(
        self, conn: sqlite3.Connection, *, bead_id: str, run_id: str | None, kind: str, payload: dict[str, Any]
    ) -> int:
        cursor = conn.execute(
            "INSERT INTO bd_outbox (bead_id, run_id, kind, payload_json, created_at) VALUES (?,?,?,?,?)",
            (bead_id, run_id, kind, json.dumps(payload), utcnow().isoformat()),
        )
        return int(cursor.lastrowid)

    def enqueue_bd_status(
        self,
        bead_id: str,
        status: str,
        *,
        if_status: str | None = None,
        run_id: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        payload = {"status": status, "if_status": if_status}
        if conn is not None:
            return self._enqueue_bd(conn, bead_id=bead_id, run_id=run_id, kind="status", payload=payload)
        with self.connect() as owned:
            return self._enqueue_bd(owned, bead_id=bead_id, run_id=run_id, kind="status", payload=payload)

    def enqueue_bd_metadata(
        self,
        bead_id: str,
        values: dict[str, Any],
        *,
        run_id: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        payload = {"values": values}
        if conn is not None:
            return self._enqueue_bd(conn, bead_id=bead_id, run_id=run_id, kind="metadata", payload=payload)
        with self.connect() as owned:
            return self._enqueue_bd(owned, bead_id=bead_id, run_id=run_id, kind="metadata", payload=payload)

    def enqueue_bd_note(
        self,
        bead_id: str,
        text: str,
        *,
        run_id: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        payload = {"text": text}
        if conn is not None:
            return self._enqueue_bd(conn, bead_id=bead_id, run_id=run_id, kind="note", payload=payload)
        with self.connect() as owned:
            return self._enqueue_bd(owned, bead_id=bead_id, run_id=run_id, kind="note", payload=payload)

    def enqueue_bd_close(
        self, bead_id: str, *, run_id: str | None = None, conn: sqlite3.Connection | None = None
    ) -> int:
        if conn is not None:
            return self._enqueue_bd(conn, bead_id=bead_id, run_id=run_id, kind="close", payload={})
        with self.connect() as owned:
            return self._enqueue_bd(owned, bead_id=bead_id, run_id=run_id, kind="close", payload={})

    def pending_bd_updates(self, bead_id: str | None = None) -> list[dict[str, Any]]:
        where = " WHERE delivered_at IS NULL" + (" AND bead_id = ?" if bead_id is not None else "")
        params = (bead_id,) if bead_id is not None else ()
        with self.connect() as conn:
            rows = conn.execute(f"SELECT * FROM bd_outbox{where} ORDER BY id", params).fetchall()
        return [dict(row) for row in rows]

    def pending_bd_bead_ids(self) -> list[str]:
        """Distinct beads with something still undelivered -- what a bounded
        sweep needs to visit, instead of every bead Alloy has ever touched."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT bead_id FROM bd_outbox WHERE delivered_at IS NULL ORDER BY bead_id"
            ).fetchall()
        return [row["bead_id"] for row in rows]

    def mark_bd_delivered(self, outbox_id: int, *, error: str | None = None) -> None:
        """`error=None` marks the row delivered (or consumed as a CAS
        conflict -- either way, done). An `error` leaves `delivered_at` NULL
        and records the attempt, so the next sweep retries it."""
        with self.connect() as conn:
            if error is None:
                conn.execute(
                    "UPDATE bd_outbox SET delivered_at = ?, last_error = NULL WHERE id = ?",
                    (utcnow().isoformat(), outbox_id),
                )
            else:
                conn.execute(
                    "UPDATE bd_outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                    (error, outbox_id),
                )

    # -- hand landings (alloy-cgf.4) -----------------------------------------
    #
    # One row per bead, keyed `<bead>@<sha>`; `alloy.hand_land` drives it
    # started -> decided -> closed -> reconciled, each step idempotent.

    def start_landing(
        self,
        *,
        op_id: str,
        bead_id: str,
        sha: str,
        run_id: str | None,
        owner_run_id: str | None,
        why: str,
        decision: dict[str, Any],
        known_run_ids: Iterable[str] | None = None,
        allow_assigned: str | None = None,
    ) -> dict[str, Any]:
        """Insert the operation in state `started`, unless the bead already
        has one: that row is returned instead, so a racing second call sees
        the first one's identity rather than recording a second landing.

        `known_run_ids` are the bead's runs as the caller read them before
        validating. Under the same lock `create_claiming_run` takes, a run
        outside that set, a `claiming` row whose process is alive, or a
        `running` row with a live pid raises `LandingRaced`: a claim that began after the validation
        read is never closed by the landing."""
        now = utcnow().isoformat()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = _latest_landing(conn, bead_id)
            if row is None:
                if known_run_ids is not None:
                    known = set(known_run_ids)
                    for (run_id,) in conn.execute("SELECT run_id FROM runs WHERE bead_id = ?", (bead_id,)):
                        if run_id not in known:
                            raise LandingRaced(f"{bead_id} got run {run_id} after the landing checked it")
                for live in conn.execute(
                    "SELECT * FROM runs WHERE bead_id = ? AND status IN (?, ?)", (bead_id, RUN_CLAIMING, RUN_RUNNING)
                ).fetchall():
                    # A `claiming` row is refused while its process lives (this
                    # one included: a claim in flight here); one whose process
                    # died is a stalled claim, landable like a stalled run.
                    claiming = live["status"] == RUN_CLAIMING
                    if _pid_alive(live["pid"]) and (claiming or live["pid"] != os.getpid()):
                        raise LandingRaced(f"{bead_id} is being claimed or run by run {live['run_id']}")
                conn.execute(
                    "INSERT INTO landing_operations (op_id, bead_id, sha, run_id, owner_run_id, state, why,"
                    " decision_json, created_at, updated_at, allow_assigned) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        op_id,
                        bead_id,
                        sha,
                        run_id,
                        owner_run_id,
                        LANDING_STARTED,
                        why,
                        json.dumps(decision),
                        now,
                        now,
                        allow_assigned,
                    ),
                )
                row = _latest_landing(conn, bead_id)
        return row

    def landing_for_bead(self, bead_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            return _latest_landing(conn, bead_id)

    def unfinished_landings(self, bead_ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """Operations short of `reconciled`, oldest first, whatever bd says of the bead."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM landing_operations WHERE state <> ? ORDER BY created_at", (LANDING_RECONCILED,)
            ).fetchall()
        wanted = set(bead_ids) if bead_ids is not None else None
        return [_landing(row) for row in rows if wanted is None or row["bead_id"] in wanted]

    def advance_landing(self, op_id: str, from_state: str, to_state: str) -> bool:
        """Compare-and-set the state; False when it was not `from_state`."""
        with self.connect() as conn:
            cursor = conn.execute(
                "UPDATE landing_operations SET state = ?, updated_at = ? WHERE op_id = ? AND state = ?",
                (to_state, utcnow().isoformat(), op_id, from_state),
            )
        return cursor.rowcount > 0

    def close_landing(
        self,
        op: dict[str, Any],
        *,
        run: dict[str, Any] | None,
        run_fields: dict[str, Any],
        outbox: list[tuple[str, dict[str, Any]]],
    ) -> bool:
        """One transaction: the operation `decided -> closed`, `run` (when
        given) settled with `run_fields` -- CAS'd on the status and pid read,
        and announced by no event of its own -- and the bd-facing `outbox`
        rows. False, with nothing written, when either compare-and-set lost.

        A failed `run` is settled the same way (it was already counted as a
        finished run when it failed, so it is not counted again). Raises
        `LandingRaced`, with nothing written, when a run other than `run`
        that is not terminal started after the operation did."""
        try:
            with self.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                newer = conn.execute(
                    "SELECT run_id FROM runs WHERE bead_id = ? AND run_id IS NOT ? AND started_at > ?"
                    " AND status NOT IN (?, ?, ?)",
                    (op["bead_id"], op.get("run_id"), op["created_at"], *sorted(TERMINAL_RUN_STATUSES)),
                ).fetchone()
                if newer is not None:
                    raise LandingRaced(f"{op['bead_id']} got run {newer['run_id']} after the landing started")
                cursor = conn.execute(
                    "UPDATE landing_operations SET state = ?, updated_at = ? WHERE op_id = ? AND state = ?",
                    (LANDING_CLOSED, utcnow().isoformat(), op["op_id"], LANDING_DECIDED),
                )
                if cursor.rowcount == 0:
                    raise _Rollback
                if run is not None:
                    fields = {**run_fields, "updated_at": utcnow().isoformat()}
                    if not _guarded_update(
                        conn, run["run_id"], fields, {"status": run["status"], "pid": run.get("pid")}
                    ):
                        raise _Rollback
                if run is not None and run["status"] not in TERMINAL_RUN_STATUSES:
                    row = conn.execute(
                        "SELECT value FROM scheduler_meta WHERE key = ?", (META_FINISHED_RUNS_SINCE_REVIEW,)
                    ).fetchone()
                    count = int(row["value"]) + 1 if row and str(row["value"]).isdigit() else 1
                    conn.execute(
                        "INSERT INTO scheduler_meta (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (META_FINISHED_RUNS_SINCE_REVIEW, str(count)),
                    )
                for kind, payload in outbox:
                    self._enqueue_bd(
                        conn, bead_id=op["bead_id"], run_id=op.get("owner_run_id"), kind=kind, payload=payload
                    )
        except _Rollback:
            return False
        self._refresh_outcomes(op["bead_id"])
        if run is not None and run_fields.get("status") in TERMINAL_RUN_STATUSES:
            self._close_pipeline_record(run["run_id"], run_fields["status"], run_fields.get("outcome_reason") or "")
        return True

    def block_landing(self, bead_id: str, assignee: str, op_id: str | None = None) -> None:
        """Mark the bead's unfinished landing (`op_id`, when the outbox row
        names it) blocked by `assignee`: delivery found that foreign assignee
        on the bead and kept the close queued."""
        where, params = ("op_id = ?", (op_id,)) if op_id else ("bead_id = ?", (bead_id,))
        with self.connect() as conn:
            conn.execute(
                f"UPDATE landing_operations SET blocked_assignee = ?, updated_at = ? WHERE {where} AND state <> ?",
                (assignee, utcnow().isoformat(), *params, LANDING_RECONCILED),
            )

    def allow_landing(
        self, op: dict[str, Any], allow_assigned: str, requeue: list[tuple[str, dict[str, Any]]]
    ) -> dict[str, Any]:
        """One transaction: the unfinished operation now allows
        `allow_assigned` and is no longer blocked, and so do its queued
        outbox rows. A `closed` operation with none of its rows queued (the
        pre-cluster-H delivery consumed them) gets `requeue` instead."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "UPDATE landing_operations SET allow_assigned = ?, blocked_assignee = NULL, updated_at = ?"
                " WHERE op_id = ? AND state <> ?",
                (allow_assigned, utcnow().isoformat(), op["op_id"], LANDING_RECONCILED),
            )
            if cursor.rowcount:
                rows = _landing_rows(conn, op)
                for row_id, payload in rows:
                    payload["allow_assigned"] = allow_assigned
                    conn.execute("UPDATE bd_outbox SET payload_json = ? WHERE id = ?", (json.dumps(payload), row_id))
                if not rows and op["state"] == LANDING_CLOSED:
                    for kind, payload in requeue:
                        self._enqueue_bd(
                            conn, bead_id=op["bead_id"], run_id=op.get("owner_run_id"), kind=kind, payload=payload
                        )
            return _latest_landing(conn, op["bead_id"]) or op

    def book_landed_run(self, run: dict[str, Any], fields: dict[str, Any]) -> bool:
        """Settle `run` with `fields` (CAS'd on the status and pid read) and
        no event: a hand landing announces the bead's one terminal outcome."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            booked = _guarded_update(
                conn,
                run["run_id"],
                {**fields, "updated_at": utcnow().isoformat()},
                {"status": run["status"], "pid": run.get("pid")},
            )
        if booked and fields.get("status") in TERMINAL_RUN_STATUSES:
            self._close_pipeline_record(run["run_id"], fields["status"], fields.get("outcome_reason") or "")
        return booked

    @property
    def events(self) -> EventLog:
        """The attention feed next to the database (see alloy.events)."""
        return EventLog(self.path.parent / "events.jsonl")

    def update_run(
        self,
        run_id: str,
        *,
        event_reason: str = "",
        bead_id: str | None = None,
        outbox: list[tuple[str, dict[str, Any]]] | None = None,
        expect: dict[str, Any] | None = None,
        **fields: Any,
    ) -> bool:
        """`outbox` (kind, payload) pairs, e.g. from `Store.enqueue_bd_status`'s
        own payload shape, are inserted into `bd_outbox` in the *same*
        transaction as this row's update -- `bead_id` is then required, since
        there is no other way to know whose outbox the rows belong to. This is
        the one write Alloy itself is authoritative for; delivering it to bd
        is `alloy.outbox.deliver_pending`'s job, called separately.

        `expect` makes the whole write a compare-and-set on the run row
        itself: `{column: value}` pairs (compared with SQL `IS`, so `None`
        matches NULL) that must all still hold, or nothing is written --
        neither the row nor its outbox rows -- and False is returned. Every
        status transition a *specific owner* makes (the executing process
        settling its own run, an adopter taking over a dead one, a cancel
        booking what it just stopped) passes the `(status, pid)` it read, so
        two writers can never clobber each other's transition: whoever moved
        the row first wins and the other learns it lost. True otherwise."""
        if not fields and not outbox:
            return True
        if outbox:
            assert bead_id is not None, "bead_id is required to enqueue outbox rows"
        if fields:
            fields["updated_at"] = utcnow().isoformat()
        with self.connect() as conn:
            previous = None
            if "status" in fields or expect:
                # One writer at a time from the read below to the commit: the
                # status this announces as "previous" is the one replaced.
                conn.execute("BEGIN IMMEDIATE")
            if "status" in fields:
                previous = conn.execute("SELECT status, bead_id FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if (fields or expect) and not _guarded_update(conn, run_id, fields, expect):
                return False
            for kind, payload in outbox or ():
                self._enqueue_bd(conn, bead_id=bead_id, run_id=run_id, kind=kind, payload=payload)
        if previous is not None and previous["status"] != fields["status"]:
            self._announce(
                run_id,
                previous["bead_id"],
                previous["status"],
                fields["status"],
                event_reason,
            )
        return True

    def _announce(self, run_id: str, bead_id: str, old: str, new: str, reason: str) -> None:
        event = _STATUS_EVENTS.get(new)
        if event is None and new == RUN_RUNNING and old == RUN_WAITING_HUMAN:
            event = EVENT_RESUMED
        if event is not None:
            self.events.emit(event, bead=bead_id, run=run_id, reason=reason)

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        outcome: str,
        reason: str = "",
        bead_id: str | None = None,
        outbox: list[tuple[str, dict[str, Any]]] | None = None,
        expect: dict[str, Any] | None = None,
        **extra_fields: Any,
    ) -> bool:
        """See `update_run` for `expect`; False means the CAS lost and
        nothing (row, outbox, finished-run count) was recorded."""
        ok = self.update_run(
            run_id,
            status=status,
            outcome=outcome,
            outcome_reason=reason,
            ended_at=utcnow().isoformat(),
            pid=None,
            event_reason=reason or outcome,
            bead_id=bead_id,
            outbox=outbox,
            expect=expect,
            **extra_fields,
        )
        if ok:
            self.set_finished_runs_since_last_review(self.finished_runs_since_last_review() + 1)
            self._refresh_outcomes(bead_id, run_id)
            self._close_pipeline_record(run_id, status, reason)
        return ok

    def _close_pipeline_record(self, run_id: str, status: str, reason: str) -> None:
        """A promoted speculative run is an ordinary run in the checkout: it
        can end through a resume, an orphan adoption or `alloy cancel`, never
        back in the scheduler's hands. Its `pipeline_runs` row closes here,
        whoever booked it. Statistics only: never raises."""
        try:
            from alloy.pipeline import close_promoted

            close_promoted(self, run_id, outcome=status, reason=reason)
        except Exception:
            pass

    def _refresh_outcomes(self, bead_id: str | None, run_id: str | None = None) -> None:
        """Statistics only (alloy.call_outcomes): never raises."""
        try:
            from alloy.call_outcomes import refresh_beads

            if bead_id is None and run_id is not None:
                bead_id = (self.get_run(run_id) or {}).get("bead_id")
            if bead_id:
                refresh_beads(self, [bead_id])
        except Exception:
            pass

    # -- scheduler meta (alloy-4ef.19) --------------------------------------

    def _meta_get(self, key: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM scheduler_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def _meta_set(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO scheduler_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def finished_runs_since_last_review(self) -> int:
        """Runs finished (any terminal status) since the last applied memory review."""
        try:
            return int(self._meta_get(META_FINISHED_RUNS_SINCE_REVIEW) or 0)
        except ValueError:
            return 0

    def set_finished_runs_since_last_review(self, count: int) -> None:
        self._meta_set(META_FINISHED_RUNS_SINCE_REVIEW, str(max(0, int(count))))

    def last_memory_review_day(self) -> str | None:
        """ISO date of the last scheduler-driven memory review attempt (once-per-day gate)."""
        return self._meta_get(META_LAST_MEMORY_REVIEW_DAY)

    def set_last_memory_review_day(self, day: str) -> None:
        self._meta_set(META_LAST_MEMORY_REVIEW_DAY, day)

    # -- runner circuit breaker ---------------------------------------------

    def mark_runner_unavailable(
        self,
        harness: str,
        until: datetime,
        *,
        model: str | None = None,
        reason: str = "",
        parsed: bool = False,
        window: str = "",
        source: str = "",
        window_keys: tuple[str, ...] | list[str] = (),
        next_probe_at: datetime | None = None,
        now: datetime | None = None,
    ) -> None:
        """Keep `harness` (or only its `model`) out of rotation until `until`.
        A later mark replaces an earlier one for the same key."""
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO runner_breaker (harness, model, until, reason, parsed, marked_at,"
                " window, source, window_keys, checked_at, next_probe_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,NULL,?) ON CONFLICT(harness, model) DO UPDATE SET"
                " until = excluded.until, reason = excluded.reason, parsed = excluded.parsed,"
                " marked_at = excluded.marked_at, window = excluded.window, source = excluded.source,"
                " window_keys = excluded.window_keys, checked_at = NULL, next_probe_at = excluded.next_probe_at",
                (
                    harness,
                    model or "",
                    _iso(until),
                    reason,
                    int(parsed),
                    (now or utcnow()).isoformat(),
                    window,
                    source,
                    ",".join(window_keys),
                    _iso(next_probe_at) if next_probe_at is not None else None,
                ),
            )

    def runner_breaker_entries(
        self, harness: str, model: str | None = None, *, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Active breaker rows covering `harness` (whole-harness entries and
        the entry for `model`), latest `until` first, as `_breaker_entry` dicts."""
        now = now or utcnow()
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runner_breaker WHERE harness = ? AND model IN ('', ?)",
                (harness, model or ""),
            ).fetchall()
        entries = [_breaker_entry(row) for row in rows]
        active = [e for e in entries if e["until_dt"] is not None and e["until_dt"] > now]
        return sorted(active, key=lambda e: e["until_dt"], reverse=True)

    def runner_unavailable_until(
        self, harness: str, model: str | None = None, *, now: datetime | None = None
    ) -> datetime | None:
        """The latest active breaker window covering `harness` (whole-harness
        entries, or the entry for `model`), or None when it may be used."""
        entries = self.runner_breaker_entries(harness, model, now=now)
        return entries[0]["until_dt"] if entries else None

    def set_breaker_checked(
        self, harness: str, model: str, at: datetime, *, next_probe_at: datetime | None = None
    ) -> None:
        """Record a re-read of the harness's state on one row (exact key);
        `next_probe_at` also pushes the next probe out."""
        with self.connect() as conn:
            if next_probe_at is None:
                conn.execute(
                    "UPDATE runner_breaker SET checked_at = ? WHERE harness = ? AND model = ?",
                    (_iso(at), harness, model),
                )
            else:
                conn.execute(
                    "UPDATE runner_breaker SET checked_at = ?, next_probe_at = ? WHERE harness = ? AND model = ?",
                    (_iso(at), _iso(next_probe_at), harness, model),
                )

    def claim_breaker_probe(self, harness: str, model: str, expected: str | None, next_at: datetime) -> bool:
        """Move one row's `next_probe_at` from `expected` (its raw stored
        value) to `next_at`; False when another caller claimed it first."""
        with self.connect() as conn:
            cursor = conn.execute(
                "UPDATE runner_breaker SET next_probe_at = ? WHERE harness = ? AND model = ? AND next_probe_at IS ?",
                (_iso(next_at), harness, model, expected),
            )
            return cursor.rowcount == 1

    def clear_breaker_entry(self, harness: str, model: str) -> None:
        """Drop exactly one breaker row (`model` '' is the whole-harness row)."""
        with self.connect() as conn:
            conn.execute("DELETE FROM runner_breaker WHERE harness = ? AND model = ?", (harness, model))

    def clear_runner_unavailable(self, harness: str, model: str | None = None) -> None:
        """A call on `harness` (`model`) worked: drop the entries that cover it."""
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM runner_breaker WHERE harness = ? AND model IN ('', ?)",
                (harness, model or ""),
            )

    def runners_unavailable(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Active breaker entries, soonest reset first (`alloy status --json`)."""
        now = now or utcnow()
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM runner_breaker ORDER BY until, harness, model").fetchall()
        active = []
        for row in rows:
            entry = _breaker_entry(row)
            if entry["until_dt"] is not None and entry["until_dt"] > now:
                active.append(
                    {
                        "harness": entry["harness"],
                        "model": entry["model"] or None,
                        "until": entry["until_dt"].isoformat(),
                        "reason": entry["reason"],
                        "reset_parsed": entry["parsed"],
                        "window": entry["window"],
                        "source": entry["source"],
                        "marked_at": entry["marked_at"],
                        "checked_at": entry["checked_at"],
                        "next_probe_at": entry["next_probe_at"],
                    }
                )
        return active

    # -- check cache --------------------------------------------------------

    def cached_check(self, run_id: str, command: str, fingerprint: str) -> dict[str, Any] | None:
        """A passing CheckResult (as a dict) this run recorded for `command`
        against the same worktree fingerprint, or None."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT result_json FROM check_cache WHERE run_id = ? AND command = ? AND fingerprint = ?",
                (run_id, command, fingerprint),
            ).fetchone()
        return json.loads(row["result_json"]) if row else None

    def cache_check(self, run_id: str, command: str, fingerprint: str, result: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO check_cache (run_id, command, fingerprint, result_json, created_at)"
                " VALUES (?,?,?,?,?)",
                (run_id, command, fingerprint, json.dumps(result), utcnow().isoformat()),
            )

    # -- memory retrieval (alloy-cgf.11) -------------------------------------

    def get_retrieval(self, run_id: str) -> dict[str, Any] | None:
        """The run's persisted lesson selection, or None (legacy: none)."""
        with self.connect() as conn:
            row = conn.execute("SELECT snapshot_json FROM memory_retrievals WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["snapshot_json"])
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def save_retrieval(self, run_id: str, snapshot: dict[str, Any]) -> dict[str, Any] | None:
        """Persist the run's selection once; the one stored afterwards (an
        earlier one wins, so a restart never reselects)."""
        text = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        with self.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO memory_retrievals (run_id, snapshot_json, created_at) VALUES (?,?,?)",
                (run_id, text, utcnow().isoformat()),
            )
        return self.get_retrieval(run_id)

    def mark_paused(self, run_id: str) -> None:
        """The run is waiting for a human; the clock stops here (see `elapsed`)."""
        self.update_run(run_id, paused_at=utcnow().isoformat())

    def mark_resumed(self, run_id: str) -> None:
        """Bank the time spent paused so wall-time limits ignore it."""
        record = self.get_run(run_id)
        if not record or not record.get("paused_at"):
            return
        try:
            paused_at = datetime.fromisoformat(record["paused_at"])
        except ValueError:
            self.update_run(run_id, paused_at=None)
            return
        paused_for = max(0.0, (utcnow() - paused_at).total_seconds())
        self.update_run(
            run_id,
            paused_at=None,
            paused_s=float(record.get("paused_s") or 0) + paused_for,
        )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def latest_run_for_bead(self, bead_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE bead_id = ? ORDER BY started_at DESC LIMIT 1",
                (bead_id,),
            ).fetchone()
        return dict(row) if row else None

    def runs_for_bead(self, bead_id: str) -> list[dict[str, Any]]:
        """Every run recorded for `bead_id`, oldest first."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE bead_id = ? ORDER BY started_at",
                (bead_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def active_runs(self, repo: Path | None = None) -> list[dict[str, Any]]:
        repo_filter = " AND repo = ?" if repo is not None else ""
        params = (RUN_DONE, RUN_FAILED, RUN_CANCELLED)
        if repo is not None:
            params += (str(repo),)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE status NOT IN (?,?,?)" + repo_filter + " ORDER BY started_at",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def all_runs(self, limit: int = 100, repo: Path | None = None) -> list[dict[str, Any]]:
        repo_filter = " WHERE repo = ?" if repo is not None else ""
        params = (str(repo), limit) if repo is not None else (limit,)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs" + repo_filter + " ORDER BY started_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def run_status_totals(self, repo: Path) -> dict[str, int]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM runs WHERE repo = ? GROUP BY status",
                (str(repo),),
            ).fetchall()
        return {row["status"]: row["n"] for row in rows}

    def metrics_rows(self, repo: Path, since: str | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Every run of `repo` started at or after `since` (all when None), and
        their agent calls -- the raw input of `alloy metrics`."""
        where, params = "WHERE runs.repo = ?", [str(repo)]
        if since:
            where += " AND runs.started_at >= ?"
            params.append(since)
        with self.connect() as conn:
            runs = conn.execute(f"SELECT * FROM runs {where} ORDER BY started_at", params).fetchall()
            calls = conn.execute(
                f"SELECT agent_calls.* FROM agent_calls JOIN runs ON runs.run_id = agent_calls.run_id {where}",
                params,
            ).fetchall()
        return [dict(row) for row in runs], [dict(row) for row in calls]

    def children_of(self, run_id: str) -> list[dict[str, Any]]:
        """Remediation runs started from `run_id` (see Engine.run_child)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE parent_run_id = ? ORDER BY started_at",
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def last_activity(self, run: dict[str, Any]) -> datetime:
        """Latest sign of life: a run update, a finished call or a started call."""
        with self.connect() as conn:
            ended = conn.execute(
                "SELECT MAX(ended_at) AS t FROM agent_calls WHERE run_id = ?",
                (run["run_id"],),
            ).fetchone()["t"]
            started = conn.execute(
                "SELECT MAX(started_at) AS t FROM inflight_calls WHERE run_id = ?",
                (run["run_id"],),
            ).fetchone()["t"]
        stamps = []
        for value in (run["updated_at"], ended, started):
            try:
                stamps.append(datetime.fromisoformat(value)) if value else None
            except ValueError:
                pass
        return max(stamps)

    def orphaned_runs(self) -> list[dict[str, Any]]:
        """Runs marked running whose process is gone -- i.e. crash survivors.

        A child run whose parent is still running is not an orphan: the parent
        drives it and recovers it, so it is only offered for adoption once the
        parent itself is orphaned.
        """
        active = self.active_runs()
        running = {run["run_id"]: run for run in active if run["status"] == RUN_RUNNING}
        orphans = []
        for run in active:
            if run["status"] != RUN_RUNNING or _pid_alive(run["pid"]):
                continue
            parent = running.get(run.get("parent_run_id"))
            if parent is not None and _pid_alive(parent["pid"]):
                continue
            orphans.append(run)
        return orphans

    # -- agent call ledger ------------------------------------------------

    def start_call(
        self,
        call_id: str,
        *,
        run_id: str,
        bead_id: str,
        role: str,
        runner: str,
        model: str | None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO inflight_calls (call_id, run_id, bead_id, role, runner, model, started_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (call_id, run_id, bead_id, role, runner, model, utcnow().isoformat()),
            )

    def set_call_pid(self, call_id: str, pid: int) -> None:
        """Record the harness pid once it is spawned (journal 9): the row is
        inserted before the process exists, and this is what lets
        `reconcile_inflight` and `alloy cancel` reach the process group after
        the `alloy run` that started it has died."""
        with self.connect() as conn:
            conn.execute("UPDATE inflight_calls SET pid = ? WHERE call_id = ?", (pid, call_id))

    def discard_call(self, call_id: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM inflight_calls WHERE call_id = ?", (call_id,))

    def active_calls(self, run_id: str | None = None) -> list[dict[str, Any]]:
        run_filter = " WHERE run_id = ?" if run_id is not None else ""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM inflight_calls" + run_filter + " ORDER BY started_at, call_id",
                (run_id,) if run_id is not None else (),
            ).fetchall()
        return [dict(row) for row in rows]

    def reconcile_inflight(self) -> list[dict[str, Any]]:
        """Remove calls left behind by processes that no longer own a live run.

        journal 9: a dead `alloy run` leaves its harness process group
        running with nobody to stop it, so the recorded harness pid is killed
        before the row goes. A live run's harness is never touched -- only
        the owner's death makes the pid safe to signal.
        """
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT inflight_calls.*, runs.pid AS run_pid FROM inflight_calls"
                " JOIN runs ON runs.run_id = inflight_calls.run_id"
            ).fetchall()
            removed = []
            for row in rows:
                if not _pid_alive(row["run_pid"]):
                    call = dict(row)
                    del call["run_pid"]
                    if call.get("pid"):
                        _terminate_group(int(call["pid"]))
                    conn.execute(
                        "DELETE FROM inflight_calls WHERE call_id = ?",
                        (call["call_id"],),
                    )
                    removed.append(call)
        return removed

    def finish_call(
        self,
        call_id: str,
        *,
        run_id: str,
        bead_id: str,
        role: str,
        iteration: int,
        result: AgentResult,
        retrieved_keys: Sequence[str] | None = None,
        attempt_id: str | None = None,
        effort: str | None = None,
        model_alias: str | None = None,
        harness: str | None = None,
        tier: str | None = None,
    ) -> None:
        """Move the call into the ledger. `retrieved_keys` are the lesson keys
        its prompt carried (None: unknown, written as NULL); `attempt_id` names
        the logical call it belongs to (see `memory_exposure`). `effort`,
        `model_alias`, `harness` and `tier` describe how it was dispatched
        (statistics only; None = unknown)."""
        record = AgentCallRecord(
            run_id=run_id,
            bead_id=bead_id,
            role=role,
            runner=result.runner,
            model=result.model,
            prompt_hash=result.prompt_hash,
            # A prompt without layers (a probe, a hand-built result) has no
            # stable prefix apart from itself: its whole-prompt hash stands in.
            prefix_hash=result.prefix_hash or result.prompt_hash,
            started_at=result.started_at,
            ended_at=result.ended_at,
            duration_s=result.duration_s,
            exit_code=result.exit_code,
            ok=result.ok,
            usage_json=json.dumps(result.usage),
            log_path=result.log_path,
            iteration=iteration,
        )
        with self.connect() as conn:
            conn.execute("DELETE FROM inflight_calls WHERE call_id = ?", (call_id,))
            conn.execute(
                "INSERT INTO agent_calls (run_id, bead_id, role, runner, model, prompt_hash,"
                " prefix_hash, started_at, ended_at, duration_s, exit_code, ok, usage_json,"
                " log_path, iteration, structured_json, retrieved_keys, attempt_id,"
                " effort, model_alias, harness, tier)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record.run_id,
                    record.bead_id,
                    record.role,
                    record.runner,
                    record.model,
                    record.prompt_hash,
                    record.prefix_hash,
                    _iso(record.started_at),
                    _iso(record.ended_at),
                    record.duration_s,
                    record.exit_code,
                    int(record.ok),
                    record.usage_json,
                    record.log_path,
                    record.iteration,
                    json.dumps(result.structured) if result.structured is not None else None,
                    json.dumps(list(retrieved_keys)) if retrieved_keys is not None else None,
                    attempt_id,
                    effort,
                    model_alias,
                    harness,
                    tier,
                ),
            )
            usage = result.usage or {}
            if not usage.get(UNAVAILABLE_KEY) and not usage.get(CHAIN_FREE_KEY):
                column = "cheap_agent_calls" if usage.get(CHEAP_KEY) else "agent_calls"
                conn.execute(
                    f"UPDATE runs SET {column} = {column} + 1 WHERE run_id = ?",
                    (run_id,),
                )

    def set_handover(self, bead_id: str, *, note: str, run_id: str, role: str) -> None:
        """The latest note a writer left on `bead_id` for whoever works on it next."""
        with self.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO handovers (bead_id, note, run_id, role, updated_at) VALUES (?, ?, ?, ?, ?)",
                (bead_id, note, run_id, role, utcnow().isoformat()),
            )

    def handover(self, bead_id: str) -> str:
        with self.connect() as conn:
            row = conn.execute("SELECT note FROM handovers WHERE bead_id = ?", (bead_id,)).fetchone()
        return str(row["note"]) if row else ""

    def agent_calls(self, run_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM agent_calls WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
        return [dict(row) for row in rows]

    def memory_exposure(self, repo: Path | str | None = None, *, since: str | None = None) -> dict[str, dict[str, int]]:
        """Per lesson key: `calls`, the logical calls whose prompt carried it,
        and `beads`, the distinct beads it was shown in. `repo` and `since`
        (an ISO time, compared with the run's `started_at`) limit the runs.

        A call chain (primary plus fallbacks), its timeout resumes and a
        resume's replay of it share one `attempt_id` and count once; a row
        without one (older than the column) counts on its own. Rows whose
        harness never ran (`unavailable`) showed nothing to anyone, and rows
        with NULL `retrieved_keys` are unknown, not empty: neither counts."""
        query = (
            "SELECT key.value AS lesson,"
            " COUNT(DISTINCT COALESCE(agent_calls.attempt_id, 'row:' || agent_calls.id)) AS calls,"
            " COUNT(DISTINCT agent_calls.bead_id) AS beads"
            " FROM agent_calls, json_each(agent_calls.retrieved_keys) AS key"
            " WHERE agent_calls.retrieved_keys IS NOT NULL"
            " AND COALESCE(json_extract(agent_calls.usage_json, '$.unavailable'), 0) = 0"
        )
        params: list[Any] = []
        if repo is not None:
            query += " AND agent_calls.run_id IN (SELECT run_id FROM runs WHERE repo = ?)"
            params.append(str(repo))
        if since is not None:
            query += " AND agent_calls.run_id IN (SELECT run_id FROM runs WHERE started_at >= ?)"
            params.append(since)
        query += " GROUP BY key.value ORDER BY key.value"
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return {row["lesson"]: {"calls": int(row["calls"]), "beads": int(row["beads"])} for row in rows}

    def call_count(self, run_id: str, *, include_children: bool = False, cheap: bool = False) -> int:
        """Agent calls made by the run; with `include_children`, also those of
        its remediation children. Limit enforcement uses the per-run count:
        each run is judged on its own calls only. Calls whose harness was
        unavailable (spend/rate limit, missing binary) do not count, and a
        call chain (primary plus fallbacks) counts once: fallback attempts
        after the first counted attempt are `chain_free`.

        The main budget and the cheap-role budget are disjoint: by default
        only calls *not* flagged `cheap` count; `cheap=True` counts only
        those that are."""
        query = (
            "SELECT COUNT(*) AS n FROM agent_calls WHERE"
            " COALESCE(json_extract(usage_json, '$.unavailable'), 0) = 0"
            " AND COALESCE(json_extract(usage_json, '$.chain_free'), 0) = 0"
            f" AND COALESCE(json_extract(usage_json, '$.cheap'), 0) {'!=' if cheap else '='} 0"
            " AND (run_id = ?"
        )
        params: tuple[Any, ...] = (run_id,)
        if include_children:
            query += " OR run_id IN (SELECT run_id FROM runs WHERE parent_run_id = ?)"
            params += (run_id,)
        query += ")"
        with self.connect() as conn:
            row = conn.execute(query, params).fetchone()
        return int(row["n"]) if row else 0

    def token_totals(self, run_id: str) -> dict:
        """Token sums for the run; `cost_usd` is None unless some call reported one."""
        return _sum_usage(normalize(json.loads(call["usage_json"])) for call in self.agent_calls(run_id))

    def models_used(self, run_id: str) -> list[dict[str, Any]]:
        """One entry per distinct (runner, model) across finished and inflight calls."""
        groups: dict[tuple[str, str | None], dict[str, Any]] = {}
        with self.connect() as conn:
            finished = conn.execute(
                "SELECT runner, model, started_at, usage_json FROM agent_calls WHERE run_id = ?",
                (run_id,),
            ).fetchall()
            inflight = conn.execute(
                "SELECT runner, model, started_at FROM inflight_calls WHERE run_id = ?",
                (run_id,),
            ).fetchall()

        for row in finished:
            key = (row["runner"], row["model"])
            group = groups.setdefault(key, {"first_at": row["started_at"], "usages": [], "calls": 0})
            if row["started_at"] < group["first_at"]:
                group["first_at"] = row["started_at"]
            group["calls"] += 1
            group["usages"].append(normalize(json.loads(row["usage_json"])))

        for row in inflight:
            key = (row["runner"], row["model"])
            group = groups.setdefault(key, {"first_at": row["started_at"], "usages": [], "calls": 0})
            if row["started_at"] < group["first_at"]:
                group["first_at"] = row["started_at"]

        entries: list[dict[str, Any]] = []
        for (runner, model), group in sorted(groups.items(), key=lambda item: item[1]["first_at"]):
            entry = {
                "runner": runner,
                "model": model,
                "harness": harness_for_runner(runner),
                "calls": group["calls"],
                **_sum_usage(group["usages"]),
            }
            entries.append(entry)
        return entries

    def models_used_by_role(self, run_id: str) -> dict[str, list[dict[str, Any]]]:
        """Per-role breakdown: one entry per distinct (runner, model) used by that role."""
        groups: dict[tuple[str, str, str | None], dict[str, Any]] = {}
        with self.connect() as conn:
            finished = conn.execute(
                "SELECT role, runner, model, started_at, usage_json FROM agent_calls WHERE run_id = ?",
                (run_id,),
            ).fetchall()
            inflight = conn.execute(
                "SELECT role, runner, model, started_at FROM inflight_calls WHERE run_id = ?",
                (run_id,),
            ).fetchall()

        for row in finished:
            key = (row["role"], row["runner"], row["model"])
            group = groups.setdefault(key, {"first_at": row["started_at"], "usages": [], "calls": 0})
            if row["started_at"] < group["first_at"]:
                group["first_at"] = row["started_at"]
            group["calls"] += 1
            group["usages"].append(normalize(json.loads(row["usage_json"])))

        for row in inflight:
            key = (row["role"], row["runner"], row["model"])
            group = groups.setdefault(key, {"first_at": row["started_at"], "usages": [], "calls": 0})
            if row["started_at"] < group["first_at"]:
                group["first_at"] = row["started_at"]

        by_role: dict[str, list[dict[str, Any]]] = {}
        for (role, runner, model), group in sorted(groups.items(), key=lambda item: item[1]["first_at"]):
            entry = {
                "runner": runner,
                "model": model,
                "harness": harness_for_runner(runner),
                "calls": group["calls"],
                **_sum_usage(group["usages"]),
            }
            by_role.setdefault(role, []).append(entry)
        return by_role

    def finished_runs_since(self, since: str, repo: Path | str) -> list[dict[str, Any]]:
        """Terminal runs for `repo` whose `ended_at` is at or after `since`, ascending."""
        statuses = tuple(TERMINAL_RUN_STATUSES)
        placeholders = ",".join("?" * len(statuses))
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM runs WHERE status IN ({placeholders}) AND ended_at >= ? AND repo = ? ORDER BY ended_at",
                (*statuses, since, str(repo)),
            ).fetchall()
        return [dict(row) for row in rows]

    def token_totals_by_role(self, run_id: str) -> dict[str, dict]:
        by_role: dict[str, list[dict]] = {}
        for call in self.agent_calls(run_id):
            by_role.setdefault(call["role"], []).append(normalize(json.loads(call["usage_json"])))
        return {role: _sum_usage(records) for role, records in by_role.items()}


def _sum_usage(records: Iterable[dict]) -> dict:
    """Unreported token counts sum as 0; an unreported cost stays None, since
    `0.0` would claim a free run rather than an unpriced one."""
    totals = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cost_usd": None,
    }
    for record in records:
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            totals[key] += record[key] or 0
        if record["cost_usd"] is not None:
            totals["cost_usd"] = (totals["cost_usd"] or 0.0) + record["cost_usd"]
    return totals


def _parse_aware(value: str | None) -> datetime | None:
    """An ISO timestamp as an aware datetime (naive means UTC), or None."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _iso(value: datetime | str) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _breaker_entry(row: sqlite3.Row) -> dict[str, Any]:
    """One runner_breaker row as a dict; `window`/`source` derived for rows
    written before those columns existed (source from `parsed`, window from
    the reason's wording and how far ahead `until` was of `marked_at`)."""
    keys = row.keys()

    def col(name: str) -> Any:
        return row[name] if name in keys else None

    until = _parse_aware(row["until"])
    marked = _parse_aware(row["marked_at"])
    parsed = bool(row["parsed"])
    source = col("source") or ("message" if parsed else "default")
    window = col("window") or ""
    if not window:
        reason = (row["reason"] or "").lower()
        if not parsed or until is None or marked is None:
            window = "unknown"
        elif "monthly" in reason:
            window = "month"
        else:
            window = "5h" if until - marked <= timedelta(hours=6) else "weekly"
    raw_keys = col("window_keys") or ""
    return {
        "harness": row["harness"],
        "model": row["model"] or "",
        "until_dt": until,
        "reason": row["reason"],
        "parsed": parsed,
        "marked_at": row["marked_at"],
        "marked_dt": marked,
        "window": window,
        "source": source,
        "window_keys": tuple(k for k in raw_keys.split(",") if k),
        "checked_at": col("checked_at"),
        "next_probe_at": col("next_probe_at"),
    }


def _arm_value(arm: str | None) -> str | None:
    """The `runs.arm` value for `arm`: a known arm, or None for unknown."""
    if arm is None or arm == ARM_UNKNOWN:
        return None
    if arm not in RUN_ARMS:
        raise ValueError(f"unknown run arm {arm!r}; expected one of {', '.join((*RUN_ARMS, ARM_UNKNOWN))}")
    return arm


def _inherited_arm(conn: sqlite3.Connection, bead_id: str, parent_run_id: str | None) -> str | None:
    """The arm a new run starts with: its remediation parent's, else the one
    the bead's latest earlier run has (a reroute cancels the run and the next
    claim makes a new row). None when neither has one."""
    if parent_run_id is not None:
        row = conn.execute("SELECT arm FROM runs WHERE run_id = ?", (parent_run_id,)).fetchone()
        if row is not None and row["arm"] is not None:
            return row["arm"]
    row = conn.execute(
        "SELECT arm FROM runs WHERE bead_id = ? AND arm IS NOT NULL ORDER BY started_at DESC, rowid DESC LIMIT 1",
        (bead_id,),
    ).fetchone()
    return row["arm"] if row is not None else None


class _Rollback(Exception):
    """Leave a `Store.connect()` block without committing."""


def _landing(row: sqlite3.Row) -> dict[str, Any]:
    record = dict(row)
    record["decision"] = json.loads(record.pop("decision_json"))
    return record


def _landing_rows(conn: sqlite3.Connection, op: dict[str, Any]) -> list[tuple[Any, dict[str, Any]]]:
    """The operation's own queued outbox rows as (id, payload): tagged with
    its id, or -- rows from before the tag -- the bead's rows carrying an
    `allow_assigned` fence, which only a hand landing writes -- queued since
    the operation started."""
    rows = conn.execute(
        "SELECT id, payload_json FROM bd_outbox WHERE bead_id = ? AND delivered_at IS NULL"
        " AND created_at >= ? ORDER BY id",
        (op["bead_id"], op["created_at"]),
    ).fetchall()
    found = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        tag = payload.get("landing")
        if tag == op["op_id"] or (tag is None and "allow_assigned" in payload):
            found.append((row["id"], payload))
    return found


def _latest_landing(conn: sqlite3.Connection, bead_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM landing_operations WHERE bead_id = ? ORDER BY created_at DESC LIMIT 1", (bead_id,)
    ).fetchone()
    return _landing(row) if row is not None else None


def _ensure_columns(conn: sqlite3.Connection, migrations: dict[str, dict[str, str]]) -> None:
    for table, columns in migrations.items():
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for column, declaration in columns.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


def _ensure_views(conn: sqlite3.Connection, views: dict[str, str]) -> None:
    """Create each view, or recreate it when its stored SQL differs."""
    for name, sql in views.items():
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'view' AND name = ?", (name,)).fetchone()
        if row is not None and row["sql"] == sql:
            continue
        if row is not None:
            conn.execute(f"DROP VIEW {name}")
        conn.execute(sql)


def _guarded_update(
    conn: sqlite3.Connection, run_id: str, fields: dict[str, Any], expect: dict[str, Any] | None
) -> bool:
    """`UPDATE runs` for `run_id`, only where every `expect` column still `IS`
    its value. False when that guard matched nothing."""
    if not fields:
        fields["updated_at"] = utcnow().isoformat()
    assignments = ", ".join(f"{key} = ?" for key in fields)
    guard = "".join(f" AND {key} IS ?" for key in (expect or {}))
    cursor = conn.execute(
        f"UPDATE runs SET {assignments} WHERE run_id = ?{guard}",
        (*fields.values(), run_id, *(expect or {}).values()),
    )
    return not expect or cursor.rowcount > 0


def _pid_alive(pid: int | None) -> bool:
    from alloy.procs import pid_alive

    return pid_alive(pid)


def _terminate_group(pid: int) -> bool:
    from alloy.procs import terminate_group

    return terminate_group(pid)
