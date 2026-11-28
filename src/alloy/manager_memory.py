"""Stable attention signatures, the manager decision journal and the ledger."""

from __future__ import annotations

import json
import os
import re
import shlex
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, Field, RootModel, TypeAdapter, ValidationError, field_validator

from alloy.events import (
    ATTENTION_EVENTS,
    EVENT_BUDGET_LANDED,
    EVENT_CANCELLED,
    EVENT_DONE,
    EVENT_HAND_LANDED,
    EVENT_NEEDS_HUMAN,
    EVENT_PROMISE_DUE,
    EventLog,
    append_unique,
    parse_timestamp,
)
from alloy.metrics_command import _ID, _NUMBER, needs_human_cause
from alloy.models import utcnow

MANAGER_STATE_FILE = "manager-state.json"
MANAGER_SNAPSHOT_FILE = "manager-precompact.json"

_QUOTED = re.compile(r"""(?<!\w)'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`[^`]*`""")
_PATH = re.compile(r"""(?<![\w/.-])/[^\s;,()'`"]+""")
_RUN_ID = re.compile(r"\b[0-9a-f]{32}\b")
_EXIT = re.compile(r"\bexit(?:ed)?\s+(-?\d+)\b")
_MAX_SIGNATURE_LENGTH = 80
_TERMINAL_OUTCOMES = {
    **dict.fromkeys(ATTENTION_EVENTS, "failed-again"),
    EVENT_DONE: "landed",
    EVENT_BUDGET_LANDED: "landed",
    EVENT_HAND_LANDED: "landed",
    EVENT_CANCELLED: "cancelled",
}
_PROMISE_EVENTS = (EVENT_DONE, EVENT_BUDGET_LANDED, EVENT_HAND_LANDED, EVENT_CANCELLED)


def _replace_json(path: Path, document: str) -> None:
    handle = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(document + "\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _is_manager_hook(hook: dict[str, Any], executable: Path, arguments: tuple[str, ...]) -> bool:
    command = hook.get("command")
    if hook.get("type") != "command" or not isinstance(command, str):
        return False
    try:
        args = shlex.split(command)
    except ValueError:
        return False
    return (
        bool(args)
        and Path(args[0]).name in {"alloy", executable.name}
        and any(command.strip() == f"{shlex.quote(args[0])} {variant}" for variant in arguments)
    )


def _merged_manager_hooks(path: Path, executable: Path) -> str:
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        settings = {}
    if not isinstance(settings, dict):
        raise ValueError("Claude settings must be a JSON object")
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("Claude settings hooks must be a JSON object")

    for event, subcommand, matcher in (
        ("SessionStart", "brief", "startup|resume|compact|clear"),
        ("PreCompact", "snapshot", None),
    ):
        arguments = f'manager {subcommand} --hook --repo "$CLAUDE_PROJECT_DIR"'
        # Commands from earlier installs (before --hook) are replaced too.
        known = (arguments, f'manager {subcommand} --repo "$CLAUDE_PROJECT_DIR"')
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"Claude settings hooks.{event} must be a list")
        merged = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise ValueError(f"Claude settings hooks.{event} entries must contain a hooks list")
            commands = group["hooks"]
            if any(not isinstance(hook, dict) for hook in commands):
                raise ValueError(f"Claude settings hooks.{event} commands must be JSON objects")
            remaining = [hook for hook in commands if not _is_manager_hook(hook, executable, known)]
            if remaining or not commands or group.keys() - {"matcher", "hooks"}:
                merged.append({**group, "hooks": remaining})

        command = f"{shlex.quote(str(executable))} {arguments}"
        entry = {"hooks": [{"type": "command", "command": command}]}
        merged.append({**entry, "matcher": matcher} if matcher is not None else entry)
        hooks[event] = merged

    return json.dumps(settings, indent=2, sort_keys=True)


def install_manager_hooks(path: Path, executable: Path, *, dry_run: bool) -> str:
    """Merge the Claude Code lifecycle hooks, or render the merge without writing."""
    if dry_run:
        return _merged_manager_hooks(path, executable)

    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        _replace_json(path, _merged_manager_hooks(path, executable))
    finally:
        os.close(directory)
    return f"Installed SessionStart (manager brief) and PreCompact (manager snapshot) hooks in {path}"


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


def _bead_records(records: Iterable[Mapping[str, Any]], bead: str) -> Iterator[tuple[datetime, Mapping[str, Any]]]:
    for record in records:
        if record.get("bead") == bead and (stamp := parse_timestamp(record.get("ts"))) is not None:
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
        try:
            self._write(record)
        except OSError:
            pass  # A journal write failure must never fail a manager action.

    def append_once(self, record: Mapping[str, Any]) -> bool:
        """Append `record` unless its id is already journaled; True when
        written. Raises OSError: a durable operation must not advance past a
        decision it failed to record. The duplicate check and the append are
        one serialized, fsynced step (`append_unique`): concurrent recoveries
        of the same operation write one line."""
        decision_id = record["id"]
        return append_unique(self.path, dict(record), lambda existing: existing.get("id") == decision_id)

    def _write(self, record: Mapping[str, Any]) -> None:
        line = json.dumps(record, default=str, separators=(",", ":")) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)

    def read(self, *, strict: bool = False) -> list[dict[str, Any]]:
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
                record = None
            if isinstance(record, dict) and isinstance(record.get("id"), str):
                records.setdefault(record["id"], record)
            elif strict and line.strip():
                raise ValueError("invalid decision record")
        return list(records.values())


