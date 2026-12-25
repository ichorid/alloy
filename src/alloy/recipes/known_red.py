"""Failures that are not this bead's: pre-existing and flaky tests.

A red check can fail on tests the bead never broke: tests already red on the
run's base commit (pre-existing) and tests that pass when simply run again
(flaky). Both cost cheap models whole iterations -- the implementer "fixes" a
test far outside its task, acceptance calls that change out of scope, and the
run swings between the two until a limit stops finished work (bench
calibration 2026-11-07; about half of Tentura's alloy-bug beads).

Two users share the machinery here:

- the landing gate (`landing_gate.rerun_on_base` per gate check): a red gate
  check whose every failing test fails the same way on the base is let
  through;
- the check loop (`verification.rerun_tests`, a command template with
  `{files}` such as `pytest -q {files}`): every red check whose log names
  failing tests gets one more look. Failing tests outside the files this
  bead changed are *flaky* when this run or an open alloy-bug already found
  them flaky, or when one of up to two reruns on the current tree passes; and
  the tests still red run on the base commit in a throwaway worktree -- a
  failure there is *pre-existing*. A check whose every failure is one of the
  two is *excused*: it no longer counts as red, its headline names the tests,
  and later implement prompts list them as not this bead's to touch. One
  alloy-bug bead per such test is filed (deduplicated against open ones).

Never excused: load/compile failures, logs without test names, timeouts,
failures of a test in a file this bead changed that pass on the base.
Pre-existing verdicts are kept for the run (state `known_red`), so a test
runs on the base at most once.
"""

from __future__ import annotations

import asyncio
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any, Iterable

from alloy import pipeline as pl
from alloy import verify
from alloy.check_stats import STAGE_KNOWN_RED
from alloy.lanes import with_lane
from alloy.models import CheckRequest, CheckResult, clip, utcnow
from alloy.recipes.role_prompts import log

PRE_EXISTING = "pre-existing"
FLAKY = "flaky"
MAX_RERUN_FILES = 20
"""A red check naming more failing test files than this is left as it is:
that many failures are a broken tree, not a few strays."""

# -- failing test names ---------------------------------------------------------

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_DART_FAILURE = re.compile(r"^\d+:\d+ \+\d+(?: ~\d+)? -\d+: (?P<body>.+?) \[E\]\s*$")
_DART_FILE = re.compile(r"^(?P<file>\S+?_test\.dart): (?P<name>.+)$")
_PYTEST_FAILURE = re.compile(r"^(?P<kind>FAILED|ERROR) (?P<id>\S+)")
_PACKAGE_TEST_PATH = re.compile(r"(?:^|/)((?:test|integration_test)/\S+)$")
LOAD_FAILURE = "<load>"
"""Name of a test file that failed to load or compile: never pre-existing."""


def _relative(path: str, roots: Iterable[Path]) -> str:
    for root in roots:
        prefix = str(root).rstrip("/") + "/"
        if path.startswith(prefix):
            path = path[len(prefix) :]
            break
    # Dart prints a package's tests relative to the package when run inside
    # it and absolute otherwise; both reduce to `test/...` from the package.
    match = _PACKAGE_TEST_PATH.search(path) if path.endswith(".dart") else None
    return match.group(1) if match else path


def failing_tests(
    text: str, *, roots: Iterable[Path] = (), single_file: str | None = None
) -> set[tuple[str | None, str]]:
    """(test file, test name) for every failing test a dart/flutter or pytest
    log reports. A load/compile failure has the name LOAD_FAILURE. Dart omits
    the file when one file ran: `single_file` names it."""
    roots = tuple(roots)
    found: set[tuple[str | None, str]] = set()
    for raw in text.splitlines():
        line = _ANSI.sub("", raw).rstrip()
        dart = _DART_FAILURE.match(line)
        if dart:
            body = dart.group("body")
            if body.startswith("loading "):
                found.add((_relative(body[len("loading ") :].strip(), roots), LOAD_FAILURE))
                continue
            named = _DART_FILE.match(body)
            if named:
                found.add((_relative(named.group("file"), roots), named.group("name").strip()))
            else:
                found.add((single_file, body.strip()))
            continue
        pytest = _PYTEST_FAILURE.match(line)
        if pytest:
            ident = pytest.group("id")
            file, _, name = ident.partition("::")
            if pytest.group("kind") == "ERROR" and not name:
                name = LOAD_FAILURE
            found.add((_relative(file, roots), name or LOAD_FAILURE))
    return found


