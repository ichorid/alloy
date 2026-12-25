"""Verification is deterministic: Alloy runs the checks the verifier names, not an LLM."""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

from alloy.models import CheckRequest
from alloy.verify import detect_command, parse_counts, run_check, spent_check_count

PYTEST = f"{sys.executable} -m pytest -q"


async def run_suite(command, worktree, **kwargs):
    return await run_check(CheckRequest(command=command, kind="regression"), worktree, **kwargs)


# ---------------------------------------------------------------------------
# run_check / CheckRequest (alloy-21u.1)
# ---------------------------------------------------------------------------


async def test_run_check_reports_nonzero_exit_code(project, tmp_path):
    from alloy.models import CheckRequest
    from alloy.verify import run_check

    log_dir = tmp_path / "logs"
    result = await run_check(
        CheckRequest(command="sh -c 'exit 3'", kind="lint"),
        project,
        timeout_s=30.0,
        log_dir=log_dir,
    )

    assert result.exit_code == 3
    assert not result.ok
    assert result.runnable
    assert result.log_path is not None
    log_name = Path(result.log_path).name
    assert log_name.startswith("check-")
    assert Path(result.log_path).read_text(encoding="utf-8").splitlines()[0] == "$ sh -c 'exit 3'"


async def test_run_check_command_not_found_is_not_runnable(project, tmp_path):
    from alloy.models import CheckRequest
    from alloy.verify import run_check

    result = await run_check(
        CheckRequest(command="definitely-not-installed-xyz-abc"),
        project,
        timeout_s=30.0,
        log_dir=tmp_path / "logs",
    )

    assert result.exit_code == 127
    assert not result.runnable
    assert result.headline() == "command not found"


async def test_run_check_times_out_instead_of_blocking(project, tmp_path):
    from alloy.models import CheckRequest
    from alloy.verify import run_check

    result = await run_check(
        CheckRequest(command=f"{sys.executable} -c 'import time; time.sleep(30)'"),
        project,
        timeout_s=1.0,
        log_dir=tmp_path / "logs",
    )

    assert result.timed_out
    assert not result.runnable


async def test_failing_suite_is_reported_with_its_exit_code(project, tmp_path):
    (project / "tests" / "test_x.py").write_text("def test_x():\n    assert False\n")
    report = await run_suite(PYTEST, project, log_dir=tmp_path / "logs")

    assert not report.ok
    assert report.exit_code != 0
    assert report.failed == 1
    assert "assert False" in report.output_tail
    assert Path(report.log_path).exists()


async def test_passing_suite_is_reported_as_ok(project, tmp_path):
    (project / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n")
    report = await run_suite(PYTEST, project, log_dir=tmp_path / "logs")

    assert report.ok
    assert report.passed == 1
    assert report.headline() == "1 passed, 0 failed"


async def test_a_hanging_suite_times_out_rather_than_blocking_the_run(project):
    report = await run_suite(f"{sys.executable} -c 'import time; time.sleep(30)'", project, timeout_s=1.0)
    assert report.timed_out
    assert not report.ok
    assert "timed out" in report.headline()


async def test_output_kept_in_state_is_bounded(project, tmp_path):
    (project / "tests" / "test_x.py").write_text("def test_x():\n    print('y' * 100000)\n    assert False\n")
    report = await run_suite(PYTEST, project, log_dir=tmp_path / "logs")

    assert len(report.output_tail) < 5000
    assert len(Path(report.log_path).read_text()) > 50_000  # the full output is on disk


def test_command_is_autodetected_from_project_layout(tmp_path):
    (tmp_path / "Cargo.toml").write_text("")
    assert detect_command(tmp_path) == "cargo test"

    node = tmp_path / "node"
    node.mkdir()
    (node / "package.json").write_text("{}")
    assert detect_command(node) == "npm test --silent"

    assert detect_command(tmp_path / "nothing") is None


def test_counts_are_parsed_from_the_common_runners():
    assert parse_counts("== 3 passed, 2 failed in 1.2s ==") == (3, 2)
    assert parse_counts("test result: FAILED. 7 passed; 1 failed") == (7, 1)
    assert parse_counts("Tests:       2 failed, 9 passed, 11 total") == (9, 2)
    assert parse_counts("nothing recognizable") == (None, None)


def test_xdist_style_pytest_output_is_parsed_from_the_final_summary():
    output = "bringing up nodes...\n........\n279 passed in 98.50s"
    passed, failed = parse_counts(output)
    assert passed == 279
    assert (failed or 0) == 0


def test_a_bare_python_is_repointed_at_an_interpreter_that_exists(monkeypatch):
    """Agents suggest `python -m pytest` on machines that only have python3."""
    import shutil

    from alloy.verify import normalize_command

    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *a, **k: None if name == "python" else real_which(name, *a, **k),
    )

    normalized = normalize_command("python -m pytest -q")

    assert not normalized.startswith("python ")
    assert normalized.endswith(" -m pytest -q")
    assert normalize_command("npm test") == "npm test"


