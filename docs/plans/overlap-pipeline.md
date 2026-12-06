# In-bead overlap (design only)

Status: design, nothing implemented. Two ways to overlap work that today
runs one step after another:

1. **Speculative landing gate.** Start the landing gate while the
   verifier's stop, the acceptance gate and the judge run, on the same
   tree, and discard it if the tree changes.
2. **Pre-staging.** Run the next bead's `refine`, `tests` and
   `tests_review` while the current bead's landing gate runs.

## The numbers

From the Tentura `alloy.db`, 2026-11-22..12-06, backfilled on a copy
(docs/downtime-analysis-2026-12.md, "Sources"). 330 runs, 299.8 h of run
wall time:

| stage | hours |
| --- | ---: |
| check: verifier | 87.4 |
| check: landing gate | 76.6 |
| agent: implement | 45.9 |
| agent: tests | 31.6 |
| check: loop | 18.4 |
| other (setup, git, harvest, unrecorded) | 9.6 |
| agent: verifier | 6.8 |
| agent: tests_review | 5.3 |
| check: baseline (prove-red) | 4.3 |
| agent: judge | 3.9 |
| agent: refine | 3.6 |
| paused (human) | 3.1 |
| check: known-red | 2.7 |
| agent: harvest | 0.8 |
| agent: acceptance | 0.04 |

The per-overlap estimates below come from the same rows. The script
groups each run's `check_runs` into gate episodes (consecutive
`landing-gate` rows) and looks at the `agent_calls` around them.

### Overlap 1: speculative gate

- 312 gate episodes, 77.2 h, of which 70 were red.
- 309 episodes had no writer call (`tests`/`implement`) between the run's
  last non-gate check and the gate. Those trees did not change, so the
  gate could have started at that check's end.
- The verifier's stop, acceptance and judge calls before those gates took
  3.54 h, median **17.7 s** per gate.
- Saving, as `min(pre-gate agent time, gate time)` per episode: **3.3 h**.
  Starting at the last check's end instead of at the judge also hides the
  graph's own overhead: `min(last check end -> gate start, gate time)` =
  **4.5 h**.
- That is 1.1-1.5 % of run wall time, about 1 minute per landed bead
  (281 landed).
- Waste: judge decisions over the window were done 177, retry 24, verify
  18. In about 19 % of cases the speculative gate is thrown away (retry
  changes the tree) or must yield (verify asks for more checks). That is
  about 14 h of extra machine time, but no wall time.

### Overlap 2: pre-staging

- 213 bead pairs where the next bead's run started within 30 min of the
  previous bead's last gate episode (other bead, same scheduler).
- The next bead's iteration-0 `refine` + `tests` + `tests_review` (and
  `context`/`estimate` where present) took **30.0 h**. The previous
  beads' last gate episodes took 47.1 h.
- Saving, as `min(next bead's pre-implement agent time, previous gate)`
  per pair: **17.8 h**. Also staging the next bead's `prove_red` baseline
  checks gives 18.7 h, but those checks compete with the gate for the test
  database (below).
- That is about 6 % of run wall time, about 5 minutes per bead.
- `tests_review` revises 62 % of the time (earlier analysis). Staging the
  whole tests <-> review loop is what makes this worthwhile.

### Interaction with gate batching

With `gate_batching` on (docs/plans/gate-batching.md) most beads skip their
own gate:

- Overlap 1 then applies only to gate-always beads and to landings while a
  batch is red.
- Overlap 2 loses its window: there is no per-bead gate to hide behind,
  only the batch gate every N beads.

Batching saves an estimated 30-40 h. The order of work is therefore
batching first, then overlap 1 for what still runs a gate. Overlap 2 is
worth it only where batching stays off.

## Overlap 1: speculative landing gate

### Where it plugs in

