"""`alloy manager land`: close a bead on work a human (or the manager) committed.

A hand landing is a durable operation, one per bead, with the id
`<bead>@<sha>`, stored in the `landing_operations` table:

    started    the row exists; the decision's identity (id, timestamp, last
               attention signature) is frozen in it
    decided    the `hand-land` decision is in the manager journal (once)
    closed     one SQLite transaction booked the bead's active or failed
               run `done` (with the commit, without a `done` event) and
               queued the bd note, stage and close in the outbox, each
               fenced on the bd owner the landing started with (none too)
    reconciled the outbox is delivered, bd says closed, and the one
               `hand-landed` event is in the feed
    aborted    `alloy manager land --abort` gave the bead back (any state
               short of `reconciled`); the row is renamed
               `<bead>@<sha>~aborted@<time>`, so a later landing starts afresh

Every step is idempotent, so `finish` resumes from whatever state a crash
left. The next `alloy manager land`, `alloy reconcile --apply` or scheduler
start finishes an unfinished operation, also after the bead is closed. A
repeat call on a finished operation is a no-op. Nothing is inferred from a
`bd close` or from commit messages without this command.

A bead assigned to anyone but Alloy (an assignee other than none or an
`alloy:<run>` takeover stamp) is refused unless the operator passes
`--allow-assigned <assignee>` naming exactly that assignee: another Alloy
home can take such a bead over without changing its status or assignee, so
the close CAS cannot tell the takeover apart, and only an operator who named
the human on purpose may close it. Every outbox row carries the allowed name
and delivery checks it again on the assignee its close CAS asserts.

A bead assigned to someone else *after* the landing validated it is not
closed, and its outbox rows are not consumed either: delivery keeps them
queued and marks the operation `blocked_assignee`. A plain retry refuses,
naming that assignee; `--allow-assigned <that assignee>` (exactly) lets the
queued close through -- or re-queues it for an operation whose rows the
pre-fix delivery consumed -- and `--abort` cancels the landing: its queued
rows are dropped, the run gets back the fields recorded before it was booked
done, a delivered stage or note is undone by a fenced outbox row, and the
claim exclusion is released. An abort is refused once bd says closed.

Claims and landings exclude each other in the store: a claim is refused
while the bead has an unfinished landing, and a landing is refused when a
run appeared after its validation read. Finishers hold one lock, and the
decision and the `hand-landed` event are written once per operation id,
fsynced, with a failed write stopping the operation short of `reconciled`.
"""

from __future__ import annotations

import fcntl
import logging
import re
import subprocess
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator

from alloy import beads as bd
from alloy.engine import Engine, EngineError
from alloy.events import EVENT_HAND_LANDED
from alloy.manager_memory import DecisionLog
from alloy.models import Outcome, utcnow
from alloy.outbox import deliver_pending
from alloy.store import (
    LANDING_ABORTED,
    LANDING_CLOSED,
    LANDING_DECIDED,
    LANDING_RECONCILED,
    LANDING_STARTED,
    RUN_CLAIMING,
    RUN_DONE,
    RUN_FAILED,
    RUN_RUNNING,
    RUN_WAITING_HUMAN,
    LandingRaced,
)

log = logging.getLogger("alloy.hand_land")

STATE_STARTED = LANDING_STARTED
STATE_DECIDED = LANDING_DECIDED
STATE_CLOSED = LANDING_CLOSED
STATE_RECONCILED = LANDING_RECONCILED
STATE_ABORTED = LANDING_ABORTED

ACTION = "hand-land"
ABORT_ACTION = "hand-land-abort"
DECISIONS_FILE = "manager-decisions.jsonl"
LOCK_FILE = "hand-land.lock"

_OPEN_STATUSES = (bd.STATUS_READY, "in_progress")
_LANDABLE_RUNS = (RUN_WAITING_HUMAN, RUN_FAILED, RUN_RUNNING, RUN_CLAIMING)
_ACTIVE_RUNS = (RUN_WAITING_HUMAN, RUN_RUNNING, RUN_CLAIMING)
# Runs a landing settles `done`: the active ones and a failed one.
_SETTLED_RUNS = (*_ACTIVE_RUNS, RUN_FAILED)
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