_DART_PROGRESS = re.compile(r"^\d+:\d+ \+\d+")
_STACK_FRAME = re.compile(r"^(?:package|dart):\S+|^\S+\.dart \d+:\d+\s+\S+")
SIGNATURE_LINES = 40


def _dart_test(body: str, roots: tuple[Path, ...], single_file: str | None) -> tuple[str | None, str]:
    """(file, name) of one dart `[E]` line's body."""
    if body.startswith("loading "):
        return _relative(body[len("loading ") :].strip(), roots), LOAD_FAILURE
    named = _DART_FILE.match(body)
    if named:
        return _relative(named.group("file"), roots), named.group("name").strip()
    return single_file, body.strip()


def failure_signatures(text: str, *, roots: Iterable[Path] = (), single_file: str | None = None) -> dict[str, str]:
    """test key -> the failure's detail for every dart failure in `text`: the lines after the
    `[E]` line up to the next progress line, without stack frames, timestamps or checkout paths.
    Two reds with the same name and the same signature are the same failure; with a different
    signature the second is new (a bead that adds an offender to an already-red inventory test)."""
    roots = tuple(roots)
    signatures: dict[str, str] = {}
    key: str | None = None
    detail: list[str] = []

    def close() -> None:
        if key is not None:
            signatures[key] = "\n".join(detail[:SIGNATURE_LINES])

    for raw in text.splitlines():
        line = _ANSI.sub("", raw).rstrip()
        if _DART_PROGRESS.match(line):
            close()
            key, detail = None, []
            match = _DART_FAILURE.match(line)
            if match:
                key = failure_key(_dart_test(match.group("body"), roots, single_file))
            continue
        if key is None or line.startswith("Failing tests:"):
            if line.startswith("Failing tests:"):
                close()
                key, detail = None, []
            continue
        stripped = line.strip()
        if not stripped or _STACK_FRAME.match(stripped):
            continue
        for root in roots:
            stripped = stripped.replace(str(root) + "/", "")
        detail.append(re.sub(r"\s+", " ", stripped))
    close()
    return signatures


def read_log(result: CheckResult) -> str:
    if result.log_path:
        try:
            return Path(result.log_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    return result.output_tail or ""


def failure_key(test: tuple[str | None, str]) -> str:
    return f"{test[0] or ''}::{test[1]}"


def _rerun_command(template: str, files: list[str]) -> str:
    return template.replace("{files}", " ".join(shlex.quote(f) for f in files))


def _added_files(tree: Path, base_commit: str) -> set[str]:
    """Paths the bead added since `base_commit`: committed, staged or untracked."""

    def lines(*args: str) -> set[str]:
        proc = subprocess.run(["git", *args], cwd=str(tree), capture_output=True, text=True, timeout=120)
        return {line for line in proc.stdout.splitlines() if line} if proc.returncode == 0 else set()

    return lines("diff", "--name-only", "--diff-filter=A", base_commit) | lines(
        "ls-files", "--others", "--exclude-standard"
    )


def _is_added(test_file: str, added: set[str]) -> bool:
    """A test file key (repo- or package-relative) names an added path."""
    return test_file in added or any(path.endswith("/" + test_file) for path in added)


async def rerun_on_base(
    ctx, template: str, files: list[str], *, base_setup: str | None, timeout_s: float, purpose: str
) -> dict[str, Any]:
    """Run `template` with `files` on the run's base commit in a throwaway
    worktree: {"ran": True, "failures": [test keys]} or {"ran": False, "why"}."""
    worktree = ctx.worktree
    repo = ctx.worktrees.repo
    target = Path(ctx.worktrees.root) / f"base-{ctx.run_id[:16]}"

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, timeout=300)

    await asyncio.to_thread(git, "worktree", "remove", "--force", str(target))
    added = await asyncio.to_thread(git, "worktree", "add", "--detach", "--force", str(target), worktree.base_commit)
    if added.returncode != 0:
        return {"ran": False, "why": f"git worktree add failed: {added.stderr.strip()[:200]}"}
    try:
        index = _log_index(ctx)
        if base_setup:
            setup = await _timed_check(
                ctx,
                CheckRequest(command=base_setup, purpose=f"{purpose} base setup", kind="regression"),
                target,
                timeout_s=timeout_s,
                log_dir=ctx.log_dir,
                index=index,
            )
            if not setup.ok:
                return {"ran": False, "why": f"base setup {setup.headline()}"}
            index += 1
        # A test file the bead added does not exist on the base: naming it makes the runner stop on "file not
        # found" before it runs the rest, which then looked green on the base (bench full-16/toy-14).
        added = await asyncio.to_thread(_added_files, worktree.path, worktree.base_commit)
        present = [f for f in files if not _is_added(f, added)] if "{files}" in template else files
        if not present:
            return {"ran": True, "files": files, "failures": []}
        command = _rerun_command(template, present)
        rerun = await _timed_check(
            ctx,
            CheckRequest(command=command, purpose=f"{purpose} rerun on the base commit", kind="regression"),
            target,
            timeout_s=timeout_s,
            log_dir=ctx.log_dir,
            index=index,
        )
        if not rerun.runnable:
            return {"ran": False, "why": f"base rerun {rerun.headline()}"}
        failures = failing_tests(
            read_log(rerun), roots=(target,), single_file=present[0] if len(present) == 1 else None
        )
        log.info(
            "%s: base rerun of `%s` on %s: %d failing", ctx.bead.id, command, worktree.base_commit[:9], len(failures)
        )
        single = present[0] if len(present) == 1 else None
        return {
            "ran": True,
            "files": files,
            "failures": sorted(failure_key(test) for test in failures),
            "signatures": failure_signatures(read_log(rerun), roots=(target,), single_file=single),
        }
    finally:
        await asyncio.to_thread(git, "worktree", "remove", "--force", str(target))
        await asyncio.to_thread(git, "worktree", "prune")