class _LedgerEntry(BaseModel, extra="forbid"):
    id: str
    text: str
    created_at: AwareDatetime
    closed_at: AwareDatetime | None = None


class _Focus(_LedgerEntry):
    kind: Literal["focus"]


class _Promise(_LedgerEntry):
    kind: Literal["promise"]
    after: str | None = None


class _Question(_LedgerEntry):
    kind: Literal["question"]
    bead: str


_EntryKind = Literal["focus", "promise", "question"]
ManagerEntry = Annotated[_Focus | _Promise | _Question, Field(discriminator="kind")]
_ENTRY = TypeAdapter(ManagerEntry)


def format_manager_entry(entry: ManagerEntry) -> str:
    label = entry.kind
    if entry.kind == "question":
        label = f"{label} for {entry.bead}"
    elif entry.kind == "promise" and entry.after is not None:
        label = f"{label} after {entry.after}"
    return f"{entry.id}  {label}  {entry.text}"


def _entry_id(kind: _EntryKind, number: int) -> str:
    return f"{kind[0]}{number}"


class _LedgerState(RootModel[list[ManagerEntry]]):
    @field_validator("root")
    @classmethod
    def _validate_ids(cls, entries: list[ManagerEntry]) -> list[ManagerEntry]:
        counts: Counter[_EntryKind] = Counter()
        for entry in entries:
            counts[entry.kind] += 1
            if entry.id != _entry_id(entry.kind, counts[entry.kind]):
                raise ValueError(f"invalid ledger entry id {entry.id!r}")
        return entries


@dataclass(frozen=True)
class ManagerLedger:
    path: Path

    def _read(self) -> _LedgerState:
        try:
            return _LedgerState.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            return _LedgerState([])
        except ValidationError as exc:
            raise ValueError(f"invalid {self.path.name} ledger in {self.path.parent}") from exc

    @contextmanager
    def _edit(self) -> Iterator[_LedgerState]:
        import fcntl

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield self._read()

    def _write(self, state: _LedgerState) -> None:
        _replace_json(self.path, state.model_dump_json(indent=2))

    def add(self, kind: _EntryKind, text: str, **details: str | None) -> str:
        with self._edit() as state:
            # Closed entries stay in the sequence, so their ids remain reserved.
            number = sum(entry.kind == kind for entry in state.root) + 1
            entry_id = _entry_id(kind, number)
            state.root.append(
                _ENTRY.validate_python(dict(kind=kind, id=entry_id, text=text, created_at=utcnow(), **details))
            )
            self._write(state)
        return entry_id

    def done(self, entry_id: str) -> None:
        with self._edit() as state:
            for entry in state.root:
                if entry.id == entry_id:
                    if entry.closed_at is None:
                        entry.closed_at = utcnow()
                        self._write(state)
                    return
            raise ValueError(f"unknown manager entry {entry_id!r}")

    def open_entries(self) -> list[ManagerEntry]:
        # Atomic replacement lets readers take a snapshot without the writer lock.
        return [entry for entry in self._read().root if entry.closed_at is None]

    def promise_due(
        self, event: dict[str, Any], stamp: datetime | None, *, announced: set[str]
    ) -> Iterator[dict[str, Any]]:
        bead = event.get("bead")
        if stamp is None or not isinstance(bead, str):
            return
        if event["event"] not in _PROMISE_EVENTS:
            return

        for entry in self._read().root:
            if entry.kind != "promise" or entry.after != bead or entry.id in announced:
                continue
            if stamp <= entry.created_at or (entry.closed_at is not None and entry.closed_at < stamp):
                continue
            announced.add(entry.id)
            yield {
                "ts": event["ts"],
                "event": EVENT_PROMISE_DUE,
                "bead": bead,
                "run": event.get("run"),
                "promise_id": entry.id,
                "reason": entry.text,
            }


def _snapshot_cutoff(path: Path) -> datetime | None:
    try:
        previous = json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError):
        return None
    return parse_timestamp(previous.get("ts")) if isinstance(previous, dict) else None


def decision_without_why(record: Mapping[str, Any]) -> bool:
    why = record.get("why")
    return why is None or (isinstance(why, str) and not why.strip())


