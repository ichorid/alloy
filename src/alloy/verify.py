"""Deterministic verification.

Alloy runs the test command itself. An LLM is never asked to "run the tests and
tell me what happened" -- the exit code is the fact, and the agents only ever see
a summary of it.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shlex
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

from alloy.models import CheckRequest, CheckResult, VerifierAction, clip
from alloy.procs import terminate_process_tree
from alloy.runners.base import AGENT_ENV, agent_marker
from alloy.sandbox import current as current_sandbox

DEFAULT_TIMEOUT_S = 900.0

# Agents write check commands assuming bash (process substitution, `mapfile`,
# arrays) because that is what every script and recipe example in this
# codebase uses. asyncio.create_subprocess_shell defaults to /bin/sh, which on
# a dash-as-sh system (most Debian/Ubuntu installs) rejects that syntax with a
# generic "Syntax error: redirection unexpected" that reads like a real check
# failure. Run under bash when it is present; fall back to the platform
# default shell otherwise rather than fail outright on a system without bash.
_CHECK_SHELL = shutil.which("bash")


def verifier_check_requests(action: VerifierAction) -> list[CheckRequest]:
    """Expand a verifier response into the checks Alloy should run.

    A batch response lists several entries in ``checks``; a legacy response
    names one command on the action itself."""
    if action.checks:
        return [
            CheckRequest(
                command=check.command.strip(),
                purpose=check.purpose,
                kind=check.kind,
                required=check.required,
            )
            for check in action.checks
            if check.command.strip()
        ]
    if action.action == "run" and action.command.strip():
        return [action.to_request()]
    return []


# Ordered: first marker file whose project layout matches wins.
AUTODETECT: list[tuple[str, str]] = [
    ("pytest.ini", "python -m pytest -q"),
    ("pyproject.toml", "python -m pytest -q"),
    ("setup.cfg", "python -m pytest -q"),
    ("package.json", "npm test --silent"),
    ("Cargo.toml", "cargo test"),
    ("go.mod", "go test ./..."),
    ("Makefile", "make test"),
]

_PYTEST = re.compile(r"(?:(\d+) passed)|(?:(\d+) failed)|(?:(\d+) errors?)")
# pytest's final line: "3 passed, 1 failed in 0.42s" (quiet) or wrapped in
# "=====" (verbose). Only that line is authoritative -- "1 error during
# collection" earlier in the output must not be counted a second time.
_PYTEST_SUMMARY = re.compile(
    r"^[=\s]*(?P<body>[^\n]*?\b(?:passed|failed|errors?|skipped|no tests ran)\b[^\n]*?)"
    r"\s+in\s+[\d.]+s\b",
    re.MULTILINE,
)
_JEST = re.compile(r"Tests:\s+(?:(\d+) failed,\s*)?(?:\d+ skipped,\s*)?(\d+) passed")
_CARGO = re.compile(r"test result: \w+\. (\d+) passed; (\d+) failed")
# package:test (`dart test`, `flutter test`) reports a named test path that
# is not a file as a failed test: `Failed to load "keeps": Does not exist.`
# An unquoted multi-word `--plain-name=slug keeps dashes` is shell-split into
# exactly such paths, and exits 1 like a real assertion failure.
_DART_MISSING = re.compile(r'Failed to load "(?P<path>[^"\n]+)": Does not exist')
_DART_PROGRESS = re.compile(r"^\d+:\d{2} \+\d+(?: ~\d+)?(?: -(?P<failed>\d+))?:", re.MULTILINE)


_ALLOY_SRC = "src/alloy/"

# Cross-cutting workflow code is exercised by tests whose names do not match
# the source module. These remain suggestions for the verifier, not checks.
_WORKFLOW_TESTS = {
    "tdd_loop.py": ("test_workflow.py", "test_prompts.py", "test_triage.py", "test_verify.py"),
    "state.py": ("test_workflow.py", "test_memory_injection.py"),
    "role_prompts.py": ("test_prompts.py", "test_workflow.py"),
    "shared_verification.py": ("test_verify.py", "test_workflow.py", "test_land.py"),
    "bug_triage.py": ("test_triage.py", "test_remediate.py", "test_workflow.py"),
}


def test_stems_from_changed_alloy_src(changed_files: list[str]) -> set[str]:
    """Map touched ``src/alloy`` modules to ``tests/test_<stem>*.py`` stems.

    Top-level ``src/alloy/foo.py`` maps to ``foo``. Subpackages use the first
    directory, e.g. ``src/alloy/monitor/app.py`` -> ``monitor``.
    """
    stems: set[str] = set()
    for path in changed_files:
        if not path.startswith(_ALLOY_SRC) or not path.endswith(".py"):
            continue
        rel = path[len(_ALLOY_SRC) :]
        parts = rel.split("/")
        if len(parts) == 1:
            stems.add(Path(parts[0]).stem)
        else:
            stems.add(parts[0])
    return stems


def diff_derived_test_paths(changed_files: list[str], repo_root: Path) -> list[str]:
    """Test modules that likely cover changed ``src/alloy`` code (hints only)."""
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return []
    paths: list[str] = []
    seen: set[str] = set()
    for stem in sorted(test_stems_from_changed_alloy_src(changed_files)):
        for match in sorted(tests_dir.glob(f"test_{stem}*.py")):
            rel = match.relative_to(repo_root).as_posix()
            if rel not in seen:
                seen.add(rel)
                paths.append(rel)
    for source in changed_files:
        if not source.startswith("src/alloy/recipes/"):
            continue
        for name in _WORKFLOW_TESTS.get(Path(source).name, ()):
            rel = f"tests/{name}"
            if rel not in seen and (repo_root / rel).is_file():
                seen.add(rel)
                paths.append(rel)
    return paths


def detect_commands(worktree: Path) -> list[str]:
    """Every command the project layout suggests, best guess first. Hints for
    the verifier; a repo with both a pyproject and a Cargo.toml gets both."""
    commands: list[str] = []
    for marker, command in AUTODETECT:
        if (worktree / marker).exists() and command not in commands:
            commands.append(command)
    return commands


def detect_command(worktree: Path) -> str | None:
    commands = detect_commands(worktree)
    return commands[0] if commands else None


def executable_of(command: str) -> str | None:
    """The program a shell command would actually run, if it is a simple one."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    return tokens[0] if tokens else None


