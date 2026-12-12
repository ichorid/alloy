# Pipelined dispatch

Status: implemented behind a flag; off by default (`--pipeline-depth 1`).
Code: `src/alloy/pipeline.py`, with hooks in `scheduler.py`, `engine.py`,
`runtime.py` and `recipes/known_red.py`. Tests: `tests/test_pipeline.py`
(buffers, transplant, garbage collection) and
`tests/test_pipeline_scheduler.py` (end to end with real git, real bd and
fake harnesses, including a SIGKILLed scheduler process).

## Why

Measured on the Tentura main lane since 2026-12-04: one run at a time for
160 h of run wall time, never two at once, 19.5 h idle. A median bead
spends 5.4 min in the tests role, 6.1 min in implement and about 25 min in
the landing gate. The gate holds the CPU. The agent roles wait on remote
APIs. So the next bead's agent work can run while the current bead's gate
runs.

## What it does

With `--pipeline-depth 2`, the scheduler starts the next bead early. The
trigger is the run in the primary checkout (the *head*) reaching its
landing gate. The next bead then starts as a *speculative run* in a
*buffer*: a detached `git worktree` at `<alloy root>/pipeline/slot-1`, on
the commit the checkout had when the speculative run started.

The speculative run executes its graph until the first check it would
run. Every check goes through `RunContext.run_check` or known-red's
`_timed_check`, so this point is the same for every recipe:

| recipe | runs in the buffer | first check (the transplant point) |
| --- | --- | --- |
| tdd-loop and variants | context, refine, estimate, tests | prove_red's baseline |
| fast-track | the first implement call | the implementer's first `run_check` |
| known-red beads | nothing: never chosen | `already_fixed` |
| script graph | nothing: never chosen | its first command |

At the transplant point the run waits, with stage `pipeline-wait`. The
wait is banked as paused time, so wall-time limits ignore it.

Once the head has finished and nothing else needs the checkout, the
scheduler *promotes* the run:

1. Takes the shared checkout lock, as `Engine.run` does.
2. Stages the buffer's work in the buffer's own index and writes a tree.
   It creates no commit and no ref.
3. Applies the buffer's diff (`git apply --binary`) to the primary checkout
   as uncommitted changes, on the checkout's new HEAD. The rules in
   "Correctness" below decide whether it may.
4. Points the run row at the checkout with a CAS update: worktree, branch,
   and `base_commit` = the new HEAD. This update is the commit point.
5. Marks the run promoted in memory at once, so nothing that follows can
   make it look unpromoted.
6. Bookkeeping, each step on its own: the registry's `promoted_at`, the
   transplant patch deleted, the buffer reset clean (it stays registered,
   idle), bd delivery, the event. A failure of any of these is logged and
   never demotes the run: it owns the checkout from step 4 on.

Steps 2 to 4 are one critical section. A cancel or stop that arrives
meanwhile (`alloy cancel`, `alloy stop`) only records its reason. The run
keeps the checkout lock and its buffer until the apply is over. The apply
is then undone and the run is given back with that reason. If the
scheduler task itself is cancelled, it waits for the apply thread, undoes
the apply and lets the cancellation through. A checkout that cannot be put
back raises a `stalled` event (stage `pipeline`) and the dirty-checkout
hold stops dispatch.

Every changed-set comparison reads NUL-separated (`-z`) file names, so a
file named `tests/test_é.py` has one spelling throughout.

Buffer resets and the size check (`du`, at most 20 s; on timeout the size
is unknown and the buffer is kept) run in a thread, never on the event
loop. A cancellation that arrives during a release waits for the thread to
end before it goes through. Until then the speculative run keeps owning the
buffer, so no new speculation starts and no sweep runs. A per-buffer lock
also makes the sweep skip a buffer whose release is still at work
(`test_the_sweep_skips_a_buffer_whose_release_is_in_progress`,
`test_a_second_cancel_during_the_buffer_release_keeps_the_buffer_owned`).

Shutdown waits as well. Release and transplant threads run as plain
executor futures, not tasks, so the cancel-all of `asyncio.run` at exit
cannot make them look finished. `_stop_pipeline` waits for each of them
without a timeout; every git step has its own timeout.
(`test_shutdown_style_cancellation_never_abandons_a_buffer_release`).
The wait drops a finished future from its set itself, and yields on every
pass. It never relies on the future's queued done-callback, which a loop
that does not yield would never run
(`test_draining_a_finished_buffer_job_never_spins`).

