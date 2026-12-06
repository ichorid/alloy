"""Scheduler lifecycle statistics: why the scheduler was down or idle.

Two tables (docs/stats.md):

- `scheduler_events`: point events -- `start`, `stop-requested` (written by
  `alloy stop` with its `--why`), `signal`, `stop` (the scheduler going down,
  with the reason it resolved) and `crash-detected` (a start found the
  previous session never wrote its `stop`).
- `scheduler_idle`: intervals in which a live scheduler did not dispatch,
  with what held it (`hold`: holder bead and hold kind) or why it was idle
  (`idle`: no ready work, slot busy, bd unavailable, ...).

Everything here is best effort: a failed write is logged and swallowed, and
nothing here is read by scheduling. Writes happen only on a change of state
plus a heartbeat every HEARTBEAT_SECONDS, never on every poll.
"""

from __future__ import annotations

import getpass
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from alloy.models import utcnow

log = logging.getLogger("alloy.lifecycle")

EV_START = "start"
EV_STOP_REQUESTED = "stop-requested"
EV_SIGNAL = "signal"
EV_STOP = "stop"
EV_CRASH = "crash-detected"
LIFECYCLE_EVENTS = (EV_START, EV_STOP_REQUESTED, EV_SIGNAL, EV_STOP, EV_CRASH)

REASON_UNKNOWN = "unknown"

IDLE_HOLD = "hold"
IDLE_IDLE = "idle"

# hold kinds (kind = hold)
HOLD_LIVE_RUN = "live-run"
HOLD_WAITING_HUMAN = "waiting-human"
HOLD_ORPHAN_RUN = "orphan-run"
HOLD_REVIEW_READY = "review-ready"
HOLD_LAND_REPAIR = "land-repair"
HOLD_DIRTY_CHECKOUT = "dirty-checkout"
HOLD_ESCALATION = "escalation-leftover"
HOLD_OTHER = "other"

# idle kinds (kind = idle)
IDLE_NO_READY = "no-ready-work"
IDLE_SLOT_BUSY = "slot-busy"
IDLE_BD_UNAVAILABLE = "bd-unavailable"
IDLE_REFUSED = "refused"
IDLE_RESUME_REFUSED = "resume-refused"
IDLE_STOPPING = "stopping"

HEARTBEAT_KEY = "scheduler_heartbeat"
HEARTBEAT_SECONDS = 300.0


def actor() -> str:
    """Who is acting: `ALLOY_AGENT` (manager, worker, ...) and the OS user."""
    try:
        user = getpass.getuser()
    except Exception:
        user = "?"
    agent = os.environ.get("ALLOY_AGENT")
    return f"{agent}@{user}" if agent else user


def hold_kind(holder: str, why: str) -> str:
    """Classify a dispatch hold from the (holder, why) the scheduler logs."""
    text = why or ""
    if holder == "primary-checkout":
        return HOLD_DIRTY_CHECKOUT
    if text.startswith("run is live"):
        return HOLD_LIVE_RUN
    if "waits for a human" in text:
        return HOLD_WAITING_HUMAN
    if "process is gone" in text:
        return HOLD_ORPHAN_RUN
    if "land-repair" in text:
        return HOLD_LAND_REPAIR
    if text.startswith("review-ready"):
        return HOLD_REVIEW_READY
    if text.startswith("escalated to a heavier recipe"):
        return HOLD_ESCALATION
    return HOLD_OTHER


def record_event(
    store: Any,
    event: str,
    *,
    reason: str | None = None,
    pid: int | None = None,
    repo: str | None = None,
    who: str | None = None,
    detail: dict[str, Any] | None = None,
    at: datetime | None = None,
) -> None:
    """Insert one `scheduler_events` row; never raises."""
    try:
        with store.connect() as conn:
            conn.execute(
                "INSERT INTO scheduler_events (at, event, pid, repo, reason, actor, detail_json)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    (at or utcnow()).isoformat(),
                    event,
                    pid,
                    repo,
                    (reason or "").strip() or REASON_UNKNOWN,
                    who,
                    json.dumps(detail, default=str) if detail else None,
                ),
            )
    except Exception:
        log.warning("could not record scheduler %s event", event, exc_info=True)