def is_runnable(command: str) -> bool:
    program = executable_of(command)
    if program is None:
        return False
    if any(character in command for character in "|&;<>$`"):
        return True  # a real shell expression; let the shell decide
    return shutil.which(program) is not None


NOOP_PROGRAMS = frozenset({"echo", "printf", "true", ":", "sleep", "exit", "pwd"})


def noop_reason(command: str) -> str:
    """Why `command` cannot verify anything, or "" when it might.

    A lone `echo`/`true`/`printf` always exits 0: recorded as a check it is a
    green result that proves nothing -- a tests role "previewing" its command
    with `echo` made every baseline look unexpectedly green (journal-operating-
    tentura 9). Compound shell expressions are left to the shell."""
    if any(character in command for character in "|&;<>$`\n"):
        return ""  # a shell expression (or an expansion worth seeing): let it run
    try:
        tokens = shlex.split(command)
    except ValueError:
        return ""
    while tokens and "=" in tokens[0] and not tokens[0].startswith("="):
        tokens = tokens[1:]  # leading VAR=value assignments
    if tokens and tokens[0] in NOOP_PROGRAMS:
        return f"`{tokens[0]}` only prints or exits; name the command that runs the check itself"
    return ""


def normalize_command(command: str) -> str:
    """Repoint a bare `python` at an interpreter that exists.

    Agents suggest `python -m pytest` constantly, and on a machine that only has
    `python3` that is exit 127 -- which looks exactly like a failing test suite
    and would burn the whole retry budget chasing it.
    """
    program = executable_of(command)
    if program != "python" or shutil.which("python"):
        return command
    replacement = shutil.which("python3") or sys.executable
    return command.replace("python", replacement, 1)


_ALLOY_JOB = re.compile(r"""^\s*(?:alloy|"?\$\{?ALLOY_BIN\}?"?)\s+job\s+(\S+)\s*(?:--\s+)?""")