Across processes, each buffer has an exclusive `flock`
(`<root>/pipeline-locks/slot-N.lock`). Whoever releases, sweeps or prepares
the buffer holds it. A restarted scheduler's recovery and sweep skip a
buffer another process still holds and try again on a later sweep. A
process that dies drops its lock, so a stale holder never blocks recovery
(`test_a_second_process_never_touches_a_buffer_another_process_is_releasing`).

The run then continues in place, exactly like a run that started there.
Its own checks, verifier loop, judge and its own landing gate all run in
the primary checkout on the new base. Nothing about landing changes:
`_settle` commits in place as before.

Harness sessions opened in the buffer are never resumed or forked after
promotion. Their history names buffer paths, and Claude sessions are
bound to their cwd. `RunContext.call` returns a synthetic failed result
for them, and every session-continuing caller then starts the role cold
with its full prompt. The session ids are kept in `pipeline_runs.sessions_json`.

## Rules

### 1. Bounded buffers (double buffering)

- **At most `depth - 1` buffers exist.** `depth` is limited to 1..2 (`pipeline.MAX_DEPTH`), so there is at most one buffer.
- **Reservation is atomic.** A buffer is reserved in a `BEGIN IMMEDIATE` transaction on `pipeline_slots`. A second reservation beyond the depth raises `BufferBusy`.
- **Buffers are reused, not recreated.** A released buffer is reset (`checkout --detach --force <base>`, `clean -fd`, `reset --hard`) and kept idle. Ignored build output (`.dart_tool`, generated files) survives, so the next bead starts warm.
- **Buffers have no branches.** They are detached worktrees, so there are none to leak.
- **The head always finishes first.** Promotion happens only when no other run in the repo is active, so a speculative run never lands before the head.

### 2. Correctness is never weakened

The transplant refuses, and leaves the checkout untouched, when any of
these holds:

- The primary checkout is not clean (tracked edits or untracked, not-ignored files).
- The buffer's base is no longer an ancestor of HEAD (history was rewritten).
- **A commit since the base touched any file the speculative run changed.**
  This is stricter than a textual merge: even a clean three-way merge is
  refused, because the run's agents reasoned about the old content.
- The patch does not apply (`git apply --check`).
- After applying, the checkout's changed set differs from the buffer's.
  The patch is then reversed.

A refused transplant *gives the bead back*:

- The run is booked cancelled, with a reason starting with `pipeline: `.
- The bead goes back to `ready`.
- The buffer's work is saved to `<root>/parked/<bead>-pipeline-<hash>.patch`
  (the working tree against HEAD, untracked files as additions). When the
  index holds work the tree does not show (a staged edit the agent then
  changed again or restored in the tree), the staged state is saved as well,
  to `<bead>-pipeline-<hash>.staged.patch` (`git diff --cached --binary`).
  `<hash>` is the content hash of both, so retrying the save of an unchanged
  buffer rewrites nothing and never piles up copies.
  Each patch is written to a temporary file beside it (mode 0600, or the
  mode of the file it replaces; never wider through the umask), synced, and
  renamed into place only after the full write; then `parked/` itself is
  synced, so the name survives a machine crash. Only then may the buffer be
  reset: a failed directory sync is a failed save and quarantines the
  buffer. A failed write (a full disk halfway through) removes the
  temporary, so it never leaves a partial file taking space. A complete
  file with the same name is reused (its directory is synced again); a
  truncated one left by a crash is rewritten. Every write first removes the
  patch's temporaries older than 1 hour whatever pid their name holds (a
  pid can be reused), and sooner those whose pid is gone.
  The save is verified before anything is reset:
  - every git command that builds the patches must succeed (an unreadable
    file makes its diff fail);
  - the files the tree patch covers (`git apply --numstat`) must be exactly
    the paths whose content differs from HEAD plus the untracked files: the
    same snapshot the patch is built from;
  - every path `git status --porcelain=v2 --ignore-submodules=none` lists
    must be in one of the two patches. A path listed only because its
    staged edit was restored in the tree is in the staged patch, so it
    never quarantines the buffer, and its staged state is still kept;
  - the staged patch must reverse-apply to the index (`git apply --cached -R
    --check`);
  - no submodule may have changed. A patch holds only a submodule's
    gitlink, never the edits made inside it, so a modified or dirty
    submodule always quarantines the buffer. The transplant refuses such a
    buffer for the same reason, and the refused work goes to quarantine
    instead of being reset;
  - the tree patch must reverse-apply to the buffer as it is.

  If the save fails (full disk, unwritable `parked/`, a failed diff, a
  file left out), nothing it wrote is kept and the buffer is *quarantined* instead of reset. Its slot state is `quarantined`, a
  `stalled` attention event (stage `pipeline`) names the buffer, and no
  speculative run starts while it holds the only slot. The sweep retries
  the save every 10 min and frees the buffer once it succeeds. Neither the
  sweep nor a depth-1 restart removes a quarantined buffer.
