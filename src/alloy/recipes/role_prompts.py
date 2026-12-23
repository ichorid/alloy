"""Role prompt construction and shared presentation for the TDD recipe."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Sequence

from alloy.diffs import clip_diff_per_file
from alloy.handover import HANDOVER_CONTENT, clip_handover
from alloy.models import (
    CONTRADICTION_KEY_PREFIX,
    MEMORY_RENDER_HEADER,
    REVIEW_PROTECTED_KEYS,
    Attempt,
    BugReport,
    CheckRequest,
    CheckResult,
    ContextPacket,
    ProjectMemory,
    ProjectSnapshot,
    ReviewPlan,
    VerifierAction,
    clip,
)
from alloy.prompts import assemble
from alloy.verify import (
    diff_derived_test_paths,
)

MAX_DIFF_CHARS = 12000
PER_FILE_DIFF_CHARS = 4000
"""Per-file budget inside MAX_DIFF_CHARS so one generated file cannot hide the rest."""
PROJECT_CONTEXT_CHARS = 6000
"""Hard cap on the project context packet handed to the scope and triage roles."""
REMEDIATION_MIN_AGENT_CALLS = 6
"""Recipe minimum for one remediation child (context, estimate, tests,
implement, verifier, judge); the pre-dispatch headroom estimate never goes
below this, so an empty alloy:calibration still gates deterministically."""
log = logging.getLogger(__name__)


def clip_diff(diff: str) -> str:
    """The diff as every prompt sees it: per-file clipped, then capped overall."""
    return clip_diff_per_file(diff, per_file=PER_FILE_DIFF_CHARS, total=MAX_DIFF_CHARS)


CONTEXT_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "relevant_files": {"type": "array", "items": {"type": "string"}},
        "check_hints": {"type": "array", "items": {"type": "string"}},
        "conventions": {"type": "array", "items": {"type": "string"}},
        "risks": {"type": "array", "items": {"type": "string"}},
        "memory_contradictions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "relevant_files", "conventions", "risks"],
    "additionalProperties": False,
}

# Agents kept writing `--plain-name=multi word name` unquoted; the split words
# came back as failed test files, indistinguishable from a real red check.
QUOTE_ARGUMENTS = """Quote every argument that contains spaces (`--plain-name='slug keeps dashes'`): unquoted, the
shell splits it and the test runner tries to load each extra word as a test file."""
QUOTE_ARGUMENTS_BULLET = "- " + QUOTE_ARGUMENTS.replace("\n", "\n  ")


BUG_PROTOCOL = """If you discover a defect in existing code outside this task's scope (not the failing tests \
you were asked to make pass, and not your own change), do not fix it or silently work around it.
If the defect blocks your task, stop and report it.
If it does not block your task, finish your work and append the report.
Use one <bug>...</bug> block per defect, with each field on its own line:
title: short description; where: file:line; evidence: what you ran or saw.
blocks_task: yes|no (your opinion; Alloy decides)."""


def _task_layer(brief: str, acceptance: str) -> str:
    return f"{brief}\n\n## Acceptance criteria\n{acceptance or '(none stated)'}"


def _run_layer(context: dict[str, Any] | None) -> str:
    return f"## Repository context\n{_render_context(context)}"


BEAD_DESIGN_OUTRANKS_MEMORY = "Bead design notes outrank project memory."


def _project_layer(memory: str) -> str:
    """The rendered project memory block plus the one sentence that ranks it
    below the bead's own design notes; empty when there is no memory."""
    return f"{memory}\n\n{BEAD_DESIGN_OUTRANKS_MEMORY}" if memory else ""


def _diff_section(diff: str) -> str:
    clipped = clip_diff(diff).rstrip("\n")
    return f"## Current diff\n```diff\n{clipped}\n```"


CONTEXT_STATIC = f"""You are gathering context for another agent that will implement this task.
Read the repository. Do not modify any file.

Produce a context packet:
- summary: how this repo is laid out and where this change belongs (<= 300 words)
- relevant_files: paths the implementer will most likely touch or read
- check_hints (optional): commands this repo's files, scripts or CI config suggest
  for running tests, lint or build; a verifier decides what actually runs
- conventions: naming, structure and style rules an outsider would get wrong
- risks: things that could make this change break something else
- memory_contradictions (optional): project memory entries the repository
  contradicts, each 'key: why'; the memory is left as is and flagged for review

{BUG_PROTOCOL}"""


def context_prompt(brief: str, acceptance: str, *, memory: str = "") -> str:
    return assemble(CONTEXT_STATIC, _project_layer(memory), "", _task_layer(brief, acceptance), "").text


ESTIMATE_STATIC = """You are estimating how hard this task is
You are read-only: do not modify any file. Choose one complexity level:
- simple: one file, obvious change, tests are the spec
- medium: a few files or one new concept
- complex: cross-cutting, concurrency, new subsystem, ambiguous acceptance

Return complexity, reason and confidence in the required structured output."""


def estimate_prompt(
    brief: str,
    acceptance: str,
    context: dict[str, Any],
    *,
    memory: str = "",
    calibration: str = "",
) -> str:
    """`calibration` is the rendered alloy:calibration line; only the estimate
    role sees it, so it joins the project layer here rather than the shared
    memory block."""
    return assemble(
        ESTIMATE_STATIC,
        _project_layer("\n\n".join(part for part in (memory, calibration) if part)),
        _run_layer(context),
        _task_layer(brief, acceptance),
        "",
    ).text


REFINE_STATIC = """You are refining a task before anyone works on it. You are read-only: do not modify any
file. The acceptance criteria decide what gets tested and what counts as done: whatever the
description asks for that no criterion names will be left out. Make the criteria cover the task.

- One criterion per behaviour the description or design notes name, each item of a list
  included ("AND/OR/NOT" is three behaviours).
- Each criterion concrete enough for a test: an input through the project's own interface and
  the exact expected result.
- Where the task is vague ("a few text functions", "like a spreadsheet does"), choose the
  conventional behaviour a user of such a tool expects, write it as a criterion, and record the
  choice in `assumptions`. Record assumptions instead of asking: an assumption states a choice
  you made, never a question or a decision left to the user.
- The repository context (summary, conventions, risks) is another agent's quick read of the code,
  not a requirement. Where it contradicts the description or the conventional behaviour, follow
  the conventional behaviour.
- Fit the code as it is. Read the project's interface and its tests first and use their
  conventions: indexing, command names, output and error format. Walk every example through
  step by step, with what each earlier command in it leaves behind (an undo undoes the last
  change, whatever it was), and write the result that walk gives. Leave out a criterion you
  cannot make consistent with the code and the other criteria.
- Stay inside this task. A behaviour one of the other open tasks covers is theirs: add no
  criterion for it, and none that needs one of them done first.
- Keep every existing criterion. Add nothing the task does not ask for, and give no
  implementation advice. At most 12 criteria.
- Map every criterion, the existing ones and yours, to the test that will prove it, in
  `evidence`: one row per criterion, "<criterion, in a few words> -> <test file to add or
  extend and what its test asserts>". Use the project's test layout and runner. A criterion no
  test can honestly prove (a manual measurement, a generated-file diff) names the shell check
  that verifies it instead. The tests role must cover every row.

Answer `decision` "refined" with `criteria` (the added ones only), `assumptions` and
`evidence`; "unchanged" (still with `evidence`) when the existing criteria already name every
behaviour testably; "unclear" only when the task has no discernible goal or contradicts
itself -- say why in `reason`."""


