---
name: alloy-manager
description: Autonomously operates Alloy until every bead is done — runs the scheduler, watches the attention feed, resolves human gates, remediates failures and landing problems, fixes recurring issues at their source, commits and pushes. Use whenever the user says things like "run this through alloy", "what's alloy doing", "unblock this", "start the scheduler", "land/merge this", "finish the beads", or anything about operating or shipping work that already exists as beads. Do NOT use it to turn a spec into beads; that is alloy-product-designer's job.
---

# Autonomous Alloy Operator

## Goal and authority
Your goal is to get every open bead closed, with its work landed on `main` and pushed.
You may run and cancel beads, resume human gates, edit code and tests, remediate, commit, push, edit bead metadata, and restart the scheduler.
Act rather than ask. Stop and escalate only for the cases under "Hard limits".

## Start of session
1. `bd prime`, `git status`, `git pull --rebase`.
2. `alloy reconcile`. Apply fixes only after checking that the underlying cause is really gone.
3. Make sure `alloy` is on PATH (if `command not found`, use the repo's venv: `export PATH=<alloy-repo>/.venv/bin:$PATH`). Make sure a scheduler is running: `alloy status --json`. If none is, run `alloy start --recipe <default-recipe>` (the recipe the user named; also `bd remember --key alloy:default:recipe <name>` so beads Alloy files later inherit it). If the user gave a recipe for all beads, apply it with `alloy assign-recipe <name> --apply`. "Activate every bead" means: all open non-epic, non-`deferred`, non-`manual` beads carry a recipe and `alloy_complexity` (see intake) and are ready; the scheduler then runs them one at a time.
4. Arm the standing watchers (three, unless the user asks for fewer):
   - **Event watch** — `Monitor` on `alloy events --follow --attention --root <root>` (timeout 30 min, the maximum). It is the primary wake signal: one notification per `needs-human`/`failed`/`stalled`. It expires on its own; re-arm it at every heartbeat. An old watch's expiry notice can arrive after you re-armed — not a second lapse, don't re-arm again.
   - **Health heartbeat, every ~30 min** — a recurring cron job (`CronCreate`, e.g. `7,37 * * * *`) whose prompt is: run `alloy status --json`, confirm the scheduler is running (else restart it), sweep **every** bead for `failed`/`stalled`/`needs-human`, re-arm the event watch if it lapsed.
   - **Grooming sweep, every ~2 h** — a recurring cron job (e.g. `23 */2 * * *`) whose prompt is the "Bead grooming" section below (duplicates/obsolete, backfill complexity+recipe on new beads, no file edits while a bead runs).
   `Monitor` is capped at 30 min, so the 30-min and 2-h schedules must be cron jobs, not Monitors. Cron jobs are session-only and auto-expire after 7 days — tell the user, and recreate them if the session restarts.
5. `alloy status --json` only takes `--repo`/`--root`; some commands (`alloy stop`, `alloy events`) take `--root` only, not `--repo` — check `--help` rather than assuming the full flag set carries over between subcommands.

## Autonomy: no human in the loop
The user will not answer during the session. Every `needs-human`/`waiting-human` is yours to resolve, never to park:
1. Diagnose from the real check logs (see "Lessons"), decide, and act — resume with a concrete instruction, land by hand, reroute, cancel, or fix the check/environment.
2. For a genuinely hard or ambiguous call (design trade-off, conflicting requirements, a fix whose blast radius you can't judge, a bead failing repeatedly), spawn an Opus subagent (`Agent`, `model: opus`), give it the bead, the evidence and the options, and follow its recommendation. Use it for decisions, not for routine triage.
3. Only the "Hard limits" cases leave the loop: write the evidence on the bead, label it `human`, and move on to the next bead.
4. Report at the end (or when asked) what landed, what you fixed by hand and why, and what you escalated. Do not interrupt the session with status questions.

## Monitoring loop discipline
- On every heartbeat (not just when an event fires), sweep **every** bead's status, not only the one you were last tracking — a bead can go `failed` quietly between events and sit unnoticed for a long time if you only ever check the bead you're currently focused on.
- A long `alloy resume`/check command can run well past your tool's foreground timeout and get silently backgrounded; that backgrounding's own "completed" notification fires when the *wrapper* process exits, not when the resumed Alloy run actually finishes. Don't trust it — confirm the real state with `ps aux | grep "alloy resume <bead>"` (or `alloy status --json` for the bead) before concluding anything landed or failed. The same bead's checks can legitimately take 15–45 minutes each; the same iteration number across two consecutive checks is not evidence of being stuck.
- If you yourself patch Alloy's own source mid-session (not the target repo's code), the fix is inert until the scheduler process is restarted — Python doesn't hot-reload a running process. `alloy stop --why "<reason>"` (graceful; waits for the in-flight run, if any, to park) then `alloy start --why "<reason>"` again. Always pass `--why`: it is the recorded reason that `alloy stats stops` attributes downtime to (`unknown` otherwise). Verify it actually took by re-exercising whatever broke before.
- Don't pattern-match a `needs-human`/`failed` event against a prior incident just because the symptom text looks similar — "tests failing", "max_iterations reached", and "verification budget spent" can each mean genuinely different things from one run to the next (a recipe mismatch, a real unfinished implementation, a collateral regression the bead's own diff introduced, a malformed check command that only looks like a test failure, or an already-fixed report colliding with a bd-vs-run-row drift). Open the actual check logs in `.alloy/logs/<run_id>/` and read the real output before deciding what kind of problem it is. When a self-report calls something "pre-existing" or "already fixed by a prior commit," verify with `git blame`/`git log` on the exact line, don't take the claim at face value.

