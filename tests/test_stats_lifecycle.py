"""Scheduler lifecycle statistics: starts, stops with their reason, crashes,
and what the scheduler was waiting on while it dispatched nothing."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from alloy import cli
from alloy.engine import Engine
from alloy.lifecycle import (
    EV_CRASH,
    EV_START,
    EV_STOP_REQUESTED,
    HEARTBEAT_KEY,
    LifecycleRecorder,
    hold_kind,
    record_event,
)
from alloy.scheduler import Scheduler
from alloy.store import Store


def _events(store: Store) -> list[dict]:
    with store.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM scheduler_events ORDER BY id")]


def _idle(store: Store) -> list[dict]:
    with store.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM scheduler_idle ORDER BY id")]


@pytest.fixture
def scheduler(beads_project, alloy_home):
    return Scheduler(engine=Engine.open(beads_project, alloy_home), poll_seconds=0.01, once=True)


async def test_serve_records_its_start_and_stop(scheduler):
    scheduler.start_reason = "deploy stats branch"
    await scheduler.serve()

    events = _events(scheduler.engine.store)
    assert [e["event"] for e in events] == ["start", "stop"]
    start, stop = events
    assert start["reason"] == "deploy stats branch" and start["pid"] == os.getpid()
    assert json.loads(start["detail_json"])["once"] is True
    assert stop["reason"] == "once" and stop["source"] == "live"


async def test_a_stop_request_with_why_is_the_stop_reason(scheduler, monkeypatch):
    scheduler.once = False
    store = scheduler.engine.store

    async def tick():
        record_event(
            store, EV_STOP_REQUESTED, reason="deploy", pid=os.getpid(), who="manager@me", detail={"now": False}
        )
        scheduler._on_stop_signal(15)
        return False

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(scheduler, "tick", tick)
    monkeypatch.setattr(scheduler, "_sleep", no_sleep)
    await scheduler.serve()

    events = _events(store)
    assert [e["event"] for e in events] == ["start", "stop-requested", "signal", "stop"]
    stop = events[-1]
    detail = json.loads(stop["detail_json"])
    assert stop["reason"] == "deploy"
    assert detail["trigger"] == "alloy stop" and detail["requested_by"] == "manager@me"
    assert detail["signals"] == ["SIGTERM"]


async def test_a_signal_without_a_request_is_an_unknown_stop(scheduler, monkeypatch):
    scheduler.once = False

    async def tick():
        scheduler._on_stop_signal(2)
        return False

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(scheduler, "tick", tick)
    monkeypatch.setattr(scheduler, "_sleep", no_sleep)
    await scheduler.serve()

    stop = _events(scheduler.engine.store)[-1]
    assert stop["event"] == "stop" and stop["reason"] == "unknown"
    assert json.loads(stop["detail_json"])["trigger"] == "signal SIGINT"


async def test_a_crash_inside_serve_is_the_stop_reason(scheduler, monkeypatch):
    scheduler.once = False

    async def tick():
        raise RuntimeError("boom")

    monkeypatch.setattr(scheduler, "tick", tick)
    with pytest.raises(RuntimeError):
        await scheduler.serve()

    stop = _events(scheduler.engine.store)[-1]
    assert stop["event"] == "stop" and stop["reason"] == "crash: RuntimeError: boom"


async def test_idle_ticks_are_attributed_and_written_only_on_change(scheduler, monkeypatch):
    scheduler.once = False
    ticks = iter(
        [
            ("no-ready-work", None),
            ("no-ready-work", None),
            ("hold", ("tentura-1", "run abc waits for a human; `alloy resume tentura-1 -m ...`")),
            ("hold", ("tentura-1", "run abc waits for a human; `alloy resume tentura-1 -m ...`")),
            ("started", None),
            ("slot-busy", None),
        ]
    )

    async def tick():
        try:
            why, hold = next(ticks)
        except StopIteration:
            scheduler._stopping = True
            return False
        if why == "started":
            return True
        scheduler._idle_why = why
        scheduler._hold = hold
        return False

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(scheduler, "tick", tick)
    monkeypatch.setattr(scheduler, "_sleep", no_sleep)
    await scheduler.serve()

    rows = _idle(scheduler.engine.store)
    assert [(r["kind"], r["hold_kind"], r["holder"]) for r in rows] == [
        ("idle", "no-ready-work", None),
        ("hold", "waiting-human", "tentura-1"),
        ("idle", "slot-busy", None),
        ("idle", "no-ready-work", None),
    ]
    assert all(r["ended_at"] is not None and r["ended_at"] >= r["started_at"] for r in rows)


async def test_a_bd_failure_is_recorded_as_bd_unavailable(scheduler, monkeypatch):
    from alloy import beads as bd

    scheduler.once = False
    calls = []

    async def tick():
        calls.append(1)
        if len(calls) == 1:
            raise bd.BeadsError("bd timed out")
        scheduler._stopping = True
        return True

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(scheduler, "tick", tick)
    monkeypatch.setattr(scheduler, "_sleep", no_sleep)
    await scheduler.serve()

    [row] = _idle(scheduler.engine.store)
    assert (row["kind"], row["hold_kind"], row["reason"]) == ("idle", "bd-unavailable", "bd timed out")


def test_a_start_after_a_session_without_stop_records_a_crash(tmp_path):
    store = Store(tmp_path / "alloy.db")
    clock = [datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)]
    dead = LifecycleRecorder(store=store, repo="/r", clock=lambda: clock[0], pid=999_999_991)
    dead.started(reason="first")
    clock[0] += timedelta(minutes=7)
    dead.heartbeat(force=True)
    dead.note(("hold", "review-ready", "b-1", "review-ready; ..."))
    # ... killed here: no stop row, the hold interval stays open.
    clock[0] += timedelta(hours=2)
    live = LifecycleRecorder(store=store, repo="/r", clock=lambda: clock[0], pid=999_999_992)
    live.started(reason=None)

    events = _events(store)
    assert [e["event"] for e in events] == [EV_START, EV_CRASH, EV_START]
    crash = events[1]
    assert crash["pid"] == 999_999_991
    assert crash["at"] == "2026-12-01T10:07:00+00:00"  # the last heartbeat
    assert events[2]["reason"] == "unknown"
    [hold] = _idle(store)
    assert hold["ended_at"] == "2026-12-01T10:07:00+00:00" and hold["estimated"] == 1
    with store.connect() as conn:
        beat = json.loads(
            conn.execute("SELECT value FROM scheduler_meta WHERE key = ?", (HEARTBEAT_KEY,)).fetchone()[0]
        )
    assert beat["pid"] == 999_999_992


def test_a_clean_stop_is_not_a_crash(tmp_path):
    store = Store(tmp_path / "alloy.db")
    first = LifecycleRecorder(store=store, repo="/r", pid=999_999_993)
    first.started(reason=None)
    first.stopped()
    LifecycleRecorder(store=store, repo="/r", pid=999_999_994).started(reason=None)
    assert [e["event"] for e in _events(store)] == ["start", "stop", "start"]


def test_a_session_from_before_the_table_without_end_is_a_crash(tmp_path):
    store = Store(tmp_path / "alloy.db")
    LifecycleRecorder(store=store, repo="/r", pid=999_999_995).started(
        reason=None, previous_session={"pid": 4242, "started_at": "2026-12-01T09:00:00+00:00", "ended_at": None}
    )
    crash = _events(store)[0]
    assert crash["event"] == EV_CRASH and crash["pid"] == 4242


@pytest.mark.parametrize(
    ("holder", "why", "kind"),
    [
        ("primary-checkout", "primary checkout x has uncommitted tracked changes", "dirty-checkout"),
        ("b-1", "run is live (run r, pid 1, stage verify)", "live-run"),
        ("b-1", "run r waits for a human; `alloy resume b-1 -m ...`", "waiting-human"),
        ("b-1", "run r is marked running but its process is gone; ...", "orphan-run"),
        ("b-1", "review-ready, waiting on land-repair bug b-2 (open)", "land-repair"),
        ("b-1", "review-ready; a human must close or reopen b-1", "review-ready"),
        ("b-1", "escalated to a heavier recipe; its edits are in the checkout", "escalation-leftover"),
        ("b-1", "something new", "other"),
    ],
)
def test_holds_are_classified(holder, why, kind):
    assert hold_kind(holder, why) == kind


# -- CLI ----------------------------------------------------------------------------


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / ".alloy"
    path.mkdir()
    Store(path / "alloy.db")
    (path / "scheduler.pid").write_text(str(os.getpid()), encoding="utf-8")
    return path


def test_alloy_stop_why_records_the_request(root, monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "signal_stop", lambda pidfile, now=False: sent.append(now) or os.getpid())
    monkeypatch.setenv("ALLOY_AGENT", "manager")
    result = CliRunner().invoke(cli.app, ["stop", "--root", str(root), "--why", "deploy stats"])
    assert result.exit_code == 0, result.output
    assert sent == [False]
    [request] = _events(Store(root / "alloy.db"))
    assert request["event"] == EV_STOP_REQUESTED and request["reason"] == "deploy stats"
    assert request["pid"] == os.getpid() and request["actor"].startswith("manager@")


def test_alloy_stop_without_why_is_unknown_and_still_signals(root, monkeypatch):
    monkeypatch.setattr(cli, "signal_stop", lambda pidfile, now=False: os.getpid())
    result = CliRunner().invoke(cli.app, ["stop", "--root", str(root), "--now", "--json"])
    assert result.exit_code == 0, result.output
    [request] = _events(Store(root / "alloy.db"))
    assert request["reason"] == "unknown" and json.loads(request["detail_json"])["now"] is True


def test_alloy_stop_with_no_scheduler_records_nothing(root, monkeypatch):
    (root / "scheduler.pid").unlink()
    monkeypatch.setattr(cli, "signal_stop", lambda pidfile, now=False: None)
    result = CliRunner().invoke(cli.app, ["stop", "--root", str(root), "--why", "x"])
    assert result.exit_code == 0 and "not running" in result.output
    assert _events(Store(root / "alloy.db")) == []


def test_spawn_detached_passes_why_to_the_foreground_process(monkeypatch, tmp_path):
    import alloy.scheduler as scheduler_module

    seen = {}

    class FakePopen:
        def __init__(self, argv, **kwargs):
            seen["argv"] = argv
            self.pid = 123

    monkeypatch.setattr(scheduler_module.subprocess, "Popen", FakePopen)
    scheduler_module.spawn_detached(tmp_path, tmp_path / ".alloy", 15.0, why="after deploy")
    argv = seen["argv"]
    assert argv[argv.index("--why") + 1] == "after deploy"