- **Start.** `alloy.recipes.shared_verification`, `_make_acceptance_nodes`
  -> `acceptance_gate`. It is entered after the verifier's `stop`
  (`_make_verifier_nodes` -> `route_after_verifier`). At its top, when the
  recipe is gated (`ctx.recipe.landing_gate`):
  - compute `changed = ctx.worktrees.changed_files(ctx.worktree,
    keep_lockfiles=True)` and `selected = landing_gate.gate_checks(...)`,
    ordered by `landing_gate._ordered` like the real gate;
  - start `asyncio.create_task(speculate(ctx, selected, fingerprint))`;
  - keep it on the `RunContext` (`runtime.py`, new attribute
    `speculative_gate`) with the `worktree.tree_fingerprint` it started on.
- **Consume.** `alloy.recipes.landing_gate._make_node_landing_gate`. Before
  its loop: if `ctx.speculative_gate` started on the current fingerprint,
  await it and take its per-command results. Passes are already in the
  check cache: `RunContext.run_check` stores a pass under (run, command,
  fingerprint) in `Store.cache_check`, so the loop's
  `ctx.run_check(...)` answers them `cached=True` at zero cost. A **red**
  result needs a new per-run map `{(command, fingerprint): CheckResult}`,
  because the cache keeps passes only. The red path (`_known_red`,
  `_gate_failed`) then runs unchanged on the reused result.
- **Cancel.** In every exit from the verify loop that does not reach the
  gate:
  - `route_after_acceptance` / the judge returning `retry` or `verify`;
  - `guard` routing to `implement`, `critic` or `human_gate`
    (`workflow_nodes._make_node_route`);
  - a run cancel. The task must be in the cancellation scope of
    `Engine._invoke` (engine.py, around `graph.ainvoke`), so `alloy cancel` and a scheduler `stop --now`
    kill its subprocess group.

  `verify.run_check` already terminates the process tree on
  `CancelledError` and records an `interrupted` row.

### State to make safe

- **Single checkout, in place.** The gate runs in the primary checkout
  while acceptance and the judge read it. Both roles are read-only (judge
  diff, `codex-readonly` and `cursor-plan` runners), so nothing writes
  tracked files meanwhile. Gate commands write ignored build output
  (`.dart_tool`, `build/`, the affected stamp in `.git`), which the tree
  fingerprint ignores.
- **Concurrency with other checks.** Today one check runs at a time. If the
  judge says `verify`, the verifier starts a new check on the same tree
  while the speculation runs. Both would use Tentura's single Postgres
  test database and the affected-green stamp, and race. Rule: a
  `RunContext` check slot (`asyncio.Lock`), held by the speculation per
  command. A loop check that wants the slot cancels the speculation,
  instead of waiting behind a 10-minute suite.
- **Check cache.** It is keyed by fingerprint, so a speculative pass is
  reusable only on the identical tree, which is already the rule. Nothing
  new is needed beyond the red-result map.
- **Stats rows.** Speculative executions are recorded like any check, with
  `stage=landing-gate` and `run_stage=landing-gate-speculative`. A
  cancelled one has `outcome=interrupted`. Consumed results appear as
  `skipped-cached` rows in the real gate, so `alloy stats gate` still
  counts each execution once. Wasted speculation shows up as
  `interrupted` speculative rows: that is the waste metric.
- **Budgets.** `max_total_checks` counts what the graph puts in
  `state["checks"]`. Speculative results enter it only when the gate
  consumes them; discarded ones never do. Wall time is unaffected, since
  the work is parallel.
- **Cost accounting.** No agent calls are involved. Machine time goes up by
  the waste (about 19 % of gate time).
- **Checkpoints.** The task is not checkpointed. After a crash or resume it
  is gone, and the landing gate runs normally. Nothing is lost.

### Failure modes and rollback

| failure | handling |
| --- | --- |
| the tree changes (retry -> implement) | fingerprint mismatch at consume; cancel at the route |
| the judge asks for more checks | the verifier's check cancels the speculation (check slot) |
| a speculative check hangs | its own `timeout_minutes`, as in the gate |
| a flaky failure in the speculation | the gate reuses it like a real red: same `_known_red` path, isolated rerun |
| the operator cancels the run | task cancelled with the run; `interrupted` rows |
| the speculation outlives the run | a `finally` in `Engine._invoke` cancels and awaits it |

