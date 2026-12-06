"""The restart-watchdog contract (scripts/alloy-scheduler@.service,
docs/downtime-analysis-2026-12.md): systemd restarts the scheduler only when it
dies unexpectedly. A clean stop exits 0, and a second scheduler on a root that
already has one exits EXIT_SCHEDULER_BUSY, which the unit never restarts."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from alloy.scheduler import EXIT_SCHEDULER_BUSY

REPO_ROOT = Path(__file__).resolve().parent.parent
UNIT = REPO_ROOT / "scripts" / "alloy-scheduler@.service"


def _unit() -> dict[str, list[str]]:
    keys: dict[str, list[str]] = {}
    for line in UNIT.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "[")) or "=" not in line:
            continue
        key, _, value = line.partition("=")
        keys.setdefault(key.strip(), []).append(value.strip())
    return keys


def test_the_unit_restarts_on_failure_only_and_never_on_the_busy_exit():
    unit = _unit()
    assert unit["Restart"] == ["on-failure"], "a clean exit 0 (alloy stop) must not be restarted"
    assert str(EXIT_SCHEDULER_BUSY) in unit["RestartPreventExitStatus"][0].split()
    [exec_start] = unit["ExecStart"]
    assert " start --foreground " in exec_start and "--repo %f" in exec_start
    assert unit["KillSignal"] == ["SIGTERM"], "SIGTERM is what `alloy stop` sends: finish the run, exit 0"
    assert unit["TimeoutStopSec"] == ["infinity"], "a stop must not SIGKILL a landing"
    assert int(unit["StartLimitBurst"][0]) >= 1 and int(unit["StartLimitIntervalSec"][0]) > 0
    assert unit["Slice"] == ["alloy.slice"]


def _start(beads_project: Path, alloy_home: Path) -> subprocess.Popen:
    env = {**os.environ, "ALLOY_HOME": str(alloy_home), "PYTHONPATH": str(REPO_ROOT / "src")}
    return subprocess.Popen(
        [sys.executable, "-m", "alloy.cli", "start", "--foreground", "--repo", str(beads_project), "--poll", "0.2"],
        cwd=str(beads_project),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _wait_for(predicate, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("timed out")


def test_a_clean_stop_exits_zero_and_a_second_scheduler_exits_busy(beads_project, alloy_home):
    pidfile = beads_project / ".alloy" / "scheduler.pid"
    first = _start(beads_project, alloy_home)
    try:
        _wait_for(lambda: pidfile.exists() and pidfile.read_text().strip() == str(first.pid))

        second = _start(beads_project, alloy_home)
        out, _ = second.communicate(timeout=60)
        assert second.returncode == EXIT_SCHEDULER_BUSY, out
        assert "already running" in out

        first.send_signal(signal.SIGTERM)  # what `alloy stop` sends
        first.communicate(timeout=60)
        assert first.returncode == 0, "a clean stop must exit 0, or the unit would restart it"
    finally:
        if first.poll() is None:
            first.kill()
            first.wait(timeout=10)
