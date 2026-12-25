# Alloy

Local-first orchestration for durable, adaptive coding-agent workflows.

Alloy runs one task at a time, in its own git worktree, through a checkpointed
LangGraph workflow that can call Claude Code, Codex, Cursor and Pi — and survives
the process, the terminal or the machine going away mid-task.

```
              Beads              durable work graph, source of truth
                │
         Alloy scheduler         picks READY work, claims it, no LLM
                │
            LangGraph            one checkpointed run per task
                │
    ┌───────────┼───────────┐
    ▼           ▼           ▼
  Claude      Codex     Cursor/Pi
    └───────────┼───────────┘
                ▼
          git worktree → tests → branch
```

## Two timescales, two owners

**Beads owns the project.** Tasks, priorities, dependencies, readiness, which
recipe to run, and the execution status Alloy writes back:

```
t-a3f  status: implementing
       alloy_recipe:   tdd-loop
       alloy_run_id:   019f2c…
       alloy_worktree: <repo>/.alloy/worktrees/t-a3f
       alloy_stage:    verify
```

**LangGraph owns the task.** Every step inside one run — context, tests,
implementation, verification, judgement, consilium, the human gate — lives in a
SQLite checkpoint, not on the bead.

## Supervising Alloy without polling

Alloy pushes; a supervising agent should not poll `alloy status`. Every time a
run needs a human, fails, stalls, resumes, finishes or is cancelled, Alloy
appends one JSON line to `<repo>/.alloy/events.jsonl`, and `alloy events` reads it:

```bash
alloy events --follow --attention      # block; print one line per needs-human/failed/stalled event
alloy events --since 1h                # catch up on what happened while you were away
alloy events --follow --since 30m --json
```

| event         | meaning |
|---------------|---------|
| `needs-human` | the run parked at the human gate; the reason says what to decide (`alloy resume <bead> -m "..."`) |
| `failed`      | the run ended failed; the worktree is kept |
| `stalled`     | a running run showed no sign of life for `--stall-minutes` (default 30, `alloy start --stall-minutes 0` disables) or its process died |
| `resumed`     | a parked run is running again |
| `done`, `cancelled` | informational |

Each line looks like `2026-09-25T10:04:11 needs-human alloy-x1 run=019f2c… <reason>`;
`--json` gives `{"ts","event","bead","run","reason"}`. A stall is announced
once, and again only if the run moves and then stalls anew. Activity means a
run update or an agent call starting or finishing, so one harness call
that legitimately runs longer than the threshold is reported too; raise
`--stall-minutes` if yours do.

### Instruction for a supervising agent

> Supervise Alloy for this repo. Do not poll. Start `alloy events --follow
> --attention` with the Monitor tool (persistent) and go idle; each stdout
> line is one event that needs you. On start-up, and whenever you are restarted,
> first run `alloy events --since 2h --attention` and `alloy status` once to
> catch up on anything you missed. For each event: `needs-human` -- read the
> reason, `bd show <bead>` and `alloy logs <bead>`, decide, then unblock with
> `alloy resume <bead> -m "<guidance>"`; if the decision is genuinely the
> owner's (product, security, spend), tell the owner instead of guessing.
> `failed` -- inspect `alloy logs <bead>` and the worktree, then retry with
> guidance, file a follow-up bead, or escalate. `stalled` -- check
> `alloy status <bead>`; if the harness is hung, `alloy cancel <bead>` then
> `alloy resume <bead>`; if the process died, restart `alloy start`. Ignore
> `done`/`resumed`. If the Monitor stream ends, restart it. Never act on the
> same event twice.

Use `alloy manager snapshot --repo PATH` in a PreCompact hook to save open
promises and owner questions, plus decisions without a reason since the
previous snapshot, to `PATH/.alloy/manager-precompact.json`. The command skips
the write if the state directory is missing.

`alloy manager land <bead> --why "<reason>" [--commit <sha>] [--allow-assigned <assignee>]`
closes a bead on work committed by hand (the commit defaults to the one commit
on the current branch whose message names the bead). It refuses a closed
(dismissed) bead, a live run owner and a commit HEAD does not contain. It also
refuses a bead assigned to anyone but Alloy (none, or an `alloy:<run>` stamp),
because another Alloy home could have taken it over unseen, unless
`--allow-assigned` names the current assignee exactly. A durable operation
`<bead>@<sha>` moves started -> decided -> closed -> reconciled: one
`hand-land` decision in the journal, the active run booked done with the
commit (no `done` event), the bd close through the outbox, then one
`hand-landed` event, counted as landed by `alloy manager candidates` and
promises. A repeat call is a no-op, another sha is refused, and a crash midway
is finished by `alloy reconcile --apply` or the next scheduler start.

## Install

```bash
npm install -g @beads/bd            # the durable work graph
uv venv && uv pip install -e .      # Alloy itself
uv tool install ./vendor/freehand-ai  # Freehand, the harness for GPT Sol writers
alloy init                          # <repo>/.alloy + Beads status registration
```

`alloy init` reports which harness CLIs it can see. Alloy drives them through
their own CLIs, so it uses your existing subscriptions — no API keys.

## The first milestone

