# Project Instructions for AI Agents

This file provides instructions and context for AI coding agents working on this project.

<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:1105d646 -->
## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for persistent knowledge — do NOT use MEMORY.md files

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/core-concepts/sync-concepts.md for details and anti-patterns.

## Agent Context Profiles

The managed Beads block is task-tracking guidance, not permission to override repository, user, or orchestrator instructions.

- **Conservative (default)**: Use `bd` for task tracking. Do not run git commits, git pushes, or Dolt remote sync unless explicitly asked. At handoff, report changed files, validation, and suggested next commands.
- **Minimal**: Keep tool instruction files as pointers to `bd prime`; use the same conservative git policy unless active instructions say otherwise.
- **Team-maintainer**: Only when the repository explicitly opts in, agents may close beads, run quality gates, commit, and push as part of session close. A current "do not commit" or "do not push" instruction still wins.

## Session Completion

This protocol applies when ending a Beads implementation workflow. It is subordinate to explicit user, repository, and orchestrator instructions.

1. **File issues for remaining work** - Create beads for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **Handle git/sync by active profile**:
   ```bash
   # Conservative/minimal/default: report status and proposed commands; wait for approval.
   git status

   # Team-maintainer opt-in only, unless current instructions forbid it:
   git pull --rebase
   git push
   git status
   ```
5. **Hand off** - Summarize changes, validation, issue status, and any blocked sync/commit/push step

**Critical rules:**
- Explicit user or orchestrator instructions override this Beads block.
- Do not commit or push without clear authority from the active profile or the current user request.
- If a required sync or push is blocked, stop and report the exact command and error.
<!-- END BEADS INTEGRATION -->


## Build & Test

_Add your build and test commands here_

```bash
# Example:
# npm install
# npm test
```

## Architecture Overview

_Add a brief overview of your project architecture_

Verification is a check loop, not a fixed test command. A read-only `verifier`
agent names one check at a time (the tests written for the bead, the wider
suite, lint, typecheck, build or any project script), Alloy runs it in a
subprocess and reads the exit code, and the `judge` step only says `done` when
the required checks are green. The context role may supply `check_hints`, the
optional `alloy_test_cmd` bead metadata is one more hint, and autodetection
(e.g. `cargo test` next to a `Cargo.toml`) fills in when neither gives any;
the verifier sees them under "Hints from the repository (not yet verified)"
and decides what to run. Alloy never runs a hint on its own.

The recipe's `complexity:` block defines `routing: shadow` (estimate without
changing runners) or `routing: live` (select a tier for roles with `tiered: true`),
ordered `tiers:` chains for `simple`, `medium`, and `complex`, optional per-entry
`effort:` (`claude --effort` or Codex `model_reasoning_effort`), and
`escalate_after_retries:` for moving up a tier after repeated retries in live mode.
`alloy_complexity` supplies the operator override; `alloy_complexity_estimated`
records Alloy's estimate or escalation. `alloy recipes` shows routing, escalation,
tier chains, effort, and runner availability. Use `--probe` to smoke-test each
distinct runner/model/effort entry with a two-minute timeout before relying on
model aliases or effort flags; any failed probe gives a non-zero exit, and
transcripts go under Alloy's logs without run-ledger entries.
`alloy status <bead-id> --json` includes `complexity`, `complexity_source`, and
`dispatch_tier` (null in shadow mode).

Every bead runs **in place**: directly in the primary checkout, on whatever
branch is already there. Alloy creates no worktree or branch of its own and
runs one bead at a time. It commits a bead's work with a plain `git add -A`,
which cannot tell its own changes apart from anyone else's, so a fresh
(non-resume, non-retry) start refuses, and the scheduler holds dispatch,
while the checkout has uncommitted changes to tracked files or untracked,
not-ignored files (gitignored files and Alloy's own `.alloy/`, `.beads/`
state never count). Manual work alongside Alloy belongs in a separate clone,
or committed or stashed before the next bead is picked.

