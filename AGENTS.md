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
alloy stop [--now] [--why "<reason>"]  # stop the scheduler after the current task (--now: cancel it too); --why is the recorded stop reason
alloy stats time|checks|gate|stops|models|waste [--since 14d] [--bead ID] [--json]  # read-only statistics; checks --rank feeds gate ordering (docs/stats.md)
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

A gate check that timed out or exited 75/124/137/143 without naming a failing
test runs once more; twice parks the run (`infrastructure: ...`), so fix the
machine and resume. `handoff: {max_repairs, checks: [...]}` (tdd-loop family)
runs quick checks right after implement and sends a red one back to the same
implementer session without a new iteration. `verification: {queue_wait:
<regex>}` keeps test-queue time out of check time limits (README).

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

Recipe `gated-review` is fast-track plus a read-only `review` role: a done
change is reviewed statically (accept / repair against the acceptance
criteria; it never runs tests or asks for more verification) before the
landing gate. A repair is a new implement iteration, at most
`limits.max_review_rounds` (default 2) times; past that, or when the review
call fails, the change is accepted and the open point journaled as a
follow-up (README "`gated-review`").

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
to the fallback and both attempts appear in `alloy logs`. In the built-in
recipes a GPT Sol writer slot runs on the `freehand` runner first, then on
`codex` with the same model, then on Claude or Cursor.

`freehand` is the Freehand harness (vendored in `vendor/freehand-ai`; install
with `uv tool install ./vendor/freehand-ai`). It reuses the Codex CLI sign-in,
so its usage limits are Codex's: the breaker and `alloy limits` count it as
`codex`. It has no read-only mode, so read-only roles stay on `codex-readonly`
or `cursor-plan`. Its sessions live under `FREEHAND_HOME` (the `runners:`
`home:`), and forks keep the parent's prompt-cache key: a forked implement
call should show most of its input as `cached_input_tokens`. If it does not,
report that rather than switching runners by hand.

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
alloy memory list [--recipe R]             # inventory with owner, provenance, age and flags
alloy memory review                        # read-only plan; nothing changes
alloy memory review --apply                # apply alloy-owned verdicts
alloy memory embed                         # splice the embed set into AGENTS.md and CLAUDE.md
alloy memory stats [--since 7d]            # lesson exposure; first-pass/iterations/check min per arm
alloy memory promote-candidates            # enforceable lessons seen in >=3 beads (report only)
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

With `memory.quarantine: true` in the recipe, generated memory with a URL,
a credential-like string or override wording is quarantined (kept out of
every prompt, flagged by `alloy memory list --recipe R`), generated lessons
are not pinned, and an `embed` verdict on generated memory becomes a
proposal for a human instead of an edit to AGENTS.md or CLAUDE.md
(`docs/plans/project-memory.md`).

With `memory.review_batching: true` the review sends every entry whole in
byte-budgeted batches, re-sends only entries changed since their last review
(coverage in `alloy:meta:review-coverage`), keeps unchanged entries' embeds,
and lists near-duplicate clusters as advice only, never as a forget.

With `memory.harvest_write_guard: true` a harvest overwrites an existing
lesson only if the agent was shown its body, the body is unchanged at write
time and the new text keeps it and adds to it. Any other change, or a lost
race, is stored as `alloy:review:proposal:<key>` instead.

With `memory.harvest_bounded: true` the harvest prompt lists every lesson key
but shows the text of only the 8 lessons most relevant to the bead, picked
once at run start by the retrieval selector; off, it shows every body.

With `memory.retrieval: {enabled: true, k, max_chars, min_score}` each run
picks, once at start, the lessons most relevant to the bead's own text (and
the paths it names) for each worker role, stores that selection before any
agent runs, and shows it as a quoted `## Retrieved lessons` block in the task
part of the prompt; acceptance never sees it. A run that started before the
switch was turned on, or the holdout arm, keeps the legacy prompts until it
finishes; off, prompts are byte-identical to before. `memory.holdout_percent:
N` holds N% of beads out (a fixed hash of the bead id, kept on the run row
across resumes, reroutes and remediation children): they get only the legacy
memory block.
`alloy memory stats` reports, per lesson, the logical calls and distinct
beads that were shown it, and per arm (`treated`, `holdout`, `unknown`) the
first-pass rate, mean iterations and check minutes of finished top-level
runs. `alloy memory promote-candidates` lists enforceable lessons shown in at
least 3 distinct beads with a suggested mechanism (test, lint rule, check);
it files nothing.

Prompts are five layers in fixed order — static, project, run, task,
volatile — and `prefix_hash` (sha256 of the first three) is recorded on every
agent call. The `prefix` column of `alloy logs` shows the truncated hash: if
it changes mid-run, something volatile leaked into the cacheable prefix.

## Manager memory

Start the manager session as `ALLOY_AGENT=manager claude`. The hooks run in
every Claude Code session in the repo and do nothing without that marker;
Alloy sets `ALLOY_AGENT=<role>` on each agent it starts.
Start any `claude` you launch yourself from the manager session as
`ALLOY_AGENT=worker claude …`.

```bash
alloy manager install-hooks                       # install Claude Code hooks once per repo
alloy manager brief                               # read commitments and recent attention events
alloy manager snapshot                            # save commitments and unexplained decisions before compaction
alloy events --follow --attention --recall         # watch attention events with prior decisions
alloy manager promise "<text>"                     # record a promise
alloy manager ask-owner <bead> "<question>"        # record an owner question
alloy manager done <id>                           # close a promise or owner question
alloy manager land <bead> --why "<reason>"        # close a bead on a hand-made commit [--commit <sha>]
alloy manager candidates                          # recurring decisions and outcomes, then "Attention signatures"
alloy memory stats [--since 7d]                   # lesson exposure; first-pass/iterations/check min per arm
alloy memory promote-candidates                   # enforceable lessons seen in >=3 beads (report only)
```

Pass `--why` with the reason for every `alloy resume`, `alloy cancel` and `alloy reroute`.
Record every "I will check later" with `alloy manager promise` and every owner-only question with `alloy manager ask-owner`, in the same turn; chat does not survive compaction, the ledger does. Land work committed by hand with `alloy manager land <bead> --why "<reason>" [--commit <sha>]` (one decision, one `hand-landed` event; a repeat is a no-op, `alloy reconcile --apply` finishes a crashed one), not `bd close`.
In each grooming sweep read `alloy manager candidates` (its `Attention signatures` table counts recurring stops, such as `needs-human:max_wall_time`, with no recorded decision) and `alloy memory promote-candidates`; a lesson that keeps recurring belongs in a test, lint rule or check, written by hand (memory tiers and the lesson lifecycle: `docs/plans/project-memory.md`).
Remembered decisions never authorize owner-only decisions.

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
role (Claude Sonnet, falling back to Cursor), which reads the task brief, acceptance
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
the `scope` role reads the child's diff against the bug bead and the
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
reviewed: 2026-11-26
review due: 2026-12-03
<!-- alloy:memory:end -->