Rollback: recipe key `landing_gate_speculative: true` (default false), and
`ALLOY_SPECULATIVE_GATE=off` everywhere as the kill switch.

### Tests (fake engine/fixtures)

- tdd-loop with gate, verifier stop -> acceptance -> judge done:
  - the gate check executes once, during acceptance;
  - the landing gate's row is `skipped-cached`;
  - the run is done.
- judge `retry` after speculation: the speculative row is `interrupted`,
  and the real gate runs on the new tree.
- judge `verify`: the verifier's check starts only after the speculation
  is cancelled; no two checks overlap (timestamps).
- A red speculation: the landing gate goes back to `implement` without a
  second execution.
- `alloy cancel` during the speculation: no orphan process (pid gone), and
  the run stays resumable.
- With the flag off the graph runs exactly as today (golden prompts and
  `check_runs` unchanged).

### Rollout

1. Flag on for one recipe (fast-track: short judge, frequent gate).
2. After two days compare `alloy stats time` per landed bead and the
   `interrupted` speculative hours.
3. All gated recipes.

## Overlap 2: pre-staging the next bead

### Where it plugs in

- **Scheduler.** `Scheduler.tick` -> `_run_picked` / `_run_current` run one
  bead at a time (`concurrency=1`, `_running()`).
  - Pre-staging adds a **stage slot**. When the current run enters
    `landing-gate` (`runs.stage`, set by `ctx.set_stage("landing-gate")`),
    the scheduler picks the next ready bead (`next_task`) and starts a
    second `Engine.run` for it with `stage_only=True`.
  - `_dispatch_holder` must not count a staged run as a holder, and
    `_epic_dispatch_blocked` must not stage an epic sibling of the current
    bead: siblings share a unit and are strictly sequential.
- **Engine and graph.** `tdd_loop.build_graph`: START -> `already_fixed`
  -> `context`/`refine` -> `estimate` -> `tests` -> `prove_red` ->
  `tests_review` -> `implement`.
  - A staged run stops before `prove_red` with a new interrupt `staged`.
    It reorders to `tests` -> `tests_review` (staged) -> `prove_red`
    (unstaged), because prove-red needs the real tree and the test DB.
  - The run row goes to `waiting-staged`. Its wait is booked into
    `runs.paused_s`, which `RunContext._wall_breach` already subtracts
    from `max_wall_time`.
- **Where the staged run writes.** Not in the primary checkout. A
  persistent staging checkout `<root>/stage/` (`git worktree add`, reused
  and reset to HEAD per bead) amortises Tentura's `pub get` and
  `build_runner` setup. The lanes branch already runs a second checkout
  per root, and the same isolation (own root paths, no shared pid file)
  applies.
