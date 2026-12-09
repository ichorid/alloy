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

Standard library and Freehand only: it must not import Alloy, which is not
installed in Freehand's environment.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

CODEX_BASE = "https://chatgpt.com/backend-api/codex"
CODEX_AUTH_ENV = "ALLOY_FREEHAND_CODEX_AUTH"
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
