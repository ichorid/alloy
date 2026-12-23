"""Claude Code CLI adapter.

Uses the user's existing Claude Code authentication; no API key is required.
Claude is the only harness here with native structured output (``--json-schema``).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from alloy.runners.base import CLIRunner
from alloy.step_schema import SHARED_SCHEMA, SessionStep, step_instruction, violations


class ClaudeRunner(CLIRunner):
    name = "claude"
    binary = "claude"
    default_model = "sonnet"
    supports_native_schema = True

    # Owner request 2026-12-08: Claude Code's experimental code mode may raise
    # efficiency. It is a default: a recipe's `runners.claude.env` (or
    # `claude-write`) that sets the variable, e.g. to "0", wins.
    default_env = {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1"}

    def __init__(self, *args, env: dict[str, str] | None = None, **kwargs) -> None:
        super().__init__(*args, env={**self.default_env, **(env or {})}, **kwargs)

    def new_session_id(self) -> str | None:
        # `--session-id <uuid>`: the id is known before the call ends, so a
        # call stopped at the time limit can still be resumed.
        return str(uuid.uuid4())

    def build_command(
        self,
        prompt: str,
        *,
        model: str | None,
        structured_schema: dict | None,
        effort: str | None = None,
        resume_session: str | None = None,
        session_id: str | None = None,
        fork_session: str | None = None,
    ) -> list[str]:
        args: list[str] = []
        if resume_session:
            # `--resume <session-id>` (checked against claude 2.1.280).
            args += ["--resume", resume_session]
        elif fork_session:
            # `--resume <id> --fork-session` branches a new session; the new
            # id is the one given by `--session-id`.
            args += ["--resume", fork_session, "--fork-session"]
            if session_id:
                args += ["--session-id", session_id]
        elif session_id:
            args += ["--session-id", session_id]
        args += ["-p", prompt, "--output-format", "json"]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        if isinstance(structured_schema, SessionStep):
            args += ["--json-schema", json.dumps(SHARED_SCHEMA)]
        elif structured_schema:
            args += ["--json-schema", json.dumps(structured_schema)]
        args += self.extra_args
        return args

    def build_command_stdin(
        self,
        *,
        model: str | None,
        structured_schema: dict | None,
        effort: str | None = None,
        resume_session: str | None = None,
        session_id: str | None = None,
        fork_session: str | None = None,
    ) -> list[str]:
        # Reuse the command builder to retain ClaudeWriteRunner's permissions.
        args = self.build_command(
            "",
            model=model,
            structured_schema=structured_schema,
            effort=effort,
            resume_session=resume_session,
            session_id=session_id,
            fork_session=fork_session,
        )
        del args[args.index("-p") + 1]
        return args

    def build_prompt(self, prompt, structured_schema):
        if isinstance(structured_schema, SessionStep):
            return prompt + step_instruction(structured_schema.step)
        return super().build_prompt(prompt, structured_schema)

    def step_answer(self, structured_schema, text, structured):
        if not isinstance(structured_schema, SessionStep):
            return text, structured, None
        step = structured_schema.step
        answer = (structured or {}).get(step)
        if step == "implement":
            # The work is in the tree: a report that went astray costs only
            # its summary, never a second implementer.
            report = answer.get("report") if isinstance(answer, dict) else None
            return (report if isinstance(report, str) else text), None, None
        if structured is None:
            # No structured answer at all: the recipe's own handling, as for
            # any schema. Only an answer under the wrong shape is asked again.
            return text, None, None
        if answer is None:
            return text, None, f"the structured answer has no `{step}` key"
        errors = violations(answer, structured_schema, step)
        if errors:
            return text, None, "invalid structured answer: " + "; ".join(errors[:5])
        return json.dumps(answer, ensure_ascii=False), answer, None

    def parse(self, stdout, stderr, exit_code):
        try:
            envelope = json.loads(stdout)
        except (json.JSONDecodeError, ValueError):
            return stdout.strip(), None, {}, None, False
        if not isinstance(envelope, dict):
            return stdout.strip(), None, {}, None, False

        text = envelope.get("result") or ""
        structured = envelope.get("structured_output")
        if not isinstance(structured, dict):
            structured = None
        usage: dict[str, Any] = dict(envelope.get("usage") or {})
        if "total_cost_usd" in envelope:
            usage["total_cost_usd"] = envelope["total_cost_usd"]
        if "num_turns" in envelope:
            usage["num_turns"] = envelope["num_turns"]
        failed = bool(envelope.get("is_error"))
        if failed:
            text = text or json.dumps(envelope.get("error", envelope))[:2000]
        return str(text), structured, usage, envelope.get("session_id"), failed


class ClaudeWriteRunner(ClaudeRunner):
    """Claude with file-editing permission, for roles that must change the worktree."""

    name = "claude-write"

    def build_command(
        self, prompt, *, model, structured_schema, effort=None, resume_session=None, session_id=None, fork_session=None
    ):
        return [
            "--permission-mode",
            "bypassPermissions",
            *super().build_command(
                prompt,
                model=model,
                structured_schema=structured_schema,
                effort=effort,
                resume_session=resume_session,
                session_id=session_id,
                fork_session=fork_session,
            ),
        ]