- **Transplant.** When the current bead commits, the next tick resumes the
  staged run in the primary checkout:
  - `git diff` of the staging checkout (test files only, from the
    `tests` role's write set), applied with `git apply -3` onto the new
    HEAD;
  - then `prove_red` on the real tree, then the normal graph.
  - A failed apply, or a red-proof that no longer holds, routes back to
    `tests` (the edge `route_after_prove_red` -> `tests` exists). That
    costs one tests round, which is no worse than today.

### State to make safe

- **Single checkout, in place.** The current bead commits with `git add
  -A` in the primary checkout. A staged bead must never write there, so
  the staging checkout is mandatory, not optional.
- **The dirty-checkout start rule.** `Engine` refuses a fresh start on a
  dirty primary checkout. The transplant is a resume of the staged run,
  not a fresh start, so it must apply only after the current bead's
  commit has left the checkout clean.
- **Check cache.** It is keyed by run and fingerprint, and the staging
  checkout has its own fingerprints, so there is no cross-talk. Staged
  checks (if any) are not reusable after the transplant: different tree.
- **Test lock.** Tentura has one Postgres test database. Staged roles must
  not run pg checks while the gate runs; that is why `prove_red` stays
  unstaged. Agent-side `alloy job` suites in the staging checkout need
  the same rule: agent prompts for staged roles forbid `*-affected` and
  pg suites. This is the main source of risk.
- **Stats rows.** A staged run is a real run row (own `run_id`, agent
  calls attributed to it).
  - `alloy stats time` adds run wall time, so overlapping runs would be
    double counted. It must subtract `paused_s` and mark staged spans
    (`runs.stage = staged`) to report "overlapped hours" instead.
  - `stats stops` idle accounting is unaffected, because the scheduler is
    busy anyway.
- **Cost accounting and budgets.** Agent cost goes to the staged run,
  which is correct.
  - Discarded staging (the current bead parks, the staged bead gets
    rerouted or cancelled) is real spend. The run becomes `cancelled` with
    a `staging-discarded` reason, counted by `alloy stats waste`.
  - `max_agent_calls` and the iteration limits apply to the staged run as
    usual.
- **Memory and bd.** `refine` writes the "## Refined by Alloy" acceptance
  into bd while the other bead runs; nothing conflicts. The bead goes
  `implementing` when staged. `reconcile` and the monitor must show
  `staged`, not "running twice".
- **Lanes.** A staged bead stays in its lane; only same-lane beads are
  staged.

### Failure modes and rollback

| failure | handling |
| --- | --- |
| the current gate goes red, back to implement | the staged run waits (paused); transplant only after the commit |
| the current bead parks at the human gate | the staged run waits; with `hold_policy` the parked bead is moved aside and the staged bead goes next |
| staged tests no longer apply on the new HEAD | `git apply -3` fails -> discard the staged diff, rerun `tests` normally |
| the staged bead depended on the current bead's change | impossible for bd-ready beads (deps closed); epic siblings are never staged |
| a crash mid-staging | the staged run is an ordinary resumable run; recover adopts it in the staging checkout |
| the staging checkout is dirty or broken | reset it; a second failure turns staging off for the session (log + event) |
| the operator stops the scheduler | a stop drains both runs; `--now` cancels both |

Rollback: recipe key `prestage: {enabled: false}` (default), scheduler flag
`--no-prestage` as the kill switch. A staged run left behind is cancelled
by `alloy cancel <bead>` like any run.

### Tests (fake engine/fixtures)

- Two ready beads, A with a slow gate (fake check sleeping): B's
  refine/tests/tests_review calls happen while A's gate check runs
  (timestamps). B's first `implement` call comes after A's commit, in the
  primary checkout, with B's test files present.
- A's gate goes red: B stays staged and is resumed only after A lands.
- B's staged test file conflicts with A's commit: B's next call is
  `tests` again, and the staged diff is saved under `<root>/parked/`.
- No pg/affected check runs in the staging checkout during A's gate
  (command log).
- `alloy stats time` does not double count the overlapped wall time.
- Flag off: scheduler behaviour and `runs` rows exactly as today.

### Rollout

1. Lanes merged first (second-checkout plumbing).
2. Flag on for a client-only lane, where the gate's pg suites are absent,
   to prove the transplant without database contention.
3. Measure staged-hours used vs discarded (`stats waste`).
4. Enable on main only once the pg-check prohibition for staged roles is
   enforced by Alloy (refusal in `run_check` for a staged run), not only
   asked for in prompts.

## Ranking

| overlap | expected gain (14 d window) | risk | gain / risk |
| --- | --- | --- | --- |
| 1 speculative gate | 3.3-4.5 h (about 1 min per landed bead); about 0.6 h if gate batching is on (the migrations area, a likely `gate_always` set, holds 14 % of gate hours) | low to moderate: one background task, a check slot, a red-result map; reuses the check cache | **first** |
| 2 pre-staging | 17.8 h (about 5 min per bead); much less with gate batching (no per-bead gate window) | high: a second concurrent run, a staging checkout, a transplant, DB contention, stats double counting | second; only if batching stays off |

Overlap 1 is small but contained, and it can ship within a week behind its
flag. Overlap 2 has four times the gain but touches the scheduler's
one-run invariant, the in-place commit model and the test database.
Batching the gate (30-40 h estimated) should go before either.