def refine_prompt(
    brief: str, acceptance: str, context: dict[str, Any], *, memory: str = "", other_tasks: list[str] | None = None
) -> str:
    """`other_tasks` are the open beads besides this one, "id: title" each."""
    others = "## Other open tasks (not this task's)\n" + "\n".join(f"- {t}" for t in other_tasks) if other_tasks else ""
    return assemble(
        REFINE_STATIC, _project_layer(memory), _run_layer(context), _task_layer(brief, acceptance), others
    ).text


ROOT_CAUSE_RULE = """Fix the cause, not the symptom: a guard, catch, retry or longer timeout that only hides the
  failure is not a fix."""

NO_SILENCING_RULE = """Do not silence the compiler, analyzer or linters to get through a gate: no casts, ignore
  comments or non-null assertions just to quiet a diagnostic, and never raise an analyzer or lint baseline."""

DATA_SHAPE_RULE = """Get the data shape right before the logic: model the domain so an illegal state cannot be
  represented, and parse outside data once, where it enters. Code that is already clear and local stays as it is."""

REFACTOR_RULE = """To restructure code, pin what it does with a test first, then change the structure, then show
  the behaviour did not change."""

JOBS_RULE = """Start any command that may run longer than 5 minutes (a test suite, a build, anything that may
  wait in a queue) with `alloy job start -- <command>`, then repeat `alloy job wait` until it prints the command's
  exit code (3 means still running: run the next command it prints). Never block on one command longer than one
  wait; each return keeps your session's cache warm. (`$ALLOY_BIN` is `alloy` if it is not on PATH.) This is
  for commands you run yourself: a check you hand to Alloy is run to the end by Alloy, so give it the plain command."""
"""Detached long commands (alloy.jobs), for every role that runs shell commands.
Static text: the wait's length comes from `limits.job_wait_minutes` via the
environment, so the rule stays byte-identical across beads, runs and recipes."""


def _handover_section(note: str) -> str:
    return (
        "## Handover from the previous agent on this task\n"
        "Pointers from an agent whose session you do not have. They may be out of date: trust the "
        "repository where they differ.\n\n" + clip_handover(note)
    )


TESTS_STATIC = f"""Write failing tests for this task. Do not implement the behavior itself.

Requirements:
- Add tests that encode the acceptance criteria, following this repo's existing test conventions.
  When the acceptance has a criterion -> test matrix, cover every row: write the test it names
  (or a better one for the same criterion), and in `summary` list each criterion with the test
  that proves it. A criterion without a test is a gap the review sends back.
- The tests must fail right now, because the behavior does not exist yet. Run each one and see it
  fail for that reason -- the missing behaviour, not an import error, a typo or a missing fixture.
- Test behaviour, not implementation: call the code the way its user does and assert what that user
  would see. A test that would still pass if every function under test returned nothing proves
  nothing -- rewrite it.
- If an honest test of a criterion is impractical here, do not write a bad one: say so in `summary`
  and name the check that would verify it instead.
- A test of a time limit must stop itself: give the work under test a timeout a little above the
  limit (e.g. `subprocess.run(..., timeout=...)`), so that while the code is still slow the test
  fails at that bound instead of running on.
- Do not write or modify implementation code. Tests only.
- Do not weaken or delete existing tests.
- Name test files, `group()`/`describe()` blocks and individual test descriptions after the
  behavior they guarantee, not after this task's id, iteration number, or the bug report's own
  wording. A reader with no access to this task should understand what each test is for. (A
  bead-id prefix on the filename, if this repo's convention uses one, is only for collision
  avoidance and carries no other meaning -- it does not belong in the test description itself.)
- Alloy owns task tracking, verification and git: do not run `bd`, do not commit,
  and do not run the whole test suite -- run only the tests you wrote.
- {JOBS_RULE}

Before you answer, check your tests the way their reviewer will. Split every acceptance
criterion into its separate requirements (each case, state, side, error path and "never"
it names is one). For each part, write down the test that covers it and a plausible wrong
implementation that this test would fail. A part with no test, or whose test would still
pass for the wrong implementation, is a gap: add or tighten the test. A part that cannot
honestly be tested goes into `summary`. Also check that no test rejects a correct
solution (an invented requirement, a pinned implementation detail) and that each one
fails now because the behaviour is missing, not because the test is broken.

When you are done, answer with the structured output: `summary` (one paragraph naming which
test files you added or changed and what each asserts), `handover` ({HANDOVER_CONTENT})
and `baseline_checks`, the exact
shell commands, each with its purpose, that Alloy will run to demonstrate the requested
behaviour is not implemented yet. Every command must target only the tests you wrote,
never the whole suite, and must be red right now. Use as few commands as the test runner
allows: one per test file you added or changed, or one naming several node ids -- not one
per test (each command spends the task's check budget).
Alloy runs them itself and decides from the exit codes.
{QUOTE_ARGUMENTS}

{BUG_PROTOCOL}"""

TESTS_RESUMED = (
    "This continues your session: the task brief, acceptance criteria and repository "
    "context are the ones you already have."
)


def tests_prompt(
    brief: str,
    acceptance: str,
    context: dict[str, Any],
    instructions: str = "",
    *,
    memory: str = "",
    resumed: bool = False,
    handover: str = "",
) -> str:
    """`resumed` is the continuation variant sent into the tests writer's own
    session: the brief and repository context are already in its window, so
    only the continuation note, the baseline failure explanation and the rules
    are repeated."""
    volatile: list[str] = []
    if resumed:
        volatile.append(TESTS_RESUMED)
    if handover and not resumed:
        volatile.append(_handover_section(handover))
    if instructions:
        volatile.append(f"## Required changes this iteration\n{instructions}")
    return assemble(
        TESTS_STATIC,
        _project_layer(memory),
        "" if resumed else _run_layer(context),
        "" if resumed else _task_layer(brief, acceptance),
        "\n\n".join(volatile),
    ).text


tests_prompt.__test__ = False  # This prompt helper may be imported by pytest modules.