```bash
bd q "add a slugify() helper to mypkg"
bd update t-a3f --set-metadata alloy_recipe=tdd-loop \
                --acceptance "slugify('Hello World') == 'hello-world'"

alloy run t-a3f
```

Alloy cuts a worktree on `alloy/t-a3f`, asks Cursor for context, asks Claude for
failing tests, asks Codex to implement, **runs the suite itself**, asks a judge
what to do next, and loops — up to the limits in the recipe.

```bash
alloy status --json         # machine-readable, for humans and manager agents
alloy monitor               # live view: runs, current agent, tokens, judge verdicts
alloy monitor --once --json # the same as one snapshot, for scripts
alloy metrics --since 7d     # factory health: outcomes, needs-human causes, agent time and cost
alloy stats time|checks|gate|stops|models|waste [--since 14d] [--bead ID] [--json]  # read-only statistics (docs/stats.md)
alloy limits [--json]       # probe installed harness usage limits; refresh limits.json
alloy logs t-a3f            # every agent call, with the path to its transcript
alloy resume t-a3f -m "use NFKD"
alloy cancel t-a3f          # a scheduler-owned run is stopped inside the scheduler, which keeps serving
alloy start                 # the polling scheduler, concurrency 1
alloy reconcile [--apply]   # find (and fix) beads whose bd status, alloy_* metadata and runs disagree
alloy assign-recipe tdd-loop-sonnet [--from tdd-loop] [--apply]   # retarget beads that pin a recipe
```

### Operating notes

- **Human-operated beads.** A bead labelled `manual` or `merge-gate`, or with
  `alloy_manual=true`, is never dispatched, run or landed, whatever
  `alloy_recipe` it carries. Epics with children are never run as tasks; they
  close once every descendant is closed.
- **Dispatch holds are re-announced.** When a review-ready bead or a run with
  no live process keeps every other top-level bead waiting for more than
  `--stall-minutes`, the scheduler logs a warning and emits a `stalled` event
  naming the holder and the command that clears it. `alloy reconcile <bead>`
  explains what is out of step.
- **No landing step.** A `done` run commits its work in the primary checkout
  as `<bead-id>: <title>` and closes the bead; the recipe's `landing_gate:`
  decides what must be green first.
- **Recipe defaults only reach unassigned beads.** `alloy start --recipe` and
  `alloy:default:recipe` never override a bead's own `alloy_recipe`. The
  scheduler logs how many ready beads pin another recipe; `alloy
  assign-recipe` retargets them and skips epics and human-operated beads.
- **Lanes: two schedulers, one Beads database.** A bead labelled
  `lane:<name>` is dispatched only by a scheduler started with `--lane
  <name>` (its own checkout and `--root`); unlabelled beads belong to lane
  `main`, the default. See [docs/lanes.md](docs/lanes.md).
- **Fresh worktrees can run a setup hook.** An executable
  `<repo>/.alloy/worktree-setup` runs inside every newly created worktree
  (codegen, dependency fetch), with `ALLOY_PRIMARY_CHECKOUT` and
  `ALLOY_WORKTREE` set. A failure is logged and the run goes ahead. Processes
  still running inside an isolated worktree are stopped when a remediation
  child finishes, when its run is cancelled and when the worktree is removed.

## The `tdd-loop` recipe

```
context → write failing tests → implement → verify → judge → guard
                                    ↑                          │
                                    │             done / retry / verify /
                                    │               consilium / human / abort
                                    └── synthesize ← critics (parallel)
```

Three things are worth knowing about it:

**Verification is deterministic, and the checks are chosen, not fixed.** A
read-only `verifier` agent names one check at a time — the tests written for
the bead, the wider suite, lint, typecheck, build or any project script — and
Alloy runs it in a subprocess and reads the exit code. No LLM is asked to run a
shell command and report back, and no single test command is assumed: the
context role's `check_hints`, an optional `alloy_test_cmd` hint on the bead and
project-layout autodetection are handed to the verifier as unverified hints.
The `verification:` block of a recipe caps how many checks may run and for how
long; it never says what they are.

Two optional `verification:` keys let the loop tell a failure that is not the
bead's from one that is: `rerun_tests` (a command with `{files}`, e.g.
`python3 -m pytest -q {files}`) and `base_setup` (as at the landing gate,
below). With `rerun_tests` set, a red check's failing tests outside the files
the run changed get one isolated rerun; a green rerun marks the test flaky.
Tests still red are rerun on the base commit; red there too marks them
pre-existing. A check whose every failure is flaky or pre-existing does not
send the run back to implement or block `done`. Alloy files one `alloy-bug`
per test file and kind, leaving out tests an open bug already names, and later
implement, verifier, acceptance and judge prompts list those tests as not this
task's. A pre-existing bug carries the test ids (metadata `alloy_known_red`)
and a `git bisect run` hint; a tdd-loop run of it first reruns those tests and
closes it as already fixed, with no agent call, when they pass. A load or compile error, more than 20
failing files, or any unparsed failure leaves the check red as before.

**The judge proposes; Alloy disposes.** `guard` is a plain Python function and it
is the only place the loop can continue from. It refuses `done` while tests are
red, downgrades a `consilium` request when the budget is spent, and escalates to
a human when a limit is hit. An agent cannot talk its way past a limit. A judge
`verify` (the diff is right, only required checks never ran on this tree) goes
back to the verifier with the judge's commands instead of a new implement
iteration, once per iteration; a second one in the same iteration is a retry.

