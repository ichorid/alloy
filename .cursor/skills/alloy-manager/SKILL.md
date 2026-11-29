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
3. Make sure a scheduler is running: `alloy status --json`. If none is, run `alloy start`.
4. Tail `alloy events --follow --attention`. Every ~15 min, also run `alloy status --json`.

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
- **Recipe switch**: `alloy assign-recipe <new> --apply`. It skips epics and manual beads.
- **Tests that compare against `main`** break in in-place mode: fix or drop that comparison in the target repo.
- **Oversized remediation rejected as too-broad**: cherry-pick the files listed as needed, commit, then resume the parent.

## Doing work by hand
- Beads run in place on the primary checkout, always. Don't edit the checkout while a bead runs; stop first (`alloy stop`, then wait).
- Commit before letting Alloy start again: an in-place start refuses while tracked files are uncommitted.
- Finishing a bead yourself: run the quality gates (tests, lint, build), commit, `git push`, `bd close <bead>`, then `alloy reconcile <bead> --apply` to clear stale run state.
- Epics close once all their children are closed. Don't run epics.
- Checklists and gates: label them `manual`, complete them yourself, then close them.

## Lessons from long unattended sessions

**Resume budget stops.** Resuming a human gate keeps the same run and adds
one recipe budget window, including more iterations and active wall time.
The iteration count and active time already spent carry forward. Time spent
parked is excluded. If a budget stop leaves real defects, split the remaining
work into smaller beads with independently testable acceptance criteria.
Reserve resume for infrastructure stops, such as a usage limit or runner outage.

**Long commands run as jobs (`alloy job`).** The tests, implement and fast-track roles start anything that may run past ~5 min with `alloy job start -- <cmd>` and poll it with `alloy job wait`. Each wait lasts at most `limits.job_wait_minutes` (default 20) and exits 3 while the command is still running. Every return is a new turn, which keeps the session's prompt cache warm through suites that outlast it (~30 min). Each agent call has its own jobs dir, `<log_dir>/jobs/<call-id>/` (`log`, `rc`, `cmd`), and Alloy stops every job still running when the call ends, including a timeout. The scheduler log then says `stopped N job(s) the agent left running`. That line is normal cleanup, not a fault. A resumed session therefore re-runs its suite. A job nobody polls for `limits.job_abandon_minutes` (45) is killed. Codex's sandbox can't detach, so `alloy job start` runs the command in the foreground there. Claude's shell timeouts are raised to wait + 1 min. When an agent's own test run 'hung', read its job log before raising a role timeout. New Alloy code reaches running beads only after a scheduler restart: `scripts/alloy-startup`, in a gap.

**Cursor models: never fast.** Cursor defaults to its fast variants: in the cloud API, `composer-2.5` defaults to fast=true and `grok-4.7` to High Fast in MAX mode, at several times the price. Every Cursor role in a recipe names an explicit non-fast CLI id: `composer-2.5`, `grok-4.7-high`/`-medium`/..., never `*-fast`, a bare family name or `auto`. Check the id with `agent --list-models`. Anything that calls the cloud API sends `params` with `fast: false`, context 256k and an explicit effort. The ground truth is the usage feed (`aiserver.v1.DashboardService/GetFilteredUsageEvents` with the CLI token): it names the exact variant per call. Any `*-fast` row from an Alloy run is a recipe bug.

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
- After each manual fix: `git pull --rebase && git push`. If the push fails, resolve it and retry; never force-push `main`.
- Run the full suite before any push that touches shared code.

## Hard limits: escalate instead of acting
- Destructive operations: force-push, history rewrite, deleting branches with unmerged work, dropping data.
- Changing a bead's acceptance criteria in a way that weakens what was asked, or deleting or skipping tests to get green.
- Secrets, credentials, production deploys, spending or external services beyond what the project already uses.
- The same bead failing 3 fresh runs after your interventions. Write up the evidence on the bead, label it `human`, and move on.

## Session end
When no open beads remain besides those escalated to a human:
1. Run the full quality gates.
2. `git pull --rebase && git push`.
3. `alloy reconcile` shows nothing out of step.
4. Report what landed (SHAs), what you fixed by hand and why, what you escalated, and any `check-hints` or setup hooks you added.
