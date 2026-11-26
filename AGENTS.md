# AGENTS.md — driving Alloy

You are an agent that plans and drives work through **Alloy**. You do not need
to read Alloy's source to do this — this file is the whole interface.

## Python environment

Always run this project through its uv-managed venv: `uv run pytest`,
`uv run python ...`, `uv sync` (or an activated `.venv`). Never use system
`python`/`pip`, a bare `.venv/bin/python` without activation, or
`pip install -e .` from inside an Alloy worktree — that repoints the shared
venv's `alloy` install at the worktree.

## The mental model

Two systems, two timescales:

- **Beads (`bd`) owns the project.** Tasks, priorities, dependencies,
  readiness, and which recipe to run. This is where you plan.
- **Alloy (`alloy`) owns execution.** It picks up one READY bead at a time,
  runs it in its own git worktree through a checkpointed agent loop (context →
  write failing tests → implement → verifier-chosen checks → judge), and writes status back
  onto the bead. It does **not** plan, decompose, or prioritize — that's your
  job, done entirely in Beads before you ever call `alloy run`.

**Alloy runs one bead at a time.** A bead must be small enough that a handful
of checks can prove it, and it must finish inside a recipe's limits (default: 5
iterations, 90 minutes, 20 agent calls — see `alloy recipes`). Verification is
a loop, not a fixed command: a read-only `verifier` agent names one check at a
time (the tests written for the bead, the wider suite, lint, typecheck, build
or any project script), Alloy runs it in a subprocess and reads the exit code,
and the verifier stops when the evidence is sufficient. If a task can't be
checked by commands the verifier can run, it isn't a good Alloy bead.

## From a spec to running work

Never hand a whole feature to Alloy as one bead. Decompose first:

1. **Create one epic** for the feature, for tracking only — it never gets an
   `alloy_recipe` and is never passed to `alloy run`:
   ```bash
   bd create --title "Add OAuth login" --type epic --spec-id <doc-id-or-path>
   ```