def test_shell_expressions_are_left_to_the_shell(project):
    from alloy.verify import is_runnable

    assert is_runnable("cd sub && make test")
    assert not is_runnable("definitely-not-installed")


# ---------------------------------------------------------------------------
# phantom test paths: an unquoted multi-word argument, not a real failure
# ---------------------------------------------------------------------------

# Captured from `dart test test/slug_test.dart --plain-name=slug keeps dashes`
# (package:test, the runner under `flutter test` too).
DART_ALL_PHANTOM = """00:00 +0: loading test/slug_test.dart
00:00 +0 -1: loading keeps [E]
  Failed to load "keeps": Does not exist.
00:00 +0 -2: loading dashes [E]
  Failed to load "dashes": Does not exist.
00:00 +0 -2: test/slug_test.dart: slug keeps dashes
00:00 +1 -2: Some tests failed.
"""

# `--plain-name=other keeps`: one phantom path *and* a real assertion failure.
DART_PHANTOM_AND_REAL = """00:00 +0: loading test/slug_test.dart
00:00 +0 -1: loading keeps [E]
  Failed to load "keeps": Does not exist.
00:00 +0 -1: test/slug_test.dart: other
00:00 +0 -2: test/slug_test.dart: other [E]
  Expected: <2>
    Actual: <1>
00:00 +0 -2: Some tests failed.
"""


def test_phantom_paths_only_when_every_failure_is_a_missing_test_path():
    from alloy.verify import phantom_paths

    assert phantom_paths(DART_ALL_PHANTOM) == ["keeps", "dashes"]
    # A real failure alongside must never be relabelled as a malformed command.
    assert phantom_paths(DART_PHANTOM_AND_REAL) == []
    # Without the runner's failure count there is no proof nothing else failed.
    assert phantom_paths('Failed to load "keeps": Does not exist.\n') == []
    assert phantom_paths("00:01 +3 -1: Some tests failed.\n") == []


async def test_a_phantom_only_failure_stays_red_but_says_the_command_is_malformed(project, tmp_path):
    from alloy.recipes.shared_verification import _is_red

    output = tmp_path / "dart.out"
    output.write_text(DART_ALL_PHANTOM, encoding="utf-8")
    result = await run_check(CheckRequest(command=f"cat {output}; exit 1", kind="targeted"), project, timeout_s=30.0)

    assert result.phantom_paths == ["keeps", "dashes"]
    assert result.runnable and not result.ok
    assert _is_red(result.model_dump(mode="json"))  # no evidence anything passed
    assert result.headline().startswith("likely malformed command")
    assert '"keeps", "dashes"' in result.headline()
    assert "--plain-name" in result.headline()


async def test_a_real_failure_next_to_a_phantom_path_keeps_its_plain_headline(project, tmp_path):
    output = tmp_path / "dart.out"
    output.write_text(DART_PHANTOM_AND_REAL, encoding="utf-8")
    result = await run_check(CheckRequest(command=f"cat {output}; exit 1", kind="targeted"), project, timeout_s=30.0)

    assert result.phantom_paths == []
    assert result.headline() == "exit 1"