Cycles that do not pass through `guard` -- the reported-bug repair cycle
(implement → triage → implement), the verifier ↔ check loop, acceptance ↔
verifier, fast-track's implement ↔ check -- are gated too: every node that
starts agent work first checks the run's limits (`implement`, which starts a
new iteration, includes `max_iterations`; nodes inside an iteration check the
rest) and on a breach routes to `guard`, which parks the run (or budget-lands
it) exactly as for any other limit. Every implement call is an iteration,
bug-repair ones included. Wall time is also checked right before each agent
call, fallbacks included: once it is spent no new call starts (only `harvest`
and `memory_reviewer`, which run after the loop, are exempt).

The run-wide check cap (`verification.max_total_checks`) stops the verifier, not
the run: when it is spent mid-iteration, the acceptance gate and the judge still
read the evidence already gathered (they are exempt from that one limit), and a
green iteration finishes `done`. An acceptance `verify_more` at the cap may
budget-land like any other budget stop. So may an acceptance `repair` whose
`criteria_met` is true (every listed criterion already shown by passing
evidence): Alloy finishes `done` under the same green-tree conditions and files
the extra request as a P3 `alloy-bug` follow-up. A needs-human limit stop names its
class in the reason, `Alloy stopped the loop (<class>): <limit>`: `nearly-done`
(every target of the last iteration green), `stalled` (nothing red in the
previous iteration got fixed, compared by failing test id where the log names
them), `progressing` or `infrastructure` (a check could not run, a runner was
unavailable); `alloy metrics` counts them under `needs_human.by_exhaustion`.
When a retry follows two iterations in a row that fixed nothing, guard calls a
consilium instead (while `max_consiliums` lasts and a critic is available).

```yaml
limits:
  max_iterations: 5
  max_consiliums: 1
  max_wall_time_minutes: 90
  max_agent_calls: 20
```

**Critics are independent.** Each consilium critic gets the same evidence packet
and none of its peers' opinions; a synthesizer reconciles them into one
instruction set. Critics run read-only and never edit code. A critic whose CLI
isn't installed is skipped, not fatal.

## Configuration

Graph logic is Python. YAML only says who plays which role:

```yaml
roles:
  context:   {runner: cursor-plan}
  tests:     {runner: claude-write, model: sonnet}
  implement:
    runner: astra                     # alias for codex
    fallback: {runner: claude-write, model: fable}   # if codex is missing or fails
  judge:     {runner: claude, model: sonnet}
```

An optional `refine` role (tdd-loop) runs once per bead, after context: it
turns everything the description names into testable acceptance criteria,
writes the conventional choice for each vague point as an assumption, and
appends both to the bead's acceptance in bd under "Refined by Alloy" (metadata
`alloy_refined` records that it ran; alloy-bug beads are skipped). A bead with
no discernible goal is labelled `alloy-needs-spec` and the run goes on with
its own criteria. The role sees the other open tasks' titles (same epic first)
and is told to leave their behaviour to them and to fit the code's existing
conventions. Without the role nothing changes.

Cursor roles (`cursor`, `cursor-plan`) take the CLI's model ids, and every
id must be an explicit **non-fast** variant: `composer-2.5`, `grok-4.7-high`.
Never use `*-fast`, a bare family name or `auto`. Cursor defaults to its fast
variants, which bill at several times the price (in the cloud API,
`composer-2.5` defaults to fast=true and `grok-4.7` to High Fast in MAX mode).
`agent --list-models` lists the ids. Cursor's usage feed names the variant
each call actually used.