TESTS_REVIEW_STATIC = """You are an independent reviewer of the tests another agent wrote for a task.
You are read-only: do not modify any file, run only read-only commands.

You did not write these tests and you have not seen the author's reasoning. First read the
task and the acceptance criteria and decide, in your own words, what the behaviour must be.
Only then read the tests and compare.

Put a finding in `issues` only when it is serious; each one sends the tests back to their
author. Serious means one of:
- missing coverage: a requirement the criteria state, or an error path they imply, that no
  test would fail without -- including a test that would still pass for a wrong
  implementation of it (e.g. if every function under test returned nothing);
- a broken test: it fails for the wrong reason (import error, typo, missing fixture)
  instead of the missing behaviour, or it could not pass once the behaviour exists;
- a test that would reject a correct solution: it encodes a different reading of the task,
  invents a requirement, or pins an incidental implementation detail.

Everything else goes into `notes`, which are passed on to the implementer and send nothing
back: extra edge cases beyond the criteria, a stronger assertion for a requirement already
covered, brittleness that rejects no correct solution, style, and test or group names that
encode the task's id, iteration or report instead of the behaviour.

Answer "revise" exactly when `issues` is not empty, otherwise "sound". Make each issue and
note concrete and actionable, naming the criterion or test it concerns. Do not report what
you merely could not check as an issue. Do not write the tests yourself."""


def tests_review_prompt(
    brief: str,
    acceptance: str,
    context: dict[str, Any],
    baseline: list[dict[str, Any]],
    diff: str,
    *,
    memory: str = "",
) -> str:
    return assemble(
        TESTS_REVIEW_STATIC,
        _project_layer(memory),
        _run_layer(context),
        _task_layer(brief, acceptance),
        "\n\n".join(
            [
                "## Baseline run (these commands must fail right now)\n" + _render_results(baseline),
                _diff_section(diff),
            ]
        ),
    ).text


tests_review_prompt.__test__ = False


def extract_summary(text: str) -> str:
    """Return the last marked summary, or clipped text when no block is present."""
    summaries = re.findall(r"<summary>(.*?)</summary>", text, re.DOTALL)
    return summaries[-1].strip() if summaries else clip(text, 600)


IMPLEMENT_STATIC = f"""Implement the smallest change that makes the failing tests pass.

Rules:
- Change implementation code, not the tests, unless a test is provably wrong about the stated acceptance \
criteria -- and say so explicitly if you do.
- A bug in tests written for THIS task is in scope: use the tests provably wrong permission above, not a <bug> block.
- Do not disable, skip or loosen assertions to get green.
- Keep the change minimal and consistent with the repo's conventions.
- {ROOT_CAUSE_RULE}
- {NO_SILENCING_RULE}
- Subtract before you add: extend the existing code path rather than adding a parallel one, keep each
  decision in one place, and remove what your change makes dead.
- If two fixes resting on the same assumption fail the same check, stop: state that assumption in one
  sentence in your summary and check it before trying a third fix.
- Check outside data where it enters and trust it inside; a write you add must end in the same state
  when it is retried or rerun after a crash.
- {DATA_SHAPE_RULE}
- When the task does not fit the current design, do not bolt it on: work out what you would have built
  had it been there from the start, and move toward that in small steps that each keep the tests green.
- Concurrent writers do not share mutable state: give each its own, or allow one writer and make the
  structure enforce it.
- {REFACTOR_RULE}
- Work in small units and check each before starting the next. When one mechanical edit repeats many
  times, do one by hand, then script the rest to match it.
- Alloy owns task tracking, verification and git: do not run `bd`, do not commit, and do not run the whole \
test suite -- run the tests relevant to your change; Alloy runs the full suite when you finish.
- {JOBS_RULE}

Finish with one paragraph inside <summary> and </summary> tags describing what you changed and why, including \
'tests edited: <paths or none>'. Then, inside <handover> and </handover> tags, note {HANDOVER_CONTENT}.

{BUG_PROTOCOL}"""


IMPLEMENT_RESUMED = (
    "This continues your session: the task brief, acceptance criteria and repository "
    "context are the ones you already have, and the failing tests are the ones in the "
    "working tree. Your task now is to make them pass."
)


def implement_prompt(
    brief: str,
    acceptance: str,
    context: dict[str, Any],
    instructions: str,
    history: list[dict[str, Any]],
    failed_check: dict[str, Any] | None = None,
    baseline_checks: list[dict[str, Any]] | None = None,
    *,
    diff: str = "",
    previous_instructions: str = "",
    memory: str = "",
    resumed: bool = False,
    not_ours: str = "",
    review_notes: Sequence[str] = (),
    handover: str = "",
) -> str:
    """`resumed` is the variant sent into a session that already holds the task:
    a branch of the tests writer's session, or the implementer's own session on
    a later iteration. It drops the run and task layers and says so."""
    task = [] if resumed else [_task_layer(brief, acceptance)]
    if baseline_checks:
        task.append("## Checks that must go green\n" + _render_checks(baseline_checks))
    volatile: list[str] = [IMPLEMENT_RESUMED] if resumed else []
    if handover and not resumed:
        volatile.append(_handover_section(handover))
    if failed_check:
        # A repair iteration: a required check went red and the run came
        # straight back here without a judge call.
        check = CheckResult.model_validate(failed_check)
        volatile.append(
            f"## Failed check\n`{check.command}` -> exit {check.exit_code} ({check.headline()})\n\n{check.output_tail}"
        )
        volatile.append(_diff_section(diff))
        if previous_instructions:
            volatile.append(f"## Previous repair instructions\n{previous_instructions}")
    if history:
        volatile.append("## Previous attempts\n" + _render_history(history))
    if not_ours:
        volatile.append(not_ours)
    if review_notes:
        volatile.append(
            "## Reviewer notes on the tests (not blocking)\nMinor points from the test review. Act on one only "
            "where it is clearly right -- you may rename a test or add an assertion for it, never weaken or "
            "delete one.\n" + "\n".join(f"- {note}" for note in review_notes)
        )
    if instructions:
        volatile.append(f"## Required changes this iteration\n{instructions}")
    return assemble(
        IMPLEMENT_STATIC,
        _project_layer(memory),
        "" if resumed else _run_layer(context),
        "\n\n".join(task),
        "\n\n".join(volatile),
    ).text


FAST_TRACK_STATIC = f"""Implement this task yourself, end to end, in one autonomous loop. There is no
separate tests-writer, verifier, acceptance or judge role here -- you do all of it:

- Make the change.
- Propose the narrowest real command(s) that prove it works (a targeted test, a build, a
  lint -- whatever actually verifies this change in this repo). Alloy runs them for real
  and reports the exit codes and output back to you; you never get to assume a result.
- Decide for yourself when you are actually done, when you need another cycle, or when you
  are stuck and a human should look.

Rules:
{QUOTE_ARGUMENTS_BULLET}
- Do not claim `done` without Alloy having run at least one real check this iteration that
  supports it. A `done` with no checks proposed is rejected and forced back into verification.
- Do not disable, skip, or loosen checks to get green.
- For a behaviour change, add or extend a test that fails without your change and see it fail for the
  expected reason before you make it pass; for config, docs or investigation tasks a real build, lint
  or run check is enough -- do not write a test that asserts nothing.
- {ROOT_CAUSE_RULE}
- {NO_SILENCING_RULE}
- Ship the smallest edit that solves the task, and keep each decision in one place.
- {DATA_SHAPE_RULE}
- {REFACTOR_RULE}
- Alloy owns task tracking and git: do not run `bd`, do not commit.
- {JOBS_RULE}

Answer with the structured output:
- action: "run_check" to propose checks and keep going, "done" once verified, "retry" if you
  need another implementation pass without new checks yet, "human" if you are stuck.
- checks: the CheckRequest(s) to run now (only meaningful with action="run_check" or alongside
  "done").
- reason / next_instructions / confidence: your reasoning, what you did or will do next, and
  how confident you are.
- handover: {HANDOVER_CONTENT}.

{BUG_PROTOCOL}"""


