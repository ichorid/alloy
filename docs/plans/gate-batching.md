# Gate batching (opt-in)

Status: implemented behind `gate_batching:`, in two modes. Both are off by
default, and no shipped or Tentura recipe turns either on.

- `mode: marked` (**the recommended mode**): landing groups by judgement.
  The bead's `alloy_gate` metadata (`here` / `defer` / `auto`) and, for
  `auto`, a deterministic policy over the actual diff decide when a group's
  gate runs. `alloy gate plan` proposes the marks.
- `mode: count` (`enabled: true` alone; kept for compatibility): a group
  closes after `batch_size` landings.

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
  mode: marked             # or `enabled: true` for the count mode; default: off
  max_group: 7             # marked: hard cap on a group (the gate runs at 7)
  chain_cap: 5             # marked: longest epic chain deferred before its gate
  gate_always:             # a bead touching any of these runs its full gate itself
    - "packages/server/migrations/**"
  # the `auto` policy (defaults shown where they are generic)
  foundation_paths: ["**/migrations/**", "**/pubspec.yaml", "**/pubspec.lock", "**/*.arb",
                     "**/di.dart", "**/pyproject.toml", "**/package.json", "...lockfiles...",
                     ".github/workflows/**"]
  wire_paths: ["**/*.graphql", "**/*.gql", "**/*.proto", "**/openapi*.yaml", "**/openapi*.json",
               "**/schema.json"]
  max_packages: 3          # a diff touching more packages gates now
  max_files: 15            # a diff of more files gates now
  small_files: 4           # a diff of at most this many files in one package may defer
  p_fail_high: 0.3         # gate now when the landing-gate ranking says P(red) >= 0.3
  defer_complexity: [simple, medium]
  package_roots: [packages, apps, libs, services, crates, modules]
  neutral_paths: ["docs/**", "**/*.md", ".beads/**", "**/.beads.gate.lock*"]
  batch_size: 3            # count mode only: landings per group
  base_env: ALLOY_GATE_BASE  # env var the batch gate exports (default)
