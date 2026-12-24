#!/usr/bin/env python3
"""Stand-in for a coding-agent CLI.

Emits the exact JSON envelope of the harness it impersonates, so the real
adapters are exercised, and records every invocation. Behaviour comes from
$ALLOY_FAKE_CONFIG, keyed by the role inferred from the prompt -- which keeps
tests readable without coupling them to argv order.
"""

import json
import os
import re
import sys
import time
from pathlib import Path

DEFAULT_ESTIMATE_STRUCTURED = {
    "complexity": "simple",
    "reason": "single-file helper with obvious tests",
    "confidence": 0.9,
}

ROLE_MARKERS = [
    ("timeout_resume", "Alloy stopped your previous turn"),
    ("review", "You are statically reviewing a finished coding task"),
    ("context", "You are gathering context"),
    ("estimate", "You are estimating how hard this task is"),
    ("refine", "You are refining a task before anyone works on it"),
    ("tests_review", "You are an independent reviewer of the tests"),
    ("tests", "Write failing tests"),
    ("triage", "You are triaging a bug report"),
    ("scope", "You are deciding whether a bug fix is safe to merge"),
    ("implement", "Implement the smallest change"),
    ("implement", "Implement this task yourself, end to end"),
    ("verifier", "You are choosing the next verification check"),
    ("acceptance", "You are deciding whether there is enough evidence"),
    ("judge", "You are judging whether"),
    ("critic", "You are one of several independent critics"),
    ("synthesize", "Several independent critics reviewed"),
    ("harvest", "You are harvesting a durable lesson"),
    ("memory_reviewer", "You are reviewing project memory"),
]


def find_prompt(argv: list[str]) -> tuple[str, str]:
    """The prompt is whichever argument carries a role marker; a schema argument
    sits alongside it and must not be mistaken for it."""
    candidates = [sys.stdin.read()] if "-" in argv else argv
    for arg in candidates:
        if arg.startswith("Your answer was rejected"):
            return re.findall(r"exactly one key, `(\w+)`", arg)[-1], arg
    for arg in candidates:
        for role, marker in ROLE_MARKERS:
            if marker in arg:
                return role, arg
    prompt = candidates[0] if "-" in argv else sys.stdin.read()
    if prompt:
        for role, marker in ROLE_MARKERS:
            if marker in prompt:
                return role, prompt
        return "unknown", prompt
    candidates = [a for a in argv if not a.startswith("-")]
    return "unknown", max(candidates, key=len) if candidates else ""


def has_positional(options: list[str]) -> bool:
    """Whether anything but options follows `codex exec fork ID`."""
    rest = iter(options)
    for arg in rest:
        if arg in ("-c", "--model"):
            next(rest, None)
        elif arg == "-" or not arg.startswith("-"):
            return True
    return False


def find_resume(argv: list[str]) -> str | None:
    """The session id passed to `--resume <id>` (claude, cursor) or
    `exec resume <id>` (codex), if any -- not a fork."""
    if argv[:2] == ["exec", "resume"] and len(argv) > 2:
        return argv[2]
    if "--fork-session" in argv or "--fork" in argv:
        return None
    for index, arg in enumerate(argv[:-1]):
        if arg == "--resume":
            return argv[index + 1]
    return None


def find_fork(argv: list[str]) -> str | None:
    """The session id a call branches from: `exec fork <id>` (codex) or
    `--resume <id> --fork-session` (claude) or `--resume <id> --fork`
    (freehand)."""
    if argv[:2] == ["exec", "fork"] and len(argv) > 2:
        return argv[2]
    if "--fork-session" in argv or "--fork" in argv:
        for index, arg in enumerate(argv[:-1]):
            if arg == "--resume":
                return argv[index + 1]
    return None


def shared_tool_answer(argv: list[str], prompt: str, structured, text: str, entry: dict):
    """Like the real model, answer the shared StructuredOutput tool under the
    step's key; scripts keep giving the step's own answer. A `raw_structured`
    entry is sent as it is."""
    if "raw_structured" in entry:
        return entry["raw_structured"]
    asked = re.findall(r"exactly one key, `(\w+)`", prompt)
    if not asked or "--json-schema" not in argv:
        return structured
    step = asked[-1]
    if step == "implement":
        return {step: {"report": text}}
    return None if structured is None else {step: structured}


def take(config: dict, role: str, runner: str, counters: Path) -> dict:
    entry = config.get(f"{role}@{runner}", config.get(role))
    if entry is None:
        return {}
    if isinstance(entry, dict):
        return entry
    key = f"{role}@{runner}"
    state = json.loads(counters.read_text()) if counters.exists() else {}
    index = state.get(key, 0)
    state[key] = index + 1
    counters.write_text(json.dumps(state))
    return entry[min(index, len(entry) - 1)] if entry else {}