- The bead then runs again in place, from scratch, on the new tree. Selection never speculates on a bead whose latest run was given back this way.

A promoted run passes its own landing gate on the rebased tree before it
lands. If the head's gate goes red and the head returns to implement, the
speculative run keeps waiting at its transplant point, because the head's
run is still active. It is promoted only after the head has landed (or
ended in another way); see the red-gate test.

An unpromoted run that ends without reaching a check is given back the
same way. This covers a done verdict, a human gate, a reroute or a failed
verdict. A crash of the graph itself books it failed, as for any run.
Nothing is ever committed from a buffer, and a buffer never waits for a
human.

### 3. Test suites serialize

**Scheduler-side guarantee:** no check of a speculative run ever runs in a
buffer. The first `run_check` waits until promotion, and promotion waits
until no other run is active and no batch gate is due. So Alloy-run
checks of the two runs never overlap. This is stronger than a lock: two
runs never even queue for one. Tests:
`test_a_check_waits_at_the_transplant_point_until_promotion` and the
`check_runs` timestamps in
`test_a_speculative_run_overlaps_the_landing_gate_and_lands_after_the_head`.

**Agent-side (enforced by a guard, with the gaps below):** agents can
still run commands from their own tool calls. The tests writer sometimes
runs a test file, and the fast-track implementer may build. The buffer's
`## Checkout` note tells them not to. Alloy also enforces it:

- **The suite lock.** At depth 2, every check the scheduler process runs
  holds an exclusive `flock` on the *suite lock*
  (`<alloy root>/pipeline-suites.lock`; `ALLOY_PIPELINE_SUITE_LOCK` points
  it elsewhere, for example at one machine-wide file). This covers
  `RunContext.run_check`, known-red's `_timed_check` and the batch gate.
  At depth 1 no lock is taken.
- **The guard.** Every harness call of an unpromoted speculative run gets
  an environment that makes the usual suite runners wait for that lock
  before they start:
  - shims first on `PATH` for `flutter` (`test`, `drive`, `build`,
    `analyze`, `run`), `dart` (`test`, `analyze`, `run`, `compile`),
    `pytest` and `py.test`. Other subcommands (`flutter --version`,
    `dart format`) run at once.
  - a pytest plugin (`-p alloy_pipeline_guard` in `PYTEST_ADDOPTS`, the
    module on `PYTHONPATH`). It covers pytest however it is started:
    `python -m pytest`, `uv run pytest`, a venv's `bin/pytest`.
  - **Inside a project test wrapper** the guard never waits long. Tentura's
  `run_with_test_cleanup.sh` takes its own lane lock first and exports
  `TENTURA_TEST_LOCK_HELD`; the head's check takes the suite lock first
  and its wrapper then waits for the lane lock. Two orders of two locks
  would deadlock. So when any `*_TEST_LOCK_HELD` variable is set, the
  guard tries the suite lock for at most 2 s (`ALLOY_PIPELINE_NESTED_WAIT_S`).
  If the lock is still busy, the command is refused with exit 75 and a
  message telling the agent not to retry. Its wrapper then lets go of the
  lane lock, and the head's check goes on. The head stalls at most those
  2 s, and the two suites still never overlap. Tests (one per lock order):
  `test_the_guard_never_deadlocks_with_a_project_wrapper_lock_agent_first`
  and `..._head_first`.