def land(
    engine: Engine, bead_id: str, *, why: str, commit: str | None = None, allow_assigned: str | None = None
) -> LandResult:
    """Hand-land `bead_id` on `commit` (default: the one commit on the
    current branch whose message names the bead). `allow_assigned` must
    name the bead's assignee exactly when that is not Alloy's own."""
    if not why.strip():
        raise LandingError("--why must say why the bead is landed by hand")
    # A recorded operation decides first: its identity, not today's bead
    # state (closed by the operation itself), says what a repeat call means.
    existing = engine.store.landing_for_bead(bead_id)
    if existing is not None and existing["state"] != STATE_ABORTED:
        return _repeat(engine, existing, commit, allow_assigned)

    # Read before validating: a claim that lands after this read is a run
    # `start_landing` does not know, and refuses the landing over.
    known_runs = [record["run_id"] for record in engine.store.runs_for_bead(bead_id)]
    bead = engine.beads.show(bead_id)
    _check_assignee(bead, allow_assigned)
    run = _eligible_run(engine, bead)
    sha = _resolve_commit(engine.repo, bead_id, commit)
    pending = DecisionLog(_journal_path(engine)).capture(bead_id, engine.store.events)
    op_id = f"{bead_id}@{sha}"
    owner = bead.metadata.get(bd.META_RUN_ID)
    try:
        op = engine.store.start_landing(
            op_id=op_id,
            bead_id=bead_id,
            sha=sha,
            run_id=run["run_id"] if run is not None else None,
            owner_run_id=str(owner) if owner else None,
            why=why.strip(),
            decision=asdict(pending),
            known_run_ids=known_runs,
            allow_assigned=allow_assigned,
            restore={"bead": {"stage": bead.metadata.get(bd.META_STAGE)}},
        )
    except LandingRaced as exc:
        raise LandingError(f"{exc}; not landing it (`alloy cancel {bead_id}` stops that run)") from exc
    if op["op_id"] != op_id:  # another call recorded its own landing first
        return _repeat(engine, op, sha, allow_assigned)
    result = LandResult(finish(engine, op), noop=False)
    _reconcile_bead(engine, bead_id)
    return result


def _repeat(engine: Engine, op: dict[str, Any], commit: str | None, allow_assigned: str | None) -> LandResult:
    if commit is not None:
        sha = _rev_parse(engine.repo, commit) or commit
        if sha != op["sha"]:
            raise LandingError(
                f"{op['bead_id']} already has hand-landing {op['op_id']} ({op['state']}) on commit {op['sha']}; "
                f"refusing a second landing on {sha}"
            )
    if op["state"] == STATE_RECONCILED:
        return LandResult(op, noop=True)
    if allow_assigned is not None and allow_assigned != op.get("allow_assigned"):
        op = _allow(engine, op, allow_assigned)
    return LandResult(finish(engine, op), noop=False)


def _allow(engine: Engine, op: dict[str, Any], allow_assigned: str) -> dict[str, Any]:
    """Let an unfinished operation close a bead assigned to `allow_assigned`,
    which must be exactly the foreign assignee that blocked it (or, for an
    operation never marked, the one bd shows now)."""
    with _finish_lock(engine):
        op = _reload(engine, op)
        if op["state"] in (STATE_RECONCILED, STATE_ABORTED):
            return op
        observed = op.get("blocked_assignee") or engine.beads.show(op["bead_id"]).assignee or ""
        if allow_assigned != observed:
            shown = repr(observed) if observed else "nobody"
            raise LandingError(
                f"hand-landing {op['op_id']}: {op['bead_id']} is assigned to {shown}, not {allow_assigned!r}; "
                "--allow-assigned must name that assignee exactly"
            )
        return engine.store.allow_landing(op, allow_assigned, _outbox_rows({**op, "allow_assigned": allow_assigned}))