2. **Create child beads**, one per independently-testable unit of work (one
   migration, one endpoint, one UI wiring, one test suite — not "backend
   work"). Two ways to do this in bulk instead of one at a time:
   ```bash
   bd create -f breakdown.md          # batch-create from a markdown outline
   bd create --graph plan.json        # batch-create a full dependency graph from JSON
   ```
   Or one at a time:
   ```bash
   bd create --title "<unit of work>" --parent <epic-id> \
     --description "<what, from the spec>" \
     --design "<how, if the spec says>" \
     --deps blocked-by:<other-bead-id>
   ```
3. **Wire dependencies** so Beads' readiness graph enforces the order the spec
   implies (Alloy only ever sees unblocked, READY beads):
   ```bash
   bd link <bead-a> blocks <bead-b>
   bd graph                       # sanity-check the shape before running anything
   ```
4. **Tag every leaf bead for Alloy** — this is required, Alloy ignores beads
   without a recipe:
   ```bash
   bd update <bead-id> --set-metadata alloy_recipe=tdd-loop \
                        --acceptance "<one concrete, testable criterion>"
   ```
   Write acceptance criteria as something a test can check, not a paraphrase
   of the spec section. Never tell the agent to commit or push ("Commit:
   fix(...)", "git push", "push to main"): Alloy commits, and an agent that reads
   such a line tries anyway and parks. Alloy only flags them (`brief-lint`
   event); fix the bead text. In a ship bead,
   let the bump script pick the version instead of hard-coding one. The `judge`/`guard` step in the recipe only accepts
   `done` when verification is objectively green — vague acceptance text just
   burns iterations against the bead's limits.
5. Optionally suggest a check hint. Alloy never runs it by itself; the
   verifier sees it under "Hints from the repository (not yet verified)" next
   to what the context role and project-layout autodetection suggested, and
   decides which checks actually run:
   ```bash
   bd update <bead-id> --set-metadata alloy_test_cmd='pytest -q tests/oauth'
   ```

## Alloy commands

```bash
alloy init [--repo PATH]              # one-time: create <repo>/.alloy, register Beads statuses
alloy recipes                         # list recipes, roles, runners, limits — check before running
alloy run <bead-id> [--recipe NAME]   # run one bead to done / human-gate / failure
alloy status [<bead-id>] --json       # what's running, stage, iteration count, tests
alloy metrics [--since 7d] [--recipe R] [--json]  # outcomes, needs-human causes, agent time/cost by role+model, parks, duplicate bugs
alloy logs <bead-id>                  # every agent call in the run + transcript paths
alloy resume <bead-id> -m "<message>" # continue a paused/crashed run with guidance
alloy cancel <bead-id>                # stop the run (in-scheduler if the scheduler owns it); bead returns to ready unless closed
alloy reconcile [<bead-id>] [--apply] # find/fix drift between bd status, alloy_* metadata and the run ledger
alloy assign-recipe <recipe> [--from R] [--apply]  # retarget beads pinning another recipe; skips epics and manual beads
alloy start [--poll SECS] [--recipe N]  # scheduler: poll Beads, run READY work, concurrency 1
alloy stop [--now]                    # stop the scheduler after the current task (--now: cancel it too)
alloy monitor [--once [--json]]       # live htop-style view of every active run; --once prints one snapshot
alloy limits [--json]                 # probe installed harness usage limits; refresh limits.json
alloy job start -- <cmd> | wait [id] | status | log | kill   # detached long commands (agents use these)
```

Beads labelled `manual` or `merge-gate` (or with `alloy_manual=true`) are
human-operated: Alloy never dispatches, runs or lands them, whatever
`alloy_recipe` says. When nothing dispatches, run `alloy reconcile` before
suspecting the scheduler; it names the bead holding dispatch and why.

Recipes with `sandbox: {mode: auto}` (shipped: `tdd-loop-sol-no-context`) run
every agent and check of a run in one bubblewrap namespace with a private,
capped tmpfs `/tmp` (`tmp_size: auto` = 50% of the alloy.slice memory limit)
that vanishes with the run. `alloy status --json` shows it under `sandbox`;
`ALLOY_SANDBOX=off` turns it off everywhere. A docker container cannot see
files under the private /tmp: list such paths in `sandbox.share`.

A recipe with `graph: script` calls no agent: it runs its `prepare:` commands,
then each `checks:` entry (`{cmd, purpose, timeout_minutes}`) on its own, and
finishes `done` when all are green. A check red twice (it gets one isolated
rerun; green on the rerun is noted as flaky) parks the bead at the human gate.
Use it for ship/version-bump beads instead of an agent recipe -- see README
"`graph: script`".

A recipe's `landing_gate:` (`[{paths: [glob...], checks: [{cmd, purpose,
timeout_minutes}]}]`) runs, on the final tree, every check whose globs match a
path the bead's diff touches, before the bead may finish `done` (budget-landed
included). A red gate check is one more implement iteration, or a human gate
when a limit is spent. At a budget limit an acceptance `repair` with
`criteria_met: true` budget-lands like `verify_more`; the extra request becomes
a P3 `alloy-bug` follow-up. A gated recipe skips the final broader pass: a done
verdict goes straight to the gate.

`verification: {rerun_tests: "<cmd with {files}>", base_setup: <cmd>}` lets
the check loop excuse failures that are not the bead's: a failing test
outside the changed files that is green on one isolated rerun (flaky) or red
on the base commit too (pre-existing) neither sends the run back to implement
nor blocks `done`; it gets one `alloy-bug` per test file (metadata
`alloy_known_red`; a run of that bug closes it when the tests already pass)
and an out-of-scope note in later implement, verifier, acceptance and judge
prompts (README "Verification is deterministic").

A spent `max_total_checks` hands the iteration's evidence to acceptance
instead of parking; limit stops read `Alloy stopped the loop (<class>): ...`
with class nearly-done / stalled / progressing / infrastructure; two
iterations that fix nothing turn the next retry into a consilium (README "The
judge proposes; Alloy disposes").

A tdd-loop recipe with a `refine` role appends testable criteria and recorded
assumptions to a vague bead's acceptance in bd ("## Refined by Alloy",
metadata `alloy_refined`, label `alloy-needs-spec` when it finds no goal); it
sees the other open tasks' titles and leaves their behaviour to them.

A fast-track recipe with `escalate: {after_iterations: N,
when_packages_touched_over: M, package_roots: [glob...], to: <recipe>}`
reroutes a bead that ran N implement rounds without done, or touched more
than M package roots, to `<recipe>` -- like `alloy reroute`, with a bead note
and an `escalated` event. The rerouted bead dispatches next despite its own
edits in the checkout; other beads wait behind it.

Agents start long commands (suites, builds, anything that may queue) with
`alloy job start -- <cmd>` and poll with `alloy job wait`, which returns
within `limits.job_wait_minutes` (default 20) so their prompt cache stays
warm; a job nobody polls for `limits.job_abandon_minutes` (default 45) is
killed. Each agent call has its own jobs dir, and Alloy stops every job still
running there when the call ends. Project scripts need no change -- see
README "Long commands: `alloy job`".

Ctrl-C or SIGTERM on `alloy run` stops the harness with it and leaves the run
resumable (`alloy run <bead-id>` again picks it up). The detached scheduler
logs to `<repo>/.alloy/scheduler.log`.

Roles can name a `fallback` runner in the recipe YAML (see `alloy recipes`):
when the primary is missing, rate-limited or times out, the same prompt goes
to the fallback and both attempts appear in `alloy logs`. The built-in
recipes fall back from Codex to Claude Fable for implementation.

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
transcripts go under Alloy's logs without run-ledger entries. It also warns
(`warnings` in `--json`) when the judge or acceptance model shares a vendor
family with an implementer the recipe can dispatch.
`alloy status <bead-id> --json` includes `complexity`, `complexity_source`, and
`dispatch_tier` (null in shadow mode).

```bash
bd update <id> --set-metadata alloy_complexity=complex
alloy recipes --probe                     # probe all recipes' distinct tier entries
alloy recipes --probe --recipe tdd-loop --json
```

`--json` on any command gives machine-readable output — prefer it over parsing
the table output.

## Project memory

Alloy stores what it learns about a repository as Beads memories and reads
them once per run into a `## Project memory` block in every role's prompt.
Memory informs; the guard decides. Nothing remembered can raise a limit,
skip a check or pass a human gate.

