"""The attention feed: one JSON line per event a supervisor should hear about.

Alloy appends to `<root>/events.jsonl` when a run needs a human, fails,
stalls, finishes or resumes. A supervising agent tails the file with
`alloy events --follow` instead of polling `alloy status`.

Appends are single `O_APPEND` writes of one short line, so concurrent writers
(the scheduler, `alloy run`, `alloy resume`) never interleave.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import chain
from pathlib import Path
from typing import Any, Callable, Iterator

from alloy.models import utcnow

EVENT_NEEDS_HUMAN = "needs-human"
EVENT_FAILED = "failed"
EVENT_STALLED = "stalled"
EVENT_DONE = "done"
EVENT_CANCELLED = "cancelled"
EVENT_RESUMED = "resumed"
EVENT_PROMISE_DUE = "promise-due"
EVENT_BUDGET_LANDED = "budget-landed"
"""A budget-stopped run landed as done on all-green checks (informational;
the bead carries the `budget-landed` label for a later audit)."""

EVENT_HAND_LANDED = "hand-landed"
"""`alloy manager land` closed the bead on a commit made by hand. The one
terminal event of that landing (the run is booked done without a `done`
event); manager outcomes count it as landed. Carries `operation` and `commit`."""

EVENT_FLAKY_CHECK = "flaky-check"
"""A `script` recipe check was red once and green on its isolated rerun
(informational; the bead carries a note naming both logs)."""

EVENT_ESCALATED = "escalated"
"""A fast-track run outgrew its recipe (`escalate:`): the bead was rerouted to
the target recipe, its run cancelled, its edits kept (informational)."""

EVENT_BRIEF_LINT = "brief-lint"
"""A run start dropped git-write instruction lines from the bead text agents
see (`dropped`), or found hard-coded versions in a ship bead (`version_pins`);
the bd text itself is unchanged (warning)."""

# Events that mean "somebody has to look"; the rest are informational.
ATTENTION_EVENTS = frozenset({EVENT_NEEDS_HUMAN, EVENT_FAILED, EVENT_STALLED})

_DURATION = re.compile(r"^(\d+(?:\.\d+)?)([smhd])$")
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_EventDeriver = Callable[[dict[str, Any], datetime | None], Iterable[dict[str, Any]]]


def parse_since(value: str, now: datetime | None = None) -> datetime:
    """`30m`, `2h`, `1d`, `90s` (ago) or an ISO timestamp."""
    text = value.strip()
    match = _DURATION.match(text)
    if match:
        return (now or utcnow()) - timedelta(seconds=float(match[1]) * _UNITS[match[2]])
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"not a duration (30m, 2h) or ISO timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=utcnow().tzinfo)
    return parsed


def parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


@dataclass(frozen=True)
class EventLog:
    path: Path

    def emit(
        self,
        event: str,
        *,
        bead: str,
        run: str | None = None,
        reason: str = "",
        **extra: Any,
    ) -> dict[str, Any]:
        record: dict[str, Any] = {
            "ts": utcnow().isoformat(),
            "event": event,
            "bead": bead,
            "run": run,
            "reason": reason,
            **extra,
        }
        line = json.dumps(record, default=str, separators=(",", ":")) + "\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, line.encode())
            finally:
                os.close(fd)
        except OSError:
            pass  # the feed is a courtesy; it must never fail a run
        return record

    def emit_once(
        self,
        event: str,
        *,
        key: str,
        bead: str,
        run: str | None = None,
        reason: str = "",
        **extra: Any,
    ) -> bool:
        """Append the event unless the feed already has an `event` record with
        the same `extra[key]`; True when written. Unlike `emit`, this is an
        acknowledged write for a durable operation's projection: the check
        and the append are serialized (`append_unique`), the line is fsynced,
        and an OSError is raised, never swallowed."""
        record: dict[str, Any] = {
            "ts": utcnow().isoformat(),
            "event": event,
            "bead": bead,
            "run": run,
            "reason": reason,
            **extra,
        }
        value = extra[key]
        return append_unique(
            self.path,
            record,
            lambda existing: existing.get("event") == event and existing.get(key) == value,
        )

    def read(
        self,
        *,
        since: datetime | None = None,
        only: frozenset[str] | None = None,
        derive: _EventDeriver | None = None,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        return list(_select(lines, since, only, derive, strict=strict))

    def follow(
        self,
        *,
        since: datetime | None = None,
        only: frozenset[str] | None = None,
        derive: _EventDeriver | None = None,
        interval: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
        stop: Callable[[], bool] = lambda: False,
    ) -> Iterator[dict[str, Any]]:
        """Yield matching events forever. With `since`, replay history first;
        without it, start at the end of the file so only new events arrive."""
        history_end = self.path.stat().st_size if since is None and self.path.exists() else 0
        # A deriver may need history to make decisions about new events.
        offset = history_end if derive is None else 0
        pending = b""
        while not stop():
            try:
                size = self.path.stat().st_size
            except OSError:
                size = 0
            if size < max(offset, history_end):  # truncated or rotated
                offset, history_end, pending = 0, 0, b""
            if size > offset:
                replay = offset < history_end
                with open(self.path, "rb") as handle:
                    handle.seek(offset)
                    chunk = handle.read(history_end - offset if replay else -1)
                offset += len(chunk)
                *lines, pending = (pending + chunk).split(b"\n")
                decoded = (raw.decode("utf-8", errors="replace") for raw in lines)
                for record in _select(decoded, since, only, derive):
                    if not replay:
                        yield record
                continue
            sleep(interval)


def append_unique(path: Path, record: dict[str, Any], exists: Callable[[dict[str, Any]], bool]) -> bool:
    """Append `record` as one JSON line to `path` unless a line already
    satisfies `exists`; True when written.

    The scan and the append happen under an exclusive `flock` of the file, so
    two writers of the same uniquely keyed record (concurrent recoveries of
    one operation) cannot both pass the check. Plain `O_APPEND` writers that
    take no lock are unaffected. The write is flushed and fsynced before
    returning, and so is a line that is already there (an earlier append may
    have been flushed and then failed its fsync); any failure raises
    OSError."""
    import fcntl

    line = json.dumps(record, default=str, separators=(",", ":")).encode() + b"\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        data = handle.read()
        for raw in data.splitlines():
            try:
                existing = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(existing, dict) and exists(existing):
                # Found is not durable: an earlier append can have been
                # flushed and then failed its fsync. Sync before vouching.
                os.fsync(handle.fileno())
                return False
        # A torn last line (a crashed writer) must not swallow this record.
        handle.write((b"\n" if data and not data.endswith(b"\n") else b"") + line)
        handle.flush()
        os.fsync(handle.fileno())
    return True


def _parse(line: str) -> dict[str, Any] | None:
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return record if isinstance(record, dict) and "event" in record else None


def _select(
    lines: Iterable[str],
    since: datetime | None,
    only: frozenset[str] | None,
    derive: _EventDeriver | None,
    *,
    strict: bool = False,
) -> Iterator[dict[str, Any]]:
    """Derive related events at each trigger's timestamp before filtering."""
    for line in lines:
        record = _parse(line)
        if record is None:
            if strict and line.strip():
                raise ValueError("invalid event record")
            continue
        if strict and (
            not isinstance(record["event"], str)
            or any(
                record.get(key) is not None and not isinstance(record[key], str) for key in ("reason", "stage", "cause")
            )
        ):
            raise ValueError("invalid event record")
        stamp = parse_timestamp(record.get("ts")) if since is not None or derive is not None else None
        derived = derive(record, stamp) if derive is not None else ()
        in_window = since is None or (stamp is not None and stamp >= since)
        for event in chain((record,), derived):
            if in_window and (only is None or event.get("event") in only):
                yield event


def format_line(record: dict[str, Any]) -> str:
    """One greppable line: `<ts> <event> <bead> run=<id> <reason>`."""
    parts = [
        str(record.get("ts", ""))[:19],
        str(record["event"]),
        str(record.get("bead", "")),
    ]
    if record.get("run"):
        parts.append(f"run={record['run']}")
    if record.get("lane"):
        parts.append(f"lane={record['lane']}")
    if record.get("reason"):
        parts.append(" ".join(str(record["reason"]).split()))
    return " ".join(parts)
