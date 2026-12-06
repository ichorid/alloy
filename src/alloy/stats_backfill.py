"""`alloy stats backfill`: best-effort statistics for history recorded before
the statistics tables existed (docs/stats.md).

Every row written here has `source='backfill'` and `estimated=1`, and a rerun
first deletes the earlier backfill rows it would write again, so it is
idempotent and never touches a live row:

- check_runs, from `logs/<run>/check-<n>-<kind>-<start ms>.log`: start from
  the file name, end from the file's mtime (the final log is written once,
  when the check ends), command/exit/cached from its header. Stage and
  iteration are inferred from the agent call that preceded the check; the
  tree fingerprint is estimated as "same run, same last writer call" (a
  tests/implement call is what changes the tree); the change area comes
  from the run's commit range. Runs that already have live rows are skipped.
- scheduler_events / scheduler_idle, from scheduler.log (times of day only:
  dates are anchored on "run <id> started" lines, whose start time the run
  table knows). Only history before the first live `start` row is written.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from alloy.check_stats import (
    OUTCOME_CACHED,
    OUTCOME_FAIL,
    OUTCOME_PASS,
    OUTCOME_TIMEOUT,
    STAGE_BASELINE,
    STAGE_GATE,
    STAGE_KNOWN_RED,
    STAGE_LOOP,
    STAGE_VERIFIER,
    classify_area,
    classify_command,
    committed_paths,
    insert_check_rows,
)
from alloy.lifecycle import (
    EV_CRASH,
    EV_START,
    EV_STOP,
    EV_STOP_REQUESTED,
    IDLE_HOLD,
    hold_kind,
)
from alloy.paths import AlloyPaths
from alloy.store import Store

log = logging.getLogger("alloy.stats_backfill")

_CHECK_NAME = re.compile(r"^check-(\d+)-(.+)-(\d{10,})\.log$")
_KNOWN_RED_PURPOSES = ("rerun on the base commit", "base setup", "isolated rerun of failing tests", "still red")
_WRITER_ROLES = ("tests", "implement")


# -- check_runs -----------------------------------------------------------------


def _header(path: Path) -> dict[str, str]:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            lines = [handle.readline() for _ in range(7)]
    except OSError:
        return {}
    header: dict[str, str] = {}
    if lines and lines[0].startswith("$ "):
        header["command"] = lines[0][2:].rstrip("\n")
    for line in lines[1:]:
        line = line.rstrip("\n")
        if not line:
            break
        key, sep, value = line.partition("=")
        if sep:
            header[key] = value
    return header


def _stage(header: dict[str, str], previous: dict[str, Any] | None) -> str:
    purpose = header.get("purpose", "")
    if any(text in purpose for text in _KNOWN_RED_PURPOSES):
        return STAGE_KNOWN_RED
    if purpose == "landing gate":
        return STAGE_GATE
    role = (previous or {}).get("role")
    if role in ("judge", "acceptance") and header.get("kind") == "regression":
        return STAGE_GATE
    if role in ("tests", "tests_review"):
        return STAGE_BASELINE
    if role == "verifier":
        return STAGE_VERIFIER
    return STAGE_LOOP


def _outcome(header: dict[str, str]) -> tuple[str, int | None]:
    raw = header.get("exit", "")
    exit_code = int(raw) if raw.lstrip("-").isdigit() else None
    if header.get("cached") == "true":
        return OUTCOME_CACHED, exit_code
    if exit_code == -1:
        return OUTCOME_TIMEOUT, exit_code
    return (OUTCOME_PASS if exit_code == 0 else OUTCOME_FAIL), exit_code


_END_STAMPED_S = 2.0
"""A log whose mtime is this close to the time in its name was named when the
check ended (before the streaming .log.partial, alloy 224b920): its start is
estimated as the end of whatever ran before it."""


def _log_entries(log_dir: Path) -> list[tuple[datetime, datetime, Path, dict[str, str], str]]:
    """(name time, mtime, path, header, kind tag) per check log, in name order."""
    entries = []
    for path in log_dir.glob("check-*.log"):
        match = _CHECK_NAME.match(path.name)
        if not match:
            continue
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        header = _header(path)
        if "command" not in header:
            continue
        named = datetime.fromtimestamp(int(match.group(3)) / 1000.0, tz=timezone.utc)
        entries.append((named, mtime, path, header, match.group(2)))
    entries.sort(key=lambda entry: (entry[0], entry[2].name))
    return entries


def _span(
    named: datetime, mtime: datetime, cached: bool, floor: datetime, call_ends: list[datetime]
) -> tuple[datetime, datetime]:
    """(start, end) of one check from its log's name time and mtime."""
    if cached:
        return named, named
    if (mtime - named).total_seconds() >= _END_STAMPED_S:
        return named, mtime
    start = max([floor, *(end for end in call_ends if end <= named)])
    return min(start, named), named


