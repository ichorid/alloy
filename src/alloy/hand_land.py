"""`alloy manager land`: close a bead on work a human (or the manager) committed.

A hand landing is a durable operation, one per bead, with the id
`<bead>@<sha>`, stored in the `landing_operations` table:

    started    the row exists; the decision's identity (id, timestamp, last
               attention signature) is frozen in it
    decided    the `hand-land` decision is in the manager journal (once)
    closed     one SQLite transaction booked the bead's active run `done`
               (with the commit, without a `done` event) and queued the bd
               note, stage and close in the outbox
    reconciled the outbox is delivered, bd says closed, and the one
               `hand-landed` event is in the feed

Every step is idempotent, so `finish` resumes from whatever state a crash
left. The next `alloy manager land`, `alloy reconcile --apply` or scheduler
start finishes an unfinished operation, also after the bead is closed. A
repeat call on a finished operation is a no-op. Nothing is inferred from a
`bd close` or from commit messages without this command.
"""

from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

from alloy import beads as bd
from alloy.engine import Engine, EngineError
from alloy.events import EVENT_HAND_LANDED
from alloy.manager_memory import DecisionLog
from alloy.models import Outcome, utcnow
from alloy.outbox import deliver_pending
from alloy.store import (
    LANDING_CLOSED,
    LANDING_DECIDED,
    LANDING_RECONCILED,
    LANDING_STARTED,
    RUN_CLAIMING,
    RUN_DONE,
    RUN_FAILED,
    RUN_RUNNING,
    RUN_WAITING_HUMAN,
    TERMINAL_RUN_STATUSES,
)

log = logging.getLogger("alloy.hand_land")

STATE_STARTED = LANDING_STARTED
STATE_DECIDED = LANDING_DECIDED
STATE_CLOSED = LANDING_CLOSED
STATE_RECONCILED = LANDING_RECONCILED

ACTION = "hand-land"
DECISIONS_FILE = "manager-decisions.jsonl"

_OPEN_STATUSES = (bd.STATUS_READY, "in_progress")
_LANDABLE_RUNS = (RUN_WAITING_HUMAN, RUN_FAILED, RUN_RUNNING, RUN_CLAIMING)
_ACTIVE_RUNS = (RUN_WAITING_HUMAN, RUN_RUNNING, RUN_CLAIMING)
_CLOSABLE = [
    bd.STATUS_READY,
    "in_progress",
    "blocked",
    "deferred",
    bd.STATUS_IMPLEMENTING,
    bd.STATUS_WAITING_HUMAN,
    bd.STATUS_REVIEW_READY,
    bd.STATUS_FAILED,
]


class LandingError(EngineError):
    pass


@dataclass
class LandResult:
    operation: dict[str, Any]
    noop: bool


def land(engine: Engine, bead_id: str, *, why: str, commit: str | None = None) -> LandResult:
    """Hand-land `bead_id` on `commit` (default: the one commit on the
    current branch whose message names the bead)."""
    if not why.strip():
        raise LandingError("--why must say why the bead is landed by hand")
    # A recorded operation decides first: its identity, not today's bead
    # state (closed by the operation itself), says what a repeat call means.
    existing = engine.store.landing_for_bead(bead_id)
    if existing is not None:
        return _repeat(engine, existing, commit)

    bead = engine.beads.show(bead_id)
    run = _eligible_run(engine, bead)
    sha = _resolve_commit(engine.repo, bead_id, commit)
    pending = DecisionLog(_journal_path(engine)).capture(bead_id, engine.store.events)
    op_id = f"{bead_id}@{sha}"
    owner = bead.metadata.get(bd.META_RUN_ID)
    op = engine.store.start_landing(
        op_id=op_id,
        bead_id=bead_id,
        sha=sha,
        run_id=run["run_id"] if run is not None else None,
        owner_run_id=str(owner) if owner else None,
        why=why.strip(),
        decision=asdict(pending),
    )
    if op["op_id"] != op_id:  # another call recorded its own landing first
        return _repeat(engine, op, sha)
    result = LandResult(finish(engine, op), noop=False)
    _reconcile_bead(engine, bead_id)
    return result


