# Scheduler downtime, Tentura, 2026-11-22 .. 2026-12-06

Where the Tentura scheduler's wall time went in the 14 days before
2026-12-06 19:23 UTC (335.6 h), and which cheap fixes the numbers justify.

## Sources and method

All reads were read-only on `/home/vader/MY_SRC/tentura`:

- `alloy.db`, copied with the SQLite backup API to a scratch directory. The
  live database had almost no statistics rows (one live `start`, two idle
  intervals, four `check_runs`), because the statistics code reached the
  running scheduler only on 2026-12-06 18:23 UTC. So `alloy stats backfill
  --since 30d` ran **against the copy** (`ALLOY_ROOT=<scratch>`), with
  `scheduler.log` copied and `logs/` symlinked. It wrote 146
  `scheduler_events`, 91 `scheduler_idle` and 8877 `check_runs` rows into the
  copy. The live database was checked afterwards: still 4-5 live `check_runs`
  rows, no backfill rows.
- `scheduler.log` (one file, 7.8 MB). Every `scheduler up` line names the
  Alloy commit it runs, so a deploy shows up as a commit change between two
  starts.
- `events.jsonl` (`needs-human` -> `resumed`/`cancelled`/`done` pairs: the real
  human-wait time), `manager-decisions.jsonl` (the manager's `--why` texts).
- `git reflog` of the Tentura primary checkout (`HEAD`, `origin/main`) and
  `git log` of the Alloy repo, to see what happened while the scheduler was
  down.
- The kernel journal (`journalctl -k`), for OOM kills.

`alloy stats stops --since 14d` on the copy:
28 starts, 27 stops, **down 34.74 h**; every stop was preceded by a
`stop requested` line (an `alloy stop`), and every stop reason is `unknown`
because nobody passed `--why` before the statistics existed.

Each of the 27 gaps between a stop and the next start was classified by hand
from the evidence inside the gap (the per-gap dump is reproducible with the
queries above):

- **push/PR window**: `HEAD` rebased onto `origin/main`, a `Merge pull request`
  fast-forwarded in, hand-made pre-push fix commits, or a manager decision
  that says "push window".
- **deploy**: the next `scheduler up` line names a different Alloy commit.
- **manual work**: hand commits in the primary checkout with no push.

## Downtime (scheduler not running): 34.74 h

| cause | count | hours | notes |
| --- | ---: | ---: | --- |
| Push/PR window | 16 | 21.07 | rebase onto `origin/main`, hand pre-push fixes, waiting for the PR's CI, merge. The longest: 6.99 h (Phantoms M1, 11-25), 3.25 h (M2), 2.31 h (M8) |
| Push/PR window that also deployed a new Alloy | 2 | 3.93 | 11-26 (r6d manager memory + M3 PR), 11-30 (stall-check fix + M6 PR) |
| Alloy deploy only | 4 | 1.61 | manager hooks (0.99 h), memlife (0.05 h), ctlfix (0.53 h), loop-policy (0.04 h) |
| Manual work in the primary checkout | 4 | 7.78 | M9 na29.6 manual deadlock-gate run (4.72 h), na29.7 release fix (2.96 h), two docs cherry-picks (0.10 h) |
| Unexplained restart | 1 | 0.35 | 12-01 11:28-11:49 UTC: same Alloy commit, no repo activity, no decision |
| Crash (a start with no stop before it) | 0 | 0 | no `crash-detected` row in 49 starts since 2026-11-07 |
| OOM kill | 0 | 0 | kernel journal: no `Out of memory` / `oom-kill` line since 2026-11-22 |
| **Total** | **27** | **34.74** | |

Every stop was an operator stop. 25.0 h (72 %) were push/PR windows; the
scheduler was stopped from before the rebase until after the PR merged, and
most of that time was spent waiting for CI on a branch that no longer needed
the checkout.

Before each of those stops there was also a **drain**: `alloy stop` finishes
the current run first. The 27 drains total 13.63 h (longest 120, 105, 97 and
87 min). The run kept working, so that time is not lost, but nothing new was
dispatched and the operator waited for it before starting the push.

## Idle while the scheduler was alive (300.86 h alive)

| state | count | hours | notes |
| --- | ---: | ---: | --- |
| A run active | - | 295.11 | union of run intervals; it includes the human waits below, because a resumed run keeps its run row |
| Human wait, harness usage limit | 2 | 2.51 | the judge's 5-hour limit (hc1d.34 106 min, lksj 44 min). Skipping would not help: the limit is account-wide |
| Human wait, budget limit (`max_wall_time`, `max_iterations`) | 17 | 1.91 | 0.35 h of it beyond the first 30 min |
| Human wait, other (baseline, unrunnable checks, judgement) | 29 | 0.24 | the manager answers in 1-2 min |
| Dirty-checkout hold | - | 0.96 | hand edits in the primary checkout |
| Escalation-leftover hold | - | 0.59 | |
| No ready work + pick overhead | 354 intervals | 4.04 | 350 intervals under 5 min (1.87 h, about 19 s per pick); one 73-min gap on 12-05 |

Human-wait hours come from `events.jsonl`, intersected with the time the
scheduler was alive: 48 episodes, **4.66 h**. The backfilled `scheduler_idle`
says `waiting-human 11.64 h`, which overstates it. The log has no line when
`alloy resume` restarts the run in another process, so the backfilled hold
lasts until the resumed run ends (hc1d.24: parked for 10 min, booked as 58
min). The live recorder has no such bias: it writes a new interval as soon as
the hold reason changes from "waits for a human" to "run is live".

The existing `dispatch.park_after_human_minutes: 45` (on in all four Tentura
recipes) did not fire on the long waits. The two usage-limit waits have a
`retry_at`, and the budget stops either had a diff the judge had already
called complete or were answered in under 45 minutes.

## What the numbers justify

1. **Do not keep Alloy stopped through a PR window** (process, no code). The
   checkout is needed for the rebase and for merging `origin/main` back in,
   not for pushing a branch or waiting for CI. Push the PR branch from a
   ref (`git push origin <sha>:refs/heads/<branch>`), restart Alloy, and stop
   it again, between two beads, only for the final merge of `origin/main`.
   The 18 push/PR gaps hold 25.0 h. At roughly 20 min of real checkout work
   each, **up to about 19 h of the 34.7 h** comes back. This is an estimate
   from gap lengths. The PR branches were pushed from other clones, so the
   push times are not in this reflog.
2. **Pass `--why` on every stop**, with a prefix: `deploy: ...`,
   `push: ...`, `manual: ...`. Since 2026-12-06 `alloy stats stops` reports
   the reason directly, so the next analysis needs no reflog archaeology.
3. **Restart watchdog** (implemented below, not installed). There were 0
   crashes and 0 OOM kills in 14 days, so it would have saved **0 h** in this
   window. It is insurance against a crash overnight, which costs a whole
   night. It is cheap: one unit file and a distinct exit code.
4. **Held-idle signal and opt-in `hold_policy`** (implemented below, policy
   off by default). The recoverable time is small: at most the 1.91 h of
   budget-limit waits, about 0.35 h of it past 30 min. The signal tells the
   manager how many ready beads are idle behind a hold and for how long.
   The policy is there for unattended nights.
5. Not worth code now: the pick overhead (about 19 s per transition, 1.9 h
   in total).

## Implemented in this branch

### Restart watchdog contract (`scripts/alloy-scheduler@.service`)

A systemd **user** unit template. It is not installed. The instance name is
the systemd-escaped repository path:

```bash
cp scripts/alloy-scheduler@.service ~/.config/systemd/user/   # edit ExecStart's alloy path first
systemctl --user daemon-reload
systemctl --user start "alloy-scheduler@$(systemd-escape --path ~/MY_SRC/tentura).service"
```

Contract:

- `alloy start --foreground` runs as the unit's main process.
  `Restart=on-failure` restarts it after a non-zero exit, an uncaught
  exception in `serve`, or death by signal (SIGKILL from the OOM killer
  included).
- A clean `alloy stop` (SIGTERM, current run finished or cancelled) exits 0,
  so systemd does not restart it. `systemctl --user stop` does the same.
- `alloy start --foreground` on a root whose scheduler is already running
  now exits with code **75** (`EXIT_SCHEDULER_BUSY`), not 1. The unit lists
  75 in `RestartPreventExitStatus`, so a second scheduler does not loop
  forever against the pid file.
- `StartLimitBurst=5` in `StartLimitIntervalSec=1800`: a scheduler that
  crashes at start (a broken recipe, a missing `bd`) stops after five
  tries. The unit then shows failed in `systemctl --user status`.
- `TimeoutStopSec=infinity` and `KillMode=mixed`: a stop waits for the
  current run, like `alloy stop`, instead of SIGKILLing a landing.
- Under the unit, start the scheduler with `systemctl --user start`, not
  `alloy start`. The detached `alloy start` would run outside the unit,
  unsupervised.

### Held-idle signal

The scheduler counts the ready beads it skipped because of a hold. When a
hold other than a live run (waiting-human, review-ready, land-repair, dirty
checkout, escalation leftover) has kept at least one ready bead idle for
`--held-idle-minutes` (default 15; 0 turns it off):

- it emits one `stalled` event with `stage: held-idle` and the fields
  `ready_idle`, `idle_minutes`, `hold_kind`. The reason reads `held-idle: 4
  ready bead(s) idle for 16 min; dispatch held by tentura-x (waiting-human):
  ...`. The attention feed (`alloy events --attention`) already includes
  `stalled`. It stands in for that period's `dispatch-hold` announcement, so
  a hold still produces one `stalled` event per `stall_minutes`; the first
  one just comes earlier when ready beads are idle;
- the existing 30-minute `dispatch-hold` re-announcement carries the same
  count;
- `scheduler.json` carries `held_idle` (holder, hold kind, since, ready
  count), and `alloy status` prints it (`--json`: `scheduler.held_idle`).

It changes no scheduling decision.

### `dispatch.hold_policy: {skip_after_minutes: N}` (opt-in, default off)

Once a run at the human gate has held at least one ready bead for N minutes,
the scheduler moves past it. It uses the park mechanism: the patch goes to
`<root>/parked/`, the in-place work is stashed, the bead is set to
`deferred` and the run is cancelled. Unlike `park_after_human_minutes`, it
never skips a **repair blocker** of the ready beads:

- a bead that a review-ready bead waits on (`alloy_land_repair`);
- an Alloy-filed known-red bug (`alloy_known_red` metadata): while it is
  open, the next beads' checks fail for its reason;
- a bead that cannot be read from bd (never skip blind).

A ready bead that depends on the held bead is not ready, so it needs no
check of its own.

The other exemptions stay as they are for parking: a diff the judge already
called complete, and a run with a `retry_at` (a usage-limit wait that ends by
itself). Setting both `hold_policy` and `park_after_human_minutes` in one
recipe is a config error. No recipe turns it on.

### Statistics backfill fix

The backfill wrote a second `start` row for the first live start. The log
time has whole seconds, so the string comparison against the live row's
fractional timestamp let it through. The backfill now compares times and
drops a backfilled event in the same second as the first live start.