async def test_rejected_test_path_does_not_spend_a_check(project):
    headline = "malformed command: test path not found: test/missing.dart"
    malformed = await run_suite(f"printf '%s\n' '{headline}' >&2; exit 2", project)
    other_failure = await run_suite("sh -c 'exit 2'", project)

    assert malformed.exit_code == 2 and not malformed.runnable
    assert headline in malformed.headline()
    assert other_failure.runnable
    assert spent_check_count([malformed, other_failure]) == 1
    assert spent_check_count([malformed.model_dump(), other_failure.model_dump()]) == 1


async def test_run_check_streams_output_to_a_partial_log_then_replaces_it(tmp_path):
    seen: list[str] = []

    async def watch() -> None:
        for _ in range(100):
            seen.extend(p.name for p in tmp_path.glob("check-*.log.partial") if "first" in p.read_text())
            if seen:
                return
            await asyncio.sleep(0.05)

    request = CheckRequest(command="echo first; sleep 1; echo second", purpose="p", kind="regression")
    watcher = asyncio.create_task(watch())
    result = await run_check(request, tmp_path, log_dir=tmp_path, index=0)
    await watcher
    assert seen, "no .partial log existed while the command was running"
    assert result.exit_code == 0
    assert list(tmp_path.glob("check-*.log.partial")) == []
    (final,) = tmp_path.glob("check-0-regression-*.log")
    assert "first" in final.read_text() and "second" in final.read_text()


async def test_run_check_keeps_output_printed_before_a_timeout(project, tmp_path):
    """A timed-out check still logs what it printed (alloy: tentura-1l60)."""
    log_dir = tmp_path / "logs"
    command = f"{sys.executable} -u -c 'import time; print(\"stalled-\" + \"test-name\", flush=True); time.sleep(30)'"
    result = await run_check(CheckRequest(command=command, kind="regression"), project, timeout_s=2.0, log_dir=log_dir)

    assert result.timed_out
    assert "stalled-test-name" in Path(result.log_path).read_text()


QUEUED = r"queued behind another test run on .*; waited (\d+)s"


async def test_time_in_the_test_queue_does_not_count_against_the_timeout(project, tmp_path):
    """Six of eight gate timeouts in two weeks were 13-14 of 15 minutes spent
    waiting for another run (tentura-g1sp1.14, uwhjt, rtzok, ...)."""
    waiting = "[test-cleanup] queued behind another test run on cpu lock (pid 1); waited {}s"
    script = f"echo '{waiting.format(0)}'; echo '{waiting.format(60)}'; sleep 2; echo ran"
    request = CheckRequest(command=script, kind="regression")

    stopped = await run_check(request, project, timeout_s=1.0, log_dir=tmp_path)
    assert stopped.timed_out
    finished = await run_check(request, project, timeout_s=1.0, log_dir=tmp_path, queue_wait=re.compile(QUEUED))
    assert finished.ok


async def test_a_check_is_still_stopped_once_its_own_time_is_spent(project, tmp_path):
    waiting = "queued behind another test run on cpu lock (pid 1); waited 1s"
    request = CheckRequest(command=f"echo '{waiting}'; sleep 30", kind="regression")
    result = await run_check(request, project, timeout_s=1.0, log_dir=tmp_path, queue_wait=re.compile(QUEUED))
    assert result.timed_out and result.duration_s < 10


def test_queue_wait_adds_up_separate_waits_and_split_lines():
    from alloy.verify import QueueWait

    queue = QueueWait(re.compile(QUEUED))
    line = b"queued behind another test run on cpu lock (x); waited %ds\n"
    queue.feed(line % 0 + line % 60 + (line % 120)[:-9])
    assert queue.seconds == 60
    queue.feed((line % 120)[-9:])
    assert queue.seconds == 120
    queue.feed(b"01:00 +1: a test\n" + line % 0 + line % 60)
    assert queue.seconds == 180