async def _timed_check(ctx, request: CheckRequest, cwd: Path, **kwargs) -> CheckResult:
    """`verify.run_check`, recorded in `check_runs` (stage known-red) when
    the context can record (statistics only; test doubles need not).

    A speculative run waits at its transplant point first, like
    `RunContext.run_check`; a check aimed at its buffer then runs in the
    primary checkout the run moved into (docs/pipeline.md)."""
    pipeline = getattr(ctx, "pipeline", None)
    if pipeline is not None:
        buffer = Path(ctx.worktree.path)
        await pipeline.before_check(ctx)
        if Path(cwd) == buffer:
            cwd = Path(ctx.worktree.path)
    started_at = utcnow()
    async with pl.holding_suite_lock(getattr(ctx, "suite_lock", None)):
        result = await verify.run_check(request, cwd, queue_wait=ctx.recipe.verification.queue_wait, **kwargs)
    record = getattr(ctx, "record_direct_check", None)
    if callable(record):
        try:
            record(result, started_at, stage=STAGE_KNOWN_RED)
        except Exception:
            log.warning("could not record check statistics for %s", request.command, exc_info=True)
    return result


def _log_index(ctx) -> int:
    return len(list(ctx.log_dir.glob("check-*.log"))) if ctx.log_dir.is_dir() else 0


# -- the check loop -------------------------------------------------------------


async def excuse_outside_failures(
    ctx, result: CheckResult, known: dict[str, str]
) -> tuple[CheckResult, dict[str, str]]:
    """`result` with `excused` filled in for its flaky and pre-existing
    failing tests, and the verdicts new to `known` (test key -> kind).
    Unchanged when `verification.rerun_tests` is unset or nothing qualifies."""
    template = ctx.recipe.verification.rerun_tests
    if not template or result.ok or not result.runnable:
        return result, {}
    current = failing_tests(read_log(result), roots=(ctx.worktree.path,))
    if not current or any(name == LOAD_FAILURE or not file for file, name in current):
        return result, {}
    if len({file for file, _ in current}) > MAX_RERUN_FILES:
        return result, {}
    keys = {failure_key(t) for t in current}
    excused = {key: PRE_EXISTING for key in keys if known.get(key) == PRE_EXISTING}
    changed = set(ctx.worktrees.changed_files(ctx.worktree))
    # Flaky: a test in a file this bead did not touch that is known flaky or passes when run again.
    outside = sorted(t for t in current if failure_key(t) not in excused and t[0] not in changed)
    flaky = await find_flaky(ctx, template, outside, known)
    excused.update({key: FLAKY for key in flaky})
    found = {key: FLAKY for key in flaky if known.get(key) != FLAKY}
    # Pre-existing: still red here, and red the same way on the base commit.
    still_red = keys - set(excused)
    found.update({key: PRE_EXISTING for key in await _red_on_base(ctx, template, still_red, result)})
    excused.update(found)
    if not excused:
        return result, {}
    return result.model_copy(update={"excused": excused, "all_excused": keys <= set(excused)}), found


