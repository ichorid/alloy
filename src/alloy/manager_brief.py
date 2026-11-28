"""Read-only manager context for SessionStart."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from alloy.events import ATTENTION_EVENTS, EventLog, format_line, parse_timestamp
from alloy.manager_memory import (
    MANAGER_SNAPSHOT_FILE,
    MANAGER_STATE_FILE,
    DecisionLog,
    ManagerLedger,
    decision_without_why,
    format_manager_entry,
    format_recall,
    recall_from_records,
)
from alloy.models import LESSON_KEY_PREFIX, OPERATOR_KEY_PREFIX, ProjectMemory, utcnow

_MAX_LINES = 150
_MAX_MEMORY_ROWS = 20
_MAX_MEMORY_CHARS = 240
_CLOSING_LINES = [
    "Re-arm",
    "  Monitor: alloy events --follow --attention --recall",
    "  Health heartbeat: 7,37 * * * *",
    "  Grooming sweep: 23 */2 * * *",
    "Memory informs; the guard decides.",
]


def _section(heading: str, rows: list[str]) -> list[str]:
    return [heading, *rows] if rows else []


def _error_line(exc: Exception) -> str:
    return "  Error: " + " ".join(str(exc).split())


def _ledger_lines(root: Path) -> list[str]:
    try:
        entries = ManagerLedger(root / MANAGER_STATE_FILE).open_entries()
    except (OSError, ValueError) as exc:
        return ["Ledger", _error_line(exc)]

    lines = []
    for kind, heading in (("focus", "Focus"), ("promise", "Open promises"), ("question", "Open owner questions")):
        lines.extend(_section(heading, [f"  {format_manager_entry(entry)}" for entry in entries if entry.kind == kind]))
    return lines


def _attention_rows(root: Path, decisions: list[dict[str, Any]], now: datetime) -> list[str]:
    try:
        history = EventLog(root / "events.jsonl").read(strict=True)
    except (OSError, ValueError, RecursionError) as exc:
        return [_error_line(exc)]

    since = now - timedelta(hours=2)
    rows = []
    for event in history:
        stamp = parse_timestamp(event.get("ts"))
        if event["event"] in ATTENTION_EVENTS and stamp is not None and since <= stamp <= now:
            rows.append(format_line(event))
            past = recall_from_records(event, lambda: decisions, lambda: history)
            if past is not None:
                rows.extend(format_recall(past))
    return rows


def _decision_rows(decisions: list[dict[str, Any]], since: datetime, now: datetime) -> list[str]:
    rows = []
    for record in decisions:
        stamp = parse_timestamp(record.get("ts"))
        if stamp is not None and since <= stamp <= now and decision_without_why(record):
            rows.append(f"  {stamp.isoformat(timespec='seconds')} {record.get('bead', '')} {record.get('action', '')}")
    return rows


def _snapshot_rows(path: Path, since: datetime, now: datetime) -> list[str]:
    try:
        snapshot = json.loads(path.read_bytes())
        stamp = parse_timestamp(snapshot.get("ts")) if isinstance(snapshot, dict) else None
        if stamp is None:
            raise ValueError(f"invalid {path.name} timestamp")
        if not since <= stamp <= now:
            return []
        counts = []
        for key, label in (("promises", "promises"), ("questions", "owner questions"), ("decisions", "decisions")):
            entries = snapshot.get(key)
            if not isinstance(entries, list):
                raise ValueError(f"invalid {path.name} {key}")
            counts.append(f"{len(entries)} {label}")
    except FileNotFoundError:
        return []
    except (OSError, ValueError, RecursionError) as exc:
        return [_error_line(exc)]
    return [f"  {stamp.isoformat(timespec='seconds')}  " + ", ".join(counts)]


def _one_line(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _MAX_MEMORY_CHARS else text[: _MAX_MEMORY_CHARS - 3] + "..."


def manager_memory_rows(memories: dict[str, str]) -> list[str]:
    """The manager's own memory among ``memories`` (raw ``bd memories``):
    lessons of kind ``process`` and ``alloy:operator:*`` keys, which worker
    retrieval never offers (memory-lifecycle E2). One line each, by key,
    provenance stripped, at most ``_MAX_MEMORY_ROWS``."""
    from alloy.config import MemorySpec
    from alloy.memory_meta import lesson_metadata
    from alloy.memory_retrieval import manager_only

    memory = ProjectMemory.from_raw(memories, MemorySpec())
    meta = lesson_metadata(memory)
    rows = []
    for key in sorted(memory.entries):
        if not key.startswith((LESSON_KEY_PREFIX, OPERATOR_KEY_PREFIX)) or not manager_only(key, meta.get(key)):
            continue
        label = f"{key} (process)" if key.startswith(LESSON_KEY_PREFIX) else key
        rows.append(f"  {label}: {_one_line(memory.body_of(key))}")
    if len(rows) > _MAX_MEMORY_ROWS:
        rows = [*rows[:_MAX_MEMORY_ROWS], f"  {len(rows) - _MAX_MEMORY_ROWS} more not shown."]
    return rows


def _memory_rows(memories: Callable[[], dict[str, str]] | None) -> list[str]:
    if memories is None:
        return []
    try:
        return manager_memory_rows(memories())
    except Exception as exc:  # bd unavailable, locked or malformed: report, never fail the brief
        return [_error_line(exc)]


def render_manager_brief(root: Path, memories: Callable[[], dict[str, str]] | None = None) -> str:
    """The SessionStart brief for the state under ``root``. ``memories``
    reads the project memories (``bd memories``) for the manager-memory
    section; None leaves the section out."""
    now = utcnow()
    since = now - timedelta(hours=24)
    lines = _ledger_lines(root)
    try:
        decisions = DecisionLog(root / "manager-decisions.jsonl").read(strict=True)
    except (OSError, ValueError, RecursionError) as exc:
        decisions, unexplained = [], [_error_line(exc)]
    else:
        unexplained = _decision_rows(decisions, since, now)

    lines.extend(_section("Attention events", _attention_rows(root, decisions, now)))
    lines.extend(_section("Decisions without --why", unexplained))
    lines.extend(_section("Latest pre-compact snapshot", _snapshot_rows(root / MANAGER_SNAPSHOT_FILE, since, now)))
    lines.extend(_section("Manager memory", _memory_rows(memories)))

    # User-provided text can contain line breaks. Count the rendered lines.
    lines = "\n".join(lines).splitlines()
    available = _MAX_LINES - len(_CLOSING_LINES)
    if len(lines) > available:
        kept = available - 1  # Reserve a line for the notice.
        lines = [*lines[:kept], f"{len(lines) - kept} lines dropped."]
    return "\n".join([*lines, *_CLOSING_LINES])