Keys starting with `alloy:` are alloy-owned and get a provenance trailer.
Alloy writes `alloy:check-hints` (check commands offered to the verifier),
`alloy:lesson:<key>` (harvested lessons), `alloy:human:<bead-id>` (guidance
saved with `--remember`), `alloy:calibration` (per-tier run statistics, seen
only by the estimator), `alloy:regression:<area>` (role-specific regression
areas), `alloy:default:recipe` (scheduler default), `alloy:meta:*`
(bookkeeping) and `alloy:review:*` (contradictions and proposals). Everything
else is human-owned: write it with `bd remember`, and Alloy leaves it alone.

```bash
alloy memory list                          # inventory with owner, provenance, age and flags
alloy memory review                        # read-only plan; nothing changes
alloy memory review --apply                # apply alloy-owned verdicts
alloy memory embed                         # splice the embed set into AGENTS.md and CLAUDE.md
alloy resume <bead-id> -m "<guidance>" --remember          # store under alloy:human:<bead-id>
alloy resume <bead-id> -m "<guidance>" --remember=<key>    # or a custom key
```

`alloy memory embed` rewrites only the region between the HTML-comment
markers `alloy:memory:begin` and `alloy:memory:end` in each
`memory.instruction_files` entry (default `AGENTS.md`, `CLAUDE.md`), or appends
one when it is missing. It never runs git; commit the result yourself. Do not
hand-edit inside the markers — the next embed overwrites it. Review is due
every 7 days or 20 runs (`review_every_days`, `review_every_runs`); the
scheduler runs `alloy memory review --apply` then `alloy memory embed`, and
skips the embed while an instruction file is dirty.

Prompts are five layers in fixed order — static, project, run, task,
volatile — and `prefix_hash` (sha256 of the first three) is recorded on every
agent call. The `prefix` column of `alloy logs` shows the truncated hash: if
it changes mid-run, something volatile leaked into the cacheable prefix.

## Running a decomposed feature

Either drive it bead-by-bead:
```bash
alloy run <bead-id>          # repeat down the dependency chain, checking status between
```
or start the scheduler once and let it work the whole graph unattended,
picking up each bead as its blockers clear:
```bash
alloy start
```

## Rules to not break

- Never set `alloy_recipe` or run `alloy run` on an epic bead — only on leaf
  work that has its own acceptance criteria, provable by checks the verifier
  can run.
- Don't try to push a bead to `done` yourself. `guard` is the only thing that
  can accept `done`, and it refuses while tests are red. If a run reaches
  `waiting-human`, use `alloy resume <bead-id> -m "..."` with guidance, don't
  edit the bead status directly.
- A `done` run commits its work in the primary checkout (`<bead-id>: <title>`)
  and closes the bead; there is no landing step, worktree or bead branch.
  The recipe's `landing_gate:` is what must be green first. Epics close once
  every descendant is closed. Stacked features stack naturally: each bead
  starts from the commits the previous ones left on the checked-out branch.
- `.beads/` is a Dolt database with its own version control — do not commit it
  into the project's git repo. If you want a reviewable, git-friendly record
  of issues, enable `bd config set export.auto true` and use the resulting
  `.beads/issues.jsonl`, not the Dolt data itself.