def abort(engine: Engine, bead_id: str, *, why: str) -> LandResult:
    """Cancel `bead_id`'s unfinished hand landing and give the bead back as
    it was before the landing validated it. A repeat is a no-op."""
    if not why.strip():
        raise LandingError("--why must say why the hand landing is aborted")
    op = engine.store.landing_for_bead(bead_id)
    if op is None:
        raise LandingError(f"{bead_id} has no hand-landing to abort")
    with _finish_lock(engine):
        op = _reload(engine, op)
        if op["state"] == STATE_ABORTED:
            return LandResult(op, noop=True)
        if op["state"] == STATE_RECONCILED:
            raise LandingError(f"{bead_id} is already hand-landed ({op['op_id']}); there is nothing to abort")
        closed = op["state"] == STATE_CLOSED
        if closed and engine.beads.show(bead_id).status == bd.STATUS_DONE:
            raise LandingError(
                f"hand-landing {op['op_id']}: bd already closed {bead_id}, so it cannot be given back; "
                "`alloy reconcile --apply` finishes the landing"
            )
        pending = DecisionLog(_journal_path(engine)).capture(bead_id, engine.store.events)
        record = {
            **asdict(pending),
            "action": ABORT_ACTION,
            "why": why.strip(),
            "guidance": None,
            "extra": {"commit": op["sha"], "operation": op["op_id"]},
        }
        try:
            DecisionLog(_journal_path(engine)).append_once(record)
        except OSError as exc:
            raise LandingError(f"hand-landing {op['op_id']}: could not record the abort ({exc}); not aborted") from exc
        aborted = engine.store.abort_landing(op, restore_outbox=_restore_rows(op, why.strip()))
    if aborted is None:  # finished or aborted meanwhile
        return LandResult(_reload(engine, op), noop=True)
    deliver_pending(engine.store, engine.beads, bead_id=bead_id)
    if closed and engine.beads.show(bead_id).status == bd.STATUS_DONE:
        raise LandingError(
            f"hand-landing {op['op_id']} is aborted, but a delivery already in flight closed {bead_id} in bd; "
            "reopen it with bd if it must stay open"
        )
    log.info("%s: hand-landing %s aborted", bead_id, op["op_id"])
    return LandResult(aborted, noop=False)


def finish(engine: Engine, op: dict[str, Any]) -> dict[str, Any]:
    """Drive `op` to `reconciled` from whatever state it is in.

    Finishers (`land`, `alloy reconcile --apply`, scheduler start) are
    serialized per Alloy home, and each reads the operation's state again
    once it holds the lock: delivery and the two projections are never
    driven by two processes at once."""
    with _finish_lock(engine):
        return _finish(engine, _reload(engine, op))


def _finish(engine: Engine, op: dict[str, Any]) -> dict[str, Any]:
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
    try:
        DecisionLog(_journal_path(engine)).append_once(record)
    except OSError as exc:
        raise LandingError(
            f"hand-landing {op['op_id']}: could not record the decision ({exc}); `alloy reconcile --apply` retries"
        ) from exc
    engine.store.advance_landing(op["op_id"], STATE_STARTED, STATE_DECIDED)


def _close(engine: Engine, op: dict[str, Any]) -> None:
    run = engine.store.get_run(op["run_id"]) if op.get("run_id") else None
    if run is not None and run["status"] not in _SETTLED_RUNS:
        run = None  # settled meanwhile (done, cancelled): nothing left to book
    if run is not None:
        try:
            engine._refuse_if_live(op["bead_id"], run)
        except EngineError as exc:
            raise LandingError(f"hand-landing {op['op_id']} is waiting: {exc}") from exc
    try:
        if engine.store.close_landing(op, run=run, run_fields=_landed_run_fields(op), outbox=_outbox_rows(op)):
            return
    except LandingRaced as exc:
        raise LandingError(f"hand-landing {op['op_id']} is waiting: {exc}") from exc
    if _reload(engine, op)["state"] != STATE_DECIDED:
        return  # a concurrent finisher closed it
    raise LandingError(f"hand-landing {op['op_id']}: run {op['run_id']} changed meanwhile; run the command again")


