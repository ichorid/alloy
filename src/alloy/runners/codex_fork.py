"""Launcher Alloy runs `codex exec fork` through, so the fork keeps the parent's
prompt cache.

The ChatGPT backend picks the machine that holds a cached prompt by the request's
`session-id` header and `prompt_cache_key`. Codex sends its *session* id as both
and gives a fork a new one, so the fork's first request lands elsewhere and reads
only Codex's built-in prefix from the cache, although its body repeats the
parent's history byte for byte (measured on codex-cli 0.180.0: 11,392 of 27,721
input tokens cached, against 27,702 with this launcher). No flag or config key
sets the id; only `--ephemeral` forks keep the parent's, and those cannot be
continued later.

A resumed thread, however, takes its session id from the first line of its own
rollout file. So this launcher:

1. forks without a prompt, which makes no model call;
2. writes the parent's session id into the new rollout's `session_meta` line;
3. becomes `codex exec resume <the fork>` with the prompt.

The fork is still a thread of its own: its id, history, sandbox and every later
turn are separate from the parent's and from other forks'. Only the cache route
is shared, and later resumes of the fork keep it.

Any step that does not work out leaves the call as it would have been without
this file, only uncached: a plain `codex exec fork`, or a resume of the
unmodified fork.

usage: codex_fork.py CODEX_BINARY exec fork SESSION_ID [OPTION...] PROMPT

Standard library only; run by path, not imported from the `alloy` package.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

FORK_TIMEOUT_S = 60.0


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def thread_id_of(stdout: str) -> str | None:
    """The id in the `thread.started` event of `codex exec --json` output."""
    for line in stdout.splitlines():
        if '"thread.started"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "thread.started" and event.get("thread_id"):
            return str(event["thread_id"])
    return None


def fork_without_prompt(binary: str, source: str, options: list[str]) -> str | None:
    """A new thread branched from `source`, or None (e.g. a Codex that insists
    on a prompt here)."""
    try:
        done = subprocess.run(
            [binary, "exec", "fork", source, *options],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=FORK_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return thread_id_of(done.stdout) if done.returncode == 0 else None


def rollout_of(home: Path, thread_id: str) -> Path | None:
    found = list((home / "sessions").glob(f"*/*/*/rollout-*{thread_id}.jsonl"))
    return found[0] if len(found) == 1 else None


def session_id_of(first_line: bytes, thread_id: str) -> str:
    """The session id in a rollout's first line; ValueError unless that line is
    the metadata of `thread_id` in the shape this launcher knows."""
    line = json.loads(first_line)
    meta = line.get("payload") if isinstance(line, dict) and line.get("type") == "session_meta" else None
    if not isinstance(meta, dict) or meta.get("id") != thread_id or not isinstance(meta.get("session_id"), str):
        raise ValueError(f"unexpected first line in the rollout of {thread_id}")
    return meta["session_id"]


def share_cache_route(home: Path, source: str, fork: str) -> None:
    """Give the fork's stored metadata the session id its source runs under
    (the source's own, which for a fork made here is that of *its* source)."""
    source_path, fork_path = rollout_of(home, source), rollout_of(home, fork)
    if source_path is None or fork_path is None:
        raise ValueError("rollout file not found")
    with source_path.open("rb") as handle:
        route = session_id_of(handle.readline(), source)
    first, newline, rest = fork_path.read_bytes().partition(b"\n")
    # Only the id's own bytes change, and ids are all of one length, so every
    # offset into the file stays what Codex wrote.
    old, new = (f'"session_id":"{value}"'.encode() for value in (session_id_of(first, fork), route))
    if first.count(old) != 1 or len(old) != len(new):
        raise ValueError(f"cannot replace the session id of {fork}")
    first = first.replace(old, new)
    if session_id_of(first, fork) != route:
        raise ValueError(f"cannot replace the session id of {fork}")
    temporary = fork_path.with_name(f".{fork_path.name}.alloy")
    try:
        temporary.write_bytes(first + newline + rest)
        temporary.chmod(fork_path.stat().st_mode & 0o777)
        temporary.replace(fork_path)
    finally:
        temporary.unlink(missing_ok=True)


def command_for(binary: str, args: list[str]) -> list[str]:
    """The Codex command that carries out `exec fork SOURCE [OPTION...] PROMPT`."""
    plain = [binary, *args]
    if args[:2] != ["exec", "fork"] or len(args) < 4:
        return plain
    source, options, prompt = args[2], args[3:-1], args[-1]
    fork = fork_without_prompt(binary, source, options)
    if fork is None or fork == source:
        print("alloy: no prompt-free fork; forking without the parent's prompt cache", file=sys.stderr)
        return plain
    try:
        share_cache_route(codex_home(), source, fork)
    except (OSError, ValueError) as exc:
        print(f"alloy: fork {fork} will not use the parent's prompt cache: {exc}", file=sys.stderr)
    return [binary, "exec", "resume", fork, *options, prompt]


def main() -> None:
    command = command_for(sys.argv[1], sys.argv[2:])
    sys.stderr.flush()
    # Same process, so Alloy's time limit, signals and stdin reach Codex itself.
    os.execv(command[0], command)


if __name__ == "__main__":
    main()
