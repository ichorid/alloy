# Statistics

Alloy records where a bead's time goes, so these questions have answers
from data instead of guesses from log-file mtimes:

1. How long did each check command really take, and how much of it was an
   identical rerun on an unchanged tree?
2. Why was the scheduler stopped or idle, and for how long?
3. Which model and effort bounce work back less often, per role?
4. What reasoning effort did each agent call run with?
5. What does the landing gate cost, per command?

Everything here is **additive**: new tables, new nullable columns and one
view in `<repo>/.alloy/alloy.db`, created by `Store` on open. Recording is
best effort. A failed statistics write is logged as a warning and never
changes what a check returns or what the scheduler does next.

## Commands

```bash
alloy stats time    [--since 14d] [--bead ID] [--json]  # wall time per stage and recipe; landed-bead median/p90
alloy stats checks  [--since 14d] [--bead ID] [--json] [--stage S] [--limit N]
                                                        # top commands by total and median time, identical reruns, flaky
alloy stats checks --rank [--stage landing-gate] [--json]  # gate-ordering feed (schema below)
alloy stats gate    [--since 14d] [--bead ID] [--json]  # landing-gate time per command and change area
alloy stats stops   [--since 14d] [--json]              # downtime by stop reason, idle time by hold kind and holder
alloy stats models  [--since 14d] [--bead ID] [--json]  # calls, duration, tokens, cost, bounce and rework rate per role/model/effort
alloy stats waste   [--since 14d] [--bead ID] [--json]  # extra iterations, cancelled/redone runs, needs-human by cause, false alarms
alloy stats backfill [--since 30d] [--dry-run] [--json] # estimated history from logs (writes; see below)
alloy stop  --why "<reason>"                            # recorded as the stop reason; 'unknown' when absent
alloy start --why "<reason>"                            # recorded on the start row
```

`--bead ID` matches the bead and its descendants (`ID.1`, `ID.1.2`, ...).
Every report except `backfill` opens the database read-only (`mode=ro`) and
never migrates it, so it is safe beside a live scheduler and works on a
database that has no statistics tables yet (they read as empty). Each report
says how many of its rows were backfilled.

## Tables

### `check_runs`: one row per check command execution

Written by `RunContext.run_check` after the check returns (loop, verifier,
baseline and landing-gate checks, executed or answered from the check
cache, refused, timed out or interrupted) and by `known_red`'s direct
reruns. Landing-gate commands are recorded one row each.

| column | meaning |
| --- | --- |
| `id` | row id |
| `run_id`, `bead_id` | the run and bead |
| `iteration` | the run's iteration when the check ran |
| `stage` | `loop` (implement loop: fast-track, script recipes), `verifier` (a check the verifier proposed), `landing-gate`, `baseline` (prove-red), `handoff` (a quick check between implement and the verifier), `known-red` (isolated or base-commit rerun of failing tests) |
| `run_stage` | the run's raw stage (`runs.stage`) at the time, e.g. `verify`, `implement`, `landing-gate` |
| `origin` | `CheckResult.origin`: `loop`, `gate` or `unknown` |
| `command` | the exact command as requested |
| `purpose` | the requester's purpose text |
| `request_kind` | the requester's `CheckRequest.kind` (targeted, regression, ...) |
| `kind` | Alloy's classification of the command: `targeted-test`, `affected-suite`, `unit-suite`, `all-suite`, `pg`, `analyze` (analyze/lint/typecheck), `gates`, `other` (see `alloy.check_stats.classify_command`) |
| `area` | change area of the run's diff on that tree: `client`, `server`, `both`, `migrations` (any migration file changed), `other`, `none` (empty diff); NULL = unknown |
| `required` | 1 when the check was required |
| `started_at`, `ended_at` | ISO UTC; `started_at` is taken before the tree fingerprint, `ended_at` after the post-check fingerprint |
| `duration_ms` | the command's own run time (monotonic clock); 0 for `skipped-cached` and `not-a-check`; wall time until the cancel for `interrupted` |
| `exit_code` | the exit code; -1 for a timeout; NULL for `interrupted` |
| `timed_out` | 1 when Alloy killed it at its time limit |
| `outcome` | `pass`, `fail`, `timeout`, `not-a-check` (refused before running), `skipped-cached` (same command passed on this tree earlier in the run), `interrupted` (cancelled mid-run) |
| `passed`, `failed` | test counts parsed from the output, when found |
| `fingerprint` | `worktree.tree_fingerprint` of the tree the check ran on (HEAD + diff + untracked files): equal fingerprints mean an identical tree. Backfilled rows carry an estimate `est:<hash>` (same run, same last writer call) |
| `fingerprint_after` | the fingerprint after the check (differs when the check changed the tree) |
| `log_path` | the check's log file |
| `source` | `live` or `backfill` |
| `estimated` | 1 on backfilled rows |