- A process that holds the lock marks its environment
    (`ALLOY_PIPELINE_SUITE_LOCK_HELD`), so its children (xdist workers, a
    wrapper script's own `flutter`) do not wait for their own parent.
  - Anything those commands start inherits the environment. So
    `scripts/run_tests.sh` and Tentura's `run_with_test_cleanup.sh` are
    covered through the `flutter`, `dart` or `pytest` they run.
- Waiting works both ways. An agent's suite waits while a gate check runs.
  A gate check waits while an agent's suite runs. The two never overlap.
  An agent whose call times out while waiting is killed with its harness,
  and its wait ends with it.
- After promotion the run's harnesses get the ordinary environment.

Tests: `test_a_raw_suite_in_the_buffer_waits_for_the_held_gate_lock`,
`test_the_gate_lock_waits_for_an_agent_suite_that_holds_it`,
`test_xdist_workers_of_a_guarded_pytest_do_not_wait_for_their_own_lock`
and, end to end, `test_an_agent_suite_in_the_buffer_waits_for_the_heads_gate_check`.

**Residual gaps.** A full guarantee would need a sandbox that hides the
real binaries. These still run at once:

- a suite runner called by absolute path (`/opt/flutter/bin/flutter test`);
- a runner that has no shim (`npm test`, `cargo test`, `go test`, `gradle`);
- an agent that strips the environment on purpose (`env -i`,
  `-p no:alloy_pipeline_guard`, its own `PATH`).

`python -I`/`-E` ignore `PYTHONPATH`. pytest then fails to load the guard
plugin and refuses to start, so that case fails closed. In Tentura, every
suite also goes through `scripts/run_with_test_cleanup.sh`, which takes
the machine-wide `flock` queue per lane (`~/.cache/tentura-tests-<lane>.lock`).

### 4. Choosing the speculative bead

`Scheduler.next_speculative` walks the ready beads in the scheduler's own
order (same lane, same `bd ready`). It takes the first bead that passes
all of these:

- not the head, not manual, not an epic, has a known recipe;
- its recipe allows it: `pipeline: {speculative: false}` opts a recipe out, and the script graph never runs speculatively;
- not a known-red bead (its first step is a check);
- not a bug the head's own run filed: its `alloy_discovered_in_run` metadata (written by `create_bug` for every Alloy-filed bug) is not the head's run id. The head often fixes such a bug itself once its gate goes red, and the speculative work would then only collide with the head's fix (`test_a_bug_the_head_filed_is_never_chosen_speculatively`). The `discovered-from` dependency is not read: `Bead` does not carry dependencies;
- no unfinished run to continue, and its latest run was not given back by the pipeline;
- not in the head's top-level unit (epic children stay strictly sequential);
- its recipe's dispatch policy and a red gate batch do not skip it;
- not blocked by its own epic (`_epic_dispatch_blocked`);
- the overlap guard passes (optional, on by default). The bead's title, description and acceptance criteria are scanned for path-like tokens (`a/b/c.ext`). If one of them is, or contains, a file the head currently changes, the bead is skipped. The guard is deterministic and only ever makes speculation more conservative.

If anything besides the head holds dispatch (`_dispatch_holder`: a
waiting-human run of another unit, a review-ready bead), nothing is
chosen. Beads that depend on the head are never ready while the head is
open.

### 5. Garbage collection and crash safety

**Durable record.** Two tables in `alloy.db`, created on first write only.
A root that never pipelined keeps its database byte for byte.

- `pipeline_slots` holds one row per buffer: slot, path, state (`idle`, `speculative`, `transplanting`), bead, owning run id, base, created/updated/last-used times.
- `pipeline_runs` holds one row per speculative run: head bead and run, base, wait time, buffer sessions, `promoted_at`/`promoted_base`, `ended_at`, outcome, reason, and `parked_patch`/`parked_base`: where a given-back run's work was saved under `parked/` and the commit that patch applies to (written by the scheduler's release and by recovery; null when there was no work).

A promoted run's row closes when the run ends, whoever books it: the
scheduler, `alloy resume`, an adopted orphan, `alloy cancel` or a hand
landing (`Store.finish_run`, `close_landing` and `book_landed_run` call
`pipeline.close_promoted`). Before, only the scheduler's speculative task
closed it, and only if the run had already ended when that task did; a
promoted run that waited for a human (or was cancelled by a stop) and then
landed through a resume kept `ended_at`/`outcome` NULL until the next
scheduler start (`test_a_promoted_run_that_lands_closes_its_pipeline_record`,
`test_every_terminal_booking_of_a_promoted_run_closes_its_pipeline_record`).
An unpromoted row is still closed by the pipeline itself (`book_abort`,
outcome `aborted`).

