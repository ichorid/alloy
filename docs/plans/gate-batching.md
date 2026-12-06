# Gate batching (opt-in)

Status: implemented behind `gate_batching: {enabled: true}`. Off by default,
and no shipped or Tentura recipe turns it on.

## Why

From the Tentura statistics for 2026-11-22..12-06 (`alloy stats gate`,
`alloy stats time`, on a backfilled copy of `alloy.db`):

- landing gate: 77.2 h of 299.8 h run wall time (25.7 %), 900 executions in
  312 gate episodes over 226 runs; per run median 13.8 min, p90 43.5 min;
- `server-affected` 42 % of gate time (median 10.8 min), `server-unit` 30 %
  (6.8 min), `client-affected` 23 % (8.7 min). Gates and repo-tag checks
  are 5 %;
- 70 of the 312 episodes were red, so about 78 % of gate episodes find
  nothing.

The gate repeats work: three server beads in a row each run `server-unit`
(6.8 min) on almost the same tree. Batching runs the gate once per N
landings, on the union of what they changed. With N = 3 and the suites
mostly fixed-cost (`server-unit`, `*-gates`) or growing slower than
linearly (`*-affected` over a union of changes), the expected saving is 40
to 55 % of gate time. That is about 30-40 h in this window. The saving
shrinks as the red rate grows, because a red batch costs a bisect (below).
This is an estimate, not a measurement. Measure it with `alloy stats gate`
on a trial recipe (the batch gate writes `check_runs` rows with stage
`batch-gate`).

## Configuration

```yaml
gate_batching:
  enabled: true            # default false; without it nothing below applies
  batch_size: 3            # landings per batch gate (default 3)
  gate_always:             # a bead touching any of these runs its full gate itself
    - "packages/server/migrations/**"
    - "scripts/run_tests.sh"
  base_env: ALLOY_GATE_BASE  # env var the batch gate exports (default)
```

## Flow

1. **Landing.** `landing_gate` (alloy.recipes.landing_gate) selects the
   gate checks as before. Batching then defers them when all of these hold:
   - batching is enabled;
   - the bead's changed paths match no `gate_always` glob;
   - no batch is red;
   - the bead is not a budget-landed stop.

   On a deferral the node routes to `finish` without running the selected
   checks. The bead's own targeted checks were green already: the judge
   only says done on green required checks. The state carries
   `gate_pending = {checks, paths}`.
2. **Commit.** The engine commits as always, with the trailer
   `Alloy-Gate: pending` in the message. It records one row in
   `gate_batch_landings` (bead, run, sha, changed paths, recipe,
   `state=pending`), closes the bead and sets the metadata
   `alloy_gate=pending`.
3. **Batch gate.** The scheduler runs the batch gate in `tick()`, between
   beads, when any of these holds:
   - pending landings >= `batch_size`;
   - nothing is dispatchable (queue empty, no hold);
   - a red batch's culprit has landed again.

   It needs a clean primary checkout; a dirty one leaves it for the dirty
   hold. It selects the gate checks for the **union** of the pending
   landings' paths and runs them in the primary checkout on `HEAD`, each
   with its own timeout. Logs go to `<root>/logs/gate-batch-<id>/`. The
   environment carries `ALLOY_GATE_BASE` (the parent of the oldest pending
   landing, which is the last gate-green tree) and `ALLOY_GATE_HEAD`. A
   `{base}` placeholder in a command is replaced by the same sha.
4. **Green.** Every pending row goes to `green`, the bead metadata goes to
   `alloy_gate=green`, the ref `refs/alloy/gate-green` moves to `HEAD`, and a
   `gate-batch` event (`result: green`) is written.
5. **Red.** The red checks are rerun newest first, on the tree of each
   older landing (step 6). The first landing whose predecessor tree is
   green is the culprit.
   - The culprit's row goes to `red`. The bead is reopened (`open`) with a
     note naming the red check and its log, and `alloy_gate=red`. A
     `stalled` event with `stage: gate-batch` and `result: red` is written.
   - Every other pending row stays `pending`: the tree it was tested on
     contained the culprit, so its result says nothing.
   - **Dispatch is held** for every bead except the culprit until a batch
     gate is green again. While a batch is red no gate is deferred, so the
     culprit's rerun runs its own full gate. When it lands, the next tick
     reruns the batch gate.
   - No landing has a green predecessor, i.e. the last gate-green tree is
     red too. Then the failure is not the batch's (a flaky test, the
     environment, a red base). The batch goes to `red-unattributed`,
     dispatch is held, and a `stalled` event asks a human. `alloy gate
     clear --why "<reason>"` marks the batch green by hand.
6. **Bisect mechanics.** It runs in place, in the primary checkout. The
   scheduler is idle and the checkout is clean, because Alloy commits
   everything. The scheduler records the branch and `HEAD` in the batch
   row (`state=bisecting`), runs `git checkout --detach <sha>` per step,
   and in a `finally` returns with `git checkout <branch>` and verifies
   `HEAD`. A crash mid-bisect leaves the branch name in the row;
   `Scheduler.recover()` checks it out again before anything dispatches.
   A scratch worktree per step was rejected. A Tentura tree needs `pub
   get` and `build_runner` before its suites run (minutes per step), and
   a detached checkout of a clean tree costs nothing. Only the red checks
   are rerun at each step, newest first, so the common case of one bad
   landing costs one or two extra runs of one suite.