def unwrap_job(command: str) -> tuple[str, str]:
    """The command a check should run, and why it cannot run ("" when it can).

    Alloy runs a check to the end itself, so `alloy job start -- CMD` there
    just means CMD (agents carry the jobs rule over from their own shell into
    the checks they propose; the check shell has no `alloy` on PATH, so it was
    exit 127, tentura-m8cx.13). Any other `alloy job ...` waits on or reads a
    job no check started: nothing to run."""
    match = _ALLOY_JOB.match(command)
    if not match:
        return command, ""
    if match.group(1) == "start":
        return command[match.end() :], ""
    return command, "Alloy runs each check to the end itself; give the command, not `alloy job`"


_TIMEOUT_OUTPUT_TAIL = 2 * 1024 * 1024


def _partial_tail(partial: Path | None) -> bytes:
    """The last bytes the check streamed before a timeout, or b"" when unreadable."""
    if partial is None:
        return b""
    try:
        data = partial.read_bytes()
    except OSError:
        return b""
    return data[-_TIMEOUT_OUTPUT_TAIL:]


class QueueWait:
    """Seconds a check spent waiting in its project's test queue, read from
    the lines the launcher prints while it waits (`verification.queue_wait`).

    Each line gives the seconds waited so far; a number lower than the one
    before starts a new wait (a check that queues several times). The wait
    after a launcher's last line is not seen, so the total is never too high.
    """

    def __init__(self, pattern: re.Pattern[str] | None) -> None:
        self._pattern = pattern
        self._rest = b""
        self._past = 0
        self._current = 0

    @property
    def seconds(self) -> int:
        return self._past + self._current

    def feed(self, chunk: bytes) -> None:
        if self._pattern is None:
            return
        *lines, self._rest = (self._rest + chunk).split(b"\n")
        for line in lines:
            match = self._pattern.search(line.decode("utf-8", "replace"))
            if match is None:
                continue
            waited = int(match.group(1))
            if waited < self._current:
                self._past += self._current
            self._current = waited


async def _read_within(
    process: asyncio.subprocess.Process, partial: Path | None, timeout_s: float, queue: QueueWait
) -> bytes:
    """`_read_streaming`, or TimeoutError once the check has run for
    `timeout_s` not counting the time it waited in the queue."""
    started = time.monotonic()
    reader = asyncio.ensure_future(_read_streaming(process, partial, queue))
    try:
        while True:
            left = timeout_s + queue.seconds - (time.monotonic() - started)
            if left <= 0:
                raise asyncio.TimeoutError
            done, _ = await asyncio.wait({reader}, timeout=left)
            if done:
                return reader.result()
    finally:
        if not reader.done():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader


async def _read_streaming(process: asyncio.subprocess.Process, partial: Path | None, queue: QueueWait) -> bytes:
    """Read the command's combined output to EOF, appending each chunk to
    `partial` as it arrives (a log write failure never fails the check), then
    reap the process. Same result as `process.communicate()`."""
    assert process.stdout is not None
    chunks: list[bytes] = []
    sink = None
    try:
        sink = partial.open("wb") if partial is not None else None
    except OSError:
        sink = None
    try:
        while True:
            chunk = await process.stdout.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
            queue.feed(chunk)
            if sink is not None:
                try:
                    sink.write(chunk)
                    sink.flush()
                except OSError:
                    sink = None
        await process.wait()
    finally:
        if sink is not None:
            sink.close()
    return b"".join(chunks)


def _drop_partial(partial: Path | None) -> None:
    if partial is not None:
        with contextlib.suppress(OSError):
            partial.unlink()