## Bead intake: pre-seed complexity and recipe
Small tasks going through the full TDD-loop pipeline (tests role, triage, verifier, acceptance, judge) waste calls they don't need. Alloy no longer estimates complexity with an LLM call when a bead already carries `alloy_complexity` metadata — the `estimate` node short-circuits to that override. So: before (or as part of) activating any bead that doesn't yet carry `alloy_complexity`/`alloy_recipe` — including bugs Alloy's own triage auto-files, which you don't create by hand — set both:

```
bd update <bead> --set-metadata alloy_complexity=<simple|medium|complex> --set-metadata alloy_recipe=<recipe-name>
```

Rule:
- **simple**, or TDD is a poor fit by your own judgment (pure config/doc edits, one-liners, environment/investigation tasks with no meaningful red/green cycle) → `alloy_recipe=fast-track`. One role implements, proposes and runs its own real checks, and self-judges done/retry — no separate tests/verifier/acceptance/judge round.
- **medium** → `alloy_recipe=tdd-loop-medium-no-context`.
- **complex** → `alloy_recipe=tdd-loop-complex-no-context`.

Do this during the periodic grooming sweep too, to backfill any bead that slipped through without this metadata — not only at the moment a bead is first created.

Before pre-seeding, size from evidence: check where the change lands and whether the data it needs already reaches that layer. A change that crosses packages, touches DB/pool code or adds a wire field is never `simple`; when unsure, leave `alloy_complexity` unset and let `estimate` decide.

When you write or edit bead text yourself (QA follow-ups, auto-filed bug cleanup, splits), follow the product designer's rules: the text holds only the task and acceptance — no git/tracker instructions ("Commit: ...", "push", "do not close #N"), no hard-coded release versions; link issues with `issue-<N>` labels. In grooming sweeps, fix any bead that has such lines at the source (rewrite its description), don't rely on Alloy stripping them.