## Failure modes

- **`*-affected` suites select nothing on a committed tree.** Tentura's
  `scripts/run_tests.sh server-affected` / `client-affected` diff the
  working tree against `HEAD` (`changed_in`, `affected_tests.py
  --base HEAD`). After the commit that diff is empty, so a batch gate
  running the same command would test nothing and pass. Before batching is
  turned on, the project must honour `ALLOY_GATE_BASE` (for Tentura:
  `--base "${ALLOY_GATE_BASE:-HEAD}"` in `affected_tests` and the same base
  in `changed_in`), or the recipe must use `{base}` in its gate commands.
  Alloy cannot tell whether a script honours it. This is the main reason
  the flag stays off.
- **Red main during a batch.** Between a red landing and the batch gate,
  later beads run on a tree with an unverified commit. Their own checks
  can go red for the culprit's reason. The known-red path (rerun on the
  run's base commit, which contains the culprit) classifies those failures
  as pre-existing and files an `alloy-bug`. That costs time, but it does
  not block. `batch_size` bounds how many beads are exposed (default 3).
- **Push window while gate-pending commits exist.** A push must not
  publish unverified commits. `alloy gate pending --ref <ref>
  --fail-if-pending` exits 3 when any pending or red landing is reachable
  from `<ref>`. A push recipe (a `graph: script` ship recipe) lists it as
  its first check, and `scripts/pre-push-gate-pending` is a git `pre-push`
  hook template that runs it. The safe push target is
  `refs/alloy/gate-green`, the last tree a batch gate passed:
  `git push origin refs/alloy/gate-green:refs/heads/<branch>`.
- **A lane's rebase.** A second lane (`--lane`, own checkout and root)
  that rebases onto `main` picks up gate-pending commits from the first
  lane. Lanes rebase onto `refs/alloy/gate-green` instead. The ref lives
  in the shared git object store, so both checkouts see it. Pending rows
  live in the landing lane's own `alloy.db`, so `alloy gate pending` reads
  that root.
- **Hand landings and manual commits** while a batch is pending are not
  rows. They are tested by the next batch gate, because it runs on `HEAD`,
  and a red caused by one of them bisects to the next landing after it.
  Hand-landing during a batch is therefore discouraged; the manager can
  run `alloy gate run` (the batch gate now) first.
- **Scheduler stop during a batch gate.** A stop waits for the batch gate,
  as it waits for a run. `--now` cancels only a run, not the batch gate.
  A killed scheduler leaves the rows `pending` (or `bisecting`), and the
  next start finishes the job: `recover()` restores the branch, and the
  next tick reruns the batch gate.
- **Cost accounting and stats.** A batch gate belongs to no run, so its
  `check_runs` rows carry `run_id = gate-batch-<id>`, `stage=batch-gate`
  and the `bead_id` of the newest landing. Per-run budgets
  (`max_total_checks`, wall time) do not count it, which is intended:
  it is shared work.
- **Gate-always beads.** A migration or `run_tests.sh` change runs its own
  full gate in its run, on a tree that contains the pending landings. A
  green there does not clear them, because its check selection covers its
  own paths only.

## Implementation map

- `src/alloy/config.py`: `GateBatchSpec`, parsed from `gate_batching:`.
- `src/alloy/gate_batch.py`:
  - the table `gate_batch_landings` in `alloy.db`, created on first use;
  - `defer_reason()`, `record_landing()`, `pending()`, `due()`,
    `run_batch_gate()` (with the bisect), `restore_checkout()`,
    `pending_reachable()` (push guard), `clear()`.
- `src/alloy/recipes/landing_gate.py`: deferral at the top of the node.
- `src/alloy/engine.py`: the commit trailer and `record_landing` on a done
  run with `gate_pending`.
- `src/alloy/scheduler.py`:
  - `tick()` runs a due batch gate before picking;
  - `next_task()` holds every bead but the culprit while a batch is red;
  - `recover()` restores a bisect's branch.
- `src/alloy/cli.py`: `alloy gate pending|run|clear`.
- `scripts/pre-push-gate-pending`: the hook template.

## Rollout

1. A Tentura change honouring `ALLOY_GATE_BASE` in `run_tests.sh` (owner
   decision; not part of this branch).
2. One trial recipe with `gate_batching: {enabled: true, batch_size: 2}`,
   the push hook installed, for a day of server-only beads.
3. Compare `alloy stats gate` per landed bead before and after, and count
   red batches and bisect cost. Keep it if gate hours per landed bead drop
   by at least 30 % with no red push.
4. `batch_size: 3`, then all recipes. Kill switch: set `enabled: false`, or
   remove the key. Pending rows then clear on the next batch gate, which
   still runs while rows exist.
