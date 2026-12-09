"""Freehand adapter (https://github.com/microsoft/FreeHand).

Freehand is a minimal harness: one bash tool, a short runtime-only prompt, and
a history the model may edit itself. On tentura's alloy tasks with GPT-6.2 Sol
it used 0.30x the input tokens of Codex CLI at the same check results
(harness-bench, December 2026).

Alloy runs it through :mod:`alloy.runners.freehand_shim` with Freehand's own
interpreter, `freehand -p - --json` with the prompt on stdin. The shim trusts
the worktree (so its AGENTS.md is loaded), can route calls through the Codex
CLI's sign-in, and reports each call's own token use. Configure::

    runners:
      freehand:
        home: ~/.alloy/freehand   # FREEHAND_HOME: sessions, settings, AGENTS.md
        codex_auth: true          # use ~/.codex/auth.json and the Codex backend

Freehand has no sandbox: like claude-write, its commands run with the user's
permissions inside Alloy's per-run namespace (alloy.sandbox). There is no
read-only mode, so read-only roles stay on codex-readonly or cursor-plan.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

from alloy.runners.base import CLIRunner
from alloy.runners.freehand_shim import CODEX_AUTH_ENV, CODEX_BASE

SHIM = str(Path(__file__).with_name("freehand_shim.py"))
CODEX_KEY_ENV = "ALLOY_FREEHAND_CODEX_KEY"
"""Freehand needs a key variable for an `--api-base` session; with codex_auth
the shim replaces the Authorization header, so its value is never sent."""
OK_STATUSES = {"done", "replied"}
EFFORTS = {"minimal": "low"}
"""Codex effort names Freehand lacks, mapped to its nearest."""


def interpreter_of(launcher: str | None) -> str | None:
    """The Python a console-script launcher runs (uv tool, pipx and pip write
    an absolute interpreter path in its first line)."""
    if launcher is None:
        return None
    try:
        with open(launcher, "rb") as handle:
            first = handle.readline().decode("utf-8", "replace").strip()
    except OSError:
        return None
    if not first.startswith("#!"):
        return None
    interpreter = first[2:].strip().split()[0] if first[2:].strip() else ""
    # `#!/usr/bin/env python3` would mean whatever python is on PATH, which
    # need not have Freehand installed: configure `python:` for such installs.
    if not os.path.basename(interpreter).startswith("python"):
        return None
    return interpreter if os.path.isabs(interpreter) and os.access(interpreter, os.X_OK) else None


class FreehandRunner(CLIRunner):
    name = "freehand"
    binary = "freehand"
    stdin_prompt_threshold = 0  # always stdin: no argv limits, and a prompt may start with "-"

    def __init__(
        self,
        binary: str | None = None,
        *,
        python: str | None = None,
        home: str | None = None,
        codex_auth: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(binary, **kwargs)
        self.python = os.path.expanduser(python) if python else None
        self.codex_auth = bool(codex_auth)
        if home:
            self.env_overrides.setdefault("FREEHAND_HOME", os.path.expanduser(str(home)))
        if self.codex_auth:
            self.env_overrides.setdefault(CODEX_AUTH_ENV, "1")
            self.env_overrides.setdefault(CODEX_KEY_ENV, "unused")

    def resolve_binary(self) -> str | None:
        """Freehand's interpreter, which runs the shim; not the `freehand`
        launcher itself."""
        if self.python:
            return shutil.which(self.python)
        return interpreter_of(shutil.which(self.binary))

    def build_command(
        self,
        prompt: str,
        *,
        model: str | None,
        structured_schema: dict | None,
        effort: str | None = None,
        resume_session: str | None = None,
        fork_session: str | None = None,
    ) -> list[str]:
        args = [SHIM, "-p", prompt, "--json"]
        if resume_session:
            args += ["--resume", resume_session]
        elif fork_session:
            args += ["--resume", fork_session, "--fork"]
        elif self.codex_auth:
            # A session keeps the API it was started with, so only new ones
            # take these (Freehand ignores them on --resume, with a warning).
            args += ["--provider", "openai-responses", "--api-base", CODEX_BASE, "--api-key-env", CODEX_KEY_ENV]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", EFFORTS.get(effort, effort)]
        return args + self.extra_args

    def build_command_stdin(
        self,
        *,
        model: str | None,
        structured_schema: dict | None,
        effort: str | None = None,
        resume_session: str | None = None,
        fork_session: str | None = None,
    ) -> list[str]:
        return self.build_command(
            "-",
            model=model,
            structured_schema=structured_schema,
            effort=effort,
            resume_session=resume_session,
            fork_session=fork_session,
        )

    def parse(self, stdout, stderr, exit_code):
        session_id: str | None = None
        result: dict[str, Any] | None = None
        texts: list[str] = []
        for line in stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            kind = event.get("type")
            if kind == "session":
                session_id = event.get("id") or session_id
            elif kind == "text":
                texts.append(str(event.get("delta", "")))
            elif kind == "result":
                result = event
        if result is None:
            # Killed or crashed before the end: whatever it streamed, and the
            # session id from the first event so the call can be resumed.
            return "".join(texts).strip() or stdout.strip(), None, {}, session_id, True
        if session_id is None and result.get("session"):
            session_id = Path(str(result["session"])).name
        counts = result.get("call_usage") or result.get("usage") or {}
        usage = {
            "input_tokens": counts.get("input_tokens"),
            "cached_input_tokens": counts.get("cached_tokens"),
            "output_tokens": counts.get("output_tokens"),
            "reasoning_output_tokens": counts.get("reasoning_tokens"),
            "model_calls": counts.get("model_calls"),
            "tool_calls": counts.get("tool_calls"),
            "cost_usd": counts.get("cost_usd"),
        }
        usage = {key: value for key, value in usage.items() if value is not None}
        text = str(result.get("summary") or "")
        return text, None, usage, session_id, result.get("status") not in OK_STATUSES
