"""Which verifier commands are gate-only (`verification.gate_only`).

A recipe lists regexes for the commands it reserves for the landing gate --
in Tentura the whole-suite `run_tests.sh` profiles. The verifier spells the
same suite many ways (real proposals from `.alloy/logs`):

    AFFECTED_FULL=1 ./scripts/run_tests.sh client-affected
    env -u INVITATION_TTL AFFECTED_FULL=1 scripts/run_tests.sh server-affected
    bash -o pipefail -c 'scripts/run_tests.sh server-affected 2>&1 | tail -n 80'
    scripts/test_job.sh start -- bash -c 'for profile in client-gates client-all; do
        scripts/run_tests.sh "$profile" || rc=1; done'

`is_gate_only` matches every pattern against the raw command (as before) and
against each simple command found inside it, in a canonical form: leading
`VAR=value` assignments and `env`/`nice`/`timeout`/`time`/`exec` wrappers
dropped, `bash -c '...'` and `wrapper -- CMD` unwrapped, a `./` prefix and
the script's leading options (`-j 4`, `--dry-run`, `-n`) removed, and a
`for VAR in a b c` loop variable expanded to each of its values. Only the
canonical forms are new; a raw match still counts, so nothing that was
gate-only before stops being gate-only.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Iterator, Sequence

GATE_ONLY_REFUSAL = (
    "gate-only, runs at landing: a whole-suite command is never a check here; "
    "the landing gate runs it on the final tree after verification stops"
)
"""`CheckResult.refused` of a gate-only proposal (starts with the historical
"gate-only, runs at landing", which journals and the manager match)."""

_SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", "\n", "|&", ";;"}
_REDIRECTS = {">", ">>", "<", ">&", "<&", "&>", ">|", "<<", "<<<", "&>>"}
_WRAPPERS = {"env", "nice", "time", "exec", "command", "nohup", "stdbuf", "ionice", "chrt"}
_SHELLS = {"bash", "sh", "zsh", "dash"}
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_VARIABLE = re.compile(r"^\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?$")
_NUMBER = re.compile(r"^\d+[smhd]?$")
_MAX_DEPTH = 4


def _tokens(command: str) -> list[str] | None:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return None


def _simple_commands(tokens: list[str]) -> Iterator[list[str]]:
    """Split a token stream at shell operators, dropping redirections."""
    current: list[str] = []
    skip_target = False
    for token in tokens:
        if skip_target:
            skip_target = False
            continue
        if token in _REDIRECTS:
            skip_target = True
            if current and current[-1].isdigit():
                current.pop()  # the fd of `2>&1`
            continue
        if token in _SEPARATORS:
            if current:
                yield current
            current = []
            continue
        current.append(token)
    if current:
        yield current


def _strip_prefix(words: list[str]) -> list[str]:
    """Drop `VAR=x` assignments and wrapper programs (with their options)."""
    index = 0
    while index < len(words):
        word = words[index]
        if _ASSIGNMENT.match(word):
            index += 1
            continue
        name = word.rsplit("/", 1)[-1]
        if name in _WRAPPERS:
            index += 1
            while index < len(words) and words[index].startswith("-"):
                option = words[index]
                index += 1
                # `env -u NAME`, `nice -n 19`, `chrt --idle 0`, `ionice -c 3`
                if option in {"-u", "-n", "-c", "--unset", "--idle", "-o", "-e"} and index < len(words):
                    index += 1
            if name == "chrt" and index < len(words) and words[index].isdigit():
                index += 1
            continue
        if name == "timeout":
            index += 1
            while index < len(words) and words[index].startswith("-"):
                index += 1
            if index < len(words) and _NUMBER.match(words[index]):
                index += 1
            continue
        break
    return words[index:]


def _canonical(words: list[str]) -> str:
    """`./scripts/x.sh -j 4 --dry-run profile args` -> `scripts/x.sh profile args`."""
    program = words[0]
    if program.startswith("./"):
        program = program[2:]
    rest = words[1:]
    index = 0
    while index < len(rest) and rest[index].startswith("-") and rest[index] != "--":
        option = rest[index]
        index += 1
        if len(option) == 2 and index < len(rest) and _NUMBER.match(rest[index]):
            index += 1  # `-j 4`
    return " ".join([program, *rest[index:]])


def _expansions(words: list[str], loops: dict[str, list[str]]) -> list[list[str]]:
    """`words` with each `$VAR` of a known for-loop replaced by every value."""
    variants = [words]
    for position, word in enumerate(words):
        match = _VARIABLE.match(word)
        if match and match.group(1) in loops:
            variants = [
                [*variant[:position], value, *variant[position + 1 :]]
                for variant in variants
                for value in loops[match.group(1)]
            ]
    return variants


def simple_commands(command: str, *, depth: int = 0) -> list[str]:
    """Every simple command inside `command`, canonical (see module doc)."""
    tokens = _tokens(command)
    if tokens is None:
        return []
    found: list[str] = []
    loops: dict[str, list[str]] = {}
    for words in _simple_commands(tokens):
        if words and words[0] in {"do", "then", "else", "elif", "if", "while", "until", "!", "{"}:
            words = words[1:]
        if len(words) >= 3 and words[0] == "for" and words[2] == "in":
            loops[words[1]] = words[3:]
            continue
        words = _strip_prefix(words)
        if not words or words[0] in {"done", "fi", "}", "esac"}:
            continue
        for variant in _expansions(words, loops):
            found.append(_canonical(variant))
            if depth >= _MAX_DEPTH:
                continue
            inner = _inner_command(variant)
            if inner:
                found.extend(simple_commands(inner, depth=depth + 1))
    return found


def _inner_command(words: list[str]) -> str | None:
    """The command a shell (`bash -c 'X'`) or a wrapper (`w ... -- X`) runs."""
    name = words[0].rsplit("/", 1)[-1]
    if name in _SHELLS:
        for index, word in enumerate(words[1:], start=1):
            if word == "-c" or (word.startswith("-") and not word.startswith("--") and word.endswith("c")):
                return words[index + 1] if index + 1 < len(words) else None
        return None
    if "--" in words[1:]:
        tail = words[words.index("--", 1) + 1 :]
        return shlex.join(tail) if tail else None
    return None


def is_gate_only(command: str, patterns: Iterable[re.Pattern[str]]) -> bool:
    """`command` runs something a `verification.gate_only` pattern names."""
    patterns = tuple(patterns)
    if not patterns:
        return False
    if any(pattern.search(command) for pattern in patterns):
        return True
    return any(pattern.search(form) for form in simple_commands(command) for pattern in patterns)


def gate_only_commands(checks: Sequence[dict]) -> list[str]:
    """The distinct commands among `checks` refused as gate-only."""
    seen: list[str] = []
    for check in checks:
        if str(check.get("refused") or "").startswith("gate-only") and check.get("command") not in seen:
            seen.append(str(check.get("command")))
    return seen


def gate_only_note(gate_commands: Sequence[str]) -> str:
    """The verifier prompt's paragraph for a recipe with gate-only commands."""
    listed = ""
    if gate_commands:
        listed = " For this diff it runs: " + ", ".join(f"`{command}`" for command in gate_commands) + "."
    return (
        "## Whole suites are not checks\n"
        "Whole-suite commands this recipe reserves for the landing gate (such as the project's "
        "`*-affected`, `*-all`, `*-unit` and `*-regression` suites, however spelled or wrapped) "
        "are refused and never run here: the landing gate runs them on the final tree after you stop."
        f"{listed} Verify with the tests written for this task and targeted checks for what the diff "
        "touches; when those are green, stop."
    )