- If `alloy recipes` reports a runner as missing, fix that before running —
  don't route around it by hand.

## Bugs an agent finds

Agents running inside a recipe may hit a defect in existing code that is not
their task. They do not fix it: they append a `<bug>` block (title, where,
evidence, `blocks_task: yes|no`) to their output, and stop only if it blocks
them. Before verification, Alloy hands each untriaged report to the `triage`
role (Jev, falling back to Claude), which reads the task brief, acceptance
criteria, test results, the bugs already filed and the remediations already
performed in this run, plus the project brief in `.alloy/project.md` when one
exists, and returns one of five labels:

| Label | What Alloy does |
|-------|-----------------|
| `not-a-bug` | Nothing filed; the implementer is told the report is part of its task. |
| `duplicate` | Matches a bug already filed in this run; nothing filed. |
| `non-blocking` | Filed at P3 with label `alloy-bug`; the run continues and must not fix it. |
| `blocking` | Filed at P1, `alloy-bug`, pre-claimed, with a generated acceptance criterion; the run routes to `remediate`, which fixes it in its own bead and merges the fix into the parent's branch before the task continues. |
| `needs-human` | Filed at P1 with labels `alloy-bug` and `human`; the running bead is made blocked-by it and the run parks at the human gate. |

Every filed bug bead carries a `discovered-from` dependency on the bead whose
run found it (it does not block that bead) and `alloy_discovered_in_run`
metadata. `bd list --label alloy-bug` shows everything Alloy has filed;
Supervising agents must not poll: stream `alloy events --follow --attention`
(needs-human, failed, stalled; see README "Supervising Alloy without polling")
and act per event. `alloy start --stall-minutes N` sets the stall threshold.

`bd human list` is the review path for `needs-human` bugs -- resolve or
dismiss the bug, then `alloy resume <bead-id>`. `needs-human` is the carve-out
for architecture and product decisions (schema or public API changes,
dependency swaps, behaviour the acceptance criteria contradict), not the
default; there is no cap on how many blocking bugs one run may remediate, the
triage role weighs the remediations so far and the progress made.

A merged remediation shows up on the parent's branch as the parent's own
work-in-progress commit followed by a merge of `alloy/<bug-id>`, with notes on
both beads naming the run; a remediation that could not land leaves the parent
branch clean at its WIP commit and the bug bead `failed` with the reason.

Remediation is bounded twice, never by a counter. Before a child's fix merges,
the `scope` role (Jev) reads the child's diff against the bug bead and the
project context and returns a scope verdict; only `merge` lands the fix, while
`too-broad`, `off-target` or a merge conflict fails the child and parks the
parent at the human gate with the reason. Each run's own budget is the
deterministic backstop: a run is capped by its own `max_agent_calls`
(remediation children spend their own budget, not the parent's), while wall
time spent in children still counts toward the parent's
`max_wall_time_minutes`, so a bead can only remediate as much as its own
limits allow. Each implement call folded from a blocking bug is its own
iteration and counts toward `max_iterations`; the implement → triage →
implement cycle checks every limit before each call and parks at the human
gate on a breach. Remediation is one level
deep -- a blocking bug found inside a child is filed unclaimed at P1 and the
child parks, which parks the parent in turn. When reviewing a parent branch
that carries a merged child branch, read the parent's WIP commit, the merge of
`alloy/<bug-id>`, and the parent's later commits as one unit: the parent's own
verify and judge ran again after the merge, so a fix that broke the parent
would have been caught there, and the run's `remediations` list (bead id,
child run id, outcome, reason) says which fixes landed and which did not.

## Agent skills

Decomposition and day-to-day Alloy operation are documented in these guides.
Codex and Claude must use them only when the user explicitly requests an Alloy
skill or asks to drive work through Alloy; they are not automatically invoked
for ordinary implementation requests.

| Skill | Role |
|-------|------|
| `alloy-product-designer` | Spec → epic + dependency-ordered beads |
| `alloy-manager` | Run, monitor, human gates, review, merge |

- **Cursor:** `.cursor/skills/<name>/SKILL.md`
- **Codex and Claude Code:** `docs/agent-skills/<name>/SKILL.md` (manual reference)

<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:46cd31e7 -->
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
   bd dolt push
   git push
   git status
   ```
5. **Hand off** - Summarize changes, validation, issue status, and any blocked sync/commit/push step

**Critical rules:**
- Explicit user or orchestrator instructions override this Beads block.
- Do not commit or push without clear authority from the active profile or the current user request.
- If a required sync or push is blocked, stop and report the exact command and error.
<!-- END BEADS INTEGRATION -->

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