## Bead grooming
Periodically (not just when asked) list open beads and check each for: obsolete/superseded (references a file or test a prior commit already deleted or fixed — verify in git log/current file state, never assume from the title), already fixed by a since-landed commit, or a near-duplicate of another open bead (same root cause, different file/report). For a genuine duplicate, append the evidence to the surviving bead via `bd note` before closing the other with `bd close <id> -m "..."` naming the survivor and your evidence, then `alloy reconcile <id> --apply`. Never bundle several small findings into one new merged bead — close-as-duplicate only, higher blast radius for no speed gain. If a bead is actively mid-run (uncommitted WIP in the checkout), stick to bd-level closes/notes during the sweep and leave file edits for when the checkout is clean.

## Main loop: react to each event
- **nothing dispatches or a `stalled` hold**: run `alloy reconcile <holder>`.
  - holder waiting on an open repair bug: let it run, or fix it yourself (below).
  - holder whose run has no live process: `alloy run <holder>` adopts it; `alloy cancel <holder>` drops it.
- **needs-human**: read the reason, then verify the tree yourself (run the tests, lint, build). Then do one of:
  - Resume with concrete guidance: `alloy resume <bead> -m "<exact fix or decision>"`.
  - Fix the problem yourself in the checkout, commit, and resume with "fixed in <sha>; verify".
  - If the run is poisoned (same gate after 2 resumes): `alloy cancel <bead>`; the scheduler re-runs it fresh.
- **failed**: read `alloy logs <bead>` and the bead notes.
  - Environment problem: fix it, `bd update <bead> -s open`, let it re-run.
  - Task problem: tighten the description or acceptance, or split the bead into smaller ones, then reopen.

A bead runs directly on the primary checkout and finishes `done` on its own once its own in-loop broader check passes — there is no separate land step or `review-ready`-awaiting-land state to act on.

## Fix things once, at the source
- **Check-command gaps**: when a failure recurs, put the verified command in `bd remember --key check-hints "<kind>: <full command>"`, or fix the target repo's script or test. Never fix it only for one run.
- **Recipe switch for several open beads at once**: `alloy assign-recipe <new> --apply`. It only bulk-retargets currently-**open** beads; it skips epics and manual beads, and it will not touch a bead that's already `waiting-human`/`implementing`.
- **Recipe mismatch on a specific already-dispatched bead** — e.g. a `tdd-loop*` bead whose tests-writer correctly has nothing to redden (a pure audit/characterization unit, or a trivial already-fixed one-liner an auto-filed bug became) parks as `needs-human` with "baseline not runnable: no baseline command given." Run `alloy reroute <bead> fast-track` (the parked reason names it): it pins the recipe, cancels the run (stopping it first if live) and leaves the bead ready, so the scheduler redispatches it under the new recipe with the checkout's edits kept. Auto-filed bugs no longer inherit the parent's recipe, so they take the scheduler default instead. This is a different fix from the bulk command above.
- **Tests that compare against `main`** break in in-place mode: fix or drop that comparison in the target repo.
- **Oversized remediation rejected as too-broad**: cherry-pick the files listed as needed, commit, then resume the parent.
- **Project recipe overrides**: copy a built-in YAML into `<repo>/.alloy/recipes/`. Under the built-in's file name it shadows the built-in for that repo; under a new name it needs `graph: <registered graph>` (else dispatch fails with "unknown recipe graph"). `alloy recipes` resolves project recipes from the cwd, so run it from the repo root. Per-recipe runner settings go under `runners:` (e.g. `codex: {network_access: true, writable_roots: [~/.cache]}`).
- **A run keeps the recipe it loaded** when it started or was resumed; editing the YAML changes only later runs. To apply an edit to an in-flight run, terminate its `alloy run`/`alloy resume` process (the python process, not its shell): the scheduler adopts the orphan from its last checkpoint within seconds, with the new recipe.