The `freehand` runner drives [Freehand](https://github.com/microsoft/FreeHand),
a minimal harness: one bash tool and a short prompt. Freehand 0.1.5 is vendored
unmodified in `vendor/freehand-ai` (see its `VENDORED.md`); install it with
`uv tool install ./vendor/freehand-ai`. With GPT-6.2 Sol on Tentura's tasks it used about a third of Codex
CLI's input tokens at the same check results. Alloy runs it through
`alloy/runners/freehand_shim.py`, which trusts the worktree so its AGENTS.md
is loaded, makes `--resume ID --fork` fork in headless mode, and reports each
call's own tokens. With `codex_auth: true` (the default) it signs in with the
Codex CLI's `~/.codex/auth.json` and calls the Codex backend, so no separate
Freehand sign-in is needed:

```yaml
runners:
  freehand:
    home: ~/.alloy/freehand   # FREEHAND_HOME; its AGENTS.md is the global instructions
    codex_auth: true
```

The built-in recipes run every GPT Sol writer slot (`tests`, `implement`, and
tier entries) on Freehand first and on Codex CLI next, with the same model and
effort. The limits monitor and the circuit breaker count `freehand` as the
`codex` harness, since it spends the same plan limits.

Prompt caching survives forks. Freehand sends the session's id as
`prompt_cache_key` and as the `session_id` header, and `--fork` copies the
session's metadata and system prompt, so an implement call forked from the
tests session sends the same key and the same prefix. Measured live through the
shim (gpt-6.2-sol, 16K-token prefix): the first request of a fork read 97% of
its input from the cache, a resume 93%; only a brand-new session's first
request is uncached. `usage_json.cached_input_tokens` in `agent_calls` shows it
per call.

Codex CLI's own `exec fork` does not do this: it gives the fork a new session
id, which the backend uses to find the cache, so a fork reads only Codex's
built-in prefix from it. Alloy therefore starts Codex forks through
`alloy/runners/codex_fork.py`, which forks without a prompt, stores the
parent's session id in the new thread's rollout file and resumes that thread
with the prompt. The branch keeps its own id, history and sandbox. If a Codex
version stores threads differently, the launcher says so on stderr (`alloy:
...` in the call log) and the fork runs uncached, as before.

Freehand has no sandbox and no read-only mode: use it for writing roles
(`tests`, `implement`) and keep read-only roles on `codex-readonly` or
`cursor-plan`. A read-only role that branches off a Freehand tests session
runs cold instead.

Drop a file in `~/.alloy/recipes/` or `<repo>/.alloy/recipes/` to override the
built-in of the same file name. The graph is looked up by the recipe's name, so
a recipe under a new name says which registered graph it runs:

```yaml
name: tdd-loop-complex-codex
graph: tdd-loop-complex-no-context
```

### `graph: script` -- no agent at all

Work that needs no judgement (a "ship" bead: bump the version, run the full
regression) runs on the `script` graph. The recipe declares the commands;
Alloy runs them and no agent is ever called:

```yaml
name: ship
graph: script
prepare: [{cmd: "bash scripts/bump_client_version.sh", purpose: "bump client patch version"}]
checks:
  - {cmd: "./scripts/run_tests.sh client-gates", purpose: "client gates", timeout_minutes: 15}
  - {cmd: "./scripts/run_tests.sh server", purpose: "server suite", timeout_minutes: 30}
limits: {max_wall_time_minutes: 60}
```

`prepare:` commands run once, in order; a red one parks the run at the human
gate with its output (a resume runs it again, never an earlier one). Each is
checkpointed as started before it runs, so a run that stopped while one ran
parks for a human instead of bumping the version twice. Each
`checks:` entry then runs on its own -- never chained -- through the same
check runner, sandbox and `check-N-*.log` files as the agent recipes, with its
own `timeout_minutes` (default `verification.max_command_timeout_minutes`). A
red check is rerun once in isolation: green there is recorded as flaky (a bead
note naming both logs and a `flaky-check` event) and the run goes on; red again
parks the run naming the check and its log, and a resume reruns that check. A
green run finishes `done` and is committed like any other bead.
`max_wall_time_minutes` counts check time only, so a queue wait in a wrapper
script or a night at the human gate does not spend it. A string entry is
shorthand for `{cmd: ...}`. A script recipe has no `landing_gate:` (it is
refused); its `checks:` are the gate.

### `handoff:` -- quick checks right after implement

Rule checks that take seconds (tags, registries, lints, the tests next to a
change) are wasted at the landing gate: by then a verifier round and the long
suites have run, and a one-line fix costs a new iteration. In the tdd-loop
family a recipe can run them right after every implement call:

```yaml
handoff:
  max_repairs: 2        # per iteration
  checks:               # entries as in landing_gate:, rerun_on_base included
    - paths: ["packages/client/**"]
      checks: [{cmd: "./scripts/run_tests.sh client-gates", purpose: "lints", timeout_minutes: 15}]
```

All selected checks run, and everything red goes back in one message to the
implementer's own session (a fresh implement call when that session cannot be
resumed). That repair counts as an agent call but not as an iteration, and the
checks spend none of `max_total_checks`. The step never parks or fails a run:
a check that could not run, a repair that changed nothing and what is still
red after `max_repairs` all go on to the verifier, and the landing gate
decides. A pass also answers the same command at the landing gate while the
tree is unchanged. fast-track has no such step; its worker goes straight from
done to the landing gate, so order the quick checks first there.

### `landing_gate:` -- checks the final tree must pass, by changed path

A verifier may skip the suite of a package the diff touched, or a gate may
have passed only on an earlier iteration's tree. A recipe's `landing_gate:`
closes both holes for the tdd-loop family and fast-track:

```yaml
landing_gate:
  - paths: ["packages/client/**"]
    checks: [{cmd: "./scripts/run_tests.sh client-gates", purpose: "client gates", timeout_minutes: 15}]
  - paths: ["packages/server/**", "packages/*/pubspec.yaml"]
    checks: [{cmd: "./scripts/run_tests.sh server", purpose: "server suite", timeout_minutes: 30}]
```

A gated recipe has no final broader pass: once the judge (or fast-track's
worker) says done, the run goes straight to the gate -- the gate is the
declared landing step, so a second "broadest check" on top of it only ran the
whole suite twice. Before a run finishes `done` -- after that green
iteration, or as a budget-landed stop -- Alloy lists the paths the bead's diff touches relative to the run's
base -- a moved file under its old and its new path, and lockfiles too --
selects every entry with a matching glob (`**` spans directories, `*` stays
within one) and runs those checks, each command once, on the final tree. Only this run's check cache, keyed on the unchanged tree, can answer one
without running it. A red gate check sends the run back to `implement` with
the failing output as its instructions (a new iteration; fast-track's worker
sees it as a failed check); when a limit is already spent -- a budget-landed
stop included -- the run parks at the human gate instead. Without
`landing_gate` the graph is unchanged.