```

For Tentura the foundation list would add `packages/client/lib/design_system/**`,
`scripts/run_tests.sh`, `packages/server/lib/di/**` and the ARB files (already
covered by `**/*.arb`).

A package is `<root>/<name>` for a path under a `package_roots` directory
(`packages/client/lib/x.dart` -> `packages/client`), else the path's top-level
directory (`scripts/a.sh` -> `scripts`), and `.` for a top-level file.
`neutral_paths` count for neither files nor packages: docs a bead edits or
cites, and bd's own files, which show up in a run's diff.

## Marked mode: landing groups by judgement

A bead's `alloy_gate` metadata (set by the manager, by hand or with
`alloy gate plan --apply`):

| mark | meaning |
| --- | --- |
| `here` | after this bead lands (targeted checks green), the full gate runs and covers every gate-pending landing since the last green gate |
| `defer` | it lands gate-pending; the gate waits |
| `auto` (default; also a missing or unknown value) | the scheduler decides at landing time from the actual diff and the hints below |

The gate state moved to `alloy_gate_state` (`pending` / `green` / `red`),
so the mark is never overwritten.

### The decision (alloy.gate_policy.decide)

Deterministic, no model call, evaluated in the landing-gate node once the
bead's own checks are green. The first rule that applies wins:

| # | rule | applies to | condition (defaults) | result |
| ---: | --- | --- | --- | --- |
| 0 | `gate_always` / red / budget | every mark | a `gate_always` path, a red batch, a budget-landed stop | own full gate (unchanged) |
| 1 | `cap` | every mark | pending + this landing >= `max_group` (7) | gate now |
| 2 | `epic-complete` | every mark | no other open bead in the bead's epic | gate now |
| 3 | `marked-here` | `here` | - | gate now |
| 4 | `marked-defer` | `defer` | - | defer |
| 5 | `foundation` | `auto` | a changed path matches `foundation_paths` | gate now |
| 6 | `wire` | `auto` | a changed path matches `wire_paths` | gate now |
| 7 | `wide` | `auto` | packages > `max_packages` (3) or files > `max_files` (15) | gate now |
| 8 | `p-fail` | `auto` | ranking P(red) = 1 - prod(1 - p_fail) over the selected checks for the diff's area >= `p_fail_high` (0.3); skipped without a usable `landing_gate_order` ranking | gate now |
| 9 | `chain` / `chain-cap` | `auto` | an open bead of the same epic and lane depends on this one: defer, unless pending landings of the epic + 1 >= `chain_cap` (5) | defer / gate now |
| 10 | `chain-end` | `auto` | it depends on a gate-pending landing of its epic and nothing after it does | gate now |
| 11 | `small` | `auto` | files <= `small_files` (4), one package, complexity in `defer_complexity` (simple, medium) | defer |
| 12 | `default` | `auto` | anything else (including an unknown complexity) | gate now |

"Gate now" means two things, depending on what is pending:

- **nothing pending:** the bead's own landing gate runs in its run, exactly as
  without batching (recorded as `own-gate`). A red stays in the bead's loop,
  which is cheaper than land-and-reopen;
- **pending landings:** the bead lands gate-pending with `gate_request` set,
  and the scheduler runs the group's gate at its next tick, before it picks
  another bead. A red bisects as below, so the culprit is found even when it
  is not this bead.

Each decision writes one journal line on the run (`landing gate gate
decision defer (small): small: 1 file(s) in the diff, ...; group of 2`), one
log line, and a `gate_decisions` row (mode, mark, action, rule, reason, files,
packages, p_fail, estimated own-gate seconds, group size).

### The group lifecycle

1. **Open.** The first deferred landing opens a group: a
   `gate_batch_landings` row, the `Alloy-Gate: pending` trailer,
   `alloy_gate_state=pending`.
2. **Grow.** Deferred landings join it. Each row records its decision and
   `est_gate_s`, the median landing-gate time of its selected checks.
3. **Close.** The scheduler runs the group gate (`due()`) when any of these holds:
   - a landing asked for it (`gate_request`: a gate-now decision, a `here`
     mark, the cap, the end of an epic or a chain);
   - an explicit request (`alloy gate request --why "push: ..."`, before a
     push or a lane merge);
   - the group reached its cap (`max_group`; `batch_size` in count mode),
     a safety net for landings recorded without a decision. A direct run
     at the cap runs its own landing gate;
   - nothing is dispatchable (the queue is empty);
   - a red group's culprit landed again or closed after being reopened.
4. **Green.** Every row goes green, `refs/alloy/gate-green` moves, a pending
   request is cleared, and a `gate_batch_runs` row records size, result and
   duration.
5. **Red.** Bisect, reopen the culprit and hold dispatch, as in the flow
   below. The `gate_batch_runs` row records the culprit. An explicit request
   is consumed on a red verdict too, so the culprit can resume work.

### `alloy gate plan` (manager side, read-only)

`alloy gate plan [--lane L] [--recipe R] [--json] [--apply]` walks the open
Alloy beads (not epics, not manual) and proposes marks:

- **singletons `here`**: the bead text names a foundation or wire path, or a
  wide change (rules 5-7 on the estimate);
- **chains**: linear `blocks` runs between open beads of one epic and one
  lane, split at `chain_cap`; every bead `defer`, the last `here`;
- **small-fix runs**: ready beads whose estimate is small (rule 11), per lane
  and package, at most `max_group`; the last one in queue order (priority,
  id) `here`, the rest `defer`;
- everything else stays `auto`, with the reason.

No diff exists yet, so sizes are estimated from the paths the bead's title,
description, design and acceptance text name: a token with a `/` whose first
directory exists at the repository root. Package-relative paths such as
`lib/x.dart` and URLs are left out, so the estimate errs small; the plan
says it is an estimate, and the landing-time decision reads the real diff.
`--apply` writes only `alloy_gate` on the `here`/`defer` beads whose mark
differs. The plan is advisory: dispatch order still follows the queue, and
the safety nets close a group whose `here` bead lands late.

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
2. **Commit.** The engine includes `Alloy-Gate: pending` and the run ID
   in the commit message. It records one row in
   `gate_batch_landings` (bead, run, sha, changed paths, recipe, group cap,
   `state=pending`, and in marked mode the decision and `gate_request`),
   then settles the run and closes the bead. An interrupted run can find
   its commit by the run ID and finish recording it.
3. **Batch gate.** The scheduler runs the batch gate in `tick()`, between
   beads, when `due()` says so (the group lifecycle above; in count mode:
   pending landings >= `batch_size`, an empty queue, a request, or a red
   batch's culprit landing again).

   The gate locks the primary checkout against other Alloy runs and gates.
   It requires a clean checkout, pins `HEAD`, and verifies that every
   landing is reachable from it. The commands run in a private checkout of
   that SHA, with a separate Git index, HEAD and working files. Any rewrite
   of the private HEAD or its reflog, or any tracked edits left by a check,
   stops the gate. Reachable pending commits from other batches need their
   own verification first. Before a due gate runs, recovery settles its
   interrupted landings, including commits identified by their
   `Alloy-Gate` and `Alloy-Run` trailers before the landing row was written.
   The scheduler reports uncovered commits without a recoverable owner.
   Logs go to
   `<root>/logs/gate-batch-<id>/`. `ALLOY_GATE_BASE` and `{base}` identify
   the lane's green ref when it is an ancestor of the pinned tip. On first
   use, Alloy seeds that ref from `origin/<landing-branch>` when available
   and requires the published tip to be an ancestor of the lane tip. This
   assumes `origin` only receives guarded pushes to that branch. When the
   green ref cannot supply a base, Alloy uses the merge base with the default
   branch (`origin/HEAD` when available), or the first-parent root if there is no
   earlier common base. For a root tip it compares against the empty tree.
   That fallback always selects checks from the whole diff, even when every
   commit in the diff is a recorded landing. `ALLOY_GATE_HEAD` identifies
   the pinned checkout.
4. **Green.** Every pending row goes to `green`, the bead metadata goes to
   `alloy_gate_state=green`, the lane's green ref moves to the tested SHA, and a
   `gate-batch` event (`result: green`) is written.
5. **Red.** Alloy follows contiguous recorded landings backwards from the
   tested tip. It attributes the failure to a landing when the same named
   tests fail there and those tests pass on its immediate parent. During
   these comparisons `ALLOY_GATE_BASE` and `{base}` identify the failing
   tip, so affected checks have a comparison tree. Use `pytest -v` to
   report individual passing tests. Wrappers can report a passing test
   with `ALLOY_GATE_PASSED=<path>::<test>` on its own line.
   - The culprit's row goes to `red`. The bead is reopened (`open`) with a
     note naming the red check and its log, and `alloy_gate_state=red`.
     The scheduler retries the reopen after an interruption or Beads error. A
     `stalled` event with `stage: gate-batch` and `result: red` is written.
   - Every other pending row stays `pending`: the tree it was tested on
     contained the culprit, so its result says nothing.
   - **Dispatch is held** for every bead except the culprit until a batch
     gate is green again. While a batch is red no gate is deferred, so the
     culprit's rerun runs its own gate. A clean parked epic sibling can
     wait while the culprit runs. When the culprit lands, the next tick
     reruns the batch gate even if its repair used an unbatched recipe.
   - Unnamed or different failures, a parent lacking a matching passing
     test, and gaps in the landing history go to `red-unattributed`,
     dispatch is held, and a `stalled` event asks a human. `alloy gate
     clear --why "<reason>"` records a manual waiver for the batch.
6. **Bisect mechanics.** Each predecessor gets its own private checkout
   and only the red commands rerun there. Recipes must be able to set up
   dependencies from a fresh checkout. The recovery path still handles
   saved branch and SHA records from older in-place bisects.

## Failure modes

- **A check cannot be batched.** The supported forms are
  `scripts/run_tests.sh <profile>`, bare `pytest` or `python -m pytest`
  with the executable resolved from PATH outside the repository, and the
  exact `alloy_test_cmd` from the bead. Shell syntax such as globs, pipelines,
  or redirections and collection or dry-run options stay in the per-landing
  gate. Previously deferred commands that no longer qualify hold the batch.
  Exit zero is required, together with a positive test summary or a project
  profile's `ALLOY_GATE_CHECKS=<count>` report. A custom `alloy_test_cmd` must
  emit that report as its last line after its checks complete.
- **A check leaves the checkout dirty.** The private checkout must still be
  on the pinned commit with the same tracked tree hash, an empty porcelain
  status and no diff against HEAD after each check. The repository's own
  tracked scripts, wrappers and test fixtures are trusted to exercise the
  pinned content and report what ran. A fixture that swaps and restores
  tracked bytes mid-run or a wrapper that fabricates results is outside
  the batch gate's threat model.
- **The recipe was removed after a crash.** Recovery uses the final
  checkpoint and the commit trailer to register and settle the landing.
  The pending batch still holds pushes until its recipe and checks are
  available again or an operator explicitly waives the gate.
- **`*-affected` suites select nothing on a committed tree.** Tentura's
  `scripts/run_tests.sh server-affected` / `client-affected` diff the
  working tree against `HEAD` (`changed_in`, `affected_tests.py
  --base HEAD`). After the commit that diff is empty, so a batch gate
  running the same command can select zero tests. Every batch command
  must supply positive execution evidence. Known empty selections veto a
  pass even if the command exits zero or also prints a positive count.
  Before batching is
  turned on, the project must honour `ALLOY_GATE_BASE` (for Tentura:
  `--base "${ALLOY_GATE_BASE:-HEAD}"` in `affected_tests` and the same base
  in `changed_in`), or the recipe must use `{base}` in its gate commands.
  Use the runner's positive test summary or print
  `ALLOY_GATE_CHECKS=<positive count>` after the wrapper confirms what ran.
  A non-test check can print `ALLOY_GATE_CHECKS=1` after it completes its
  verification. A silent exit zero leaves the gate red.
- **Red main during a batch.** Between a red landing and the batch gate,
  later beads run on a tree with an unverified commit. Their own checks
  can go red for the culprit's reason. The known-red path (rerun on the
  run's base commit, which contains the culprit) classifies those failures
  as pre-existing and files an `alloy-bug`. That costs time, but it does
  not block. The group cap bounds how many beads are exposed (`max_group`
  7 in marked mode, `batch_size` 3 in count mode); the auto policy keeps
  risky diffs (foundation, wire, wide, likely red) out of groups.
- **Push window while gate-pending commits exist.** A push must not
  publish unverified commits. `alloy gate pending --ref <ref>
  --fail-if-pending` exits 3 when any pending or red landing is reachable
  from `<ref>`. The guard checks the ledger and Git commit trailers, using
  landing proofs published by each lane. Once a batch proof is in the
  pushed history, or already exists for the branch being updated, the tip
  needs an exact proof bound to that branch. A push recipe lists the guard as
  its first check. Install the updated `scripts/pre-push-gate-pending` hook
  in the landing repository. It passes Git's local and destination refs and
  SHAs to the guard on every update. Push the
  verified local branch to its matching branch on `origin`, for example
  `git push origin main`. For pending rows, the manager can run
  `alloy gate request --why "push: ..."` to verify the group at the next
  scheduler tick. To verify the current tip directly, stop the scheduler
  with `alloy stop` and run `alloy gate run` on the landing branch.
  `alloy gate run` exits successfully only after a green verdict.
  For the main lane, `refs/alloy/gate-green` identifies the last verified
  tip. Alloy binds proof to the live branch where the gate runs. Once a
  verified lane is merged, its proof still covers its own landing trailers
  after the source branch is deleted, provided the pushed history contains
  both the landing and its proof.
- **Lanes.** Each lane has its own checkout, `--root` and `alloy.db`, so its
  groups, status row and holds are its own: a red group in a lane whose
  branch is not `main` holds only that lane's dispatch and stays on that
  lane's branch; `main` and the other lanes go on. Chains form only between
  beads of one lane (rule 9 and the planner). Before merging a lane with
  pending landings into `main`, run `alloy gate request --why "lane merge: <lane>"`
  on the lane's root and wait for green. For an empty batch, follow the
  manual sequence under Known limitations and recovery. Confirm the
  source tip with `alloy gate pending --fail-if-pending --root <lane-root>`
  before merging. The pre-push hook also requires proof on the destination
  tip after the merge. A lane that rebases onto `main` rebases onto
  `refs/alloy/gate-green` of the main lane instead, so it never picks up
  main's gate-pending commits. Each linked lane publishes a separate ref.
  `alloy gate pending --json` reports the ref under `green_ref`.
- **Hand landings and manual commits** while a batch is pending are not
  rows. When the history contains commits outside the pending rows, the
  batch gate adds the manual gate's checks for the whole diff, including
  checks from the pending landings' recipes. It requires all selected
  checks to run successfully before publishing proof for `HEAD`.
  A failure introduced between recorded landings is left unattributed.
  Hand-landing during a batch is therefore discouraged; the manager can
  run `alloy gate run` (the batch gate now) first.
- **An ordinary tip with an empty batch.** After a lane's first green gate
  or a merge of verified landings, `alloy gate run` can verify manual commits,
  successful per-bead gates, waived batches and merge commits. It uses the
  same base as a batch with pending landings.
  The path diff selects landing checks from batching-enabled recipes.
  If no path matches, the gate runs the configured
  landing checks from those recipes, so an unmatched or empty diff still
  needs positive execution evidence. A project with only affected-test
  commands may need a full-suite check in its recipe for these cases.
  A manual batch has no bead metadata to authorize a custom command.
  Configure such a check as a tracked test profile for manual batches.
  Green proves the exact tested tip. Red leaves the previous proof in place.
  Fix the tree and run `alloy gate run` again. `alloy gate clear` waives
  pending landings and does not issue a tip proof.
- **Scheduler stop during a batch gate.** A stop waits for the batch gate,
  as it waits for a run. `--now` cancels only a run, not the batch gate.
  A killed scheduler leaves the landings open. The next tick reruns the
  gate with a fresh private checkout.
- **Cost accounting and stats.** A batch gate belongs to no run, so its
  `check_runs` rows carry `run_id = gate-batch-<id>`, `stage=batch-gate`
  and the `bead_id` of the newest landing. Per-run budgets
  (`max_total_checks`, wall time) do not count it, which is intended:
  it is shared work.
- **Gate-always beads.** A migration or `run_tests.sh` change runs its own
  full gate in its run, on a tree that contains the pending landings. A
  green there does not clear them, because its check selection covers its
  own paths only.

- **Stats.** `alloy stats gate` adds a gate-batching section when the
  window has batching rows: decisions by rule and action, group gates (size
  mean / median / max, results), and the time saved = the own gates the
  grouped landings skipped (sum of `est_gate_s`) minus the group gates run
  (bisects included). Landings without check history have no estimate and
  are counted apart, so the saving is a lower bound.

## Known limitations and recovery

Stop the lane scheduler with `alloy stop` before manual recovery. Run the
commands with the affected lane's checkout and Alloy root.

- **A destination merge needs a manual verification recipe.** Run the gate
  on the destination branch after merging. This applies to fast-forwards too,
  even when the source branch already has a proof for the same SHA.
  Save this as `.alloy/recipes/manual-verification.yaml` in the destination
  checkout, with a tracked `scripts/run_tests.sh` that implements `full`.
  Keep the existing bead recipes and recipe assignments.

  ```yaml
  name: manual-verification
  gate_batching: {enabled: true}
  landing_gate:
    - paths: ["**"]
      checks:
        - cmd: scripts/run_tests.sh full
          purpose: verify the merged tip
  ```

  Batching rejects shell globs in check commands. If an existing recipe
  selects `pytest -q tests/test_*.py` for the merge, move it into a `docs`
  profile. For pytest, the executable `scripts/run_tests.sh` can use this
  dispatch. Commit the script before running the gate.

  ```sh
  #!/bin/sh
  set -eu
  case "$1" in
    full) exec pytest -q ;;
    docs) exec pytest -q tests/test_*.py ;;
    *) exit 2 ;;
  esac
  ```

  Use the profile in the existing recipe's `landing_gate` entry.

  ```yaml
  - paths: ["handbook/**"]
    checks:
      - cmd: scripts/run_tests.sh docs
        purpose: verify docs
  ```

  From the destination checkout run
  `alloy stop --root <destination-root> --why "verify lane merge"`,
  wait for the scheduler to exit, then run
  `alloy gate run --root <destination-root>` before pushing.
- **A pre-merge request with zero open landings is dropped.** If the source
  tip already has an exact proof, `alloy gate pending --fail-if-pending`
  passes and the lane can merge. If the empty batch needs a new proof,
  run `alloy stop --root <lane-root> --why "verify source tip before merge"`,
  wait for the scheduler to exit, then run
  `alloy gate run --root <lane-root>`. Confirm with
  `alloy gate pending --fail-if-pending --root <lane-root>` before merging.
- **Branch switch before the first binding.** A legacy batch can bind to a
  topic branch if it contains the pending commit and the old run never
  recorded its branch. The intended branch then has an empty ledger and
  cannot publish a proof through that binding. Inspect the green ref printed
  by `alloy gate pending --json`. For the main lane, switch back with
  `git switch main` and correct the binding with
  `git symbolic-ref refs/alloy/gate-branches/gate-green refs/heads/main`.
  For a linked lane, substitute the final component of its `green_ref` and
  its intended `refs/heads/<branch>`. If the green history is on the topic
  branch, merge it into the intended branch before `alloy gate run`.
  To keep the intended branch's current tree while joining related history,
  use `git merge --no-ff -s ours refs/alloy/gate-green` on the main lane
  (use the lane's green ref on linked lanes), then `alloy gate run`.
  A switch during a fresh run can instead leave a pending commit on the
  topic branch while its run records `main`. Switch to the recorded branch,
  merge the actual pending commit without rewriting its SHA, and run
  `alloy gate run`. If you are abandoning the stranded batch, use
  `alloy gate clear --why "abandon stranded batch after branch switch"`
  and verify the intended branch with `alloy gate run` if it needs a proof.
  The default path with batching off is unaffected.
- **Requested gate stalls a culprit repair.** If the interrupted repair's
  recipe was removed, the scheduler may keep attempting to adopt the run.
  When the fix is already committed and the checkout is clean, run
  `alloy cancel <bead-id> --why "repair committed manually"` to retire the
  orphan and then `alloy gate run` to verify the repaired batch. If the repair
  is still in progress, restore its recipe if needed and run
  `alloy resume <bead-id> --why "finish repair before the requested gate"`
  followed by `alloy gate run` once it lands. This manual resume also works
  around a requested gate that repeatedly skips a dirty checkout ahead of a
  due retry. The default path with batching off is unaffected.
- **Group cap after a crash before ledger insertion.** A committed landing
  can have a pending trailer while its row is still missing. A second direct
  run can defer based on the smaller ledger count, and recovery can leave
  more pending rows than the configured cap. Run
  `alloy resume <bead-id> --why "record the interrupted landing"` for the
  interrupted owner and `alloy gate run` before starting more runs. The gate
  verifies the recovered rows in Git ancestry order even above the cap.
  The default path with batching off is unaffected.
- **A rollback or history rewrite omits the lane's green tip.** Run
  `alloy gate run` on the bound branch. The gate checks the whole fallback
  diff. Pending landings still need to be reachable from the tip. A branch
  with an existing proof requires a proof for the rewritten tip before push.

## Implementation map

- `src/alloy/config.py`: `GateBatchSpec` (`mode`, thresholds), parsed from
  `gate_batching:`.
- `src/alloy/gate_policy.py`: marks, `DiffShape`, `p_fail()` from the
  ranking, `estimated_gate_seconds()`, `BeadGraph` / `place_of()` (epic,
  lane, chain, epic completion), `decide()`.
- `src/alloy/gate_plan.py`: `named_paths()`, `plan()`, `apply()`, `render()`.
- `src/alloy/gate_batch.py`:
  - the tables `gate_batch_landings`, `gate_batch_status`,
    `gate_decisions`, `gate_batch_runs` in `alloy.db`, created on first use;
  - `defer_reason()`, `record_landing()`, `record_decision()`, `due()`,
    `request()`, `run_batch_gate()` (with the bisect), `restore_checkout()`,
    `pending_reachable()` (push guard), `clear()`.
- `src/alloy/recipes/landing_gate.py`: deferral and the marked decision at
  the top of the node.
- `src/alloy/engine.py`: the commit trailer and `record_landing` on a done
  run with `gate_pending`.
- `src/alloy/scheduler.py`:
  - `tick()` runs a due batch gate before picking;
  - `next_task()` holds every bead but the culprit while a batch is red;
  - `recover()` restores a bisect's branch.
- `src/alloy/cli.py`: `alloy gate pending|run|request|plan|clear`.
- `src/alloy/stats_command.py`: `report_batching()` under `alloy stats gate`.
- `scripts/pre-push-gate-pending`: the hook template.

## Rollout

1. A Tentura change honouring `ALLOY_GATE_BASE` in `run_tests.sh` (owner
   decision; not part of this branch).
2. One trial recipe with `gate_batching: {mode: marked, max_group: 3}` and
   the Tentura foundation list, the push hook installed, for a day of
   server-only beads. The manager runs `alloy gate plan` and applies only the
   chains first.
3. Read `alloy stats gate`: decisions by rule, group sizes, red groups,
   bisect cost and saved hours. Keep it if gate hours per landed bead drop
   by at least 30 % with no red push.
4. `max_group: 7`, then all recipes. Kill switch: remove the key (or set
   `enabled: false`). Every landing then runs its own gate again; rows
   already pending clear on the next group gate, which still runs while rows
   exist. Marks stay on the beads and do nothing.
