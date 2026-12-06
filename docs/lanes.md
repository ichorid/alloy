# Lanes

A lane lets two Alloy schedulers share one Beads database without taking the
same beads. Each scheduler runs from its own checkout of the project, with its
own `--root`, and serves one lane.

## Which lane a bead is in

- A bead labelled `lane:<name>` (for example `lane:client`) is in lane
  `<name>`.
- A bead with no `lane:*` label is in the default lane, `main`.
- An epic child is in the lane its own label names. The epic's label does not
  count.
- A bug or follow-up that Alloy files during a run gets the run's lane label.
  Bugs from a `main` run get no lane label.

```bash
bd label add tentura-abc.3 lane:client      # move a bead to lane client
bd label remove tentura-abc.3 lane:client   # back to main
```

## Running two schedulers

```bash
# lane 1: the primary checkout, default lane (unchanged behaviour)
alloy start --repo ~/src/project --why "lane main"

# lane 2: a second checkout of the same project, its own state directory
alloy start --repo ~/src/project-client --root ~/src/project-client/.alloy \
  --lane client --why "lane client"
```

- `--lane` defaults to `$ALLOY_LANE`, then to the lane this `--root` last ran
  with (recorded in `<root>/scheduler.json` as `lane` and `repo`), then to
  `main`. After the first `--lane client` start, a plain `alloy start
  --root <checkout2>/.alloy` keeps serving `client`. To switch that root back,
  pass `--lane main`.
- The `main` scheduler dispatches only beads without a `lane:*` label.
  Starting a scheduler with no `--lane` therefore never takes another lane's
  beads.
- Dispatch holds stay inside a lane. In the other lane, none of these hold
  dispatch:
  - a review-ready bead
  - a run parked at the human gate
  - an epic sibling's run
  - a dirty checkout
- Daily memory maintenance (`memory review` + `embed`) runs only in the
  `main` scheduler, because project memory belongs to the Beads database and
  there is one per project.
- `alloy reconcile` checks only its own lane's beads. If you name a bead from
  another lane, it reports that and fixes nothing. Without this, `--apply`
  would reopen a bead that the other lane is running: the bead is
  `implementing`, but this root's ledger has no run for it.

Everything else is keyed by `--root`, so two roots do not collide:

- the pid file and `scheduler.json`
- `alloy.db` (runs, events, circuit breaker)
- `workflows.db`, `logs/`, `worktrees/` and per-call job dirs
- `events.jsonl`

These are shared on purpose:

- `~/.alloy/recipes` and `~/.alloy/limits.json` (harness usage, which is
  account-wide)
- the memory write lock, which follows the Beads database

## Seeing lanes

```bash
alloy status [--json]            # scheduler.lane, and a lane per bead; queue positions count per lane
alloy events [--follow]          # lines from a non-main root carry lane=<name>
alloy stats <report>             # header/JSON name the lane of a non-main root
alloy monitor --root A --root B  # one view over both schedulers (or --roots A,B)
alloy monitor --lane client      # only that lane's queue and runs
alloy monitor --once [--json]    # same flags; JSON adds schedulers, lane_filter and a lane per entry
```

The monitor shows every lane by default. A `lane` column appears after `bead`
when the view covers more than `main`:

- a non-main scheduler or bead
- several roots
- a `--lane` filter

A one-lane project sees the table it always had. Queued beads are numbered
within their own lane. The JSON shape changes are listed in
`docs/plans/execution-monitor.md` under "Shape note (lanes)".