async def run_check(
    request: CheckRequest,
    worktree: Path,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    log_dir: Path | None = None,
    index: int = 0,
    env: Mapping[str, str] | None = None,
    unset_env: Iterable[str] = (),
    queue_wait: re.Pattern[str] | None = None,
) -> CheckResult:
    """Run one shell command, capture what happened, persist the evidence.

    `queue_wait` (`verification.queue_wait`) keeps the time the command waits
    in the project's test queue out of `timeout_s`."""
    command, refused = unwrap_job(request.command)
    refused = refused or noop_reason(command)
    if refused:
        return CheckResult(
            command=request.command,
            purpose=request.purpose,
            kind=request.kind,
            required=request.required,
            exit_code=126,
            refused=refused,
        )
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)  # before the spawn: a failure here leaves no orphan process
    started = time.monotonic()
    check_env = command_env(worktree)
    for key in unset_env:
        check_env.pop(key, None)
    if env:
        check_env.update(env)
    sandbox = current_sandbox()
    if sandbox is not None and sandbox.kind != "off":
        # The run's sandbox: same shell, joined to the run's namespace.
        argv, check_env = sandbox.wrap([_CHECK_SHELL or "/bin/sh", "-c", command], worktree, check_env)
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(worktree),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=check_env,
            start_new_session=True,
        )
    else:
        process = await asyncio.create_subprocess_shell(
            command,
            executable=_CHECK_SHELL,
            cwd=str(worktree),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=check_env,
            start_new_session=True,
        )
    timed_out = False
    # The output streams into `check-<n>-<kind>-<ms>.log.partial` while the
    # command runs, so the scheduler's stall check sees a live file (its mtime)
    # instead of a silent run for the whole of a long landing-gate suite. The
    # final `.log` replaces it below.
    log_ms = int(time.time() * 1000)
    partial = log_dir / f"check-{index}-{request.kind}-{log_ms}.log.partial" if log_dir is not None else None
    try:
        raw = await _read_within(process, partial, timeout_s, QueueWait(queue_wait))
    except asyncio.TimeoutError:
        timed_out = True
        await terminate_process_tree(process)
        # Keep what the check printed before the timeout (the streamed
        # `.partial` file), so a stalled suite can be triaged from its log.
        raw = _partial_tail(partial)
    except BaseException:
        await terminate_process_tree(process)
        _drop_partial(partial)
        raise

    output = raw.decode("utf-8", "replace")
    duration = time.monotonic() - started
    exit_code = -1 if timed_out else (process.returncode or 0)
    passed, failed = parse_counts(output)
    phantoms = phantom_paths(output) if exit_code != 0 else []
    if exit_code == 2 and output.startswith("malformed command: test path not found: "):
        refused = output.partition("\n")[0]

    log_path: str | None = None
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / f"check-{index}-{request.kind}-{log_ms}.log"
        header = f"$ {command}\npurpose={request.purpose}\nkind={request.kind}\nexit={exit_code}\n\n"
        path.write_text(header + output, encoding="utf-8")
        _drop_partial(partial)
        log_path = str(path)

    return CheckResult(
        command=request.command,
        purpose=request.purpose,
        kind=request.kind,
        required=request.required,
        exit_code=exit_code,
        duration_s=duration,
        timed_out=timed_out,
        output_tail=clip(output, 3000),
        log_path=log_path,
        passed=passed,
        failed=failed,
        refused=refused or "",
        phantom_paths=phantoms,
    )


def is_cached_check(item: Any) -> bool:
    """True for a check record answered from the run's check cache
    (`CheckResult.cached`): nothing ran, so it spends no check budget.
    Records written before the flag existed carry no key and count as run."""
    if isinstance(item, Mapping):
        return bool(item.get("cached"))
    return bool(getattr(item, "cached", False))


def spent_check_count(items: Any) -> int:
    """Count checks toward `max_total_checks`, excluding cached and refused checks."""
    return sum(
        not is_cached_check(item) and not (item.get("refused") if isinstance(item, Mapping) else item.refused)
        for item in items or []
    )


def cached_check_count(items: Any) -> int:
    return sum(1 for item in items or [] if is_cached_check(item))


def checks_label(items: Any) -> str:
    """`14 checks` or `14 checks (+4 cached)`: spent budget first, cached
    answers (recorded, but free) beside it."""
    cached = cached_check_count(items)
    text = f"{spent_check_count(items)} checks"
    return f"{text} (+{cached} cached)" if cached else text