Columns added after the tables first shipped (`parked_patch`,
`parked_base`) are added in place, `ALTER TABLE ... ADD COLUMN`, on the
first pipeline write of a newer Alloy; an older database upgrades on the
next restart and keeps every row. Reads never migrate, so `alloy status`
and `alloy stats` still work on an old database (the new columns read as
missing). Tests: `test_an_old_pipeline_runs_table_gains_the_parked_columns_in_place`,
`test_a_given_back_run_records_its_parked_patch_and_base`.

**Every create and remove is logged and emitted.** Each action logs a
line and emits an attention-feed event `pipeline` with an `action` field:
`speculate`, `promoted`, `refused`, `given-back`, `overlap-detected`,
`buffer-created`, `buffer-removed`, `recovered`.

**Refusals are measured.** A run that gives its bead back emits one more
`pipeline` event once its work is parked:

- `action: "refused"`: the transplant refused it (rule 2);
- `action: "given-back"`: it ended before its first check.

Both carry these fields:

| field | meaning |
| --- | --- |
| `class` | `refused`: `overlap`, `apply`, `changed-set`, `submodule`, `dirty`, `not-ancestor`, `row-moved`, `aborted` or `error` (`TransplantResult.kind`, never parsed from the reason). `given-back`: the graph's outcome, `waiting-human`, `reroute`, `done`, `failed` or `no-outcome`. |
| `files` | `overlap` only: the files a commit since the base changed and the bead changed too. Otherwise `[]`. |
| `buffer_files` | every file the buffer changed (at most 200). |
| `head`, `head_run` | the head bead and its run. |
| `head_red_checks` | the head run's landing-gate checks that failed (exit code other than 0, or timed out) and ended after the speculative run started (a check already running then counts). |
| `discovered_from_head` | the bead is a bug an Alloy run of the head bead filed (`alloy_discovered_in_run`). |
| `pre_calls`, `pre_agent_s`, `pre_cost_usd`, `pre_uncached_in`, `pre_out` | the spend thrown away: the run's agent calls, their seconds, notional cost and tokens (uncached input, output). `pre_uncached_in` subtracts the cached count where a runner reports one. |
| `wait_s` | seconds it waited at its transplant point. |
| `parked` | the saved patch (`parked/<bead>-pipeline-<hash>.patch`), or null when there was no work. |

Other give-backs (operator cancel, stop, red gate batch, an escalation
leftover, a wait over `slot_idle_hours`) emit no such event; their run row
reason says why. Tests:
`test_a_refused_transplant_emits_a_refused_event_with_class_and_spend`
(overlap and apply),
`test_a_speculative_run_that_ends_before_its_first_check_emits_a_given_back_event`
and `test_a_transplant_names_the_class_of_its_refusal`.

**A red head is watched (instrumentation only).** The speculative run is
chosen while the head is in its landing gate, so the overlap guard (rule 4)
compares with the head's changes at that moment. If the head's gate then
goes red and the head goes back to work, it may start to edit a file the
buffer changed (tentura-fnj3f: the head fixed the very lines the bug bead
was about). Once the head run has left `landing-gate` while a speculative
run waits, the pipeline watcher compares the head's live changes
(`checkout_changes` of the checkout) with the buffer's actual changes, at
most every `PIPELINE_OVERLAP_SECONDS` (30 s), until the head ends or the
run is promoted or aborted. Files both change emit `pipeline` with
`action: "overlap-detected"` (each file once per speculative run): `files`
(the overlap), `buffer_files`, `head`, `head_run`, `head_stage` and
`head_red_checks`. Nothing is aborted: aborting early would save no
inference, only free the buffer sooner, and the transplant's rules still
decide (`test_a_red_head_touching_a_buffer_file_emits_overlap_detected`).

**Crash during speculation.** `Scheduler.recover()` runs `pipeline.recover`
at every start, whatever the depth. It handles these cases:

- A run tied to a buffer whose process is gone and that never moved into the checkout is booked cancelled (`pipeline: ... interrupted ...`), and its bead goes back to ready.
- The tie exists from the run's first row write: the speculative claim creates its `claiming` row with the buffer as its worktree, before bd is touched. A crash at any point of the claim leaves a row recovery knows is speculative. `_resolve_stuck_claiming` keeps that buffer path when it promotes such a row, so it is never adopted into the checkout (`test_a_speculative_run_killed_inside_its_claim_is_never_adopted_in_place`).
- Its buffer work is saved to `parked/`, and the buffer is reset.
- Such a run is never adopted in place: `Engine._execute` refuses to continue any run whose recorded worktree is a buffer (`EngineError`), so `alloy run`/`alloy resume` cannot either.
- A promoted run's row names the checkout, so it is adopted like any orphan. Its buffer sessions stay refused.

**Crash during the transplant.** The slot is marked `transplanting`
before `git apply` touches the checkout, and the patch is kept at
`<root>/pipeline/transplant-<run>.patch` until the commit point. Recovery
of a run still pointing at its buffer reverses that patch. If it cannot,
recovery emits a `stalled` event (stage `pipeline`) naming the checkout,
and the ordinary dirty-checkout hold keeps dispatch stopped until a human
looks.

**Sweep** (at recovery and every 10 min while no speculative run exists):

- Releases buffers whose run is not live.
- Removes buffers that are beyond the depth (so restarting at depth 1 removes them all), missing or broken, or idle for more than `slot_idle_hours` (12 h).
- Removes any directory or `git worktree` under `<root>/pipeline/` that the registry does not know.
- Deletes stale transplant patches.
- Runs `git worktree prune`.
- Removes the `pipeline/` directory itself at depth 1.