def check_rows_for_run(run: dict[str, Any], calls: list[dict[str, Any]], area: str | None) -> list[dict[str, Any]]:
    log_dir = Path(run.get("log_dir") or "")
    if not run.get("log_dir") or not log_dir.is_dir():
        return []
    ordered = sorted(calls, key=lambda c: c.get("started_at") or "")
    call_ends = sorted(e for e in (_aware(c.get("ended_at")) for c in ordered) if e is not None)
    floor = _aware(run.get("started_at")) or datetime.fromtimestamp(0, tz=timezone.utc)
    rows = []
    for named, mtime, path, header, tag in _log_entries(log_dir):
        outcome, exit_code = _outcome(header)
        started, ended = _span(named, mtime, outcome == OUTCOME_CACHED, floor, call_ends)
        if outcome != OUTCOME_CACHED:
            floor = max(floor, ended)
        stamp = started.isoformat()
        previous = None
        writer = None
        for call in ordered:
            if (call.get("started_at") or "") > stamp:
                break
            previous = call
            if call.get("role") in _WRITER_ROLES:
                writer = call
        epoch = f"{run['run_id']}:{(writer or {}).get('id', 'start')}"
        command = header["command"]
        rows.append(
            {
                "run_id": run["run_id"],
                "bead_id": run.get("bead_id"),
                "iteration": (previous or {}).get("iteration"),
                "stage": _stage(header, previous),
                "run_stage": None,
                "origin": None,
                "command": command,
                "purpose": header.get("purpose"),
                "request_kind": header.get("kind") or tag,
                "kind": classify_command(command),
                "area": area,
                "required": None,
                "started_at": stamp,
                "ended_at": ended.isoformat(),
                "duration_ms": int(max(0.0, (ended - started).total_seconds()) * 1000),
                "exit_code": exit_code,
                "timed_out": int(outcome == OUTCOME_TIMEOUT),
                "outcome": outcome,
                "passed": None,
                "failed": None,
                "fingerprint": "est:" + hashlib.sha256(epoch.encode()).hexdigest()[:24],
                "fingerprint_after": None,
                "log_path": str(path),
                "source": "backfill",
                "estimated": 1,
            }
        )
    return rows


def _aware(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)


def backfill_checks(store: Store, repo: Path, since: datetime | None, dry_run: bool) -> dict[str, int]:
    summary = {"check_runs_written": 0, "runs_scanned": 0, "runs_skipped_live": 0}
    with store.connect() as conn:
        where, params = ("WHERE started_at >= ?", (since.isoformat(),)) if since else ("", ())
        runs = [dict(r) for r in conn.execute(f"SELECT * FROM runs {where} ORDER BY started_at", params)]
        live = {r[0] for r in conn.execute("SELECT DISTINCT run_id FROM check_runs WHERE source = 'live'")}
    areas: dict[tuple[str, str], str | None] = {}
    for run in runs:
        summary["runs_scanned"] += 1
        if run["run_id"] in live:
            summary["runs_skipped_live"] += 1
            continue
        with store.connect() as conn:
            calls = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, role, iteration, started_at, ended_at FROM agent_calls WHERE run_id = ?",
                    (run["run_id"],),
                )
            ]
        key = (run.get("base_commit") or "", run.get("committed_sha") or "")
        if key not in areas:
            paths = committed_paths(run.get("repo") or repo, *key)
            areas[key] = classify_area(paths) if paths is not None else None
        rows = check_rows_for_run(run, calls, areas[key])
        summary["check_runs_written"] += len(rows)
        if dry_run:
            continue
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM check_runs WHERE run_id = ? AND source = 'backfill'", (run["run_id"],))
            insert_check_rows(conn, rows)
    return summary


# -- scheduler.log ----------------------------------------------------------------

_LINE = re.compile(r"^(\d\d):(\d\d):(\d\d) (INFO|WARNING|ERROR|DEBUG|CRITICAL)\s+(\S+?): (.*)$")
_RUN_STARTED = re.compile(r": run ([0-9a-f]{32}) started \(")
_UP = re.compile(r"^scheduler up \(pid (\d+)")
_HELD = re.compile(r"^dispatch held by (\S+): (.*)$")
_HOLD_ENDS = re.compile(r"^(?:picked |recovering |resuming )| started \(|^scheduler (?:down|up)")


@dataclass
class LogLine:
    index: int
    seconds: int
    offset: int
    logger: str
    message: str
    at: datetime | None = None


