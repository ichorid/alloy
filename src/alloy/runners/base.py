"""Common interface and subprocess plumbing for coding-agent harnesses.

Every adapter turns one CLI into an :class:`AgentResult`. Provider quirks --
flag names, JSON envelopes, how structured output is coaxed out -- stop here and
never reach the workflow graph.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from alloy.models import BAD_STEP_ANSWER_KEY, TIMED_OUT_KEY, AgentResult, RunnerUnavailable, clip, prompt_hash, utcnow
from alloy.procs import terminate_process_tree
from alloy.sandbox import wrap_command

DEFAULT_TIMEOUT = timedelta(minutes=20)

AGENT_ENV = "ALLOY_AGENT"
"""Set on every harness Alloy starts: the role, or `worker` when the caller
names none. It replaces any inherited value (the manager's session starts the
scheduler with `ALLOY_AGENT=manager`), so the manager hooks stay off for
Alloy's own agents."""
DEFAULT_AGENT = "worker"
MANAGER_AGENT = "manager"
"""`ALLOY_AGENT` of the manager's own Claude Code session; never valid for a
harness Alloy starts."""


def agent_marker(env: Mapping[str, str], default: str = DEFAULT_AGENT) -> str:
    """The `ALLOY_AGENT` value for a process Alloy starts: the given one, or
    `default` when it is missing, empty or the manager's."""
    value = env.get(AGENT_ENV) or ""
    return default if value in ("", MANAGER_AGENT) else value


_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


@runtime_checkable
class AgentRunner(Protocol):
    name: str

    async def run(
        self,
        prompt: str,
        cwd: Path,
        *,
        model: str | None = None,
        effort: str | None = None,
        timeout: timedelta | None = None,
        structured_schema: dict | None = None,
        on_spawn: Callable[[int], None] | None = None,
        resume_session: str | None = None,
        env: dict[str, str] | None = None,
    ) -> AgentResult: ...


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Best-effort recovery of a JSON object from free-form agent output."""
    if not text:
        return None
    candidates: list[str] = []
    stripped = text.strip()
    if stripped.startswith("{"):
        candidates.append(stripped)
    candidates.extend(reversed(_FENCE.findall(text)))
    candidates.extend(reversed(_balanced_objects(text)))
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _advance_string(char: str, escaped: bool) -> tuple[bool, bool]:
    if escaped:
        return True, False
    if char == "\\":
        return True, True
    return char != '"', False


def _balanced_objects(text: str) -> list[str]:
    """Every top-level {...} span, in order of appearance."""
    spans: list[str] = []
    depth = 0
    start = -1
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            in_string, escaped = _advance_string(char, escaped)
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}":
            if depth:
                depth -= 1
                if depth == 0 and start >= 0:
                    spans.append(text[start : index + 1])
    return spans


def _failure_message(text: str, stderr: str, exit_code: int) -> str:
    """What to record for a failed call: the parsed answer first (for codex
    that is the JSONL `error` event, e.g. "out of credits"), then stderr --
    whose first line is often just noise like "Reading additional input
    from stdin..."."""
    parts = [part.strip() for part in (text, stderr) if part and part.strip()]
    return clip("\n".join(parts), 1000) or f"exit {exit_code}"


def schema_instructions(schema: dict[str, Any]) -> str:
    """Prompt prefix for harnesses without native structured output. It goes
    before the role text so it lands in the cacheable static prefix."""
    return (
        "\n\n---\nRespond with a single JSON object and nothing else -- no prose "
        "before or after, no markdown fence. It must validate against this schema:\n"
        f"{json.dumps(schema, indent=2)}\n"
    )


def _accepts_kwarg(func: Callable[..., Any], name: str) -> bool:
    """Subclasses (GenericCLIRunner, user adapters) may predate a keyword; only
    pass it to those that declare it."""
    try:
        return name in inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False


def _declared(func: Callable[..., Any], values: dict[str, Any]) -> dict[str, Any]:
    """The set (non-None) keywords of `values` that `func` declares."""
    return {name: value for name, value in values.items() if value is not None and _accepts_kwarg(func, name)}