def _repeat(engine: Engine, op: dict[str, Any], commit: str | None) -> LandResult:
    if commit is not None:
        sha = _rev_parse(engine.repo, commit) or commit
        if sha != op["sha"]:
            raise LandingError(
                f"{op['bead_id']} already has hand-landing {op['op_id']} ({op['state']}) on commit {op['sha']}; "
                f"refusing a second landing on {sha}"
            )
    if op["state"] == STATE_RECONCILED:
        return LandResult(op, noop=True)
    return LandResult(finish(engine, op), noop=False)


def finish(engine: Engine, op: dict[str, Any]) -> dict[str, Any]:
    """Drive `op` to `reconciled` from whatever state it is in."""
    if op["state"] == STATE_STARTED:
        _decide(engine, op)
        op = _reload(engine, op)
    if op["state"] == STATE_DECIDED:
        _close(engine, op)
        op = _reload(engine, op)
    if op["state"] == STATE_CLOSED:
        _deliver(engine, op)
        _announce(engine, op)
        engine.store.advance_landing(op["op_id"], STATE_CLOSED, STATE_RECONCILED)
        op = _reload(engine, op)
        log.info("%s: hand-landed on %s", op["bead_id"], op["sha"])
    return op


def recover_landings(engine: Engine, bead_ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Finish every unfinished operation (for `bead_ids`, default all)."""
    return [finish(engine, op) for op in engine.store.unfinished_landings(bead_ids)]


def book_landed_run(engine: Engine, record: dict[str, Any], op: dict[str, Any]) -> bool:
    """Book an active run of a hand-landed bead `done`, without an event:
    the landing already announced the bead's one terminal outcome."""
    return engine.store.book_landed_run(record, _landed_run_fields(op))


# -- steps -------------------------------------------------------------------


def _decide(engine: Engine, op: dict[str, Any]) -> None:
    record = {
        **op["decision"],
        "action": ACTION,
        "why": op["why"],
        "guidance": None,
        "extra": {"commit": op["sha"], "operation": op["op_id"]},
    }
    DecisionLog(_journal_path(engine)).append_once(record)
    engine.store.advance_landing(op["op_id"], STATE_STARTED, STATE_DECIDED)


def _close(engine: Engine, op: dict[str, Any]) -> None:
    run = engine.store.get_run(op["run_id"]) if op.get("run_id") else None
    if run is not None and run["status"] in TERMINAL_RUN_STATUSES:
        run = None
    if run is not None:
        try:
            engine._refuse_if_live(op["bead_id"], run)
        except EngineError as exc:
            raise LandingError(f"hand-landing {op['op_id']} is waiting: {exc}") from exc
    outbox = [
        ("note", {"text": f"alloy: hand-landed by the manager on commit {op['sha']}: {op['why']}"}),
        ("metadata", {"values": {bd.META_STAGE: "finished"}}),
        ("status", {"status": bd.STATUS_DONE, "if_status_in": _CLOSABLE}),
    ]
    if engine.store.close_landing(op, run=run, run_fields=_landed_run_fields(op), outbox=outbox):
        return
    if _reload(engine, op)["state"] != STATE_DECIDED:
        return  # a concurrent finisher closed it
    raise LandingError(f"hand-landing {op['op_id']}: run {op['run_id']} changed meanwhile; run the command again")


def _deliver(engine: Engine, op: dict[str, Any]) -> None:
    deliver_pending(engine.store, engine.beads, bead_id=op["bead_id"])
    status = engine._bead_status(op["bead_id"])
    if status != bd.STATUS_DONE:
        raise LandingError(
            f"hand-landing {op['op_id']}: bd says {op['bead_id']} is {status!r}, not closed yet "
            "(bd unreachable, or another run owns the bead); `alloy reconcile --apply` retries"
        )


def _announce(engine: Engine, op: dict[str, Any]) -> None:
    if any(
        event.get("event") == EVENT_HAND_LANDED and event.get("operation") == op["op_id"]
        for event in engine.store.events.read()
    ):
        return
    engine.store.events.emit(
        EVENT_HAND_LANDED,
        bead=op["bead_id"],
        run=op.get("run_id"),
        reason=op["why"],
        operation=op["op_id"],
        commit=op["sha"],
    )


# -- helpers -------------------------------------------------------------------


def _reload(engine: Engine, op: dict[str, Any]) -> dict[str, Any]:
    return engine.store.landing_for_bead(op["bead_id"]) or op


def _journal_path(engine: Engine) -> Path:
    return engine.paths.root / DECISIONS_FILE


def _landed_run_fields(op: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": RUN_DONE,
        "outcome": Outcome.DONE.value,
        "outcome_reason": f"hand-landed on {op['sha']}: {op['why']}",
        "ended_at": utcnow().isoformat(),
        "pid": None,
        "committed_sha": op["sha"],
    }


def _reconcile_bead(engine: Engine, bead_id: str) -> None:
    from alloy.reconcile import reconcile

    try:
        reconcile(engine, [bead_id], apply=True)
    except (EngineError, bd.BeadsError) as exc:  # the landing itself is complete
        log.warning("%s: reconcile after the hand landing failed: %s", bead_id, exc)


def _eligible_run(engine: Engine, bead: bd.Bead) -> dict[str, Any] | None:
    """The active run the landing books done (None: no run to settle), or
    LandingError when the bead is not something a hand landing may close."""
    if bead.status == bd.STATUS_DONE:
        raise LandingError(
            f"{bead.id} is already closed (dismissed or closed by hand) and has no hand-landing; nothing to land"
        )
    if bead.issue_type == "epic":
        raise LandingError(f"{bead.id} is an epic; `alloy close-epic {bead.id}` closes it")
    try:
        engine._refuse_if_any_live(bead.id)
    except EngineError as exc:
        raise LandingError(str(exc)) from exc
    record = engine.store.latest_run_for_bead(bead.id)
    if bead.status not in _OPEN_STATUSES and (record is None or record["status"] not in _LANDABLE_RUNS):
        last = f"its last run {record['run_id']} is {record['status']}" if record else "it has no run"
        raise LandingError(
            f"{bead.id} is '{bead.status}' and {last}; a hand landing takes an open or in-progress bead, "
            "or one whose run needs a human, stalled or failed"
        )
    return record if record is not None and record["status"] in _ACTIVE_RUNS else None


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)