def _scan(text: str) -> list[LogLine]:
    lines: list[LogLine] = []
    offset = 0
    previous = None
    for index, raw in enumerate(text.splitlines()):
        match = _LINE.match(raw)
        if not match:
            continue
        seconds = int(match.group(1)) * 3600 + int(match.group(2)) * 60 + int(match.group(3))
        if previous is not None and seconds < previous - 600:
            offset += 1  # crossed midnight
        previous = seconds
        lines.append(LogLine(index, seconds, offset, match.group(5), match.group(6)))
    return lines


def _anchors(lines: list[LogLine], run_starts: dict[str, datetime]) -> list[tuple[int, date]]:
    """(line position, local date) of each "run <id> started" line whose
    run start time (from the run table) matches its time of day."""
    anchors = []
    for position, line in enumerate(lines):
        found = _RUN_STARTED.search(": " + line.message) if "started (" in line.message else None
        if not found or found.group(1) not in run_starts:
            continue
        local = run_starts[found.group(1)].astimezone()
        if abs((local.hour * 3600 + local.minute * 60 + local.second) - line.seconds) < 900:
            anchors.append((position, local.date()))
    return anchors


def _bases(lines: list[LogLine], anchors: list[tuple[int, date]]) -> list[date]:
    """Per line, the date its day offset counts from. Between two anchors that
    disagree (a gap of a day or more without a midnight line), the switch is
    put at the largest jump in clock time."""

    def base(position: int, day: date) -> date:
        return day - timedelta(days=lines[position].offset)

    def clock(i: int) -> int:
        return lines[i].offset * 86400 + lines[i].seconds

    bases = [base(*anchors[0])] * len(lines)
    for (p, p_day), (f, f_day) in zip(anchors, anchors[1:]):
        bp, bf = base(p, p_day), base(f, f_day)
        split = f + 1 if bp == bf else max(range(p + 1, f + 1), key=lambda i: clock(i) - clock(i - 1))
        for i in range(p, f + 1):
            bases[i] = bp if i < split else bf
    last = anchors[-1]
    for i in range(last[0], len(lines)):
        bases[i] = base(*last)
    return bases


def parse_log(text: str, run_starts: dict[str, datetime], *, fallback_end: datetime) -> list[LogLine]:
    """Timestamped lines with absolute (UTC) times; see the module doc."""
    lines = _scan(text)
    if not lines:
        return []
    anchors = _anchors(lines, run_starts) or [(len(lines) - 1, fallback_end.astimezone().date())]
    for line, day in zip(lines, _bases(lines, anchors)):
        naive = datetime.combine(day + timedelta(days=line.offset), time()) + timedelta(seconds=line.seconds)
        line.at = naive.astimezone().astimezone(timezone.utc)
    return lines