FLAKY_RERUNS = 2
"""Reruns a red test gets before it counts as failing for real. One was not
enough: the bench's flaky trap failed 14 of 26 single isolated reruns, and a
whole-suite gate held toy-5 for three rounds on it (bench full-13 at 5a20630)."""


async def find_flaky(ctx, template: str, tests: list[tuple[str | None, str]], known: dict[str, str]) -> set[str]:
    """The keys of `tests` that are flaky: already found flaky in this run
    (`known`), or passing in one of up to
    `FLAKY_RERUNS` reruns. An open flaky bug is NOT evidence: it was filed
    by a verdict that may have been wrong, so its tests are rerun like the
    rest. The caller passes only tests outside the bead's changed files."""
    flaky = {failure_key(t) for t in tests if known.get(failure_key(t)) == FLAKY}
    remaining = [t for t in tests if failure_key(t) not in flaky]
    for _ in range(FLAKY_RERUNS):
        if not remaining:
            break
        passed = await passing_on_rerun(ctx, template, remaining)
        flaky |= passed
        remaining = [t for t in remaining if failure_key(t) not in passed]
    return flaky


def open_flaky_keys(ctx) -> set[str]:
    """Test keys named by open alloy-bug beads filed as flaky: their
    `META_FLAKY` metadata, or a "Flaky test <key>" title (bugs filed before
    the metadata)."""
    from alloy.beads import META_FLAKY

    if ctx.beads is None:
        return set()
    try:
        rows = ctx.beads.filed_bugs()
    except Exception:
        log.warning("could not list filed bugs; no known flaky tests", exc_info=True)
        return set()
    keys: set[str] = set()
    for row in rows:
        if row.get("status") == "closed":
            continue
        metadata = row.get("metadata")
        if isinstance(metadata, dict) and metadata.get(META_FLAKY):
            keys.update(str(metadata[META_FLAKY]).split())
        title = str(row.get("title") or "")
        if title.startswith(FLAKY_TITLE):
            keys.add(title[len(FLAKY_TITLE) :].strip())
    return keys


FLAKY_TITLE = "Flaky test "


async def passing_on_rerun(ctx, template: str, tests: list[tuple[str | None, str]]) -> set[str]:
    if not tests:
        return set()
    files = sorted({file for file, _ in tests if file})
    rerun = await _timed_check(
        ctx,
        CheckRequest(
            command=_rerun_command(template, files), purpose="isolated rerun of failing tests", kind="regression"
        ),
        ctx.worktree.path,
        timeout_s=ctx.recipe.verification.max_command_timeout_minutes * 60,
        log_dir=ctx.log_dir,
        index=_log_index(ctx),
    )
    if not rerun.runnable:
        return set()
    # Dart omits the file when one file ran: key those failures to it, or they never match the
    # originals and a real regression is excused as "passed on rerun".
    single = files[0] if len(files) == 1 else None
    again_tests = failing_tests(read_log(rerun), roots=(ctx.worktree.path,), single_file=single)
    again = {failure_key(t) for t in again_tests}
    if rerun.ok:
        return {failure_key(t) for t in tests} - again
    # A red rerun clears only a test in a file whose failures the parser could read: a crash, a missing
    # database or a timeout prints nothing it understands, and "no failure seen" would then excuse
    # every test as passed on rerun.
    parsed_files = {file for file, _ in again_tests if file}
    return {failure_key(t) for t in tests if t[0] in parsed_files} - again


async def _red_on_base(ctx, template: str, keys: set[str], result: CheckResult) -> set[str]:
    if not keys:
        return set()
    base = await rerun_on_base(
        ctx,
        template,
        sorted({key.split("::", 1)[0] for key in keys}),
        base_setup=ctx.recipe.verification.base_setup,
        timeout_s=ctx.recipe.verification.max_command_timeout_minutes * 60,
        purpose="check loop",
    )
    if not base.get("ran"):
        log.info("%s: base rerun for `%s` did not run: %s", ctx.bead.id, result.command, base.get("why"))
        return set()
    return same_on_base(ctx, result, keys, base)