def write_manager_snapshot(path: Path, ledger: ManagerLedger, journal: DecisionLog) -> str | None:
    """Preserve open commitments and unexplained decisions before compaction."""
    import fcntl

    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        return None
    try:
        # Serialize the cutoff read and replacement without a separate lock file.
        fcntl.flock(directory, fcntl.LOCK_EX)
        cutoff = _snapshot_cutoff(path)
        ts = utcnow().isoformat()
        entries = ledger.open_entries()
        promises = [entry.model_dump(mode="json") for entry in entries if entry.kind == "promise"]
        questions = [entry.model_dump(mode="json") for entry in entries if entry.kind == "question"]
        decisions = []
        for record in journal.read():
            if not decision_without_why(record):
                continue
            stamp = parse_timestamp(record.get("ts"))
            if cutoff is None or (stamp is not None and stamp > cutoff):
                decisions.append(record)
        snapshot = {"ts": ts, "promises": promises, "questions": questions, "decisions": decisions}
        _replace_json(path, json.dumps(snapshot, indent=2))
    finally:
        os.close(directory)
    return f"{len(promises)} promises, {len(questions)} owner questions, {len(decisions)} unexplained decisions"


def outcome(
    record: Mapping[str, Any],
    events: Iterable[Mapping[str, Any]],
    decisions: Iterable[Mapping[str, Any]],
) -> str:
    """Return the first outcome after capture, regardless of the event's run."""
    captured = parse_timestamp(record.get("ts"))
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


def candidates(decisions: list[dict[str, Any]], events: list[dict[str, Any]], min_count: int) -> list[dict[str, Any]]:
    """Summarize recurring decision signatures and their observed outcomes."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for decision in decisions:
        sig = decision.get("signature")
        if isinstance(sig, str) and sig:
            groups[sig].append(decision)

    rows: list[dict[str, Any]] = []
    for sig, group in groups.items():
        count = len(group)
        if count < min_count:
            continue
        outcomes = Counter(outcome(decision, events, decisions) for decision in group)
        landed = outcomes["landed"]
        resolved = count - outcomes["pending"] - outcomes["superseded"]
        _, latest = max(
            (
                (stamp, decision)
                for decision in reversed(group)
                if (stamp := parse_timestamp(decision.get("ts"))) is not None
            ),
            key=lambda entry: entry[0],
            default=(None, {}),
        )
        rows.append(
            {
                "signature": sig,
                "count": count,
                "landed": landed,
                "resolved": resolved,
                "landed_ratio": landed / resolved if resolved else None,
                "latest_why": latest.get("why"),
                "latest_guidance": latest.get("guidance"),
            }
        )

    return sorted(
        rows,
        key=lambda row: (-row["count"], row["landed_ratio"] is None, -(row["landed_ratio"] or 0), row["signature"]),
    )


def attention_candidates(events: Iterable[Mapping[str, Any]], min_count: int) -> list[dict[str, Any]]:
    """Summarize recurring attention-event signatures, apart from decision outcomes."""
    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for event in events:
        if event.get("event") in ATTENTION_EVENTS:
            groups[signature(dict(event))].append(event)

    rows: list[dict[str, Any]] = []
    for sig, group in groups.items():
        if len(group) < min_count:
            continue
        # Later lines win ties; events without a timestamp never count as latest.
        _, latest = max(
            (
                (stamp, event)
                for event in reversed(group)
                if (stamp := parse_timestamp(event.get("ts"))) is not None
            ),
            key=lambda entry: entry[0],
            default=(None, {}),
        )
        rows.append(
            {
                "signature": sig,
                "count": len(group),
                "beads": len({bead for event in group if isinstance(bead := event.get("bead"), str)}),
                "latest_reason": latest.get("reason"),
            }
        )

    return sorted(rows, key=lambda row: (-row["count"], -row["beads"], row["signature"]))


def recall_for_event(event: dict[str, Any], journal: DecisionLog, events: EventLog) -> dict[str, Any] | None:
    """Find earlier decisions for the same signature from other beads and runs."""
    return recall_from_records(event, journal.read, events.read)


def recall_from_records(
    event: dict[str, Any],
    read_decisions: Callable[[], list[dict[str, Any]]],
    read_history: Callable[[], list[dict[str, Any]]],
) -> dict[str, Any] | None:
    if event.get("event") not in ATTENTION_EVENTS or (before := parse_timestamp(event.get("ts"))) is None:
        return None

    sig = signature(event)
    run = event.get("run")
    decisions = read_decisions()
    matches = [
        (stamp, decision)
        for decision in reversed(decisions)
        if decision.get("signature") == sig
        and isinstance(decision.get("bead"), str)
        and decision.get("bead") != event.get("bead")
        and (run is None or decision.get("run") != run)
        and (stamp := parse_timestamp(decision.get("ts"))) is not None
        and stamp < before
    ]
    if not matches:
        return None

    # Stable sorting keeps later journal entries first for equal timestamps.
    matches.sort(key=lambda entry: entry[0], reverse=True)
    history = read_history()
    return {
        "signature": sig,
        "count": len(matches),
        "decisions": [{**decision, "outcome": outcome(decision, history, decisions)} for _, decision in matches[:3]],
    }


def format_recall(past: dict[str, Any]) -> list[str]:
    lines = [f"  ↳ seen {past['count']}× before (sig={past['signature']})"]
    for decision in past["decisions"]:
        explanation = decision.get("why") or decision.get("guidance") or ""
        explanation = " ".join(str(explanation).split())
        lines.append(f"    {decision['ts'][:10]} {decision['bead']}: {explanation} → {decision['outcome']}")
    return lines