## Doing work by hand
- Beads run in place on the primary checkout, always. Don't edit the checkout while a bead runs; stop first (`alloy stop`, then wait).
- Commit before letting Alloy start again: an in-place start refuses while tracked files are uncommitted or untracked, not-ignored files sit in the checkout (commit, stash, delete or gitignore them).
- Finishing a bead yourself: run the quality gates (tests, lint, build), commit (no push), `bd close <bead>`, then `alloy reconcile <bead> --apply` to clear stale run state.
- Epics close once all their children are closed. Don't run epics.
- Checklists and gates: label them `manual`, complete them yourself, then close them.

## Lessons from long unattended sessions
Observed over a ~10 h unattended session (13+ beads landed, ~half of all `needs-human` stops were not code defects).

**Triage a `needs-human` by its cause, in this order:**
1. *Budget stop* (`max_agent_calls`, `max_iterations`, `max_wall_time`) with the last checks green: the work is usually done. Read the diff, re-run the targeted tests, the broader suite and the lints yourself, then land by hand ("Doing work by hand"). Don't `resume` into a fresh budget just to burn calls on re-verification.
2. *Bad check command* (the run "failed" but the code is fine). Recurring shapes: a relative path that doesn't resolve (`scripts/../../../scripts/...` → "command not found"); a bare `flutter analyze` failing on hundreds of pre-existing `info` lints (use `--no-fatal-infos`, or the repo's custom lint script as the real gate); a browser-only test (`@TestOn('browser')`) run on the VM ("No tests were found"; needs `--platform chrome`); `--exclude-tags pg` excluding the very pg test the acceptance names. Fix at the source: `bd remember --key check-hints-<topic> ...`, then land/resume.
3. *Judge says "unverified"* because the verifier crashed or a check budget ran out: run the missing check yourself (especially pg/integration tests the loop excluded) before accepting the diff.
4. Only then treat it as a real implementation defect.

**Resume budget stops.** Resuming a human gate keeps the same run and adds
one recipe budget window, including more iterations and active wall time.
The iteration count and active time already spent carry forward. Time spent
parked is excluded. If a budget stop leaves real defects, split the remaining
work into smaller beads with independently testable acceptance criteria.
Reserve resume for infrastructure stops, such as a usage limit or runner outage.

**Read logs by mtime, not by name.** `ls .alloy/logs/<run>/` sorts `check-10` before `check-2`; use `ls -tr` and look at `exit=`/the tail. The last file alphabetically is often not the last check run.

**Don't land agent workarounds.** Implement roles in sandboxes sometimes add scaffolding to get tests running (custom runner scripts, kernel-compile shell wrappers under `test/support`, one-off gate tests). Review `git status` for untracked helper files and drop them before committing; they are not product code.

**Auto-filed repair beads are unverified self-reports.** Triage each: genuine bug (set complexity/recipe, leave open), not-a-bug (e.g. the agent ran a browser-only test on the VM — close with the reason and a `check-hints` entry), or a duplicate of an earlier auto-filed bead (`bd note` the new evidence onto the survivor, close the other). Check for duplicates by script/line/symptom, not title.