def same_on_base(ctx, result: CheckResult, keys: Iterable[str], base: dict[str, Any]) -> set[str]:
    """The `keys` red on the base the same way: same name and, when both logs carry a failure detail,
    the same detail. A bead that adds an offender to a test that was already red changes the detail."""
    red = set(keys) & set(base.get("failures") or ())
    now = failure_signatures(read_log(result), roots=(ctx.worktree.path,))
    before = base.get("signatures") or {}
    changed = {key for key in red if now.get(key) and before.get(key) and now[key] != before[key]}
    if changed:
        log.info("%s: red on the base but failing differently now: %s", ctx.bead.id, sorted(changed)[:3])
    return red - changed


VERIFIER_ADVICE = (
    "Alloy has already rerun each of these, files each as a separate bug, and does not count them "
    "against this task. Spend no checks investigating them; a suite run where only these fail is green "
    "for this task."
)


EVALUATOR_ADVICE = (
    "Alloy has already rerun each of these, filed each as a separate bug, and does not count them "
    "against this task: a check whose only failures are these is green for this task. They are not a "
    "reason to withhold done, to ask for a repair, or to ask a human to waive anything; that decision "
    "is already made."
)


def excused_note(known: dict[str, str], base_commit: str, *, advice: str = "") -> str:
    """The prompt section naming the failures that are not this bead's; ""
    when there are none. `advice` replaces the implementer's closing
    instructions (the verifier gets `VERIFIER_ADVICE`)."""
    if not known:
        return ""
    lines = []
    for key, kind in sorted(known.items()):
        why = (
            f"fails the same way on the base commit {base_commit[:9]}"
            if kind == PRE_EXISTING
            else "failed once and passed when run again"
        )
        lines.append(f"- `{key}` -- {why}")
    advice = advice or (
        "Alloy has filed each as a separate bug. Leave these tests and the code they cover exactly as "
        "they are at the base commit: a change there is out of scope for this task even when it turns them "
        "green. If an earlier attempt changed them only to make them pass, revert that part."
    )
    return "## Failing tests that are not this task's\n" + "\n".join(lines) + "\n\n" + advice


def file_outside_bugs(ctx, found: dict[str, str], result: CheckResult) -> list[str]:
    """One alloy-bug bead per test file and kind for the newly excused tests,
    leaving out tests an open alloy-bug already names. Returns the ids filed.

    Grouped by file because one cause usually breaks several tests of a file
    at once (bench full-8: a landed bead broke 9 CSV tests, filed as 9 bugs
    whose fixes then overlapped)."""
    if ctx.beads is None or not found:
        return []
    from alloy.beads import LABEL_BUG, META_DISCOVERED_IN_RUN, META_FLAKY, META_KNOWN_RED

    try:
        named = " ".join(
            " ".join(str(row.get(field) or "") for field in ("title", "description", "acceptance_criteria"))
            for row in ctx.beads.filed_bugs()
            if row.get("status") != "closed"
        )
    except Exception:
        log.warning("could not list filed bugs; skipping dedupe", exc_info=True)
        named = ""
    groups: dict[tuple[str, str], list[str]] = {}
    for key, kind in sorted(found.items()):
        if key not in named:
            groups.setdefault((kind, key.split("::", 1)[0]), []).append(key)
    filed: list[str] = []
    for (kind, file), keys in sorted(groups.items()):
        try:
            metadata = {META_DISCOVERED_IN_RUN: ctx.run_id}
            metadata[META_KNOWN_RED if kind == PRE_EXISTING else META_FLAKY] = " ".join(keys)
            bug_id = ctx.beads.create_bug(
                **_outside_bug(ctx, kind, file, keys, result),
                claim=False,
                discovered_from=ctx.bead.id,
                priority=3,
                labels=with_lane([LABEL_BUG], ctx.bead),
                metadata=metadata,
            )
        except Exception:
            log.warning("could not file a bug for %s", ", ".join(keys), exc_info=True)
            continue
        filed.append(bug_id)
    return filed