### `scheduler_events`: scheduler lifecycle

| column | meaning |
| --- | --- |
| `at` | ISO UTC |
| `event` | `start`, `stop-requested` (written by `alloy stop`), `signal` (SIGTERM/SIGINT reached the scheduler), `stop` (the scheduler went down), `crash-detected` (a start found the previous session never wrote its `stop`; `at` is that session's last heartbeat) |
| `pid` | the scheduler's pid (for `stop-requested`, the pid it was aimed at; for `crash-detected`, the dead one) |
| `repo` | the target repository (NULL on backfilled rows) |
| `reason` | `--why` text; for `stop`: the newest `stop-requested` reason aimed at this pid, `crash: <Exception>` when `serve` raised, `once`, else `unknown`; `unknown` whenever nothing was given |
| `actor` | `ALLOY_AGENT@user` of whoever acted (`scheduler` for its own rows) |
| `detail_json` | `start`: alloy commit, poll seconds; `stop`: trigger (`alloy stop`, `exception`, `once`, `signal SIGTERM`, `none`), `requested_by`, `now`, signals received |
| `source`, `estimated` | as above |

### `scheduler_idle`: why a live scheduler dispatched nothing

One interval per change of state (a repeated state writes nothing).

| column | meaning |
| --- | --- |
| `pid`, `repo` | the scheduler |
| `kind` | `hold` (another unit holds dispatch) or `idle` |
| `hold_kind` | for `hold`: `live-run`, `waiting-human`, `orphan-run`, `review-ready`, `land-repair`, `dirty-checkout`, `escalation-leftover`, `other`; for `idle`: `no-ready-work`, `slot-busy` (a run of another process fills the slot), `bd-unavailable`, `refused` (the engine refused the picked bead), `resume-refused`, `stopping` |
| `holder` | the bead holding dispatch (`primary-checkout` for a dirty checkout) |
| `reason` | the scheduler's hold text or bd error |
| `started_at`, `ended_at` | ISO UTC; `ended_at` NULL while open. A crashed session's open interval is closed at its last heartbeat with `estimated = 1` |
| `source`, `estimated` | as above |

The heartbeat lives in `scheduler_meta` under `scheduler_heartbeat`
(`{"pid", "at", "repo"}`), rewritten at most every 5 minutes and on start.

### New `agent_calls` columns

| column | meaning |
| --- | --- |
| `effort` | `RoleSpec.effort` of the entry that ran (claude `--effort`, codex `model_reasoning_effort`); NULL = none configured. Effort baked into a model name (`grok-4.7-high`) stays in `model` |
| `model_alias` | `RoleSpec.model` as configured (`model` is what the result reported) |
| `harness` | `limits.harness_for_runner(runner)` |
| `tier` | the live-routing tier the run had when the call ran (NULL in shadow mode or after a resume until the tier is set again; `runs.dispatch_tier` has the run's last one) |
| `outcome` | role-specific verdict on the call, see below |
| `bounced` | 1 = the next step sent the work back, 0 = it went forward, NULL = not applicable or not known yet |
| `rework` | 1 = the bead needed rework after this call, 0 = it landed as is, NULL = not applicable or not known yet |
| `outcome_at` | when the three were last derived |

Outcomes are derived by `alloy.call_outcomes.derive_outcomes` and stored
after every finished run (`Store.finish_run`) and hand landing
(`Store.close_landing`) for all calls of that bead; `alloy stats models`
derives them on the fly, so older rows count too.

| role | `outcome` | `bounced` | `rework` |
| --- | --- | --- | --- |
| `tests` | `revise`, the reviewer's verdict, or `no-review` | any following `tests_review` (before the next `tests` call) said `revise` | - |
| `implement` | `check-failed` / `checks-passed` (executed checks between this call and the next implement call, landing gate included); `next-implement` (history without check rows: another implement call followed); `run-<status>` | a check in that window failed or timed out | the run was cancelled/failed, the bead got a later run, or it was hand-landed after the run |
| `verifier` | `ran-check` for `action=run`; for `action=stop` the next acceptance decision | acceptance said `verify_more` | - |
| `judge` | the decision | - | for `done`: as for implement, counted from the judge call |
| others | their own `decision` / `verdict` / `action` / `severity` | - | - |

### View `model_quality`

`SELECT * FROM model_quality` aggregates `agent_calls` per
`(role, model, effort)` (model = `COALESCE(model, model_alias, '')`, effort
`''` when none), skipping calls whose harness was unavailable: `calls`,
`failed_calls`, `median_s`, `p90_s` (nearest rank), `total_s`,
`input_tokens`, `output_tokens`, `cost_usd` (`total_cost_usd` where the
harness reports it), `bounce_known`/`bounce_rate`, `rework_known`/
`rework_rate` (rates over the calls where the value is known). It reads the
persisted outcome columns; `alloy stats models` reports the same fields from
freshly derived outcomes.

## `alloy stats checks --rank` JSON schema

For ordering landing-gate and verifier checks by failure probability per
unit of cost. Only executed checks count (`pass`, `fail`, `timeout`; a
timeout is a failure). `--stage` limits the rows (e.g. `landing-gate`),
`--since` the window.

```json
{
  "schema": "alloy.stats.checks.rank/1",
  "since": "2026-11-22T16:00:00+00:00",
  "stage": "landing-gate",
  "prior": {"p_fail_global": 0.0736, "pseudo_count": 2.0, "backfill_weight": 0.5},
  "rows": [
    {
      "command": "./scripts/run_tests.sh server-affected",
      "area": "server",
      "runs": 82,
      "fails": 12,
      "p_fail_smoothed": 0.143,
      "median_ms": 600512,
      "p90_ms": 1001095,
      "expected_cost_ms": 640000,
      "ratio": 0.0134,
      "estimated": true,
      "live_runs": 10,
      "backfill_runs": 72
    }
  ]
}
```

- `command`: the exact command with whitespace collapsed.
- `area`: the change area (`client`, `server`, `both`, `migrations`, `other`,
  `none`, `unknown`); `*` is the same command over every area (a fallback
  for an area with few runs).
- `runs`, `fails`: unweighted counts; `live_runs` + `backfill_runs` = `runs`.
- `p_fail_smoothed`: `(w_fails + k * p0) / (w_runs + k)` with `k` =
  `prior.pseudo_count` and `p0` = `prior.p_fail_global`, the weighted
  failure rate over every row in the selection; a live row weighs 1, a
  backfilled row `prior.backfill_weight`.
- `median_ms`, `p90_ms`: unweighted, nearest rank.
- `expected_cost_ms`: weighted mean duration.
- `ratio`: `p_fail_smoothed / expected_cost_ms * 60000`, expected failures
  found per minute of check time; higher runs first.
- `estimated`: true when any backfilled (or otherwise estimated) row
  contributed.

Rows are sorted by `ratio` descending, then command and area. New fields
may be added; existing ones keep their meaning under this schema name.

## Backfill

`alloy stats backfill` writes estimated rows for history recorded before
these tables existed. Every row has `source = 'backfill'` and
`estimated = 1`; a rerun deletes and rewrites only backfill rows, so it is
idempotent and never touches live rows.

- `check_runs` from `logs/<run>/check-<n>-<kind>-<ms>.log`. Logs written
  since the streaming `.log.partial` (alloy 224b920) are named at the check's
  start and their mtime is its end. Older logs were named when the check
  ended, so the start is estimated as the end of the preceding check or
  agent call. Stage and iteration come from the preceding agent call
  (purpose `landing gate` or a regression check after the judge =
  landing gate; after tests = baseline; after the verifier = verifier;
  known-red purposes = known-red). The change area comes from the run's
  `base_commit..committed_sha`. Runs that have live rows are skipped.
- `scheduler_events` and `scheduler_idle` from `scheduler.log`. The log has
  times of day only: dates are anchored on `run <id> started` lines (the run
  table knows their start). `scheduler up` = start, `stop requested` =
  stop-requested, `scheduler down` = stop (reason `unknown`); a start with
  no `scheduler down` before it = crash-detected at the last line before it.
  A `dispatch held by` line opens a hold that the next pick, run start,
  scheduler start/stop or different holder closes. Only history before the
  first live `start` row is written.
- Afterwards it re-derives and stores the call outcomes of every bead in
  the window.

## Cost of recording

- Per check: one `INSERT` after the check, plus a read-only
  `git diff --name-only` and `git ls-files --others` once per distinct tree
  (cached by fingerprint) for the change area. The fingerprints themselves
  were already computed for the check cache.
- Per agent call: four more values in the existing `INSERT`.
- Per finished run or hand landing: one read of the bead's runs, calls and
  checks and an `UPDATE` per call whose outcome changed.
- Scheduler: a row on start, stop, signal and every change of idle state,
  and a heartbeat at most every 5 minutes. Nothing per poll.

All writes use the store's normal connection (WAL, 30 s busy timeout).
