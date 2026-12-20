"""Launcher Alloy runs Freehand through, with Freehand's own interpreter.

Freehand (https://github.com/microsoft/FreeHand) is unchanged; this file only
adapts it to headless use by Alloy:

- It trusts the working directory, so Freehand loads the worktree's AGENTS.md as
  Codex does. A headless Freehand leaves an untrusted folder's AGENTS.md out and
  nobody is there to answer its trust question.
- With ALLOY_FREEHAND_CODEX_AUTH=1 its OpenAI Responses calls go to the Codex
  backend with the Codex CLI's sign-in (~/.codex/auth.json, read on every call,
  so tokens the Codex CLI refreshes are picked up). The runner then starts new
  sessions with `--api-base CODEX_BASE`; no separate Freehand sign-in is needed.
- It makes `--resume ID --fork` fork. Freehand's headless mode (`-p`) ignores
  `--fork` and would continue the session itself, so a second branch off the
  same tests session would see the first branch's work.
- It adds `call_usage` to the `result` event: this call's tokens. Freehand's own
  `usage` counts the whole session, and a resumed or forked session starts with
  its parent's counters.
- It passes every bash command through `rtk rewrite`, the engine behind rtk's
  Claude Code and Codex hooks, so `git status` runs as `rtk git status` and its
  output reaches the model condensed. Freehand's own `pre_bash` hook can only
  block a command, not change it. Commands rtk does not rewrite run unchanged,
  and so does every command on any rtk failure. Test runners stay raw: rtk
  would cut their output to a summary. ALLOY_FREEHAND_RTK=0 turns this off.

Standard library and Freehand only: it must not import Alloy, which is not
installed in Freehand's environment.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

CODEX_BASE = "https://chatgpt.com/backend-api/codex"
CODEX_AUTH_ENV = "ALLOY_FREEHAND_CODEX_AUTH"
RTK_ENV = "ALLOY_FREEHAND_RTK"
RTK_TIMEOUT_S = 2.0
# A rewrite that sends a test runner through rtk is dropped: rtk filters test
# output down to a summary, and gates and the model need the failure detail.
RTK_KEEP_RAW = re.compile(
    r"\brtk\s+(?:pytest|jest|vitest|playwright|rspec|phpunit|pest|paratest|ctest|phpt|test|err|make"
    r"|\S+(?:\s+run)?\s+(?:test|nextest))(?=[\s;&|)]|$)"
)
COUNTERS = (
    "model_calls",
    "tool_calls",
    "input_tokens",
    "cached_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cost_usd",
)


def codex_auth_path() -> Path:
    home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    return Path(home) / "auth.json"


def codex_headers(headers: dict[str, str], auth_path: Path) -> dict[str, str]:
    tokens = json.loads(auth_path.read_text(encoding="utf-8"))["tokens"]
    return {
        **headers,
        "Authorization": "Bearer " + tokens["access_token"],
        "ChatGPT-Account-ID": tokens["account_id"],
        "originator": "freehand",
        "User-Agent": "freehand",
    }


def read_counters(session_dir: Path) -> dict[str, float]:
    try:
        meta = json.loads((session_dir / ".state" / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {key: meta.get(key) or 0 for key in COUNTERS}


def call_usage(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    return {key: after.get(key, 0) - before.get(key, 0) for key in COUNTERS}


def fork_in_argv(argv: list[str], find, fork) -> list[str]:
    """`--resume ID --fork` -> `--resume NEW` where NEW is a fresh copy of ID,
    made with Freehand's own `session.fork`."""
    if "--fork" not in argv or "--resume" not in argv:
        return argv
    index = argv.index("--resume") + 1
    if index >= len(argv):
        return argv
    source = find(argv[index])
    if source is None:
        return argv  # Freehand reports the unknown session itself
    branch = fork(source)
    print(f"Forked {source.name} into {branch.name}.", file=sys.stderr)
    out = [arg for arg in argv if arg != "--fork"]
    out[out.index("--resume") + 1] = branch.name
    return out


def find_rtk() -> str | None:
    found = shutil.which("rtk")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "rtk"
    return str(local) if local.is_file() and os.access(local, os.X_OK) else None


def rtk_rewrite(command: str, rtk: str, run=None) -> str:
    """`command` as rtk's hooks would run it; unchanged if rtk declines, fails
    or is slow, or if the rewrite would filter a test runner."""
    if not command.strip():
        return command
    try:
        done = (run or subprocess.run)(
            [rtk, "rewrite", command],
            capture_output=True,
            text=True,
            timeout=RTK_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return command
    # 0 and 3 both print a rewrite; 3 only defers approval, which Freehand never asks.
    rewritten = (done.stdout or "").rstrip("\n")
    if done.returncode not in (0, 3) or not rewritten.strip() or RTK_KEEP_RAW.search(rewritten):
        return command
    return rewritten


def route_bash_through_rtk(agent_class, rtk: str) -> None:
    tool_bash = agent_class.tool_bash

    def tool_bash_via_rtk(self, args, k):
        command = str(args.get("command") or "")
        rewritten = rtk_rewrite(command, rtk)
        if rewritten != command:
            self.journal("alloy_rtk_rewrite", command=command, rewritten=rewritten)
            args = {**args, "command": rewritten}
        return tool_bash(self, args, k)

    agent_class.tool_bash = tool_bash_via_rtk


def install(cwd: Path) -> None:
    from freehand import session, ui
    from freehand.runtime import providers

    session.set_trust(cwd, True)

    if os.environ.get(CODEX_AUTH_ENV) == "1":
        post = providers._post

        def codex_post(agent, url, headers, body, read_stream):
            if url.startswith(CODEX_BASE + "/"):
                headers = codex_headers(headers, codex_auth_path())
            return post(agent, url, headers, body, read_stream)

        providers._post = codex_post

    emit = ui.JsonEvents.emit

    def emit_with_call_usage(self, obj):
        if obj.get("type") == "session" and obj.get("path"):
            self._alloy_session = Path(obj["path"])
            self._alloy_before = read_counters(self._alloy_session)
        elif obj.get("type") == "result" and getattr(self, "_alloy_session", None) is not None:
            obj = {**obj, "call_usage": call_usage(self._alloy_before, read_counters(self._alloy_session))}
        emit(self, obj)

    ui.JsonEvents.emit = emit_with_call_usage

    rtk = find_rtk() if os.environ.get(RTK_ENV) != "0" else None
    if not rtk:
        return
    try:
        from freehand.runtime.agent import Agent
    except ImportError:  # a Freehand without this module: commands run as they come
        return
    # The rewritten command calls `rtk` by name in Freehand's shell.
    rtk_dir = str(Path(rtk).parent)
    if rtk_dir not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = rtk_dir + os.pathsep + os.environ.get("PATH", "")
    route_bash_through_rtk(Agent, rtk)


def main() -> int:
    # Run as a script, Python puts this file's folder first on sys.path, where
    # Alloy's own freehand.py would shadow the freehand package.
    here = str(Path(__file__).resolve().parent)
    sys.path[:] = [entry for entry in sys.path if str(Path(entry or ".").resolve()) != here]
    install(Path.cwd())
    from freehand import session
    from freehand.cli import main as freehand_main

    sys.argv[1:] = fork_in_argv(sys.argv[1:], session.find, session.fork)

    return freehand_main()


if __name__ == "__main__":
    sys.exit(main())