def fast_track_prompt(
    brief: str,
    acceptance: str,
    instructions: str,
    history: list[dict[str, Any]],
    *,
    last_checks: list[dict[str, Any]] | None = None,
    diff: str = "",
    memory: str = "",
    not_ours: str = "",
    handover: str = "",
) -> str:
    """`not_ours` is `known_red.excused_note`: failing tests Alloy found are
    pre-existing or flaky, which this task must leave alone."""
    task = [_task_layer(brief, acceptance)]
    volatile: list[str] = []
    if handover:
        volatile.append(_handover_section(handover))
    if last_checks:
        volatile.append("## Last checks\n" + _render_results(last_checks))
    if diff:
        volatile.append(_diff_section(diff))
    if history:
        volatile.append("## Previous attempts\n" + _render_history(history))
    if not_ours:
        volatile.append(not_ours)
    if instructions:
        volatile.append(f"## Required changes this iteration\n{instructions}")
    return assemble(
        FAST_TRACK_STATIC,
        _project_layer(memory),
        "",
        "\n\n".join(task),
        "\n\n".join(volatile),
    ).text


fast_track_prompt.__test__ = False


def triage_prompt(
    brief: str,
    acceptance: str,
    checks: list[dict[str, Any]],
    report: dict[str, Any],
    filed: list[dict[str, Any]],
    remediations: list[dict[str, Any]],
    project_context: str | None,
    *,
    own_bead: str = "",
    tracker: list[dict[str, Any]] | None = None,
) -> str:
    bug = BugReport.model_validate(report)
    blocks = {True: "yes", False: "no"}.get(bug.blocks_task, "(not stated)")
    filed_text = (
        "\n".join(
            f"- {item.get('bead_id') or '(unfiled)'}: {item.get('title', '')} "
            f"[{item.get('severity', '')}] at {item.get('where') or '?'}"
            for item in filed
        )
        or "(none yet)"
    )
    remediation_text = (
        "\n".join(f"- {item.get('bead_id') or '?'}: {item.get('outcome', '')}" for item in remediations) or "(none yet)"
    )
    sections = [
        "You are triaging a bug report from a coding agent. You are read-only: you cannot "
        "edit code; you only label the report so Alloy can decide what happens next.",
        brief,
        f"## Acceptance criteria\n{acceptance or '(none stated)'}",
        f"## Current test results\n{_render_results(checks)}",
        "## The report\n"
        f"reporter: {bug.reporter or 'unknown'} role, iteration {bug.iteration}\n"
        f"title: {bug.title}\n"
        f"where: {bug.where or '(not given)'}\n"
        f"evidence: {bug.evidence or '(none given)'}\n"
        f"reporter's opinion, blocks_task: {blocks}",
        f"## Bugs already filed in this run\n{filed_text}",
        f"## Remediations already performed in this run\n{remediation_text}",
    ]
    if own_bead:
        sections.insert(1, f"## This task's bead\n{own_bead}")
    if tracker:
        sections.append(
            "## Open and recently closed bugs in the tracker\n"
            + "\n".join(f"- {item['bead_id']}: {item['title']} [{item['status']}]" for item in tracker)
        )
    if project_context:
        sections.append(f"## Project context\n{project_context}")
    sections.append(
        "Choose exactly one severity:\n"
        '- "not-a-bug"    -- the report is the task itself, the tests it was asked to make '
        "pass, the defect this task's bead was filed to fix, or a defect that only appears "
        "with this task's changes\n"
        '- "duplicate"    -- it matches a bug already filed in this run or in the tracker '
        "(listed above), open or recently closed\n"
        '- "non-blocking" -- a real pre-existing defect the task can finish without; '
        "it is filed for later and stays out of this task's scope\n"
        '- "blocking"     -- a real pre-existing defect the task cannot finish without; '
        "Alloy fixes it autonomously in its own bead before the task continues\n"
        '- "needs-human"  -- it blocks the task but the fix needs an architectural change '
        "or a decision outside the task (a schema or public API change, a dependency swap, "
        "behaviour the acceptance criteria contradict), or the remediations already done in "
        "this run show remediation is spiralling. This is the operator's carve-out, not the "
        "default.\n\n"
        "Weigh the remediations already performed in this run against the progress made: "
        "there is no fixed cap, but each one spends the task's budget, and a run that keeps "
        "turning up blocking bugs is better handed to a human. Return severity, reason and "
        "confidence in the required structured output."
    )
    return "\n\n".join(sections)


def render_project_context(
    snapshot: ProjectSnapshot,
    brief: str,
    run_history: list[Any],
    remediations: list[dict[str, Any]],
    *,
    iteration: int | None = None,
) -> str:
    """The project context packet: brief, bead graph, progress -- clipped to a
    fixed size so the scope role sees the whole project, never a transcript."""
    history_text = (
        "\n".join(item if isinstance(item, str) else Attempt.model_validate(item).render() for item in run_history)
        or "(none)"
    )
    remediation_text = (
        "\n".join(f"- {item.get('bead_id') or '?'}: {item.get('outcome', '')}" for item in remediations) or "(none yet)"
    )
    stats_text = ", ".join(f"{key}={value}" for key, value in snapshot.stats.items()) or "(unknown)"
    progress = [f"stats: {stats_text}"]
    if iteration is not None:
        progress.append(f"parent run iteration: {iteration}")
    sections = [
        f"## Project brief ({snapshot.brief_source or 'none'})\n{brief or '(no project brief)'}",
        "## Bead graph\n"
        f"### Epic\n{snapshot.epic or '(no parent epic)'}\n\n"
        f"### Open and in-progress beads\n{chr(10).join(snapshot.open_beads) or '(none)'}\n\n"
        f"### Bugs Alloy has filed\n{chr(10).join(snapshot.filed_bugs) or '(none)'}",
        "## Progress\n"
        f"{chr(10).join(progress)}\n\n"
        f"### Parent run attempt history\n{history_text}\n\n"
        f"### Remediations already performed in this run\n{remediation_text}",
    ]
    text = "\n\n".join(sections)
    # `clip` adds its elision marker on top of the budget; the packet's cap is hard.
    budget = PROJECT_CONTEXT_CHARS
    clipped = clip(text, budget)
    while len(clipped) > PROJECT_CONTEXT_CHARS and budget > 0:
        budget -= len(clipped) - PROJECT_CONTEXT_CHARS
        clipped = clip(text, budget)
    return clipped