def _outbox_rows(op: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The landing's bd rows, tagged with its id. Every row is fenced on the
    owner bd had when the landing started -- also when there was none: a
    claim stamped since then wins -- and on the assignee: Alloy's own, or the
    one the operator allowed."""
    fence = {"expect_owner": op.get("owner_run_id"), "allow_assigned": op.get("allow_assigned"), "landing": op["op_id"]}
    return [
        ("note", {"text": f"alloy: hand-landed by the manager on commit {op['sha']}: {op['why']}", **fence}),
        ("metadata", {"values": {bd.META_STAGE: "finished"}, **fence}),
        ("status", {"status": bd.STATUS_DONE, "if_status_in": _CLOSABLE, **fence}),
    ]


def _restore_rows(op: dict[str, Any], why: str):
    """For `Store.abort_landing`: bd rows undoing the landing rows already
    consumed (a delivered stage, a delivered note), fenced on the landing's
    owner so a claim since then is left alone."""

    def rows(restore: dict[str, Any], consumed: set[str]) -> list[tuple[str, dict[str, Any]]]:
        fence = {"expect_owner": op.get("owner_run_id")}
        out: list[tuple[str, dict[str, Any]]] = []
        if "metadata" in consumed:
            stage = (restore.get("bead") or {}).get("stage")
            values = {bd.META_STAGE: stage} if stage else {}
            out.append(("metadata", {"values": values, "unset": [] if stage else [bd.META_STAGE], **fence}))
        if "note" in consumed:
            out.append(("note", {"text": f"alloy: hand-landing {op['op_id']} aborted by the manager: {why}", **fence}))
        return out

    return rows


def blocked_message(op: dict[str, Any], assignee: str) -> str:
    bead = op["bead_id"]
    return (
        f"hand-landing {op['op_id']}: {bead} was assigned to {assignee!r} after the landing checked it, so it "
        f"was not closed and the close stays queued; `alloy manager land {bead} --why <why> "
        f"--allow-assigned {assignee}` closes it anyway, `alloy manager land {bead} --abort --why <why>` "
        "gives the bead back"
    )


def _deliver(engine: Engine, op: dict[str, Any]) -> None:
    results = deliver_pending(engine.store, engine.beads, bead_id=op["bead_id"])
    held = next((result.blocked_assignee for result in results if result.blocked_assignee), None)
    try:
        bead: bd.Bead | None = engine.beads.show(op["bead_id"])
    except bd.BeadsError:
        bead = None  # bd unreachable: reported as not closed below
    status = bead.status if bead is not None else None
    if held is None and bead is not None and status != bd.STATUS_DONE and not bd.is_alloy_assignee(bead.assignee):
        if bead.assignee != op.get("allow_assigned"):
            held = bead.assignee
            engine.store.block_landing(op["bead_id"], held, op["op_id"])
    if held is not None and status != bd.STATUS_DONE:
        raise LandingError(blocked_message(op, held))
    if status != bd.STATUS_DONE:
        raise LandingError(
            f"hand-landing {op['op_id']}: bd says {op['bead_id']} is {status!r}, not closed yet "
            "(bd unreachable, or another run owns the bead); `alloy reconcile --apply` retries"
        )


def _announce(engine: Engine, op: dict[str, Any]) -> None:
    """The one `hand-landed` event, keyed by the operation id: written once
    (serialized check-and-append), and acknowledged -- a failed write raises,
    so the operation is not booked `reconciled` without its event."""
    try:
        engine.store.events.emit_once(
            EVENT_HAND_LANDED,
            key="operation",
            bead=op["bead_id"],
            run=op.get("run_id"),
            reason=op["why"],
            operation=op["op_id"],
            commit=op["sha"],
        )
    except OSError as exc:
        raise LandingError(
            f"hand-landing {op['op_id']}: could not write the hand-landed event ({exc}); "
            "`alloy reconcile --apply` retries"
        ) from exc


# -- helpers -------------------------------------------------------------------


def _reload(engine: Engine, op: dict[str, Any]) -> dict[str, Any]:
    return engine.store.landing_for_bead(op["bead_id"]) or op


def _journal_path(engine: Engine) -> Path:
    return engine.paths.root / DECISIONS_FILE


@contextmanager
def _finish_lock(engine: Engine) -> Iterator[None]:
    path = engine.paths.root / LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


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


def _check_assignee(bead: bd.Bead, allow_assigned: str | None) -> None:
    """Refuse unless the assignee is Alloy's own and nothing else was
    allowed, or exactly the one `allow_assigned` names."""
    assignee = bead.assignee or ""
    if allow_assigned is not None:
        if allow_assigned != assignee:
            shown = repr(assignee) if assignee else "nobody"
            raise LandingError(
                f"{bead.id} is assigned to {shown}, not {allow_assigned!r}; --allow-assigned must name "
                "the current assignee exactly"
            )
        return
    if not bd.is_alloy_assignee(assignee):
        raise LandingError(
            f"{bead.id} is assigned to {assignee!r}, not to Alloy; another Alloy home could have taken it "
            f"over unseen. Pass `--allow-assigned {assignee}` to land it anyway"
        )


def _eligible_run(engine: Engine, bead: bd.Bead) -> dict[str, Any] | None:
    """The run the landing books done -- an active one, or a failed one
    (None: no run to settle) -- or LandingError when the bead is not
    something a hand landing may close."""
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
    return record if record is not None and record["status"] in _SETTLED_RUNS else None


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