async def _drain(stream: asyncio.StreamReader | None, sink: bytearray) -> None:
    if stream is None:
        return
    while chunk := await stream.read(65536):
        sink.extend(chunk)


async def _feed(stream: asyncio.StreamWriter | None, data: bytes) -> None:
    if stream is None:
        return
    try:
        stream.write(data)
        await stream.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass  # the harness exited without reading all of its prompt
    finally:
        stream.close()


async def _settle_io(tasks: list[asyncio.Future], grace_s: float = 5.0) -> None:
    """Let the pipe readers reach EOF after the harness was killed; a pipe a
    surviving grandchild still holds open must not hang the call."""
    _, pending = await asyncio.wait(tasks, timeout=grace_s)
    for task in pending:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


class CLIRunner:
    """Base adapter: builds argv, runs it, records raw output, normalizes the result.

    Subclasses supply :meth:`build_command` and :meth:`parse`.
    """

    name: str = "cli"
    binary: str = ""
    default_model: str | None = None
    supports_native_schema: bool = False
    stdin_prompt_threshold = 60_000

    def __init__(
        self,
        binary: str | None = None,
        *,
        default_model: str | None = None,
        extra_args: list[str] | None = None,
        env: dict[str, str] | None = None,
        log_dir: Path | None = None,
    ) -> None:
        self.binary = binary or self.binary
        self.default_model = default_model or self.default_model
        self.extra_args = list(extra_args or [])
        self.env_overrides = dict(env or {})
        self.log_dir = log_dir

    # -- capability -------------------------------------------------------

    def resolve_binary(self) -> str | None:
        return shutil.which(self.binary)

    def available(self) -> bool:
        return self.resolve_binary() is not None

    # -- subclass hooks ---------------------------------------------------

    def build_command(
        self,
        prompt: str,
        *,
        model: str | None,
        structured_schema: dict | None,
        effort: str | None = None,
        resume_session: str | None = None,
    ) -> list[str]:
        """Arguments after the binary. ``effort`` and ``resume_session`` are
        only passed to subclasses that declare them, so adapters without an
        effort or resume flag need not know."""
        raise NotImplementedError

    def build_command_stdin(
        self,
        *,
        model: str | None,
        structured_schema: dict | None,
        effort: str | None = None,
        resume_session: str | None = None,
    ) -> list[str] | None:
        """Arguments for a prompt on stdin, or None if unsupported."""
        return None

    def build_prompt(self, prompt: str, structured_schema: dict | None) -> str:
        if structured_schema and not self.supports_native_schema:
            return schema_instructions(structured_schema) + prompt
        return prompt

    def parse(self, stdout: str, stderr: str, exit_code: int) -> tuple:
        """Return ``(text, structured, usage, session_id)`` or, with a fifth
        element, ``(text, structured, usage, session_id, failed)``.

        ``failed`` lets an adapter report that the harness signalled an error
        inside its output envelope even though the process exited 0 (a cursor
        rate limit, a codex ``error`` event with no answer after it). The call
        is then recorded as not ok so the role's fallback fires."""
        return stdout.strip(), extract_json_object(stdout), {}, None

    # -- execution --------------------------------------------------------

    def new_session_id(self) -> str | None:
        """A session id to start a fresh call under, for harnesses that accept
        one up front (claude `--session-id`). Knowing the id before the call
        ends is what lets a call stopped by the time limit be resumed later;
        harnesses that print their id early (codex) or cannot resume return
        None."""
        return None

    def can_fork(self) -> bool:
        """Whether this harness can branch a new session off an earlier one."""
        return _accepts_kwarg(self.build_command, "fork_session")

    def full_argv(self, binary_path: str, command: list[str]) -> list[str]:
        """The process to start for `command`; adapters may put a launcher in
        front of the harness."""
        return [binary_path, *command]

    def _partial_session_id(self, stdout: str, stderr: str) -> str | None:
        """The session id in the output of a call that was stopped midway."""
        try:
            return self._normalise_parsed(self.parse(stdout, stderr, -1))[3]
        except Exception:  # partial output: any parse failure means "unknown"
            return None

    def _build_invocation(
        self, prompt, model, structured_schema, effort, resume_session, session_id=None, fork_session=None
    ):
        model = model or self.default_model
        effective_prompt = self.build_prompt(prompt, structured_schema)
        optional = {
            "effort": effort,
            "resume_session": resume_session,
            "session_id": session_id,
            "fork_session": fork_session,
        }
        command = None
        stdin_prompt = None
        if len(effective_prompt) > self.stdin_prompt_threshold:
            command = self.build_command_stdin(
                model=model,
                structured_schema=structured_schema,
                **_declared(self.build_command_stdin, optional),
            )
            if command is not None:
                stdin_prompt = effective_prompt.encode("utf-8")
        if command is None:
            command = self.build_command(
                effective_prompt,
                model=model,
                structured_schema=structured_schema,
                **_declared(self.build_command, optional),
            )
        return effective_prompt, command, stdin_prompt

    async def run(
        self,
        prompt: str,
        cwd: Path,
        *,
        model: str | None = None,
        effort: str | None = None,
        timeout: timedelta | None = None,
        structured_schema: dict | None = None,
        on_spawn: Callable[[int], None] | None = None,
        resume_session: str | None = None,
        fork_session: str | None = None,
        env: dict[str, str] | None = None,
    ) -> AgentResult:
        """`on_spawn(pid)` fires once the harness exists (journal 9): the
        caller records the pid so the process group can still be killed if
        `alloy run` itself dies before the call ends.

        `resume_session` continues an earlier harness session (the
        ``session_id`` of a previous :class:`AgentResult`) instead of
        starting cold; adapters whose CLI cannot resume simply ignore it.

        `fork_session` starts a new session branched from an earlier one: it
        has everything that session saw (warm cache) but the original stays
        as it was. The result's `session_id` is the new branch.

        `env` is set for this call only, over the runner's own `env`."""
        if fork_session is not None and not self.can_fork():
            raise RunnerUnavailable(f"{self.name}: cannot fork a session")
        binary_path = self.resolve_binary()
        if binary_path is None:
            raise RunnerUnavailable(f"{self.name}: '{self.binary}' not found on PATH")

        assigned_session = None if resume_session else self.new_session_id()
        effective_prompt, command, stdin_prompt = self._build_invocation(
            prompt, model, structured_schema, effort, resume_session, assigned_session, fork_session
        )
        argv = self.full_argv(binary_path, command)
        digest = prompt_hash(effective_prompt)
        prefix = getattr(prompt, "prefix_hash", "")  # set by alloy.prompts.assemble
        started = utcnow()
        clock = time.monotonic()

        env = {**os.environ, **self.env_overrides, AGENT_ENV: DEFAULT_AGENT, **(env or {})}
        env[AGENT_ENV] = agent_marker(env)
        limit_s = (timeout or DEFAULT_TIMEOUT).total_seconds()

        timed_out = False
        # Inside the run's sandbox (alloy.sandbox), when one is active: the
        # harness joins the run's private-/tmp namespace via nsenter, which
        # execs it -- the pid and process group are still the harness's own.
        spawn_argv, spawn_env = wrap_command(argv, cwd, env)
        try:
            process = await asyncio.create_subprocess_exec(
                *spawn_argv,
                cwd=str(cwd),
                stdin=asyncio.subprocess.PIPE if stdin_prompt is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=spawn_env,
                start_new_session=True,  # own process group: see alloy.procs
            )
        except OSError as exc:
            raise RunnerUnavailable(f"{self.name}: cannot execute {binary_path}: {exc}") from exc

        # Output is collected as it arrives, so a call stopped by the time
        # limit still leaves what it printed -- codex announces its session id
        # on the first line, which is what lets the call be resumed.
        out_buf, err_buf = bytearray(), bytearray()
        io_tasks = [
            asyncio.ensure_future(_drain(process.stdout, out_buf)),
            asyncio.ensure_future(_drain(process.stderr, err_buf)),
        ]
        if stdin_prompt is not None:
            io_tasks.append(asyncio.ensure_future(_feed(process.stdin, stdin_prompt)))
        try:
            if on_spawn is not None:
                on_spawn(process.pid)
            await asyncio.wait_for(asyncio.gather(process.wait(), *io_tasks), timeout=limit_s)
        except asyncio.TimeoutError:
            timed_out = True
            await terminate_process_tree(process)
            await _settle_io(io_tasks)
        except BaseException:
            # Cancellation (operator stop, scheduler shutdown, SIGTERM): the
            # harness must die with us, not keep editing the worktree.
            await terminate_process_tree(process)
            await _settle_io(io_tasks)
            raise

        raw_out, raw_err = bytes(out_buf), bytes(err_buf)
        stdout = raw_out.decode("utf-8", "replace")
        stderr = raw_err.decode("utf-8", "replace")
        exit_code = -1 if timed_out else (process.returncode or 0)
        duration = time.monotonic() - clock

        log_path = self._write_log(digest, argv, effective_prompt, stdout, stderr, exit_code, started=started)

        if timed_out:
            return AgentResult(
                runner=self.name,
                model=model,
                ok=False,
                exit_code=exit_code,
                text="",
                structured=None,
                started_at=started,
                ended_at=utcnow(),
                duration_s=duration,
                usage={TIMED_OUT_KEY: True},
                log_path=log_path,
                prompt_hash=digest,
                prefix_hash=prefix,
                error=f"timed out after {limit_s:.0f}s",
                session_id=resume_session or assigned_session or self._partial_session_id(stdout, stderr),
            )

        text, structured, usage, session_id, failed = self._normalise_parsed(self.parse(stdout, stderr, exit_code))
        ok = exit_code == 0 and not failed
        problem = None
        if ok:
            text, structured, problem = self._checked_answer(structured_schema, text, structured)
        ok = ok and problem is None
        usage = {**usage, BAD_STEP_ANSWER_KEY: True} if problem else usage
        return AgentResult(
            runner=self.name,
            model=model,
            ok=ok,
            exit_code=exit_code,
            text=clip(text, 20000),
            structured=structured,
            started_at=started,
            ended_at=utcnow(),
            duration_s=duration,
            usage=usage,
            log_path=log_path,
            prompt_hash=digest,
            prefix_hash=prefix,
            error=None if ok else problem or _failure_message(text, stderr, exit_code),
            session_id=session_id,
        )

    def _checked_answer(
        self, structured_schema: dict | None, text: str, structured: dict | None
    ) -> tuple[str, dict | None, str | None]:
        """`step_answer`, after digging the JSON out of a harness that only
        answers in text."""
        if structured_schema and structured is None:
            structured = extract_json_object(text)
        return self.step_answer(structured_schema, text, structured)

    def step_answer(
        self, structured_schema: dict | None, text: str, structured: dict | None
    ) -> tuple[str, dict | None, str | None]:
        """`(text, structured, problem)` of a successful call: what the harness
        answered for the step it was asked, or why that is no valid answer."""
        return text, structured, None

    @staticmethod
    def _normalise_parsed(
        parsed: tuple,
    ) -> tuple[str, dict | None, dict, str | None, bool]:
        """Accept the historical 4-tuple from :meth:`parse` as well as the
        5-tuple with ``failed``."""
        if len(parsed) == 4:
            return (*parsed, False)
        text, structured, usage, session_id, failed = parsed
        return text, structured, usage, session_id, bool(failed)

    def _write_log(
        self,
        digest: str,
        argv: list[str],
        prompt: str,
        stdout: str,
        stderr: str,
        exit_code: int,
        *,
        started: datetime | None = None,
    ) -> str | None:
        """Raw transcripts live on disk, never in graph state.

        The filename carries the call's *start* time so `ls` shows calls in
        the order they began -- a 20-minute call must not sort after the
        test log written a second after it finished.
        """
        if self.log_dir is None:
            return None
        self.log_dir.mkdir(parents=True, exist_ok=True)
        stamp = int((started.timestamp() if started else time.time()) * 1000)
        path = self.log_dir / f"{stamp}-{self.name}-{digest}.json"
        payload = {
            "runner": self.name,
            "argv": argv,
            "prompt": prompt,
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return str(path)