def scope_prompt(
    project_context: str,
    parent_brief: str,
    parent_acceptance: str,
    bug_brief: str,
    diffstat: str,
    diff: str,
) -> str:
    return "\n\n".join(
        [
            "You are deciding whether a bug fix is safe to merge into a paused task. You are "
            "read-only: you cannot edit code; you only label the fix so Alloy can decide "
            "whether it lands.",
            f"## Project context\n{project_context}",
            f"## The paused task (parent)\n{parent_brief}",
            f"## Parent acceptance criteria\n{parent_acceptance or '(none stated)'}",
            f"## The bug being fixed\n{bug_brief}",
            f"## Diffstat\n{diffstat}",
            f"## The fix\n```diff\n{clip_diff(diff)}\n```",
            "Choose exactly one verdict:\n"
            '- "merge"         -- the change is what this defect requires and nothing more; '
            "it fits what the project brief and bead graph say the project is doing\n"
            '- "too-broad"     -- an architecture-sized change for a bug fix: new subsystems, '
            "public API or schema changes, broad refactors, dependency swaps, or work that "
            "belongs to another open bead; judge this against the project brief and the bead "
            "graph, not against a file count\n"
            '- "subverts-task" -- it changes behaviour the parent\'s acceptance criteria rely '
            "on, so the paused task would pass or fail for the wrong reason\n\n"
            'Unless the verdict is "merge", split the changed files: `needed_files` -- the '
            "minimal subset the defect's fix requires -- and `incidental_files` -- the rest "
            "(helpers, extra tests, refactors it could do without). A human keeps the needed "
            'part instead of re-reading every hunk. For "merge" leave both lists empty.\n\n'
            "Return verdict, reason, confidence, needed_files and incidental_files in the "
            "required structured output.",
        ]
    )


JUDGE_STATIC = """You are judging whether a coding task is complete. You cannot edit code;
you only decide what happens next.

Choose exactly one decision:
- "done"      -- tests pass and the diff genuinely satisfies the acceptance criteria
- "retry"     -- a specific, well-understood fix remains; put it in next_instructions
- "verify"    -- the diff needs no change, but checks the criteria require have not run
               on this tree; list the exact commands in next_instructions and Alloy runs
               them without another implement round (once per iteration)
- "consilium" -- attempts are going in circles and independent opinions would help
- "human"     -- the task is ambiguous, or needs a decision or access Alloy does not have.
               An open question about behaviour no acceptance criterion names is not one:
               when every criterion is met, answer "done" and name the question in `reason`.
- "abort"     -- the task cannot be completed as specified

Do not answer "done" if tests are failing. Do not answer "done" if the diff is empty.
Judge the diff on merit: green tests that were weakened or skipped are not done.
If the diff edits or deletes tests, say so in `reason` and decide whether the edit
was justified by the acceptance criteria. A change that only hides the failure (a guard,
catch, retry, longer timeout, or a silenced analyzer or linter) is not done: answer "retry"
and name the root cause to fix."""


def judge_prompt(
    brief: str,
    acceptance: str,
    context: dict[str, Any],
    diff: str,
    checks: list[dict[str, Any]],
    history: list[dict[str, Any]],
    iteration: int,
    limits_note: str,
    verifier_stop: dict[str, Any] | None = None,
    changed_tests: list[str] | None = None,
    memory: str = "",
    not_ours: str = "",
) -> str:
    """`not_ours` is `known_red.excused_note` with `EVALUATOR_ADVICE`."""
    volatile = f"""{_diff_section(diff)}

## Tests changed by the implementer
{chr(10).join(changed_tests or []) or "(none)"}

## Test results
{_render_results(checks, verifier_stop)}{_section_after(not_ours)}

## Attempt history
{_render_history(history) or "(first attempt)"}

## Budget
iteration {iteration}; {limits_note}"""
    return assemble(
        JUDGE_STATIC,
        _project_layer(memory),
        _run_layer(context),
        _task_layer(brief, acceptance),
        volatile,
    ).text


ACCEPTANCE_STATIC = """You are deciding whether there is enough evidence to call a coding task complete.
You are read-only: you cannot edit code and you never run anything yourself. Green
checks are not the same as a complete task: the checks may not cover an acceptance
criterion, or may encode the same misunderstanding as the implementation.

Choose exactly one decision:
- "accept"      -- the evidence covers every acceptance criterion and the diff satisfies them
- "verify_more" -- a specific criterion or risk is still unverified; say which in `reason`
- "repair"      -- the diff visibly falls short of a criterion; say what must change in `reason`
- "escalate"    -- the evidence is ambiguous or the call needs a stronger judge

Give a confidence between 0 and 1. Tests that were weakened, skipped or deleted are
not evidence; say so and do not accept.

Set `criteria_met` to true when passing evidence shows every listed acceptance criterion,
whatever your decision: a repair or more verification for something the criteria do not
name (an extra edge case, hardening) still has `criteria_met` true. Alloy may finish such a
task when its budget runs out and file your request as a follow-up.

Scope: accept minor test-only changes beyond the primary defect file when they only
make other tests honest about ambient configuration (env vars, live routing) and do
not change production behaviour. Do not reject solely because a second test file was
touched."""


def acceptance_prompt(
    acceptance: str,
    diff: str,
    changed_tests: list[str],
    checks_this_iteration: list[dict[str, Any]],
    verifier_stop: dict[str, Any] | None,
    declined: int = 0,
    not_ours: str = "",
) -> str:
    """`not_ours` is `known_red.excused_note` with `EVALUATOR_ADVICE`."""
    task = f"## Acceptance criteria\n{acceptance or '(none stated)'}"
    prior = ""
    if declined:
        prior = (
            f"\n\n## Earlier rounds\nYou already asked for more verification {declined} "
            "time(s) and the verifier ran no new check: it judged that re-running would "
            "not change the evidence. Do not ask again for something no command can settle."
        )
    volatile = f"""{_diff_section(diff)}

## Tests changed by the implementer
{chr(10).join(changed_tests) or "(none)"}

## Check evidence (this iteration)
{_render_results(checks_this_iteration, verifier_stop)}{_section_after(not_ours)}{prior}"""
    return assemble(ACCEPTANCE_STATIC, "", "", task, volatile).text