A gate check that was stopped before it finished -- its time limit, or exit
75 (no lock or scratch space), 124, 137 or 143 -- and printed no failing test
says nothing about the diff. It runs once more on the same tree, without an
implement round; stopped again, the run parks with a reason that starts with
`infrastructure:`.

`verification: {queue_wait: "<regex>"}` keeps time in a project's test queue
out of every check's time limit. The regex matches the line the project's
launcher prints while it waits, and its one group is the seconds waited so
far, e.g. `queued behind another test run on .*; waited (\d+)s`.

A gate check can tell a pre-existing failure from the bead's own:

```yaml
    checks:
      - cmd: ./scripts/run_tests.sh server-affected
        rerun_on_base: ./scripts/run_tests.sh server-files {files}
        base_setup: cd packages/server && dart pub get && dart run build_runner build -d
```

When that check is red, Alloy reads the failing tests from its log (dart and
flutter `[E]` lines, pytest `FAILED`/`ERROR` lines), checks out the run's base
commit in a temporary `git worktree` under the Alloy worktree root, runs
`base_setup` there (generated code is usually gitignored, so a fresh worktree
cannot compile without it), then `rerun_on_base` with `{files}` replaced by
the failing test files. If every failing test fails there too, the failure is
pre-existing: journalled, noted on the bead, and the gate moves on to its next
check. A test that passes on the base, in a file the bead did not change, is
flaky when the run already found it flaky, when an open `alloy-bug` names it as
flaky, or when one of up to two reruns of it on the final tree (the same
`rerun_on_base` command) passes: journalled, filed as an `alloy-bug`
(deduplicated), and it does not hold the gate either. The check loop's
`verification.rerun_tests` uses the same rule. A load or compile failure, a timed-out or unparseable
run, or a test that passes on the base and fails again keeps the check red. Test files the bead added do not
exist on the base and are left out of the base rerun. The base result is kept for the rest of the run; a later
red reruns on the base only the test files it does not cover yet.

### `dispatch:` -- what the scheduler may start, and when it parks

```yaml
dispatch:
  require_test_cmd: true            # no alloy_test_cmd: label alloy-needs-test-cmd, skip
  stale_base_upstream: origin/main  # bead/epic id in an upstream-only commit: label alloy-stale-base, skip
  fetch_minutes: 15                 # how often the scheduler fetches that remote
  park_after_human_minutes: 45      # a run holding the queue at the human gate this long is parked
```

Everything is off by default. A skipped bead is labelled and noted once and
the queue moves on to the next ready bead (no dispatch hold); the stale-base
label is removed once the checkout has the upstream commits. Parking saves the
run's uncommitted work as a patch under `<alloy root>/parked/`, sets the bead
`deferred` (before the cancel, so the cancel's revert to ready leaves it
alone), cancels the run and, for an in-place run, stashes the work
(`git stash list` shows `alloy-park <bead>`) so the next bead starts clean. A
stop whose diff the judge already called complete -- a red landing gate, or a
limit right after a `done` verdict -- is never parked. Independently of any
recipe, a dirty primary checkout now holds dispatch (announced like any other
hold) instead of booking a refused run every poll; a refused start no longer
counts as the bead's own earlier attempt, so the next pick cannot sweep
someone else's changes into the bead's commit.

### fast-track `escalate:` -- reroute a mis-sized bead

A bead sized wrong for fast-track spins until `max_iterations` and parks. A
fast-track recipe can hand it over instead:

```yaml
escalate:
  after_iterations: 2              # implement rounds that ended in a retry
  when_packages_touched_over: 1    # distinct package roots the diff touches
  package_roots: ["packages/*"]
  to: tdd-loop-medium-no-context
```

Before each implement call Alloy checks both triggers (either may be left
out). When one fires, the run ends and the bead is rerouted exactly as
`alloy reroute <bead> <to>` does: the target recipe is pinned, the run booked
cancelled, the checkout's edits kept and the bead left ready for the
scheduler, which dispatches it next: those edits are its own, so the
clean-checkout hold does not apply to it, and other beads wait behind it. A note on the bead and an `escalated` event say why. Without
`escalate:` nothing changes. `to` must name a known recipe other than the
recipe itself (checked when the recipe loads), and a target that has its own
`escalate:` block is refused at reroute time -- the run fails with the reason
instead of passing the bead back and forth.

### `gated-review` -- a static review before the landing gate

`gated-review` is fast-track plus one read-only `review` role:

```
implement -> run_check -> ... -> guard(done) -> review -> landing_gate -> finish
                                                  \-> implement (repair)
```

Use it where tdd-loop runs keep stopping on budget with every check green
because acceptance or the judge asked for more verification. The review reads
the diff, the tests the implementer changed and the headlines of the checks it
ran (command, pass/fail, counts), and answers `accept` or `repair` against the
acceptance criteria. It never runs a test and never asks for more
verification: the landing gate and the implementer's own required checks stay
the only test authority.