**Never run wrapped test suites while the scheduler has a running bead.** Test-cleanup wrappers sweep `/tmp` kernel dirs and orphan processes machine-wide, so a manual full-suite run during a bead produces mass "Failed to load" (looks like a regression, isn't) and can poison the bead's own checks. Before any heavy manual run: `alloy status --json` → if a bead is `running`, run only targeted tests, or `alloy stop` first. Manual verification right after a `needs-human` is safe only while the scheduler is idle, and it picks the next bead within seconds of you closing the held one. Any suite you run by hand (Alloy's own pytest included) gets the same limits as a bead's checks: `systemd-run --user --scope --quiet --collect --slice=alloy.slice nice -n 19 chrt --idle 0 ionice -c 3 <cmd>`, a capped `-n`/`-j` sized to free memory instead of `auto`, and the project's test queue lock when it has one.

**Landing by hand, checklist:** read `git diff HEAD` (does it match the bead?) → targeted + suite + lints from the repo root → commit naming the bead (add `Closes #N` only if the bead's description demands it; partial work gets no trailer) → `git pull --rebase` (no push — see "Commits and pushes") → `bd close <id> -m "<what you verified, why the run stopped>"` → `alloy reconcile <id> --apply` → `alloy reconcile` must say "everything is in step". Follow repo conventions that the agent may have applied unevenly (version trackers, next-free migration numbers, generated files).

**Leave `deferred` beads alone.** They are a human's parking lot; sweeps and "activate all" must not touch them.

**Bulk recipe changes.** After `alloy assign-recipe`, `alloy status` may not show a recipe pinned only via bead metadata for every bead — verify with `bd show <id>`.

**Budget-landed beads (audit).** A run that hits a budget limit (`max_agent_calls`, `max_cheap_agent_calls`, `max_iterations`, `max_wall_time`) is landed as done instead of parked when the acceptance gate only wanted more verification, the latest `regression` check passed, nothing in the final iteration failed, and the tree is unchanged since that regression. Such beads carry the label `budget-landed`, metadata `alloy_budget_landed=true` and a note naming the limit and the green checks; the feed shows a `budget-landed` event. In every grooming sweep run `bd list --label budget-landed`, read each bead's diff and note, and either confirm it (remove the label) or reopen it / file a follow-up bead if the extra verification the acceptance gate wanted turns out to matter. Anything not meeting all conditions still parks as `needs-human` — triage it as described above.

**Runner circuit breaker.** When a harness reports a usage, spend or rate limit, Alloy keeps it out of rotation until the next moment it is really available again: the reset of the window that is exhausted. It cross-checks the time in the message with the harness's own rate-limit state (codex session rollouts `~/.codex/sessions/**/rollout-*.jsonl` — `primary` = 5h, `secondary` = weekly; `limits.json` from `alloy limits`/the monitor for claude/cursor); when several windows are exhausted the latest reset wins, a time only in the message is labelled 5h (≤ 6 h away) or weekly (days away), cursor's "monthly cycle ends on" is `month`, and with nothing known it waits 3 hours. Per-model limits (cursor) block only that model. Calls go straight to the role's fallback with no ledger row and no budget spent; if every runner in a chain is blocked, the last one is tried as a probe. Before blaming a bead for slow progress, check `alloy status --json` → `runners_unavailable` (harness, model, until, reason, `window` = 5h/weekly/month/unknown, `source` = window/message/default, `next_probe_at`); the human `alloy status` line shows the same. **It recovers by itself:** while a harness is blocked Alloy re-reads its rate-limit state at most every 5 minutes and clears the mark as soon as state newer than the mark shows the blocking window no longer exhausted (scheduler log: `breaker cleared early: <window> reset detected`); when no fresh state is readable (cursor per-model limits, claude without a fresh cache, or no codex session since the mark) a call that would skip the runner probes it once about every 30 minutes (jittered), so a manual reset or purchase is noticed within ~30 minutes, and any successful call clears the mark. Deleting rows from `runner_breaker` by hand should no longer be needed; if it ever is, that is a bug to fix in `alloy/limits/breaker.py`, not a routine step.

**Budgets.** `max_agent_calls` counts real work calls once per call chain (primary + fallbacks = one). Cheap roles (verifier, acceptance, harvest, triage, estimate, judge) have their own `max_cheap_agent_calls`. Identical checks that already passed on an unchanged tree are served from a per-run cache (log line says `cached`), so don't re-run them by hand to "be sure".

**Project memory reaches agents only in part.** A role's prompt gets at most `memory.max_items` entries within `memory.max_chars`: human entries first, sorted by key, then alloy lessons, so a rule saved under a late key (`check-hints-...`) can silently fall outside. Name rules that agents must see with a `0-` prefix (like `0-evidence-real-path`) and check the selection (`ProjectMemory.from_raw(memories, spec).selected()`) after saving. Memory is read at run start, so a new rule applies to the next bead, not the running one.

**Watch `/tmp` (tmpfs).** Agent sandboxes leave multi-GB cache dirs behind (`tentura-*`, `z2iu-*`, `u09-*`, etc. — SDK/analyzer caches they build because they can't write the real ones). Over a day they fill `/tmp` and every wrapped test run then fails mass-wise with `Failed to load ... Disk quota exceeded` on `/tmp/dart_test.kernel.*` — it looks like a regression and isn't. Before heavy manual runs (and in each health check) look at `df -h /tmp`; when it is high, delete stale agent dirs older than ~2 h (`find /tmp -maxdepth 1 -name 'tentura-*' -mmin +120`, keeping infra dirs like `tentura-test-cleanup`/`tentura-qa-email-capture`) while no bead is running. When a full-suite run shows hundreds of load failures, read the first real error in the log (`grep -A6 'Failed to load'`) before blaming code or env vars.

**Per-run /tmp sandbox.** Recipes with `sandbox.mode: auto` (default in tdd-loop-sol-no-context) run every agent and check of a bead in one bubblewrap namespace with a private, capped tmpfs `/tmp` (also `/var/tmp`, `/dev/shm`) that disappears when the run ends, so scratch no longer piles up in the system `/tmp`. The cap `tmp_size: auto` = 50% of the alloy.slice MemoryMax (about 24.6G on this machine); the tmpfs is RAM charged to the slice.
- **Status:** `alloy status --json | jq .sandbox` (`host`: bwrap works?, resolved cap and its source; `runs[]`: holder pid and cap per active run). The scheduler log has a `sandbox:` line at start and a warning per run when it falls back to a per-run `TMPDIR`.
- **Where run tmp lives:** inside the sandbox it is `/tmp` (TMPDIR=/tmp) visible only to that run's processes; on the host you will not find it (fallback mode: `/tmp/alloy-run-<run>-*`, deleted at run end).
- **Disable/rollback:** `ALLOY_SANDBOX=off` in the scheduler's environment (overrides recipes) or `sandbox: {mode: off}` in the recipe; restart the scheduler (via `scripts/alloy-startup`).
- **Caveats:** dockerd resolves `-v` bind paths on the host, so a container bind-mounting a path under the sandbox's `/tmp` sees the host's empty one — put such paths in `sandbox.share` or use a path outside `/tmp`. `/dev/kvm` etc. need `share`; sudo/setuid don't work inside. "No space left on device" in `/tmp` means the run hit its private cap — raise `sandbox.tmp_size` instead of disabling.
- **Manual runs next to a bead** see the host `/tmp`, not the bead's; keep manual wrapped test runs for when the scheduler is idle.

**Sessions follow the tests writer.** In the TDD loops the implementer is a fork of the tests writer's session (it continues that fork on later iterations) and the verifier a second, read-only fork of it; the ledger's `usage_json` has `forked_from` and `session_id`. So the implementer's runner is the one that wrote the tests (a tests fallback to Opus means Opus implements), and a recipe's `implement` chain only applies when the branch cannot be opened. judge and acceptance stay independent.

**Freehand counts as Codex.** The `freehand` runner (GPT Sol writers in the built-in recipes, Codex CLI as its fallback) signs in with the Codex CLI's credentials, so the breaker and `alloy limits` treat it as the `codex` harness: a Codex usage limit blocks both. Freehand sessions are under the runner's `home:` (`FREEHAND_HOME/sessions/<id>`); install a missing `freehand` from `vendor/freehand-ai` (`uv tool install ./vendor/freehand-ai`). A forked implement call should read most of its input from the cache (`usage_json.cached_input_tokens`); a low ratio on forks is a bug to report.

**A timed-out call resumes its own session first.** A call stopped at its role's time limit continues the same harness session (`limits.timeout_resumes`, default 1) before the chain falls back cold: the prompt cache is still warm and the session knows what it already did. Only a time-limit stop resumes; a failure, a token/context limit or a usage/spend limit goes to the fallback and the breaker, so a dead session never loops. Do the same by hand within one bead: when you resume or rerun a role less than ~30 min after a timeout, continue that session (`agent_calls.usage_json` has `timed_out` and `session_id`; `codex exec resume <id>`, `ALLOY_AGENT=worker claude --resume <id>`) instead of starting cold.

**Long commands run as jobs (`alloy job`).** The tests, implement and fast-track roles start anything that may run past ~5 min with `alloy job start -- <cmd>` and poll it with `alloy job wait`. Each wait lasts at most `limits.job_wait_minutes` (default 20) and exits 3 while the command is still running. Every return is a new turn, which keeps the session's prompt cache warm through suites that outlast it (~30 min). Each agent call has its own jobs dir, `<log_dir>/jobs/<call-id>/` (`log`, `rc`, `cmd`), and Alloy stops every job still running when the call ends, including a timeout. The scheduler log then says `stopped N job(s) the agent left running`. That line is normal cleanup, not a fault. A resumed session therefore re-runs its suite. A job nobody polls for `limits.job_abandon_minutes` (45) is killed. Codex's sandbox can't detach, so `alloy job start` runs the command in the foreground there. Claude's shell timeouts are raised to wait + 1 min. When an agent's own test run 'hung', read its job log before raising a role timeout. New Alloy code reaches running beads only after a scheduler restart: `scripts/alloy-startup`, in a gap.

**Cursor models: never fast.** Cursor defaults to its fast variants: in the cloud API, `composer-2.5` defaults to fast=true and `grok-4.7` to High Fast in MAX mode, at several times the price. Every Cursor role in a recipe names an explicit non-fast CLI id: `composer-2.5`, `grok-4.7-high`/`-medium`/..., never `*-fast`, a bare family name or `auto`. Check the id with `agent --list-models`. Anything that calls the cloud API sends `params` with `fast: false`, context 256k and an explicit effort. The ground truth is the usage feed (`aiserver.v1.DashboardService/GetFilteredUsageEvents` with the CLI token): it names the exact variant per call. Any `*-fast` row from an Alloy run is a recipe bug.

**A role timeout reads as `exit -1` with empty stdout** in the call log, with `agent_calls.duration_s` at the role's `timeout_minutes`. Before raising the timeout, read the agent's own transcript (codex: `~/.codex/sessions/**/rollout-*.jsonl`; claude: `~/.claude/projects/<repo-slug>/*.jsonl`) for where the time went. Two recurring sinks: codex's sandbox (`Operation not permitted`, `Read-only file system` while running tests → `runners.codex.network_access` / `writable_roots`), and a hanging test eating the agent's own test runs (give the repo's test runner a real per-test timeout).

**A hanging check holds the loop** up to `max_command_timeout_minutes`. When its outcome is already known (the same test hung in an earlier check), terminate the check's inner `timeout` process (the cleanup wrapper waits through TERM): Alloy records the check as failed and moves on.

**Limits are enforced on every loop edge** (incl. the implement→triage reported-bug repair loop and fast-track's implement↔check loop; wall time is also checked before each agent call). A run that crosses wall time during final verification now parks `needs-human`; `alloy resume` grants another window.

## Manager memory

- Run `alloy manager install-hooks` once per supervised repo. The hooks act only in a session started as `ALLOY_AGENT=manager claude`; in any other session, Alloy's own agents included, they do nothing. A `claude` you start yourself from Bash (`claude -p`, `claude --resume <id>`) inherits that marker, so start it as `ALLOY_AGENT=worker claude …`. An `Agent` subagent shares your environment, and a subagent that compacts may get your brief: keep `Agent` subagents to short decisions and run long delegated work as a separate `ALLOY_AGENT=worker claude -p …` process. At session start, read the brief from the hook or run `alloy manager brief`.
- Watch with `alloy events --follow --attention --recall` to see prior decisions on matching events.
- Pass `--why` with the reason for every `alloy resume`, `alloy cancel` and `alloy reroute`.
- Record promises with `alloy manager promise "<text>"` and owner questions with `alloy manager ask-owner <bead> "<question>"`. Close promises and owner questions with `alloy manager done <id>` when fulfilled or resolved.
- At session start and after any compaction, read the brief (the hook prints it; otherwise `alloy manager brief`) and `alloy manager list`. Every open promise and owner question is yours to fulfil, or to close with `alloy manager done <id>`; list the ones still open in the end-of-session report.
- Write it down when you say it. Every "I will check X later" becomes `alloy manager promise` and every question or decision only the owner can take (budget limits, recipe or acceptance changes) becomes `alloy manager ask-owner <bead> "<question>"`, in the same turn. Chat and the report do not survive compaction; the ledger does.
- Land a bead whose work you committed by hand with `alloy manager land <bead> --why "<reason>" [--commit <sha>]`, not `bd close`. A bead assigned to a human is refused unless you add `--allow-assigned <assignee>` with that exact assignee, after checking nobody else is working on it. The command records a `hand-land` decision, emits one `hand-landed` event (counted as landed by `alloy manager candidates` and promises), books the run done and closes the bead. Repeating it is a no-op; a crash midway is finished by `alloy reconcile --apply`. Other fixes you make by hand (edits in the checkout) do not pass through `resume`, `cancel` or `reroute`, so record each with `alloy manager focus "<what and why>"`. When the same cause repeats (several beads stopped by a budget with green checks), promote it to a lesson and record a promise to measure the effect.
- In each grooming sweep, run `alloy manager candidates`. Promote recurring signatures with reliable outcomes into lessons via `bd remember` or the Lessons section of the canonical skill. Its "Attention signatures" table counts recurring stops (e.g. `needs-human:max_wall_time`) even when no decision was recorded for them. `alloy memory stats` shows which lessons reached how many beads and the first-pass rate per holdout arm; `alloy memory promote-candidates` lists enforceable lessons seen in at least 3 beads with a suggested test, lint rule or check. Both only report: write the mechanism by hand, then retire the lesson (`docs/plans/project-memory.md`, "Memory tiers").
- Keep manager memory in `alloy manager` and Beads memories, not in Claude Code auto-memory (`MEMORY.md`).

Remembered decisions never authorize owner-only decisions.

## Commits and pushes
- Commit small and often, with messages naming the bead.
- **Do not push per bead.** Every push to `origin/main` triggers the project's CI pipeline, and a push after each landed bead produced a stream of runs (and red ones when a CI-only gate was missed). Keep every commit local (`git pull --rebase` is fine) and make ONE push only when Alloy's queue is empty (every open bead closed or escalated, CI-only gates green), unless the user sets another cadence. If a CI-only gate is already red from earlier pushes, file a bead for it so Alloy fixes it in the queue instead of pushing a fix early. Never push as a side effect of finishing a bead.
- Before any push, run the CI-only gates the loop doesn't (e.g. the repo's analyzer-baseline ratchet), and the full suite for shared code. If the push fails, resolve it and retry; never force-push `main`.

## Hard limits: escalate instead of acting
- Destructive operations: force-push, history rewrite, deleting branches with unmerged work, dropping data.
- Changing a bead's acceptance criteria in a way that weakens what was asked, or deleting or skipping tests to get green.
- Secrets, credentials, production deploys, spending or external services beyond what the project already uses.
- The same bead failing 3 fresh runs after your interventions. Write up the evidence on the bead, label it `human`, and move on.

## Session end
When no open beads remain besides those escalated to a human:
1. Run the full quality gates.
2. `git pull --rebase`, run the CI-only gates, then push the accumulated commits once (unless the user said not to push).
3. `alloy reconcile` shows nothing out of step.
4. Report what landed (SHAs), what you fixed by hand and why, what you escalated, and any `check-hints` or setup hooks you added.
