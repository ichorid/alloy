"""Stable attention signatures and the manager decision journal."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from alloy.events import (
    ATTENTION_EVENTS,
    EVENT_BUDGET_LANDED,
    EVENT_CANCELLED,
    EVENT_DONE,
    EVENT_NEEDS_HUMAN,
    EventLog,
)
from alloy.metrics_command import _ID, _NUMBER, needs_human_cause
from alloy.models import utcnow

_QUOTED = re.compile(r"""(?<!\w)'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`[^`]*`""")
_PATH = re.compile(r"""(?<![\w/.-])/[^\s;,()'`"]+""")
_RUN_ID = re.compile(r"\b[0-9a-f]{32}\b")
_EXIT = re.compile(r"\bexit(?:ed)?\s+(-?\d+)\b")
_MAX_SIGNATURE_LENGTH = 80
_TERMINAL_OUTCOMES = {
    **dict.fromkeys(ATTENTION_EVENTS, "failed-again"),
    EVENT_DONE: "landed",
    EVENT_BUDGET_LANDED: "landed",
    EVENT_CANCELLED: "cancelled",
}


def _reason_class(reason: str) -> str:
    reason = _QUOTED.sub("#", reason.lower())
    reason = _PATH.sub("#", reason)
    reason = _RUN_ID.sub("#", reason)
    reason = _ID.sub("#", reason)

    match = _EXIT.search(reason)
    code = match.group(1) if match else None
    if code == "127" or "command not found" in reason:
        return "cmd-not-found"
    if code == "-1" or "timed out" in reason:
        return "timeout"
    if code is not None:
        return f"exit-{code}"
    return "-".join(_NUMBER.sub("#", reason).split()[:6])


def signature(event: dict) -> str:
    """Group attention events by failure while omitting run-specific details."""
    kind = "-".join((event.get("event") or "").split()) or "unknown"
    if kind == EVENT_NEEDS_HUMAN:
        parts = (kind, "-".join(needs_human_cause(event).split()))
    else:
        detail = "-".join((event.get("stage") or event.get("cause") or "").split())
        reason = _reason_class(event.get("reason") or "")
        if detail and reason:
            # Keep room for the reason even with an unusually long stage or cause.
            detail = detail[: max(1, _MAX_SIGNATURE_LENGTH - len(kind) - len(reason) - 2)]
        parts = (kind, detail, reason)
    return ":".join(filter(None, parts))[:_MAX_SIGNATURE_LENGTH]


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _bead_records(records: Iterable[Mapping[str, Any]], bead: str) -> Iterator[tuple[datetime, Mapping[str, Any]]]:
    for record in records:
        if record.get("bead") == bead and (stamp := _timestamp(record.get("ts"))) is not None:
            yield stamp, record


@dataclass(frozen=True)
class Pending:
    ts: str
    bead: str
    run: str | None
    signature: str | None
    # Keep the identity stable if the same capture is appended again.
    id: str = field(default_factory=lambda: uuid4().hex, init=False)


@dataclass(frozen=True)
class DecisionLog:
    path: Path

    def capture(self, bead: str, events: EventLog) -> Pending:
        """Freeze the decision's timestamp and attention context before acting."""
        now = utcnow()
        _, latest = max(
            (
                (stamp, event)
                for stamp, event in _bead_records(reversed(events.read(only=ATTENTION_EVENTS)), bead)
                if stamp <= now
            ),
            key=lambda entry: entry[0],
            default=(now, None),
        )
        return Pending(
            ts=now.isoformat(),
            bead=bead,
            run=latest.get("run") if latest is not None else None,
            signature=signature(latest) if latest is not None else None,
        )

    def append(
        self, pending: Pending, action: str, why: str | None, guidance: str | None, extra: Mapping[str, Any]
    ) -> None:
        record = {**asdict(pending), "action": action, "why": why, "guidance": guidance, "extra": dict(extra)}
        line = json.dumps(record, default=str, separators=(",", ":")) + "\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, line.encode())
            finally:
                os.close(fd)
        except OSError:
            pass  # A journal write failure must never fail a manager action.

    def read(self) -> list[dict[str, Any]]:
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            return []

        # A retried append can leave a second line with the same decision ID.
        records: dict[str, dict[str, Any]] = {}
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and isinstance(record.get("id"), str):
                records.setdefault(record["id"], record)
        return list(records.values())


def outcome(
    record: Mapping[str, Any],
    events: Iterable[Mapping[str, Any]],
    decisions: Iterable[Mapping[str, Any]],
) -> str:
    """Return the first outcome after capture, regardless of the event's run."""
    captured = _timestamp(record.get("ts"))
    bead = record.get("bead")
    if captured is None or not isinstance(bead, str):
        return "pending"

    end = None
    result = "pending"
    for stamp, event in _bead_records(events, bead):
        terminal = _TERMINAL_OUTCOMES.get(event.get("event"))
        if terminal is not None and captured < stamp and (end is None or stamp < end):
            end, result = stamp, terminal

    for stamp, decision in _bead_records(decisions, bead):
        if decision["id"] != record["id"] and captured < stamp and (end is None or stamp < end):
            return "superseded"
    return result


def recall_for_event(event: dict[str, Any], journal: DecisionLog, events: EventLog) -> dict[str, Any] | None:
    """Find earlier decisions for the same signature from other beads and runs."""
    if event.get("event") not in ATTENTION_EVENTS or (before := _timestamp(event.get("ts"))) is None:
        return None

    sig = signature(event)
    run = event.get("run")
    decisions = journal.read()
    matches = [
        (stamp, decision)
        for decision in reversed(decisions)
        if decision.get("signature") == sig
        and isinstance(decision.get("bead"), str)
        and decision.get("bead") != event.get("bead")
        and (run is None or decision.get("run") != run)
        and (stamp := _timestamp(decision.get("ts"))) is not None
        and stamp < before
    ]
    if not matches:
        return None

    # Stable sorting keeps later journal entries first for equal timestamps.
    matches.sort(key=lambda entry: entry[0], reverse=True)
    history = events.read()
    return {
        "signature": sig,
        "count": len(matches),
        "decisions": [{**decision, "outcome": outcome(decision, history, decisions)} for _, decision in matches[:3]],
    }