- `accept` goes on to the landing gate (or, without one, to fast-track's
  final broader pass). Criteria no command can settle (a device, a visual or
  manual check) and requests beyond the criteria come back as `follow_ups`:
  they are journaled and appended to the outcome reason, never a block.
- `repair` is an ordinary new implement iteration with the review's reason as
  instructions; it counts toward `max_iterations`, and the changed code is
  reviewed again.
- `limits.max_review_rounds` (default 2) caps the repairs. A repair past it,
  one that says every criterion is met (`criteria_met`), or one the next
  iteration's limits would stop is accepted instead: Alloy journals it, files
  a P3 `alloy-bug` follow-up and finishes through the gate. A failed or
  unavailable review call is accepted without review and journaled.

`review` calls spend `max_cheap_agent_calls`, like acceptance. The built-in
`gated-review.yaml` has no `landing_gate:`; a project override adds its own
(the gate is what makes the recipe worth using). A fast-track recipe without
a `review` role has no review node.

### Bead brief lint

Alloy commits a finished bead itself, and a sandboxed agent's `.git` is
read-only, so a bead line such as `Commit: fix(client): ...`, `git push
origin main` or `Push to main` only makes an agent try and park. The fix
belongs in the bead text (see the product designer's rules); the lint only
reports. At each fresh run start it checks the bead, and whole description and
design lines that *start* with such an instruction are flagged (`git merge-base`, `git tag -l`,
`git stash list` and other read-only forms do not count), and
a `Commit:`/`Commit message:` clause with a conventional-commit prefix after a
sentence boundary is flagged as well (up to a `(Part of #N)` group, a `;`
or the end of the sentence). Agents always see the bead unchanged. The patterns live in
`alloy.brief_lint.GIT_WRITE_LINE_PATTERNS`. Lines that merely
mention commits ("the commit message includes the bead id", "do not run git
push") and anything inside fenced code blocks are kept, and the bd text is
never modified. Acceptance criteria are never changed: they describe
behaviour under test, so lines there that look like instructions are only
listed (`suspicious`). A fresh run start emits one `brief-lint` event listing
the flagged (`flagged`) and suspicious lines -- the operator's grooming sweep
rewrites such beads; for a ship bead (a `script` or `ship` recipe, or a title or
label saying ship, release or version bump) it also lists hard-coded version
numbers as a warning -- they stay in the brief.

The codex runner's own `workspace-write` sandbox has the network on by default
(test runners bind localhost; pg suites and package managers need it); extra
directories it may write, such as SDK and tool caches, are per recipe:

```yaml
runners:
  codex:
    network_access: true
    writable_roots: [~/.cache, ~/.pub-cache]
```

**One agent writes the tests and the code.** The tests writer's session is
branched (forked) for the next roles: the implementer continues the agent
that wrote (or repaired) the tests in its own branch, with the task, the
tests and a warm prompt cache, and keeps that branch across iterations; the
verifier is a second, read-only branch of the same tests session, so it shares
the tests writer's context without seeing the implementer's turns. The tests
writer is never told it will implement. Branches are re-forked when the tests
are rewritten; a branch that cannot be opened falls back to the role's own
chain, cold. Harnesses that cannot fork (cursor) keep the old behaviour, and
live complexity routing keeps choosing the implementer by tier. Off:
`sessions: {branch_from_tests: false}`.

The Claude CLI puts `--json-schema` into a tool definition at the start of the
request, so a fork under another schema misses the whole prompt cache. The
tests, implement and verifier steps therefore share one StructuredOutput tool
with a key per step (`alloy.step_schema`); Alloy checks the answer against
that step's own schema and asks once more in the same session if it is wrong.

**Handover note.** The tests writer, the implementer and fast-track may leave a
short note (files, symbols, fixtures, commands, traps; at most 1500
characters) for the next agent on the bead. Only a full prompt carries it: an
agent that resumes or forks a session is not sent it, while one that starts
cold (another harness, a fallback, a reroute or escalation, a harness that
cannot fork) is. Reviewers and judges never get it.

A call stopped at its role's time limit continues its own session once
(`limits.timeout_resumes: 1`; 0 falls back at once) before the chain moves to
the fallback: the session's prompt cache is still warm. Only a time-limit stop
resumes; a failed call, or one that hit a token or usage limit, falls back.

A harness Alloy has never heard of needs no code:

```yaml
runners:
  myagent:
    binary: myagent
    args: ["--print", "--json", "{prompt}"]
    output: json_envelope
    text_field: result
```

### Per-run sandbox: a private, capped /tmp

Agents and checks used to leave multi-GB scratch in the system /tmp (a RAM
tmpfs) until it filled up. A recipe can give every run one bubblewrap
namespace whose `/tmp`, `/var/tmp` and `/dev/shm` are private tmpfs mounts
with a size cap; every agent call and check of the run shares it, and it is
gone when the run's processes exit:

```yaml
sandbox:
  mode: auto        # auto | bwrap | off
  tmp_size: auto    # auto = 50% of the alloy.slice memory limit; or 40% (of it) / 8G
  share: []         # host paths bound through, e.g. a /tmp dir a container mounts
```

`tdd-loop-sol-no-context` ships with `mode: auto`; other built-ins are `off`.
`auto` uses bwrap when a cached startup probe (`bwrap --bind / / --tmpfs /tmp
true`) works, otherwise it logs a warning and runs unsandboxed with a per-run
`TMPDIR` that is deleted at run end; `bwrap` refuses to start the run instead.
`ALLOY_SANDBOX=off` (or `auto`/`bwrap`) in the scheduler's environment overrides
every recipe -- the one-line rollback. With no slice limit detectable (not
started via `scripts/alloy-startup`), `auto` caps /tmp at 25% of RAM and warns.

How it works (see `src/alloy/sandbox.py`): the run stays in the scheduler (or
`alloy run`) process, so pids, adoption, cancel, `stop --now` and stall
detection are unchanged. At run start Alloy launches a small bwrap *holder*
(`--bind / /`, fresh `--dev /dev`, sized tmpfs mounts, no pid namespace), and
each harness and check is spawned as `nsenter -U -m --root` into
it; nsenter execs, so the recorded pid, process group and exit code are the
command's own. The host filesystem (repo, `$HOME`, harness auth, bd's dolt,
`/run/user/<uid>`, the docker socket) stays visible and writable; `TMPDIR=/tmp`
inside. The run's own worktree/log dir are bound through if they live under
/tmp. Caveats: dockerd resolves `-v` paths in the host namespace, so a
container mounting a path under the private /tmp sees the host's (empty) one
-- list such paths in `share`; host devices like `/dev/kvm` need `share` too;
setuid tools (sudo) do not work inside. The scheduler logs the probe result
and the resolved cap at start; `alloy status --json` shows them under
`sandbox.host` and each active run's sandbox under `sandbox.runs`.

### Long commands: `alloy job`

An agent's prompt cache lives about 30 minutes. An agent that blocks inside
one long command -- a test suite, often queued behind other suites on the
same machine -- comes back to a cold cache and re-reads its whole context at
full price. So every role that runs shell commands (tests, implement,
fast-track) is told in its static prompt layer to start anything that may run
longer than 5 minutes detached and poll it:

```bash
alloy job start -- ./scripts/run_tests.sh all   # prints the job id
alloy job wait [id] [--max 20m]   # the command's exit code; 3 = still running, 70 = supervisor died
alloy job status | log [id] [lines] | kill [id]
```

Each `wait` returns within `limits.job_wait_minutes`, printing the log tail
and the exact next command, so every return is a new turn on a warm cache. A
finished wait prints the tail and the full log path and exits with the
command's own code (a command that itself exits 3 or 70 is told apart by the
last line, `finished rc=N`). `id` defaults to the newest job.