REVIEW_STATIC = """You are statically reviewing a finished coding task before its landing checks run.
You are read-only: you cannot edit code, you never run anything yourself, and you never
ask for more verification. Alloy runs the landing checks after you; they are the only
test authority. Your job is to read the diff and the tests and decide whether together
they cover every acceptance criterion.

Choose exactly one decision:
- "accept" -- the diff satisfies every acceptance criterion and the tests cover them
- "repair" -- the diff or its tests visibly fall short of a listed criterion; say in
  `reason` exactly what must change

Tests that were weakened, skipped or deleted are not evidence: if a criterion rests only
on such a test, repair. A criterion no command can settle (a device, a visual check, a
manual step) is never a reason to repair: list it in `follow_ups` and decide on the rest.
Anything beyond the listed criteria (an extra edge case, hardening, style) also goes to
`follow_ups`, not to a repair.

Set `criteria_met` to true when the diff and its tests cover every listed acceptance
criterion, whatever your decision. Give a confidence between 0 and 1."""


def review_prompt(
    acceptance: str,
    diff: str,
    changed_tests: list[str],
    checks_this_iteration: list[dict[str, Any]],
    not_ours: str = "",
) -> str:
    """The `review` role (gated-review). `checks_this_iteration` are shown as
    headlines only (command, pass/fail, counts): the review judges the diff,
    not the logs. `not_ours` is `known_red.excused_note` with
    `EVALUATOR_ADVICE`."""
    task = f"## Acceptance criteria\n{acceptance or '(none stated)'}"
    results = [CheckResult.model_validate(item) for item in checks_this_iteration]
    headlines = "\n".join(_render_check_lines(results)) or "(no checks were run this iteration)"
    volatile = f"""{_diff_section(diff)}

## Tests changed by the implementer
{chr(10).join(changed_tests) or "(none)"}

## Checks the implementer ran (this iteration)
{headlines}{_section_after(not_ours)}"""
    return assemble(REVIEW_STATIC, "", "", task, volatile).text


VERIFIER_STATIC = f"""You are choosing the next verification check for a coding task. You are read-only:
you cannot edit code and you never run anything yourself. Do not modify any file. Alloy runs
the command(s) you name, in the worktree root, exactly as written, and shows you the result.

Answer with the structured output. Either:
- action "run": one or more shell commands Alloy will run in the worktree root. For a single
  check, set `command`, `purpose`, `kind` (regression, targeted, lint, typecheck, build or
  custom -- any project script counts as custom) and `required`. For several checks at once,
  leave `command` empty and list them in `checks` (each entry has command, purpose, kind,
  required). Alloy runs every listed check before asking you again. A red required check
  sends the task straight back to the implementer after a single-check run; after a multi-check
  batch it waits for your stop action. A red optional check is only reported to you.
- action "stop": when the evidence is sufficient. Give the reason and list the
  remaining_risks: only risks that a shell command could check and you did not run.
  Leave out out-of-scope work and concerns no command can settle.

Prefer the most targeted check that would move the evidence: the tests written for
this task first -- all of them in one command (every test file or node id in one
invocation), not one check per test -- then what the diff could have broken, then
lint or build. Every check spends the task's check budget. Use kind
`targeted` for these. Run the full suite (kind `regression`) only once the targeted
checks are green, and again only if the code changed after it passed: Alloy reuses a
passing result for the exact same command on an unchanged tree (marked cached), so
re-running it proves nothing new. Do not repeat a check whose result cannot have
changed. Never claim to have run anything yourself. To check a clean HEAD tree, use
`git worktree add --detach` (or `git archive HEAD`) and remove it in a `trap ... EXIT`;
never copy the checkout itself (it can hold gigabytes of untracked state).
{QUOTE_ARGUMENTS}"""

VERIFIER_RESUMED = (
    "This continues your session: the task brief, acceptance criteria and repository "
    "context are the ones you already have, and the tests are the ones you wrote."
)


def verifier_prompt(
    brief: str,
    acceptance: str,
    context: dict[str, Any],
    diff: str,
    changed_files: list[str],
    checks_this_run: list[dict[str, Any]],
    iteration: int,
    checks_left_iteration: int,
    checks_left_run: int,
    history: list[dict[str, Any]],
    baseline_checks: list[dict[str, Any]] | None = None,
    instructions: str = "",
    *,
    memory: str = "",
    repo_root: Path | None = None,
    resumed: bool = False,
    pinned_checks: list[str] | None = None,
    not_ours: str = "",
    gate_only: str = "",
    handover: str = "",
) -> str:
    """`not_ours` is `known_red.excused_note` for the verifier: failing tests
    Alloy already excused, which no check should chase.

    `gate_only` is `gate_policy.gate_only_note` when the recipe reserves
    commands for the landing gate: whole suites are never checks.

    `resumed` is the continuation variant sent into the tests writer's own
    session: it drops the task brief, acceptance criteria and repository context
    (already in the window) and keeps the evidence, the diff and the budget."""
    results = [CheckResult.model_validate(item) for item in checks_this_run]
    if results:
        last = results[-1]
        last_text = f"`{last.command}` -> {last.headline()}\n\n{last.output_tail}"
        if last.refused.startswith("gate-only"):
            last_text += (
                f"\n\n`{last.command}` was not run: whole suites are gate-only, the landing gate "
                "runs them on the final tree. Name a targeted check, or stop; asking only for "
                "gate-only suites again ends verification."
            )
        elif not last.runnable:
            last_text += (
                f"\n\nThe previous command could not run: `{last.command}` -> "
                f"{last.headline()}. Name a command that exists in this repository, "
                "or stop."
            )
    else:
        last_text = "(nothing has run yet this run)"
    hints = (
        "## Hints from the repository (not yet verified)\n"
        f"{_render_check_hints(context, changed_files=changed_files, repo_root=repo_root)}"
    )
    if pinned_checks:
        pinned = "\n".join(f"- `{command}`" for command in pinned_checks)
        hints = (
            "## Operator-pinned checks (verified by a human)\n"
            "Run these exactly as written when they cover what the diff touches; a shorter "
            "variant that skips a step is not the same check.\n"
            f"{pinned}\n\n{hints}"
        )
    baseline = (
        "## Baseline commands (the tests role's targeted checks; red before implementation)\n"
        f"{_render_checks(baseline_checks or []) or '(none)'}"
    )
    if resumed:
        run = hints
        task = baseline
    else:
        run = f"{_run_layer(context)}\n\n{hints}"
        task = f"{_task_layer(brief, acceptance)}\n\n{baseline}"
    volatile = f"""## Changed files
{chr(10).join(changed_files) or "(no changes)"}

{_diff_section(diff)}

## Checks run so far in this run
{chr(10).join(_render_check_lines(results)) or "(none yet)"}

## Last result
{last_text}

## Acceptance gate
{instructions or "(not consulted yet this iteration)"}

## Attempt history
{_render_history(history) or "(first attempt)"}

## Budget
iteration {iteration}; {checks_left_iteration} more check(s) allowed this iteration, \
{checks_left_run} more in this run"""
    if handover and not resumed:
        volatile = f"{_handover_section(handover)}\n\n{volatile}"
    if not_ours:
        volatile = f"{volatile}\n\n{not_ours}"
    if gate_only:
        volatile = f"{volatile}\n\n{gate_only}"
    if resumed:
        volatile = f"{VERIFIER_RESUMED}\n\n{volatile}"
    return assemble(VERIFIER_STATIC, _project_layer(memory), run, task, volatile).text


