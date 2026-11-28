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
reviewed: 2026-11-26
review due: 2026-12-03
<!-- alloy:memory:end -->