```yaml
limits:
  job_wait_minutes: 20      # longest single `alloy job wait`
  job_abandon_minutes: 45   # a job nobody waited on this long is killed
```

Every agent call gets its own jobs dir, `<log_dir>/jobs/<call-id>`
(`ALLOY_JOBS_DIR`), and `alloy` on its PATH (a one-file shim that runs this
Alloy installation, also `$ALLOY_BIN`; the venv's own `python` is never put
on the agent's PATH), inside the bubblewrap sandbox too. When the call ends
-- success, failure, time limit or cancellation -- Alloy stops every job
still running there (TERM to the command's tree, KILL after 5 s); a job is
started in its own session, so the harness's process-tree kill would miss it.
A job therefore never outlives its call, and a resumed session starts with an
empty jobs dir. If Alloy itself dies, the abandonment timeout is the
backstop. Job logs stay with the run's logs.

A project's own long check scripts need no change: an agent wraps whatever
it would have run, and the checks Alloy runs itself (verifier checks,
`landing_gate`, `graph: script`) involve no agent cache at all. Two harness
details: Claude Code's shell-tool timeouts (`BASH_DEFAULT_TIMEOUT_MS`,
`BASH_MAX_TIMEOUT_MS`) are raised for the call to just over the wait unless
already set higher; and a shell in a separate pid namespace (Codex's own
`workspace-write` sandbox) kills everything it started when the tool call
returns, so there `alloy job start` runs the command in the foreground and
says so. Outside Alloy, `alloy job` works by hand with jobs under
`$XDG_STATE_HOME/alloy/jobs`.

## Project memory

Alloy keeps what it learns about a repository in Beads memories (`bd remember`,
`bd memories`, `bd forget`), not in git. At run start it reads the memories
once, renders a capped `## Project memory` block into every role's prompt, and
after the run writes back what it learned. Memory informs the agents; the
guard still decides. A remembered lesson never raises a limit, skips a check
or overrides a human gate.

Keys that start with `alloy:` are alloy-owned and carry a provenance trailer
(`[alloy run=<id> bead=<id> at=<date>]`); every other key is human-owned and
Alloy never rewrites it. What Alloy writes:

| key | what it holds |
|---|---|
| `alloy:check-hints` | check commands that proved useful, offered to the verifier as hints |
| `alloy:lesson:<key>` | lessons harvested from finished runs (why, and how to apply) |
| `alloy:human:<bead-id>` | operator guidance saved by `alloy resume --remember` |
| `alloy:calibration` | per-tier run statistics, shown only to the complexity estimator |
| `alloy:regression:<area>` | regression areas, injected role-specifically |
| `alloy:default:recipe` | the recipe the scheduler uses when a bead names none |
| `alloy:meta:*` | bookkeeping: last review date, embed set, stale-embed flag, lesson metadata (`alloy:meta:lessons`) |
| `alloy:review:*` | reviewer contradictions and pending proposals |

`alloy:meta:*`, `alloy:review:*`, `alloy:regression:*`, `alloy:calibration` and
`alloy:default:recipe` never appear in the generic prompt block.

One human-owned key has a fixed meaning: `check-hints` holds check commands an
operator verified by hand (for example the full CI build sequence), one per
line, either bare or as `<kind>: <command>`. Runs never overwrite it, unlike
`alloy:check-hints`, and the verifier sees it as "operator-pinned checks
(verified by a human)", ahead of every unverified hint:

```bash
bd remember --key check-hints "build: flutter build web --wasm && dart run tool/apply_versioned_web_assets.dart"
```

```bash
alloy memory list [--recipe R]    # inventory: key, owner, provenance, age, flags (quarantined too)
alloy memory review               # read-only review plan (stale, contradicted, proposed)
alloy memory review --apply       # execute the plan; only alloy-owned keys change
alloy memory embed                # splice the embed set into AGENTS.md / CLAUDE.md
alloy memory stats [--since 7d]   # lesson exposure; first-pass, iterations, check min per holdout arm
alloy memory promote-candidates   # enforceable lessons shown in >=3 beads; files nothing
alloy resume <bead-id> -m "..." --remember   # keep the guidance under alloy:human:<bead-id>
```

`alloy memory embed` writes only between the HTML-comment markers
`alloy:memory:begin` and `alloy:memory:end` in each file listed under
`memory.instruction_files` (default `AGENTS.md` and `CLAUDE.md`), appending a
block when the markers are missing. It never runs git. Review is due every
`review_every_days` (7) days or `review_every_runs` (20) runs; the scheduler
runs `alloy memory review --apply` and then `alloy memory embed`, skipping the
embed while an instruction file has uncommitted changes.

Every prompt is assembled from five layers in a fixed order: static (role
rules), project (memory), run (repository context and check hints), task
(brief and acceptance) and volatile (check results, diff, history). The
`prefix_hash` is the sha256 of the first three, recorded on every agent call;
the `prefix` column of `alloy logs` shows whether the cacheable prefix held
still across a run.

## Layout

Alloy stores each project's runs, checkpoints, logs, worktrees, events, and
scheduler files in that project's `.alloy` directory. `alloy monitor` reads
the current project's `.alloy` by default. `--repo` selects another project;
`--root` or `ALLOY_ROOT` overrides its state directory. `ALLOY_HOME` selects
the shared configuration directory, which defaults to `~/.alloy`.

```
<repo>/.alloy/
  alloy.db          runs + agent-call ledger
  events.jsonl      attention feed: needs-human, failed, stalled, ...
  workflows.db      LangGraph checkpoints
  logs/<run_id>/    raw transcripts and test output
  worktrees/<bead>/ one isolated checkout per task
  scheduler.pid     project scheduler lock
~/.alloy/
  recipes/          shared user recipes
  limits.json       shared harness limit samples
```

Graph state carries summaries and artifact paths. Full transcripts stay on disk,
so a long run does not turn into a context-window problem — and the ledger
(runner, model, prompt hash, duration, exit status, usage) is there to compare
recipes and harnesses on later.

```
src/alloy/
  beads.py       readiness in, execution status out
  worktree.py    isolation, one checkout per task
  verify.py      deterministic test execution
  runners/       one adapter per harness, behind one interface
  recipes/       tdd_loop.py (graph) + tdd-loop.yaml (config)
  runtime.py     what a graph node is allowed to touch
  engine.py      start, resume, settle
  scheduler.py   poll, claim, run — no LLM
  procs.py       process-tree control: a stopped run takes its harness with it
  jobs.py        `alloy job`: detached commands agents poll in bounded waits
  usage.py       one shape for every harness's token report
  events.py      the attention feed (events.jsonl) behind `alloy events`
  store.py       runs, agent calls, in-flight calls — the ledger
  monitor/       snapshot.py (one read-only view), render.py, app.py (Textual)
  cli.py         init/run/start/stop/status/events/monitor/resume/cancel/logs/recipes
```

`docs/journal.md` records every surprise met while Alloy implemented its own
execution monitor, with what was done about each.

## Tests

Use `uv run pytest -n 0 -q <test-file>` for a focused check. Use
`uv run pytest -n 8 -q` for the bounded full regression suite.

AGENTS.md keeps one generated Beads integration block. Rerunning
`bd setup codex` may add a second Codex-specific block; remove that duplicate
while retaining the installed Codex hooks and skill files.

```bash
uv run pytest -n 0 -q tests/test_workflow.py  # focused check
uv run pytest -n 8 -q                        # bounded full suite
```

The suite runs in parallel by default; `-n 0` (or `-p no:xdist`) forces a
single worker with plain, ordered output when you need to debug a test.

The suite mocks the harness CLIs — stand-in binaries that emit each vendor's real
JSON envelope — so nothing spends tokens. Everything else runs for real: git
worktrees, SQLite checkpoints, the `bd` CLI, subprocess execution, and a
`SIGKILL` mid-run to prove a crashed task resumes from its checkpoint.