def _rev_parse(repo: Path, commit: str) -> str | None:
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}")
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def _branch(repo: Path) -> str:
    return _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "HEAD"


def _resolve_commit(repo: Path, bead_id: str, commit: str | None) -> str:
    if commit is not None:
        sha = _rev_parse(repo, commit)
        if sha is None:
            raise LandingError(f"{commit!r} is not a commit in {repo}")
        if _git(repo, "merge-base", "--is-ancestor", sha, "HEAD").returncode != 0:
            raise LandingError(f"{sha} is not on the current branch ({_branch(repo)}); land a commit HEAD contains")
        return sha
    named = _commits_naming(repo, bead_id)
    if len(named) == 1:
        return named[0]
    found = "no commit" if not named else f"{len(named)} commits ({', '.join(sha[:12] for sha in named[:5])})"
    raise LandingError(f"{found} on {_branch(repo)} name {bead_id} in the message; pass --commit <sha>")


def _commits_naming(repo: Path, bead_id: str) -> list[str]:
    proc = _git(repo, "log", "HEAD", "--fixed-strings", f"--grep={bead_id}", "--format=%H%x00%B%x1e")
    if proc.returncode != 0:
        return []
    # The id as a whole word: not `<id>x`, `<id>-2` or a child `<id>.1`.
    pattern = re.compile(rf"(?<![\w.-]){re.escape(bead_id)}(?![\w-]|\.\w)")
    shas = []
    for entry in proc.stdout.split("\x1e"):
        sha, _, message = entry.strip().partition("\x00")
        if sha and pattern.search(message):
            shas.append(sha)
    return shas