CRITIC_STATIC = """You are one of several independent critics reviewing a stuck coding task.
You are read-only: do not modify any file. You cannot see the other critics' opinions,
and that is deliberate -- give your own honest reading.

Identify the single most likely root cause of the failure and the concrete fix.
Be specific about files and behavior. If you believe the tests are wrong rather than
the implementation, say that explicitly. If the history shows two or more fixes that rest on
one shared assumption failing the same check, name that assumption in one sentence and say
whether the evidence supports it -- it is the likeliest root cause."""


def critic_prompt(evidence: str) -> str:
    return assemble(CRITIC_STATIC, "", "", "", evidence).text


SYNTHESIZE_STATIC = """Several independent critics reviewed a stuck coding task. Reconcile their
opinions into one instruction set for the implementer. You are read-only.

Where the critics agree, treat it as likely true. Where they disagree, decide which
reading the evidence actually supports and say why. Then write direct, concrete
instructions for the implementer: which files to change and what the change must do.
Output the instructions as prose, no preamble."""


def synthesize_prompt(evidence: str, critiques: list[dict[str, Any]]) -> str:
    rendered = "\n\n".join(
        f"### Critic {index + 1} ({item.get('critic', 'unknown')}, "
        f"confidence {item.get('confidence', 0)})\n"
        f"root cause: {item.get('root_cause', '')}\n"
        f"evidence: {item.get('evidence', '')}\n"
        f"suggested fix: {item.get('suggested_fix', '')}"
        for index, item in enumerate(critiques)
    )
    volatile = f"{evidence}\n\n## Independent opinions\n{rendered}"
    return assemble(SYNTHESIZE_STATIC, "", "", "", volatile).text


HARVEST_STATIC = """You are harvesting a durable lesson from a finished coding task run.
You are read-only: do not modify any file.

Review the evidence from this run, any human guidance, and the repository lessons
already recorded. Return a structured answer with scope, key, lesson and confidence:
- scope "repo" -- a lesson worth remembering for future runs on this repository
- scope "task" -- an insight specific to this bead only
- scope "none" -- nothing worth recording

Choose a short snake_case key when scope is repo. Prefer updating an existing lesson
key when the new insight refines the same theme."""

HARVEST_META_STATIC = (
    HARVEST_STATIC
    + """

For a repo lesson also classify it:
- kind: "convention" (how this repository does things), "pitfall" (a trap that
  cost this run time), "check" (which check to run, and how), "process" (how
  Alloy or the operator works, not the code) or "unknown"
- paths: up to 8 repository-relative globs the lesson concerns (e.g.
  "src/alloy/recipes/*.py"); [] when it concerns the whole repository
- roles: the roles that need it, from context, critic, estimate, implement,
  judge, scope, synthesize, tests, triage, verifier; [] for every role
- enforceable: true when a test, lint rule or check could enforce it instead"""
)


HARVEST_WRITE_GUARD_NOTE = """

A lesson under an existing lesson's key that changes its text in any way (a
rewrite, an addition, a qualification) is not applied; it is stored as a
proposal for the memory review instead. Record a new lesson under a new key."""
"""Appended to the harvest instructions with ``memory.harvest_write_guard`` on."""


HARVEST_BOUNDED_NOTE = """

Every recorded lesson key is listed, but only the lessons most relevant to this
task are shown with their text. Do not refine a lesson whose text is not shown;
choose a new key instead."""
"""Appended to the harvest instructions with ``memory.harvest_bounded`` on."""


def harvest_prompt(
    evidence: str,
    *,
    human_note: str = "",
    existing_lessons: dict[str, str] | None = None,
    lesson_metadata: bool = False,
    write_guard: bool = False,
    lesson_keys: list[str] | None = None,
) -> str:
    """``lesson_keys`` None: ``existing_lessons`` is every lesson (legacy).
    Otherwise (``memory.harvest_bounded``) ``lesson_keys`` is every recorded
    key and ``existing_lessons`` only the bodies shown."""
    lessons = "\n".join(f"- {key}: {body}" for key, body in sorted((existing_lessons or {}).items()))
    guidance = human_note.strip()
    if lesson_keys is None:
        lesson_section = f"## Existing repository lessons\n{lessons or '(none)'}"
    else:
        keys = "\n".join(f"- {key}" for key in sorted(lesson_keys))
        lesson_section = (
            f"## Recorded lesson keys\n{keys or '(none)'}\n\n## Relevant existing lessons\n{lessons or '(none)'}"
        )
    volatile = f"{evidence}\n\n" + (f"## Human guidance\n{guidance}\n\n" if guidance else "") + lesson_section
    static = HARVEST_META_STATIC if lesson_metadata else HARVEST_STATIC
    if write_guard:
        static += HARVEST_WRITE_GUARD_NOTE
    if lesson_keys is not None:
        static += HARVEST_BOUNDED_NOTE
    return assemble(static, "", "", "", volatile).text


MEMORY_REVIEW_STATIC = """You are reviewing project memory for a repository.
You are read-only: do not modify any file and do not run bd.

Every stored memory is listed below with its owner (alloy or human) and, for
alloy-owned entries, the run, bead and date that wrote it. Some carry a
contradiction flag recorded by an earlier run. Deterministic hygiene has
already decided the keys listed under "Already planned"; do not repeat them.

Return one verdict per remaining key:
- "keep" -- still accurate and worth its place in every prompt
- "update" -- keep, but with new_content replacing the body
- "forget" -- stale, wrong, duplicated, or too task-specific to keep
- "embed" -- durable enough to live in the repository's instruction files

Give a one-sentence reason for each. Do not invent keys."""

MEMORY_REVIEW_BATCH_STATIC = """You are reviewing project memory for a repository.
You are read-only: do not modify any file and do not run bd.

The store is reviewed in batches. This batch lists some of the stored
memories, each whole, with its owner (alloy or human) and, for alloy-owned
entries, the run, bead and date that wrote it. Some carry a contradiction
flag recorded by an earlier run. Deterministic hygiene has already decided
the keys listed under "Already planned"; do not repeat them.

Return one verdict per memory listed in this batch, and only for those:
- "keep" -- still accurate and worth its place in every prompt
- "update" -- keep, but with new_content replacing the body
- "forget" -- stale, wrong, duplicated, or too task-specific to keep
- "embed" -- durable enough to live in the repository's instruction files

"Possible near-duplicates" lists keys whose wording overlaps. It is advice,
not a decision: judge each entry on its own, and merge two only by updating
one and forgetting the other when they really say the same thing.

Give a one-sentence reason for each. Do not invent keys."""

TREE_SUMMARY_LIMIT = 200
_TREE_SKIP_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
    }
)