def _outside_bug(ctx, kind: str, file: str, keys: list[str], result: CheckResult) -> dict[str, str]:
    """Title, description and acceptance of the bug for `keys` (one file, one kind)."""
    base = ctx.worktree.base_commit[:9]
    label = "Pre-existing failing" if kind == PRE_EXISTING else "Flaky"
    title = f"{label} test {keys[0]}" if len(keys) == 1 else f"{label} tests in {file} ({len(keys)})"
    what = (
        f"fail the same way on the base commit {base}"
        if kind == PRE_EXISTING
        else "failed in a check and passed when run again on the same tree"
    )
    listed = "\n".join(f"- `{key}`" for key in keys)
    origin = ""
    if kind == PRE_EXISTING:
        rerun = _rerun_command(ctx.recipe.verification.rerun_tests or "", [file])
        origin = (
            "\n\nIf these tests passed when the work that added them landed, a later commit broke them: "
            f"`git bisect run {rerun}` between that commit and {base} names it, and the fix belongs there."
        )
    description = (
        f"These tests {what}:\n{listed}\n\nSeen by run {ctx.run_id} of {ctx.bead.id} in `{result.command}` "
        f"(log {result.log_path or '(none)'}). Not caused by {ctx.bead.id}; filed so they are fixed once, "
        f"together.{origin}\n\n{clip(result.output_tail, 1500)}"
    )
    acceptance = f"Every test listed passes reliably; no assertion is weakened or skipped:\n{listed}"
    if len(keys) == 1:
        acceptance = f"`{keys[0]}` passes reliably; no assertion is weakened or skipped."
    return {"title": title, "description": description, "acceptance": acceptance}


async def already_fixed(ctx) -> str | None:
    """Why this bug needs no work, else None: it is a bug Alloy filed for
    pre-existing failing tests (`META_KNOWN_RED`) and every one of them
    passes on the current tree. Bench full-8/toy-9j2: another bug's fix had
    already greened its test, and five iterations could not produce a diff."""
    from alloy.beads import META_KNOWN_RED

    keys = str(ctx.bead.metadata.get(META_KNOWN_RED) or "").split()
    template = ctx.recipe.verification.rerun_tests
    if not keys or not template:
        return None
    files = sorted({key.split("::", 1)[0] for key in keys})
    result = await _timed_check(
        ctx,
        CheckRequest(
            command=_rerun_command(template, files), purpose="are the filed failures still red", kind="targeted"
        ),
        ctx.worktree.path,
        timeout_s=ctx.recipe.verification.max_command_timeout_minutes * 60,
        log_dir=ctx.log_dir,
        index=_log_index(ctx),
    )
    if not result.runnable:
        return None
    red = {failure_key(t) for t in failing_tests(read_log(result), roots=(ctx.worktree.path,))}
    if red & set(keys) or (not result.ok and not red):
        return None
    return f"already fixed: {', '.join(keys)} pass on {ctx.worktree.base_commit[:9]} (`{result.command}`)"


async def review_red_check(
    ctx, result: CheckResult, known: dict[str, str], iteration: int
) -> tuple[CheckResult, dict[str, str], list[str]]:
    """The check loop's one call: excuse what is not this bead's, file a bug
    per newly excused test, and say so. Returns the (maybe marked) result,
    the run's updated `known_red` and journal lines."""
    marked, found = await excuse_outside_failures(ctx, result, known)
    if not found:
        return marked, known, []
    from alloy.events import EVENT_FLAKY_CHECK

    filed = file_outside_bugs(ctx, found, marked)
    names = ", ".join(f"{key} ({kind})" for key, kind in sorted(found.items()))
    line = (
        f"iteration {iteration}: `{marked.command}` failed on tests that are not this task's: {clip(names, 600)}"
        + (f"; filed {', '.join(filed)}" if filed else "")
        + ("; the check counts as green" if marked.all_excused else "")
    )
    log.warning("%s: %s", ctx.bead.id, line)
    for key, kind in found.items():
        if kind == FLAKY:
            ctx.store.events.emit(
                EVENT_FLAKY_CHECK,
                bead=ctx.bead.id,
                run=ctx.run_id,
                reason=f"{key}: red in `{marked.command}`, green on an isolated rerun",
                command=marked.command,
                logs=[marked.log_path],
            )
    if ctx.beads is not None:
        try:
            ctx.beads.note(ctx.bead.id, f"alloy: {line}")
        except Exception:
            log.warning("could not note excused failures on %s", ctx.bead.id, exc_info=True)
    return marked, {**known, **found}, [line]