def latest_stop_request(store: Any, pid: int, since: str) -> dict[str, Any] | None:
    """The newest `stop-requested` row aimed at `pid` since `since`."""
    try:
        with store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM scheduler_events WHERE event = ? AND pid = ? AND at >= ? ORDER BY id DESC LIMIT 1",
                (EV_STOP_REQUESTED, pid, since),
            ).fetchone()
        return dict(row) if row else None
    except Exception:
        log.warning("could not read stop requests", exc_info=True)
        return None


IdleState = tuple[str, str, str | None, str]
"""(kind, hold_kind/idle kind, holder bead, reason)."""


@dataclass
class LifecycleRecorder:
    """The scheduler's statistics hook (one per `Scheduler.serve`)."""

    store: Any
    repo: str
    clock: Callable[[], datetime] = utcnow
    pid: int = field(default_factory=os.getpid)
    started_at: str = ""
    _open_id: int | None = field(default=None, init=False)
    _open_key: tuple[str, str, str | None] | None = field(default=None, init=False)
    _last_beat: datetime | None = field(default=None, init=False)
    signals: list[str] = field(default_factory=list, init=False)

    # -- session ------------------------------------------------------------

    def started(self, *, reason: str | None, previous_session: dict | None = None, detail: dict | None = None) -> None:
        """Record the start; first detect a previous session that died
        without its `stop` row (crash, SIGKILL, reboot) and close what it
        left open."""
        now = self.clock()
        self.started_at = now.isoformat()
        try:
            self._detect_crash(now, previous_session)
        except Exception:
            log.warning("crash detection failed", exc_info=True)
        record_event(
            self.store,
            EV_START,
            reason=reason,
            pid=self.pid,
            repo=self.repo,
            who=actor(),
            detail=detail,
            at=now,
        )
        self.heartbeat(force=True)

    def _detect_crash(self, now: datetime, previous_session: dict | None) -> None:
        with self.store.connect() as conn:
            last_start = conn.execute(
                "SELECT * FROM scheduler_events WHERE event = ? AND (repo = ? OR repo IS NULL) AND source = 'live'"
                " ORDER BY id DESC LIMIT 1",
                (EV_START, self.repo),
            ).fetchone()
            stopped = None
            if last_start is not None:
                stopped = conn.execute(
                    "SELECT 1 FROM scheduler_events WHERE event IN (?, ?) AND pid IS ? AND id > ?",
                    (EV_STOP, EV_CRASH, last_start["pid"], last_start["id"]),
                ).fetchone()
            beat = conn.execute("SELECT value FROM scheduler_meta WHERE key = ?", (HEARTBEAT_KEY,)).fetchone()
            open_rows = conn.execute(
                "SELECT id, started_at FROM scheduler_idle WHERE ended_at IS NULL AND (repo = ? OR repo IS NULL)"
                " AND pid IS NOT ?",
                (self.repo, self.pid),
            ).fetchall()
        heartbeat: dict[str, Any] = {}
        if beat is not None:
            try:
                heartbeat = json.loads(beat["value"])
            except ValueError:
                heartbeat = {}
        crashed_pid = None
        last_seen = None
        if last_start is not None and stopped is None and last_start["pid"] != self.pid:
            crashed_pid = last_start["pid"]
            last_seen = last_start["at"]
            if heartbeat.get("pid") == crashed_pid and str(heartbeat.get("at") or "") > last_seen:
                last_seen = heartbeat["at"]
        elif last_start is None and previous_session and not previous_session.get("ended_at"):
            # A session from before this table existed (scheduler.json only).
            crashed_pid = previous_session.get("pid")
            last_seen = previous_session.get("started_at")
        if crashed_pid is not None and crashed_pid != self.pid:
            record_event(
                self.store,
                EV_CRASH,
                reason="previous scheduler ended without a stop record (crash, SIGKILL or reboot)",
                pid=crashed_pid,
                repo=self.repo,
                who="scheduler",
                detail={"last_seen": last_seen, "detected_by": self.pid},
                at=_parse(last_seen) or now,
            )
        if open_rows:
            end = (heartbeat.get("at") if heartbeat.get("pid") != self.pid else None) or now.isoformat()
            with self.store.connect() as conn:
                for row in open_rows:
                    conn.execute(
                        "UPDATE scheduler_idle SET ended_at = ?, estimated = 1 WHERE id = ? AND ended_at IS NULL",
                        (max(end, row["started_at"]), row["id"]),
                    )

    def signal(self, name: str) -> None:
        self.signals.append(name)
        record_event(self.store, EV_SIGNAL, reason=name, pid=self.pid, repo=self.repo, who="scheduler")

    def stopped(self, *, error: BaseException | None = None, once: bool = False) -> None:
        """Record the stop with the reason it resolves: the `alloy stop
        --why` aimed at this pid, else a crash, else what triggered it."""
        self.note(None)
        request = latest_stop_request(self.store, self.pid, self.started_at) if self.started_at else None
        detail: dict[str, Any] = {"signals": self.signals}
        if error is not None:
            reason = f"crash: {type(error).__name__}: {str(error)[:300]}"
            detail["trigger"] = "exception"
        elif request is not None:
            reason = request.get("reason") or REASON_UNKNOWN
            detail["trigger"] = "alloy stop"
            detail["requested_by"] = request.get("actor")
            try:
                detail.update(json.loads(request.get("detail_json") or "{}"))
            except ValueError:
                pass
        elif once:
            reason = "once"
            detail["trigger"] = "once"
        else:
            reason = REASON_UNKNOWN
            detail["trigger"] = f"signal {self.signals[-1]}" if self.signals else "none"
        record_event(self.store, EV_STOP, reason=reason, pid=self.pid, repo=self.repo, who="scheduler", detail=detail)

    # -- idle intervals -----------------------------------------------------

    def note(self, state: IdleState | None) -> None:
        """The scheduler's state after a tick: None while it dispatched (or
        is about to), else why it did not. Writes only on a change."""
        try:
            self._note(state)
        except Exception:
            log.warning("could not record scheduler idle state", exc_info=True)

    def _note(self, state: IdleState | None) -> None:
        key = state[:3] if state is not None else None
        if key == self._open_key:
            self.heartbeat()
            return
        now = self.clock().isoformat()
        with self.store.connect() as conn:
            if self._open_id is not None:
                conn.execute(
                    "UPDATE scheduler_idle SET ended_at = ? WHERE id = ? AND ended_at IS NULL", (now, self._open_id)
                )
            self._open_id = None
            if state is not None:
                kind, sub, holder, reason = state
                cursor = conn.execute(
                    "INSERT INTO scheduler_idle (pid, repo, kind, hold_kind, holder, reason, started_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (self.pid, self.repo, kind, sub, holder, (reason or "")[:500], now),
                )
                self._open_id = int(cursor.lastrowid)
        self._open_key = key
        self.heartbeat()

    def heartbeat(self, *, force: bool = False) -> None:
        now = self.clock()
        if not force and self._last_beat is not None and now - self._last_beat < timedelta(seconds=HEARTBEAT_SECONDS):
            return
        self._last_beat = now
        try:
            with self.store.connect() as conn:
                conn.execute(
                    "INSERT INTO scheduler_meta (key, value) VALUES (?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (HEARTBEAT_KEY, json.dumps({"pid": self.pid, "at": now.isoformat(), "repo": self.repo})),
                )
        except Exception:
            log.warning("could not write the scheduler heartbeat", exc_info=True)


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None