**Size cap.** A released buffer larger than `slot_max_mib` (16 GiB, which
fits Tentura's 6.3 GB `.dart_tool`) is removed and recreated on next use.

**Tests:**

- `test_a_killed_scheduler_leaks_no_buffer_branch_or_run` SIGKILLs a real scheduler process mid-speculation, then asserts that:
  - recovery books the run;
  - the head lands;
  - no branch, ref or extra worktree exists;
  - the buffer is clean and idle;
  - a depth-1 restart removes everything.
- `test_an_interrupted_transplant_is_undone_on_recovery` covers a crash during the transplant.
- `test_the_depth_bounds_how_many_buffers_exist` covers the bound.

### 6. Interactions

| event | pipeline behaviour |
| --- | --- |
| `alloy stop` (graceful) | The speculative run is aborted at once: work saved to `parked/`, bead ready, buffer reset. The head finishes as before. |
| `alloy stop` twice / now | As above. The head is cancelled as before and stays resumable. A run promoted moments ago, whose buffer is still being released, is cancelled the same way (`test_stop_now_cancels_a_promoted_run_during_its_buffer_release`). |
| scheduler crash / SIGKILL | Recovery at the next start (rule 5). |
| `alloy cancel <spec bead>` | The scheduler aborts the speculative task, books it cancelled "by operator", sets the bead ready and releases the buffer. The head keeps running. After promotion it is an ordinary in-place run, cancelled as before. |
| `alloy cancel <head>` | Unchanged. The speculative run waits, then is promoted at the next tick. |
| `alloy resume <spec bead>` | Refused while it is speculative; it is never paused. After promotion: as before. |
| head reroutes / escalates | The escalated bead's edits stay in the checkout and it must run next (`_escalation_leftover`). The speculative run is aborted (bead ready), and no new speculation starts while a leftover exists. Buffer runs never count as escalation leftovers. |
| speculative run reroutes before its first check | Given back (bead ready). It runs again in place and may escalate there. |
| head's landing gate red, head back to implement | The speculative run keeps waiting. It is promoted only after the head lands or otherwise ends. While it waits, the watcher reports any file both now change (`overlap-detected`, never an abort). |
| head waits for a human (`waiting-human`) | Today's dispatch hold applies unchanged. The speculative run waits at its transplant point. `hold_policy` (park / skip) still runs: while a speculative run exists, `_pick_and_run` performs selection for its hold bookkeeping only. A parked head lets the speculative run be promoted. A run waits at most `slot_idle_hours` before it is given back. |
| speculative run hits a human gate | It never waits in a buffer. It is given back (rule 2). |
| dispatch hold by another unit's run or a review-ready bead | No speculation starts; an existing speculative run waits. The speculative run itself never holds dispatch, and is never named as a holder or parked. |
| primary-checkout hold (untracked leftovers) | The speculative run waits and the same `primary-checkout` hold is noted, so `held-idle` and the attention feed show it. The transplant itself also refuses a dirty checkout. |
| red gate batch | A speculative run the batch holds is aborted. A due batch gate runs first; the speculative run waits. |
| gate batching recipes | Promotion re-checks the landing branch (`require_landing_branch`) and records the branch on the run, as `build_context` does. |

### 7. Observability

- **`alloy status`**: the speculative run shows as an ordinary bead row with stage `pipeline-wait` while it waits. Once the root has pipelined, a `pipeline buffer slot-N: <state> <bead> (run ...) at <path>` line appears, and `--json` has a `pipeline` key with slots and open speculative runs. A root that never pipelined prints exactly what it did before.
- **Events**: `pipeline` (informational, see rule 5).
- **`check_stalls`**: ignores runs in `pipeline-wait`, since they are not stuck.
- **`alloy stats time`**:
  - Run wall time stays per run, so overlapped clock time is still counted once per run that was active. That is the right base for per-bead cost.
  - The speculative wait is reported as its own stage, `pipeline wait (speculative run at its transplant point)`, and is subtracted from "paused (waiting for a human)". It is not double counted as human time.
  - Once the root has pipelined, a `pipeline` block adds `lane_busy_h` (the union of run intervals: clock time with at least one run active) and `overlap_h` (clock time with two runs active), plus counts of speculative, promoted and given-back runs. Compare `lane_busy_h` with `wall_h` to see the overlap gain.
  - The same block measures what refusals cost, to decide whether a repair step is worth building (`test_stats_time_measures_refusals_and_the_redo_after_them`):
    - `refused`: `refused` events by `class`; `given_back`: `given-back` events by `class` (rule 5);
    - `wasted_pre_agent_s`, `wasted_pre_cost_usd`: the sum of their `pre_agent_s` and `pre_cost_usd`;
    - `redos`: one row for each run whose reason starts with `pipeline: ` and that has a next run of the same bead (the redo): `bead`, `after_run`, `class` (from the event, null without one), `run`, `pre_check_agent_s` and `pre_check_cost_usd` (the redo's agent calls that started before its first check; all of them when it ran none), `to_first_check_s` (redo start to its first check), `outcome` (`done`, `human` for `waiting-human`, `open` while it runs, else the run status: `cancelled`, `failed`) and `hunk_reuse`;
    - `hunk_reuse` (per redo and the mean): the share of the parked patch's hunks that the redo's landed commit carries. A hunk counts when every non-blank line it adds is among the lines the commit adds to the same file (whitespace at either end ignored); a hunk that only removes lines counts when the commit removes them all. Null without a parked patch or a landed commit. It estimates how much speculative work a repair step could have kept.
  - The parked patch is read from `pipeline_runs.parked_patch` (else the event's `parked`), the commit with `git show` in the run's repository; both are read-only, and anything unreadable leaves `hunk_reuse` null.
- **`scheduler.json`**: `pipeline_depth` is recorded only when it is 2.

### 8. Memory

The guard is optional: `--pipeline-min-available-mib N` (or
`ALLOY_PIPELINE_MIN_AVAILABLE_MIB`). No speculative run starts while
`/proc/meminfo` MemAvailable is below N MiB. It is checked only at start:
a running speculative run is not killed for memory.

Why an optional floor is enough:

- The speculative run's own processes are agent harnesses: node or python CLIs of a few hundred MB each, one at a time per run.
- The heavy consumers, test suites and builds, are exactly what the speculative run never starts. Agent-run suites wait for the suite lock (rule 3).
- The worst case is the gate's suite plus two harnesses, about +0.5–1 GB over today.

Recommended floor on the Tentura host: about 6144 MiB.

## How to enable

```
alloy start --pipeline-depth 2 [--pipeline-min-available-mib 6144]
# or: ALLOY_PIPELINE_DEPTH=2 alloy start
```

Per recipe opt-out:

```yaml
pipeline:
  speculative: false
```

Before enabling it for Tentura, consider the following:

- **The buffer has no generated code at first.** It is a fresh worktree with no `.g.dart`, `.dart_tool` or `node_modules`. Agents in it can read and write sources, but their own analyzer or test runs (if any) see an un-generated tree. Once warm, the buffer keeps its ignored build output between beads.
- **First creation costs time and disk.** It means checking out the tree; the caches fill on demand.
- **The buffer lives inside the repository.** It sits under the Alloy root, `.alloy/pipeline/slot-1`, which is gitignored. `bd` therefore walks up to the primary's `.beads` (`.beads` is excluded via `.git/info/exclude`).
- **Prefer fast-track and tdd-loop beads in the main lane.** The opt-out exists for recipes whose agents must build to work.

## How to roll back

Restart without the flag (`alloy stop`, then `alloy start`). At depth 1:

- recovery aborts any speculative run still recorded;
- its work goes to `parked/`;
- the sweep removes every buffer and `git worktree prune`s;
- the `pipeline/` directory is removed.

The two registry tables stay, and so do the empty lock files under
`<root>/pipeline-locks/`. Both are harmless. `alloy status` then
shows only the (empty) pipeline line. To drop them:
`sqlite3 alloy.db 'DROP TABLE pipeline_slots; DROP TABLE pipeline_runs'`.

## Failure modes and what happens

| failure | result |
| --- | --- |
| buffer cannot be created (disk, git) | Logged; no speculation this time; the slot is removed. |
| buffer work cannot be saved (disk full, `parked/` unwritable) | Buffer quarantined, not reset; `stalled` event; no speculation until a sweep saves it. |
| `alloy cancel` / `alloy stop` during the transplant | Waits for the apply, undoes it, then gives the bead back. |
| agent's wrapped suite while the head's check runs | The guard refuses it after 2 s (exit 75) instead of waiting; no deadlock with the wrapper's lane lock. |
| a second cancel during a buffer release | The release finishes first; the buffer stays owned until then. |
| scheduler exits while a release runs | The exit waits for it; a restarted scheduler skips the buffer while the old process still holds its lock. |
| agent changed a submodule | Transplant refused (`refused` event, `class: submodule`, `parked: null`); buffer quarantined, never reset. |
| agent staged an edit, then restored the file in the tree | The staged state is saved in its own `.staged.patch`; the buffer is released, not quarantined. |
| a quarantined buffer is retried every 10 min | Patches are named by content hash, and a failed save keeps nothing it wrote: no copies pile up. |
| SIGKILL during the speculative claim | The row already names the buffer; recovery books it cancelled. |
| bookkeeping error after the commit point | Logged; the run stays promoted and continues in place. |
| claim of the speculative bead refused (bd race) | Run booked cancelled (`pipeline: could not start`), buffer released. |
| head lands a change to a file the speculative run touched | Transplant refused; bead given back; work in `parked/`; a `refused` event (`class: overlap`) records the files and the spend thrown away. |
| crash between `git apply` and the run-row update | Recovery reverses the patch; bead given back. |
| crash after the run-row update | The run is in place; adopted like any orphan; buffer released without saving. |
| promoted run waits for a human, then is resumed, adopted, cancelled or hand-landed | Its `pipeline_runs` row closes when that run ends, with the run's status as outcome. |
| reverse patch fails after a crash | `stalled` event (stage `pipeline`); the dirty checkout holds dispatch until a human cleans it. |
| buffer grows beyond `slot_max_mib` | Removed on release; recreated next time. |
| speculative run waits more than 12 h | Given back. |
| the head's own checks file a bug while it is in its gate | The bug is never chosen speculatively beside that head (`alloy_discovered_in_run`); it runs after the head, in place. |
| an `alloy.db` written by an older Alloy (a lane host restarting on new code) | `pipeline_runs` gains `parked_patch`/`parked_base` in place at the first pipeline write; existing rows are kept. |

## Known limits

- Depth is capped at 2.
- The speculative run is chosen once, when the head enters its landing gate. A higher-priority bead that becomes ready later waits behind it, for one bead.
- Agent-run suites in the buffer are serialized by the suite guard (rule 3) for `flutter`, `dart`, `pytest` and whatever runs them. Other runners, absolute paths and a deliberately stripped environment are not covered.
- The overlap guard predicts files from text only. The transplant's base-moved rule is the real protection.