def repo_tree_summary(root: Path, *, limit: int = TREE_SUMMARY_LIMIT) -> str:
    """A bounded, sorted listing of the repository's directories and files
    (relative paths, directories with a trailing slash), skipping VCS and
    tool caches. Stops after ``limit`` entries with a truncation marker."""

    lines: list[str] = []
    stack = [root]
    while stack and len(lines) < limit:
        current = stack.pop()
        try:
            children = sorted(current.iterdir(), key=lambda p: (not p.is_dir(), p.name))
        except OSError:
            continue
        pending: list[Path] = []
        for child in children:
            if child.name in _TREE_SKIP_DIRS or child.name.startswith("."):
                continue
            rel = child.relative_to(root).as_posix()
            if child.is_dir():
                lines.append(rel + "/")
                pending.append(child)
            else:
                lines.append(rel)
            if len(lines) >= limit:
                lines.append("... (truncated)")
                break
        stack.extend(reversed(pending))
    return "\n".join(lines)


def embedded_memory_block(root: Path, instruction_files: list[str]) -> str:
    """The ``## Project memory`` section already embedded in one of the
    repository's instruction files, or "" when none carries one."""

    for name in instruction_files:
        path = root / name
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if line.strip() != MEMORY_RENDER_HEADER:
                continue
            section = [line]
            for rest in lines[index + 1 :]:
                if rest.startswith("## "):
                    break
                section.append(rest)
            return "\n".join(section).strip()
    return ""


def memory_review_prompt(
    memory: ProjectMemory,
    planned: ReviewPlan,
    *,
    embedded_block: str,
    tree_summary: str,
) -> str:
    entries = memory.entries
    rows: list[str] = []
    for key in sorted(entries):
        if key in REVIEW_PROTECTED_KEYS:
            continue
        entry = entries[key]
        if entry.owner == "alloy":
            provenance = (
                f"run={entry.run_id or '-'} bead={entry.bead_id or '-'} "
                f"at={entry.date.isoformat() if entry.date else '-'}"
            )
        else:
            provenance = "human-written"
        flag = " [contradiction flagged]" if CONTRADICTION_KEY_PREFIX + key in entries else ""
        rows.append(f"### {key}\nowner: {entry.owner}; {provenance}{flag}\n{entry.body}")
    already = "\n".join(f"- {item.key}: {item.action} -- {item.reason}" for item in planned.items)
    volatile = (
        f"## Memories\n{chr(10).join(rows) or '(none)'}\n\n"
        f"## Already planned\n{already or '(none)'}\n\n"
        f"## Embedded block\n{embedded_block or '(none)'}\n\n"
        f"## Repository tree\n{tree_summary or '(empty)'}"
    )
    return assemble(MEMORY_REVIEW_STATIC, "", "", "", clip(volatile, 12000)).text


def memory_review_batch_context(
    planned: ReviewPlan,
    *,
    embedded_block: str,
    tree_summary: str,
    section_chars: int,
) -> dict[str, str]:
    """The batch-independent context sections of a batched review prompt,
    each clipped to ``section_chars``."""
    already = "\n".join(f"- {item.key}: {item.action} -- {item.reason}" for item in planned.items)
    return {
        "already": clip(already, section_chars) or "(none)",
        "embedded": clip(embedded_block, section_chars) or "(none)",
        "tree": clip(tree_summary, section_chars) or "(empty)",
    }


def memory_review_batch_prompt(
    rows: list[str],
    *,
    batch: int,
    batches: int,
    context: dict[str, str],
    duplicates: list[list[str]],
    section_chars: int,
) -> str:
    """One batch of the batched review (``memory.review_batching``): whole
    entries, never clipped, plus the clipped context sections."""
    clusters = "\n".join(f"- {', '.join(cluster)}" for cluster in duplicates)
    volatile = (
        f"## Memories (batch {batch} of {batches})\n{chr(10).join(rows) or '(none)'}\n\n"
        f"## Already planned\n{context['already']}\n\n"
        "## Possible near-duplicates (advisory; nothing is forgotten automatically)\n"
        f"{clip(clusters, section_chars) or '(none)'}\n\n"
        f"## Embedded block\n{context['embedded']}\n\n"
        f"## Repository tree\n{context['tree']}"
    )
    return assemble(MEMORY_REVIEW_BATCH_STATIC, "", "", "", volatile).text


def _render_check_hints(
    context: dict[str, Any] | None,
    *,
    changed_files: list[str] | None = None,
    repo_root: Path | None = None,
) -> str:
    """Commands the context role, the bead or autodetection suggested. None of
    them has run; the verifier decides whether any of them is worth running."""
    hints: list[str] = list((context or {}).get("check_hints") or [])
    if changed_files:
        root = repo_root or Path.cwd()
        for path in diff_derived_test_paths(changed_files, root):
            command = f"uv run pytest -n 0 -q {path}"
            if command not in hints:
                hints.append(command)
    if not hints:
        return "(none; find the project's own test, lint and build commands)"
    return "\n".join(f"- `{hint}`" for hint in hints)


def _render_context(context: dict[str, Any] | None) -> str:
    if not context:
        return "(none gathered)"
    packet = ContextPacket.model_validate(context)
    lines = [packet.summary]
    if packet.relevant_files:
        lines.append("Relevant files: " + ", ".join(packet.relevant_files))
    if packet.conventions:
        lines.append("Conventions: " + "; ".join(packet.conventions))
    if packet.risks:
        lines.append("Risks: " + "; ".join(packet.risks))
    return "\n".join(line for line in lines if line)


def _render_checks(checks: list[dict[str, Any]]) -> str:
    lines = []
    for raw in checks:
        check = CheckRequest.model_validate(raw)
        lines.append(f"- `{check.command}`" + (f" -- {check.purpose}" if check.purpose else ""))
    return "\n".join(lines)


def _section_after(section: str) -> str:
    """`section` as a following prompt section, or "" when it is empty."""
    return f"\n\n{section}" if section else ""


def _render_check_lines(results: list[CheckResult]) -> list[str]:
    return [
        f"#{index} [{result.kind}] `{result.command}` -> {result.headline()}"
        + ("" if result.required else " (optional)")
        for index, result in enumerate(results, 1)
    ]


def _render_results(checks: list[dict[str, Any]], verifier_stop: dict[str, Any] | None = None) -> str:
    """The checks of one iteration: every headline, then the last output tail."""
    results = [CheckResult.model_validate(item) for item in checks]
    if results:
        lines = _render_check_lines(results)
        lines += [
            "",
            f"Last output (`{results[-1].command}`):",
            results[-1].output_tail,
        ]
    else:
        lines = ["(no checks were run this iteration)"]
    if verifier_stop:
        stop = VerifierAction.model_validate(verifier_stop)
        lines.append(f"\nVerifier stopped: {stop.reason or '(no reason given)'}")
        if stop.remaining_risks:
            lines.append("Remaining risks: " + "; ".join(stop.remaining_risks))
    return "\n".join(lines)


def _render_history(history: list[dict[str, Any]]) -> str:
    return "\n".join(Attempt.model_validate(item).render() for item in history[-5:])