def checks_summary(state: Mapping[str, Any]) -> dict[str, Any] | None:
    """The `checks` object of `alloy status --json` and the monitor snapshot.

    Read from the graph state: how many verifier checks the run has executed
    (`total`, the count that spends `max_total_checks`), how many more were
    answered from the run's check cache without running (`cached`), how many
    records the current iteration added, and what the last one said. None
    until the first check has run."""
    checks = list(state.get("checks") or [])
    if not checks:
        return None
    last = CheckResult.model_validate(checks[-1])
    return {
        "total": spent_check_count(checks),
        "cached": cached_check_count(checks),
        "iteration": int(state.get("iteration_checks", 0) or 0),
        "last": {
            "command": last.command,
            "kind": last.kind,
            "exit_code": last.exit_code,
            "headline": last.headline(),
        },
    }


def check_logs(log_dir: Path | str | None) -> list[dict[str, Any]]:
    """Every check-*.log a run wrote, in start order, with the kind, exit
    code and whether it was a cached answer (`cached=true`, written by
    `RunContext._cached_check`) from its header
    (`check-{index}-{kind}-{ms}.log`, see `run_check`)."""
    if not log_dir or not Path(log_dir).is_dir():
        return []
    entries: list[tuple[int, int, dict[str, Any]]] = []
    for path in Path(log_dir).glob("check-*.log"):
        parts = path.stem.split("-")
        try:
            index, started_ms = int(parts[1]), int(parts[-1])
        except (IndexError, ValueError):
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[:6]
        header = dict(line.split("=", 1) for line in lines[1:] if "=" in line)
        command = lines[0] if lines else ""
        entries.append(
            (
                index,
                started_ms,
                {
                    "index": index,
                    "command": command[2:] if command.startswith("$ ") else command,
                    "kind": header.get("kind") or "-".join(parts[2:-1]) or "custom",
                    "exit_code": int(header["exit"]) if header.get("exit", "").lstrip("-").isdigit() else None,
                    "cached": header.get("cached") == "true",
                    "log_path": str(path),
                },
            )
        )
    return [entry for _, _, entry in sorted(entries, key=lambda item: item[:2])]


CHECK_AGENT = "check"
"""`ALLOY_AGENT` of a check command."""


def command_env(worktree: Path) -> dict[str, str]:
    """Environment for a check command.

    The worktree's own code must be what gets imported. A Python project
    installed in editable mode into a shared virtualenv points that venv at
    the *main* checkout via a `.pth` file, so a plain `python -m pytest`
    inside a worktree silently tests code the agents never touched. Putting
    the worktree's `src/` (and its root, for flat layouts) first on
    PYTHONPATH wins over the `.pth` entry; for non-Python projects the
    variable is simply ignored.
    """
    entries = [str(worktree / "src")] if (worktree / "src").is_dir() else []
    entries.append(str(worktree))
    if os.environ.get("PYTHONPATH"):
        entries.append(os.environ["PYTHONPATH"])
    return {
        **os.environ,
        "CI": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": os.pathsep.join(entries),
        # Never the manager's marker inherited from the scheduler: a check
        # that starts `claude` must not fire the manager hooks.
        AGENT_ENV: agent_marker(os.environ, CHECK_AGENT),
    }


def phantom_paths(output: str) -> list[str]:
    """The nonexistent test paths a package:test run failed on, when they are
    *all* of its failures; [] when anything else failed too, or when the run's
    failure count cannot be read -- a real failure must never be relabelled."""
    paths = list(dict.fromkeys(m.group("path") for m in _DART_MISSING.finditer(output)))
    if not paths:
        return []
    progress = list(_DART_PROGRESS.finditer(output))
    if not progress or int(progress[-1].group("failed") or 0) != len(paths):
        return []
    return paths


def parse_counts(output: str) -> tuple[int | None, int | None]:
    """Extract pass/fail counts from common runners; None when unrecognized."""
    cargo = _CARGO.search(output)
    if cargo:
        return int(cargo.group(1)), int(cargo.group(2))

    jest = _JEST.search(output)
    if jest:
        return int(jest.group(2)), int(jest.group(1) or 0)

    summaries = list(_PYTEST_SUMMARY.finditer(output))
    if summaries:
        output = summaries[-1].group("body")  # the last summary line is the verdict

    passed = failed = None
    for match in _PYTEST.finditer(output):
        if match.group(1):
            passed = int(match.group(1))
        elif match.group(2):
            failed = (failed or 0) + int(match.group(2))
        elif match.group(3):
            failed = (failed or 0) + int(match.group(3))
    return passed, failed