There is no separate landing step. On a `done` verdict Alloy commits the work
as `<bead-id>: <title>` and closes the bead; a tracking epic closes once every
descendant is closed. What must be green before `done` is the recipe's
`landing_gate:` -- checks selected by the paths the diff touches (README
"`landing_gate:`"). Bead metadata `alloy_use_worktree`, `alloy_worktree_owner`
and `alloy_land_*` belongs to the removed worktree / `alloy land` flow and has
no effect; `alloy reconcile` clears stale `alloy_land_*` keys.

Remediation is bounded by each run's own budget: a run is capped by its own
`max_agent_calls` (remediation children spend their own budget, not the
parent's), while wall time spent in children still counts toward the parent's
`max_wall_time_minutes`.

```bash
bd update <id> --set-metadata alloy_complexity=complex
alloy recipes --probe                     # probe all recipes' distinct tier entries
alloy recipes --probe --recipe tdd-loop --json
```

## Conventions & Patterns

_Add your project-specific conventions here_

- **Monitor UI may use Nerd Font glyphs** (the owner's terminal has them). Read `docs/plans/monitor-nerd-fonts.md` before touching `src/alloy/monitor/`; icons need `nerd|unicode|ascii` fallbacks, and numeric columns are right-aligned.

<!-- alloy:memory:begin -->
reviewed: 2026-11-17
review due: 2026-11-24

### alloy:lesson:acceptance_doc_grep_phrase_must_be_in_every_named_file_verbatim
When a bead's acceptance includes a `grep -qF '<phrase>' FILE` check for AGENTS.md and/or CLAUDE.md, add that exact phrase verbatim to EACH named file in the same attempt, and run the greps before declaring done. AGENTS.md and CLAUDE.md are independent files with different prose. An edit to AGENTS.md does not satisfy a CLAUDE.md grep, and a phrase that wraps across a line break in the markdown will fail `grep -F`.
Why: in alloy-8by.1, attempts #1 and #2 changed runtime.py, store.py, tdd_loop.py and AGENTS.md. Attempt #2's judge returned repair because `grep -qF 'remediation children spend their own budget' CLAUDE.md` exited 1: CLAUDE.md had no remediation-budget paragraph. Attempt #3 added one to CLAUDE.md, keeping the phrase on a single line, and the judge returned done.
Also from this bead: (1) when flipping a rollup-behavior test to per-run accounting, keep the assertion that the parent's own calls still breach at the cap, plus a test that the child breaches on its own count. (2) Grep runtime.py, tdd_loop.py (remember_calibration) and any other call site for `include_children=True`, since calibration stats also use it. (3) Wall-time rollup to the parent was intentionally left unchanged, so the docs must say so. (4) The full parallel regression again exposed unrelated date.today() vs utcnow().date() and monitor render failures, which needed fixing before the judge accepted; see [[auto_land_changes_latest_run_assumptions_in_tests]] and [[docs_acceptance_must_cover_every_named_doc_file]].

### alloy:lesson:acceptance_greps_require_call_site_wiring
When a bead adds a mode-aware render helper (e.g. title_line, header_line(snapshot, mode)), the work isn't done until the call sites use it: MonitorApp (app.py, including self.title and _show_failure) and cli.py --once must import and call resolve_mode(interactive=...) and pass the mode through. Why: in alloy-3g0.2, attempt #1 implemented and unit-tested the render functions, and the targeted tests passed. But the bead description also said "MonitorApp shows the title line as its title", and the custom acceptance grep (`grep -F 'title_line' src/alloy/monitor/app.py && grep -F 'resolve_mode' src/alloy/monitor/app.py && grep -F 'resolve_mode' src/alloy/cli.py`) exited 1. The judge returned repair. Attempt #2 changed only the wiring (app.py, cli.py) and passed, with 944 tests green. How to apply: for any bead that adds a pure renderer plus a "the UI shows it" requirement, add the wiring in the same attempt. Grep the call sites for the new function and for resolve_mode before declaring done. Unit tests on the render functions alone don't prove the app uses them. The autouse conftest fixture forces ascii, so integration gaps stay hidden in tests.

### alloy:lesson:acceptance_tests_must_not_run_full_pytest
Acceptance/repair tests must never shell out to a full 'pytest' (no file args) from inside the suite: it collects itself and recurses, each level adding xdist workers (froze the machine at load 210 in alloy-0zj/jjg). Nested pytest calls must name files/node ids and use -n 0. The full 'uv run pytest -n 8 -q' gate belongs to the verifier as an external check. tests/conftest.py pytest_sessionstart now refuses nested full runs (ALLOY_FULL_SUITE_ACTIVE, exit 4).

### alloy:lesson:cancel_must_not_signal_scheduler_owned_pid
Engine.cancel(bead_id) must not SIGTERM a run's recorded pid without first checking whether that pid is the live scheduler daemon's own pid (read_pid(paths.scheduler_pid) in procs.py). A bead the scheduler runs in-process (alloy start) has no separate OS process -- its runs.pid IS the scheduler's own pid -- so blindly terminate_pid()'ing it takes the whole scheduler down (every other queued/future run) instead of just that one bead. Fixed by having cancel() compare record pid against the scheduler pidfile and raise EngineError (pointing at 'alloy stop') instead of signalling when they match. Any future code path that signals a run's stored pid (not just cancel) needs the same check. See tests/test_hardening.py::test_cancel_refuses_a_run_owned_by_the_live_scheduler.

### alloy:lesson:docs_acceptance_must_cover_every_named_doc_file
When a docs bead names several files (AGENTS.md, CLAUDE.md, the skill), the tests written for it must assert the content in each named file, and the acceptance greps must be run against all of them. Skills are mirrored in .claude/skills and .cursor/skills, so diff the two copies too.
Why: in alloy-vrh.11, attempt #1 updated AGENTS.md and both skill copies. The tests in tests/test_docs_auto_land.py covered only AGENTS.md and the .claude skill, so they passed. The CLAUDE.md architecture paragraph was still missing. The judge caught this because the `grep -F 'alloy land' CLAUDE.md && grep -F 'landing:' CLAUDE.md` check exited 1, and it returned repair. Attempt #2 added the paragraph to CLAUDE.md.
How to apply: for a docs-only bead, list every file the description names. Make sure each has a test or grep check, including CLAUDE.md and the .cursor skill copy (`diff -q .claude/skills/... .cursor/skills/...`). Run all of them before declaring done. Don't rely on the tests for a subset of files.

### alloy:lesson:jev_runner_must_defer_to_fake_harness
JevRunner.available() and .run() must check an ALLOY_FAKE_CONFIG-style "fake harness mode" flag first and refuse to engage (return unavailable / raise RunnerUnavailable) before checking for a real TYPESAFE_API_KEY.
Why: in alloy-w9d.7, attempt #1's acceptance run hit an unrelated regression in tests/test_scheduler.py::test_recover_adopts_runs_whose_process_died. The cause was that TYPESAFE_API_KEY happened to be set in the test environment, so jev.py's available() returned True and the real HTTP adapter ran instead of the fake CLI fallback the scheduler tests rely on. The fix (attempt #2) added a `_fake_harness_mode()` check gating both available() and run() ahead of the API-key check, restoring the fake-harness ledger path and turning the regression green.
How to apply: any runner that probes real credentials (API keys, tokens) to decide availability should check for the fake-harness env flag (ALLOY_FAKE_CONFIG) first and short-circuit to unavailable, regardless of whether real credentials are present in the ambient environment — otherwise leaked/ambient real credentials silently bypass fake-harness test fixtures and cause spurious, hard-to-diagnose regressions unrelated to the actual change under test.

### alloy:lesson:memory_reads_snapshot_at_run_start
Read project memory (bd memories/lessons) exactly once per run, in initial_state, and stash it in TddState (e.g. memory_keys, memory_lessons) rather than calling ctx.project_memory() again from a later graph step like harvest.
Why: during alloy-4ef.8, adding a second per-run project_memory() read (for harvest's existing_lessons) broke tests/test_memory.py::test_memory_injection because fake bd harnesses assert an exact number of memory-read calls; the fix was to read memory once at run start and pass the cached dict/list through state instead of re-querying.
How to apply: when a new graph step (context, harvest, etc.) needs memory contents, first check TddState for an already-cached field before adding a new ctx.project_memory()/ctx.beads.memories() call; if none exists, add the read to initial_state and thread it through state rather than calling it inline in the step.

### alloy:lesson:monitor_render_color_tag_must_wrap_full_segment
In src/alloy/monitor/render.py, when a threshold color (green/yellow/red) is required to "style" a value, the Textual markup color tag must wrap the entire visible segment (label + percent + bar, e.g. `[{color}]{label} {percent}% {bar}[/]`) as one contiguous tag, not just be present anywhere in the line or wrap an empty/separate span.
Why: in alloy-o89.2, attempt #1 emitted the percent/bar text and the `[{color}][/]` tag as separate pieces, so the hex color string appeared in the line but didn't actually color the percent+bar together. The acceptance judge rejected this as a repair because "styled" means the colored markup must visually apply to the value, not merely co-occur with it. Attempt #2 fixed it by building one `_limits_window_segment()` helper that wraps label+percent+bar in a single `[{color}]...[/]` span, which passed both the targeted tests and the acceptance judge.
How to apply: when implementing or reviewing any "render X in color Y" acceptance criterion in this codebase's Textual-markup rendering code, verify (and write tests that assert) the color tag's open/close brackets bound the actual value text as one substring, not just that the color hex code appears somewhere in the output line.

### alloy:lesson:parallel_regression_accepted_when_serial_times_out
When a change touches shared graph code (e.g. _execute/_settle, or a shared make_verify_loop() factory reused by land/tdd-loop), full regression evidence via `uv run pytest -n 0 -q` (serial) is preferred per [[refactor_of_shared_closures_requires_full_regression]], but if serial times out, `uv run pytest -n 8 -q` (parallel, xdist-safe per [[test-suite-profile-2026-09-22-279-tests]]) passing with 0 failures is accepted as equivalent regression evidence by the judge — do not keep retrying serial once it has already timed out once.
Why: in alloy-vrh.8, attempt #1's serial `uv run pytest -n 0 -q` timed out (unrelated to the land-recipe change itself) after targeted tests for the new land CLI/engine code all passed. Attempt #2 made no code changes and instead reran regression in parallel (`-n 8 -q`, 815 passed, 0 failed) plus `uv build`; the judge accepted this as sufficient regression evidence and returned done, explicitly noting serial timing out once is a known risk and parallel regression is accepted as evidence per project convention.
How to apply: when the shared-closure regression lesson requires a full run and serial (`-n 0`) exceeds normal duration or times out, switch to parallel (`-n 8`) as the regression check rather than treating the timeout itself as a failure needing a code fix; report the serial timeout as a noted risk, not a blocker.

### alloy:lesson:refactor_of_shared_closures_requires_full_regression
When a diff extracts logic out of nested closures inside a widely-reused function (e.g. pulling verifier_step/run_check_step/acceptance_gate/judge/guard out of tdd_loop.build_graph into a shared make_verify_loop() factory so a new recipe like land can reuse them), the judge will reject an outcome of 'done' if only the new recipe's own targeted tests were run, even if those pass 100%. Why: in alloy-vrh.7, attempt #1 passed its own land tests (6/6) plus a few unrelated targeted tdd_loop tests, but the judge returned 'retry' because the refactor touched shared graph-node code used by every tdd-loop-based recipe, and targeted tests don't prove the extraction preserved ctx binding and TddState field behavior across all of tdd_loop's other paths (retry/repair/human-gate/consilium, etc). Attempt #3 was accepted only after running the full regression suite (`uv run pytest -n 0 -q`, 797 passed) alongside the targeted tests. How to apply: whenever a change extracts or restructures code shared across recipes/call sites (not just adds new isolated code), proactively run the full regression suite before calling the verification loop done — don't rely on targeted tests alone, even if the acceptance criteria only mention the new recipe's own behavior.

### alloy:lesson:role_scoped_memory_snapshot_pattern
When a new stored memory key (e.g. alloy:calibration) should be visible to only one role, snapshot its raw body into its own TddState field in initial_state() (alongside memory_block/memory_check_hints) and inject it only into that role's prompt-building function's project layer — never fold it into the shared memory_block that assemble() feeds to every role.
Why: alloy-4ef.12 added CALIBRATION_KEY this way: memory_calibration is snapshotted once in initial_state (respecting [[memory_reads_snapshot_at_run_start]]), then format_calibration() renders it only inside estimate_prompt's project layer via a keyword arg, keeping tests/test_memory.py's exclusion assertions (only meta-review/calibration keys excluded from the generic render()) and tests/test_memory_injection.py's per-role prompt assertions stable.
How to apply: for any future memory key meant for a single role (not the whole team of roles), add it to _MEMORY_EXCLUDED_KEYS in models.py, give it its own memory_<name> TddState field set in initial_state(), write a small format_<name>() pure renderer, and pass the rendered line as an explicit keyword arg into just that role's *_prompt() function — do not add it to the shared memory_block/_project_layer(memory) call used by every other role.

### alloy:lesson:shared_logic_extraction_avoids_cli_scheduler_circular_import
When logic needs to be shared between cli.py and scheduler.py (e.g. memory review/embed), extract it into its own new module (memory_schedule.py) rather than having scheduler import from cli or vice versa.
Why: alloy-4ef.19's design notes flagged "Extracting review logic from cli.py risks circular imports if scheduler imports cli directly" as a risk. The implementation resolved it by creating src/alloy/memory_schedule.py holding the pure due/skip decisions (review_due, dirty_instruction_files) and the shared execution steps (review_plan, apply_review, embed_instruction_files, review_run_id), which both cli.py and scheduler.py import; cli.py's own review/embed functions became thin wrappers delegating to memory_schedule.
How to apply: before adding scheduler->cli or cli->scheduler imports for shared functionality, check whether the shared piece can be pulled into a standalone module that both sides depend on instead.

### alloy:lesson:tests_asserting_absent_env_key_must_delenv
Any test asserting "unavailable without key" behavior (e.g. JevRunner.available() returning False when TYPESAFE_API_KEY is absent) must explicitly `monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)` before asserting — never assume the key is unset in the ambient environment.
Why: in alloy-ezo, attempt #1's full regression run failed tests/test_jev.py::test_jev_unavailable_without_a_key because the acceptance/regression checks in this repo run with `TYPESAFE_API_KEY=ambient-host-key` set (multiple harness tests rely on this ambient key to match CI/host behavior — see project convention notes). A test that assumes the key is absent will spuriously fail whenever it's exercised alongside those other tests/scripts, even though the change under test (unrelated routing/fallback fix) was correct. Attempt #2 fixed it by adding `monkeypatch.delenv` at the start of the test.
How to apply: when writing or reviewing any test whose assertion depends on an environment variable being *unset* (especially TYPESAFE_API_KEY, which several other tests set to "ambient-host-key"), always delenv it explicitly via monkeypatch rather than relying on the ambient test-runner environment — this is the counterpart to [[jev_runner_must_defer_to_fake_harness]]: that lesson protects production code from ambient credentials, this one protects the tests themselves.
<!-- alloy:memory:end -->