class _Replay:
    """Rebuilds lifecycle rows from parsed log lines (see `lifecycle_from_log`)."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.idle: list[dict] = []
        self.pid: int | None = None
        self.open = False
        self.stop_requested = False
        self.last_at: datetime | None = None
        self.hold: dict | None = None

    def close_hold(self, at: datetime) -> None:
        if self.hold is not None:
            self.hold["ended_at"] = max(at, datetime.fromisoformat(self.hold["started_at"])).isoformat()
            self.idle.append(self.hold)
            self.hold = None

    def event(self, name: str, at: datetime, reason: str, detail: dict | None = None, pid: int | None = None) -> None:
        self.events.append(
            {
                "at": at.isoformat(),
                "event": name,
                "pid": self.pid if pid is None else pid,
                "reason": reason,
                "actor": None,
                "detail_json": json.dumps(detail) if detail else None,
            }
        )

    def scheduler_line(self, at: datetime, message: str) -> None:
        up = _UP.match(message)
        if up:
            self.close_hold(self.last_at or at)
            if self.open:
                self.event(EV_CRASH, self.last_at or at, "no 'scheduler down' line before the next start")
            self.pid, self.open, self.stop_requested = int(up.group(1)), True, False
            self.event(EV_START, at, "unknown")
        elif message.startswith("stop requested"):
            self.stop_requested = True
            self.event(EV_STOP_REQUESTED, at, "unknown", {"line": message[:120]})
        elif message.startswith("scheduler down"):
            self.close_hold(at)
            self.event(EV_STOP, at, "unknown", {"trigger": "stop requested" if self.stop_requested else "unknown"})
            self.open = False
        elif held := _HELD.match(message):
            self.hold_line(at, held.group(1), held.group(2))
        elif self.hold is not None and _HOLD_ENDS.search(message):
            self.close_hold(at)

    def hold_line(self, at: datetime, holder: str, why: str) -> None:
        if self.hold is not None and self.hold["holder"] == holder:
            return
        self.close_hold(at)
        self.hold = {
            "pid": self.pid,
            "kind": IDLE_HOLD,
            "hold_kind": hold_kind(holder, why),
            "holder": holder,
            "reason": why[:500],
            "started_at": at.isoformat(),
        }


def lifecycle_from_log(lines: list[LogLine]) -> tuple[list[dict], list[dict]]:
    """(scheduler_events rows, scheduler_idle rows) reconstructed from the log."""
    replay = _Replay()
    for line in lines:
        assert line.at is not None
        if line.logger == "alloy.scheduler":
            replay.scheduler_line(line.at, line.message)
        elif replay.hold is not None and _HOLD_ENDS.search(line.message):
            replay.close_hold(line.at)
        replay.last_at = line.at
    if replay.last_at is not None:
        replay.close_hold(replay.last_at)
    return replay.events, replay.idle


def _before_live(at: str, since: datetime | None, first_live: str | None) -> bool:
    """In the window and before the first live `start`. Compared as times, at
    whole seconds: a log line has whole seconds and the live row a fraction,
    so the log's own line for that first live start (same second) is not
    history and must not be written a second time."""
    moment = datetime.fromisoformat(at)
    if since is not None and moment < since:
        return False
    if first_live is None:
        return True
    return moment < datetime.fromisoformat(first_live).replace(microsecond=0)


def backfill_lifecycle(store: Store, paths: AlloyPaths, since: datetime | None, dry_run: bool) -> dict[str, int]:
    summary = {"scheduler_events_written": 0, "scheduler_idle_written": 0}
    log_path = paths.scheduler_log
    if not log_path.exists():
        return summary
    with store.connect() as conn:
        run_starts = {}
        for run_id, started in conn.execute("SELECT run_id, started_at FROM runs"):
            try:
                run_starts[run_id] = datetime.fromisoformat(started)
            except (TypeError, ValueError):
                continue
        first_live = conn.execute(
            "SELECT MIN(at) FROM scheduler_events WHERE source = 'live' AND event = ?", (EV_START,)
        ).fetchone()[0]
    fallback_end = datetime.fromtimestamp(log_path.stat().st_mtime, tz=timezone.utc)
    lines = parse_log(log_path.read_text(encoding="utf-8", errors="replace"), run_starts, fallback_end=fallback_end)
    events, idle = lifecycle_from_log(lines)
    events = [e for e in events if _before_live(e["at"], since, first_live)]
    idle = [i for i in idle if _before_live(i["started_at"], since, first_live)]
    summary["scheduler_events_written"] = len(events)
    summary["scheduler_idle_written"] = len(idle)
    if dry_run:
        return summary
    repo = None
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM scheduler_events WHERE source = 'backfill'")
        conn.execute("DELETE FROM scheduler_idle WHERE source = 'backfill'")
        for e in events:
            conn.execute(
                "INSERT INTO scheduler_events (at, event, pid, repo, reason, actor, detail_json, source, estimated)"
                " VALUES (?,?,?,?,?,?,?, 'backfill', 1)",
                (e["at"], e["event"], e["pid"], repo, e["reason"], e["actor"], e["detail_json"]),
            )
        for i in idle:
            conn.execute(
                "INSERT INTO scheduler_idle (pid, repo, kind, hold_kind, holder, reason, started_at, ended_at,"
                " source, estimated) VALUES (?,?,?,?,?,?,?,?, 'backfill', 1)",
                (i["pid"], repo, i["kind"], i["hold_kind"], i["holder"], i["reason"], i["started_at"], i["ended_at"]),
            )
    return summary


def backfill(paths: AlloyPaths, *, repo: Path, since: datetime | None = None, dry_run: bool = False) -> dict[str, Any]:
    store = Store(paths.alloy_db)
    summary: dict[str, Any] = {"database": str(paths.alloy_db), "dry_run": dry_run}
    summary.update(backfill_checks(store, repo, since, dry_run))
    summary.update(backfill_lifecycle(store, paths, since, dry_run))
    if not dry_run:
        from alloy.call_outcomes import refresh_beads

        with store.connect() as conn:
            where, params = ("WHERE started_at >= ?", (since.isoformat(),)) if since else ("", ())
            beads = [r[0] for r in conn.execute(f"SELECT DISTINCT bead_id FROM runs {where}", params)]
        written = 0
        for start in range(0, len(beads), 50):
            written += refresh_beads(store, beads[start : start + 50])
        summary["agent_call_outcomes_written"] = written
    return summary