def apply_side_effects(entry: dict) -> None:
    if entry.get("pidfile"):
        Path(entry["pidfile"]).write_text(str(os.getpid()), encoding="utf-8")
    if entry.get("detached_child_pidfile"):
        # Like codex's sandbox helper: a grandchild in its own process group.
        import subprocess

        child = subprocess.Popen(["sleep", "300"], start_new_session=False, preexec_fn=os.setpgrp)
        Path(entry["detached_child_pidfile"]).write_text(str(child.pid), encoding="utf-8")
    for spec in entry.get("write", []):
        path = Path(spec["path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(spec["content"], encoding="utf-8")
    for path in entry.get("delete", []):
        Path(path).unlink(missing_ok=True)
    if entry.get("sh"):
        # An agent's own shell command (a raw test run, a build), with the
        # environment Alloy gave the harness.
        import subprocess

        subprocess.run(entry["sh"], shell=True, check=False)
    if entry.get("sleep"):
        time.sleep(float(entry["sleep"]))


def announce_thread(runner: str, entry: dict) -> None:
    """Real codex announces its thread first, before doing any work -- a call
    killed at the time limit has still printed it. So does freehand --json."""
    if runner.startswith("codex"):
        thread_id = str(entry.get("session_id", "fake-thread"))
        print(json.dumps({"type": "thread.started", "thread_id": thread_id}), flush=True)
    elif runner.startswith("freehand"):
        session = str(entry.get("session_id", "fake-freehand-session"))
        print(json.dumps({"type": "session", "id": session, "path": f"/fake/sessions/{session}"}), flush=True)


def _is_error(entry: dict, exit_code: int) -> bool:
    return bool(entry["is_error"]) if "is_error" in entry else exit_code != 0


def print_freehand(entry: dict, body: str, is_error: bool) -> None:
    """`freehand -p --json`: streamed text, then the result event, with the
    session's usage and the shim's `call_usage` for this call alone."""
    print(json.dumps({"type": "text", "delta": body}))
    session = str(entry.get("session_id", "fake-freehand-session"))
    result = {
        "type": "result",
        "status": entry.get("status", "error" if is_error else "done"),
        "summary": body,
        "session": f"/fake/sessions/{session}",
        "usage": {"input_tokens": 900, "cached_tokens": 800, "output_tokens": 90},
        "call_usage": {
            "input_tokens": 100,
            "cached_tokens": 60,
            "output_tokens": 20,
            "reasoning_tokens": 5,
            "model_calls": 2,
            "tool_calls": 1,
        },
    }
    print(json.dumps(result))


def main() -> int:
    runner = Path(sys.argv[0]).name
    argv = sys.argv[1:]
    if argv and argv[0].endswith("freehand_shim.py"):
        runner = "freehand"  # run as Freehand's interpreter, with the shim first
    if runner.startswith("codex") and argv[:2] == ["exec", "fork"] and not has_positional(argv[3:]):
        # Like a Codex without prompt-free forks: alloy.runners.codex_fork then
        # makes a plain fork (its other path: test_codex_fork.py).
        sys.stderr.write("a prompt is required\n")
        return 1
    role, prompt = find_prompt(argv)
    resume = find_resume(argv)

    workdir = Path(os.environ["ALLOY_FAKE_DIR"])
    workdir.mkdir(parents=True, exist_ok=True)
    config = json.loads(Path(os.environ["ALLOY_FAKE_CONFIG"]).read_text())
    entry = take(config, role, runner, workdir / "counters.json")
    if role == "estimate" and "structured" not in entry:
        entry = {**entry, "structured": DEFAULT_ESTIMATE_STRUCTURED}

    record = {
        "runner": runner,
        "role": role,
        "cwd": os.getcwd(),
        "argv": argv,
        "prompt": prompt,
    }
    if resume is not None:
        record["resume"] = resume
    fork = find_fork(argv)
    if fork is not None:
        record["fork"] = fork
    with (workdir / "calls.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")

    announce_thread(runner, entry)
    apply_side_effects(entry)

    text = entry.get("text", f"{runner} handled {role}")
    session_id = str(entry.get("session_id", "fake-session"))
    structured = entry.get("structured")
    exit_code = int(entry.get("exit", 0))
    if entry.get("stderr"):
        sys.stderr.write(entry["stderr"])

    envelope_is_error = _is_error(entry, exit_code)

    if runner.startswith("claude"):
        structured = shared_tool_answer(argv, prompt, structured, text, entry)
        envelope = {
            "type": "result",
            "subtype": "success",
            "is_error": envelope_is_error,
            "result": text,
            "session_id": session_id,
            "num_turns": 1,
            "total_cost_usd": 0.01,
            "usage": {"input_tokens": 100, "output_tokens": 20},
        }
        if structured is not None:
            envelope["structured_output"] = structured
        print(json.dumps(envelope))
    elif runner.startswith("codex"):
        if entry.get("codex_error") is not None:
            print(
                json.dumps(
                    {
                        "type": "error",
                        "message": str(entry["codex_error"]),
                    }
                )
            )
        if not entry.get("codex_error_only"):
            body = text if structured is None else json.dumps(structured)
            print(
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"id": "item_0", "type": "agent_message", "text": body},
                    }
                )
            )
        print(
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                }
            )
        )
    elif runner.startswith("cursor"):
        body = text if structured is None else json.dumps(structured)
        print(
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": envelope_is_error,
                    "duration_ms": 10,
                    "result": body,
                    "session_id": session_id,
                    "usage": {"inputTokens": 100, "outputTokens": 20},
                }
            )
        )
    elif runner.startswith("freehand"):
        print_freehand(entry, text if structured is None else json.dumps(structured), envelope_is_error)
    else:  # pi and any generic templated runner
        body = text if structured is None else json.dumps(structured)
        print(json.dumps({"result": body, "usage": {"input_tokens": 100}}))

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
