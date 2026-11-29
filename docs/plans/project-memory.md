# Project memory: make Alloy adapt to the repo it works on

Source: operator request, 2026-09-22 (alloy-product-designer skill). Three
threads in one epic, because they share a substrate: `bd remember` memories
as a per-project, Dolt-synced, human-editable key/value store that Alloy
reads at the start of every run and writes to at the end.

## Problem

Every Alloy run starts cold. The context agent rediscovers the repo, the
estimator guesses complexity with no history, the test command is re-derived
per run, and the judge's `next_instructions` and every human resume message
die inside the run's LangGraph checkpoint. Alloy writes plenty *to* beads
(stage, complexity, notes, bug beads) but reads nothing project-wide back.

Separately, the prompts in `tdd_loop.py` interleave static instructions with
task-specific text (the bead brief is the second thing in every prompt), so
the provider-side prompt cache gets almost no prefix reuse across beads, and
adding a memory block naively would make it worse, not better.

## Thread 1 -- read memory into runs

- `BeadsClient` gains `memories()`, `remember(key, content)`, `forget(key)`
  over `bd memories --json`, `bd remember --key`, `bd forget`. An older `bd`
  without these commands yields an empty memory set, never an error.
- A `ProjectMemory` model normalises the raw dict: namespace (`alloy:` keys
  are Alloy-owned, everything else is human-owned), provenance trailer
  `[alloy run=<id> bead=<id> at=<YYYY-MM-DD>]` parsed off Alloy-written
  content, caps on item count and total bytes (defaults 12 items / 4000
  chars, from config), and a **deterministic** rendering: sorted by key,
  fixed format, no timestamps, so the rendered block is byte-identical
  between runs while the memory set is unchanged.
- Memory is read once per run, at run start, and stored in graph state so a
  resumed run and every iteration inside a run see the same snapshot.
- The context, estimate, tests, implement and judge prompts and the consilium
  evidence packet all receive the block. Bead design notes outrank memory;
  the prompts say so.
- The context role is asked to flag memories the repository contradicts
  (`memory_contradictions` in `CONTEXT_SCHEMA`). Contradictions never mutate
  the disputed memory; they are recorded as `alloy:review:contradiction:<key>`
  for the reviewer (Thread 3) and as a note on the bead.
- Memory informs, guard decides. Nothing read from memory can change a limit
  or let the loop continue. This invariant is tested.

## Thread 2 -- write memory from runs

- **Check hints.** (Re-scoped after `docs/plans/dynamic-verification.md`
  removed the single test command.) After a run finishes DONE, Alloy writes
  `alloy:check-hints`: the distinct runnable check commands the verifier used,
  as `<kind>: <command>` lines. The next run's verifier sees them under
  "Hints from the repository" ahead of the context role's hints and
  autodetection; the verifier still decides what to run. Unrunnable commands
  (exit 127, timeout) are never written.
- **Lesson harvest at finish.** A new read-only `harvest` role (default:
  claude, sonnet) sees the run's evidence packet, attempt history, human
  notes and the existing `alloy:lesson:*` keys and answers a structured
  `{lesson, key, confidence, scope}`. Write only when `scope == "repo"` and
  `confidence >= memory.harvest_min_confidence` (default 0.7), only for runs
  that finished DONE or FAILED after >= 2 iterations, and prefer updating an
  existing key over creating one. Failure of the role writes nothing.
- **Human guidance.** `alloy resume -m "..." --remember [KEY]` stores the
  message as `alloy:human:<bead-id>` (or KEY); with or without the flag the
  message reaches the harvest role as evidence.
- **Complexity calibration.** One key, `alloy:calibration`, holds a compact
  aggregate per level: runs, mean iterations, mean agent calls, overruns
  (limit hit). Finish updates it; the estimate prompt renders it as one line.
- **Regression awareness.** When a remediation bead is not merged
  (`engine.py` unmerged-remediation path) Alloy writes
  `alloy:regression:<top-level-path>`; the consilium evidence packet lists
  regression memories whose path prefix matches a relevant file.
- **Default recipe.** If a READY bead has no `alloy_recipe` and the scheduler
  has no `--recipe`, `alloy:default:recipe` supplies one. Limits are never
  read from memory.

## Thread 3 -- prompt stability for cache reuse

Provider caches match on exact prefix. Every prompt is therefore assembled by
one function, `alloy/prompts.py::assemble`, from five ordered layers:

1. **static**  -- role instructions, rules, `BUG_PROTOCOL`, structured-output
   schema instructions. Identical for every run of that role, ever.
2. **project** -- rendered project memory. Identical across runs while the
   memory set is unchanged.
3. **run**     -- repository context packet, check hints. Identical
   across iterations inside one run.
4. **task**    -- bead brief and acceptance criteria.
5. **volatile**-- test results, attempt history, diff, this iteration's
   instructions, budget line. Always last.

Rules the layer builder enforces: no run ids, timestamps, worktree paths,
iteration counters or clock values above the volatile layer; `_render_*`
helpers are pure functions of their input; the runner puts schema
instructions in the static layer instead of appending them to the tail.
Golden files under `tests/golden/prompts/` pin the exact layout of every
role's prompt so an accidental reordering fails CI. The agent-call ledger
records `prefix_hash` (sha256 over layers 1-3) next to the existing
`prompt_hash`, and `alloy logs` shows it, so cache stability across
iterations and across runs is measurable, not assumed.

## Thread 4 -- review facility and instruction-file embedding

- `alloy memory list [--json]` shows key, owner, provenance, age, flags.
- `alloy memory review` builds a plan: a deterministic hygiene pass (expired
  Alloy-owned memories past `memory.ttl_days`, contradiction flags whose
  subject key is gone, byte-identical duplicates) plus a read-only
  `memory_reviewer` role that sees every memory, the contradiction flags,
  the current embedded block and a repo tree summary and returns, per key,
  `keep | update | forget | embed` with a reason and optional new content.
  Without `--apply` it prints the plan and writes nothing.
- `--apply`: verdicts on Alloy-owned keys are applied. Verdicts that would
  forget or rewrite a **human-owned** key are never auto-applied; they are
  recorded as `alloy:review:proposal:<key>` and one bead labelled
  `alloy-memory-review` is created for a human. `alloy:meta:last-review`
  and `alloy:meta:embed` (sorted list of keys marked `embed`) are updated
  only when the review completed: the reviewer answered and every embeddable
  key got a hygiene item or a verdict. Otherwise both stay as they were (the
  date keeps meaning "last completed review") and only per-key verdicts are
  applied. Every apply records `alloy:meta:review-attempt` (JSON: `date`,
  `completed`, and for an incomplete one `reason` and `unreviewed`).
- `alloy memory embed` renders the `alloy:meta:embed` set into a managed
  block between `<!-- alloy:memory:begin -->` and `<!-- alloy:memory:end -->`
  in every file in `memory.instruction_files` (default: `AGENTS.md`, and
  `CLAUDE.md` when it exists). Deterministic ordering, idempotent, appends
  the block when the markers are absent, replaces only the block when they
  are present, never commits. The block header carries `reviewed: <date>` and
  `review due: <date>`.
- The scheduler runs review (apply, Alloy-owned only) followed by embed when
  `alloy:meta:last-review` is older than `memory.review_every_days` (default
  7) or more than `memory.review_every_runs` (default 20) runs finished since,
  at most once per day, never while a run is active. Embed is skipped with a
  logged reason and a note when the instruction file has uncommitted changes.
  After an incomplete review the scheduler skips embed and keeps the
  finished-run counter and `alloy:meta:embed-stale`.
- The embedded block itself is reviewed: at run start Alloy compares the
  block in the worktree against the current embed set and the `reviewed`
  date; a mismatch or a block older than twice the review interval sets
  `alloy:meta:embed-stale` which makes the next review due immediately. The
  reviewer receives the block text, so hand edits inside the markers are
  reviewed too before being regenerated.

## Configuration

A `memory:` block in the recipe YAML, parsed like `VerifySpec`:

```yaml
memory:
  enabled: true
  max_items: 12
  max_chars: 4000
  ttl_days: 90
  harvest_min_confidence: 0.7
  review_every_days: 7
  review_every_runs: 20
  instruction_files: [AGENTS.md, CLAUDE.md]
  # memory-lifecycle switches (docs/plans/memory-lifecycle.md); all off by default
  retrieval: {enabled: false, k: 3, max_chars: 2400, min_score: 0.2}
  holdout_percent: 0          # 0..100
  harvest_write_guard: false
  review_batching: false
  quarantine: false
  lesson_metadata: false
  harvest_bounded: false
roles:
  harvest:         {runner: claude, model: sonnet}
  memory_reviewer: {runner: claude, model: sonnet}
```

The lifecycle knobs are validated strictly: booleans must be YAML booleans,
`retrieval.k` is an integer 1..10, `retrieval.max_chars` an integer 200..8000,
`retrieval.min_score` a finite number 0..1, and `holdout_percent` an integer
0..100. Of them only `quarantine`, `lesson_metadata`, `review_batching`,
`harvest_write_guard`, `harvest_bounded`, `retrieval` and `holdout_percent`
change behaviour so far.

`review_batching: true` (memory-lifecycle P1.1) makes the review see the
whole store. Instead of one prompt clipped to 12,000 characters, every
reviewable entry that hygiene has not decided goes whole to the
`memory_reviewer` in batches of about 24 KB (context sections clipped to
3 KB each; an entry bigger than a batch is sent alone, unclipped), one call
per batch; a verdict counts only for a key of its own batch. Per-entry
coverage is kept in `alloy:meta:review-coverage` (versioned JSON, v1: key ->
digest of the body and contradiction flag last reviewed, the verdict, the
date): the next review re-sends only entries whose digest changed, the
others keep their recorded verdict, and an unchanged entry recorded as
`embed` stays in the embed set (subject to `quarantine`). A review with
nothing changed completes without a reviewer call. A failed batch or a
missing verdict leaves those keys unreviewed: the review is incomplete
(embed set and `alloy:meta:last-review` unchanged) and the retry re-sends
just them. Token-Jaccard near-duplicate clusters (>= 0.8) are listed in
the batch prompt and in `alloy memory review --json` (`duplicates`) as
advice; they are never forgotten automatically. The coverage key is never
rendered, embedded or shown to the reviewer, which cannot forget it. Off,
the review prompt and writes are as before.

The scheduler logs why each tick did not run maintenance (`memory
maintenance skipped: <reason>` -- run active, already ran today, memory
disabled, memory unreadable, or not due with the last review's age and the
run count): at INFO when the reason changes, at DEBUG when it repeats.

`lesson_metadata: true` (memory-lifecycle P2.1) asks the harvest role to
classify each repo lesson: `kind` (`convention`, `pitfall`, `check`,
`process`, `unknown`), `paths` (up to 8 repository-relative globs, at most
200 characters each, no absolute paths or `..`), `roles` (worker roles) and
`enforceable`. Alloy validates the answer (invalid values are dropped or read
`unknown`) and records it, after the lesson body, in the sidecar
`alloy:meta:lessons`: versioned JSON (v1) keyed by lesson key with the
`body_version` (content hash) of the body it describes, at most 64 KiB (over
the bound the oldest `unknown`-kind entries go first, then the oldest of the
rest). The provenance trailer is unchanged. The sidecar is written only by
`alloy.memory_meta.update_lesson_meta` (read, compare, write, verify, three
attempts); it is never rendered, listed or embedded, the review does not see
it and cannot forget or rewrite it, and an applied review re-records an
updated lesson's entry for its new body and drops a forgotten lesson's
entry. A lesson without an entry, or whose entry was recorded for another
body (a crash between the two writes, a hand edit), reads as `kind=unknown`.
Off, the harvest prompt, its schema and its writes are as before.

`harvest_write_guard: true` (memory-lifecycle P1.2) makes every harvest
write compare-before-write. Right before writing, Alloy reads the stored
lesson. A new key is written if it is still absent. An existing key is
written only if the harvest agent was shown its body at run start (not
omitted or quarantined), that body still equals the stored body, and the new
lesson keeps the stored text verbatim and adds to it. The write is then read
back. Otherwise -- the body was not shown, changed or was removed since the
run started, the lesson rewrites the stored text, or a concurrent write won
the race -- nothing is overwritten: the lesson is stored as
`alloy:review:proposal:<key>` (JSON: `action` `update`, `reason`,
`new_content`, `source` `harvest`, `run`, `bead`) for the memory review or
a human, and no lesson metadata is recorded. No text-similarity test waives
this, so a negated or reworded lesson is never applied automatically. The
harvest prompt gets one paragraph saying so. Off, the prompt and writes are
as before.

`harvest_bounded: true` (memory-lifecycle P1.3) bounds the harvest input.
At run start Alloy picks, with the retrieval selector (scored against the
bead's own text and the paths it names; metadata roles do not filter), at
most 8 lessons and records their keys in graph state
(`memory_harvest_keys`). The harvest prompt then lists every recorded lesson
key under `## Recorded lesson keys` and only those 8 bodies under
`## Relevant existing lessons`, plus one paragraph saying a lesson whose
text is not shown must not be refined. A lesson not shown counts as not seen
by `harvest_write_guard`, so a write to it becomes a proposal. It does not
depend on `retrieval.enabled` or the holdout arm. A run or checkpoint
without the recorded selection gets the legacy prompt with every body. Off,
the prompt is as before.

`holdout_percent: N` (memory-lifecycle P2.4) holds N% of beads out of
`retrieval` as the control arm. A bead's arm is a fixed, versioned hash of its
id (version 1: the first 8 bytes of `sha256("alloy-memory-holdout:v1:<bead
id>")`, big-endian, modulo 100; below N is `holdout`, else `treated`), so
raising N only moves beads into the holdout. It is assigned once when a run
starts with retrieval on and written to the run's `arm` column; from then on
the row wins over the hash: a resume keeps it, and a reroute or a remediation
child inherits it, whatever N says by then. A run that already stored a
retrieval selection stays `treated`. The arm is resolved before the memory
block is rendered: the holdout arm gets exactly the legacy memory block (as
with every switch off, `quarantine` included) and no `## Retrieved lessons`
block. With N 0, or retrieval off, no arm is assigned (`unknown`). A run the
engine adopts or resumes without a recorded selection (one started before
retrieval, even with no checkpoint yet) never selects: it gets a persisted
legacy marker, no block and no new arm. Each `agent_calls` row of a role that
carries the retrieved block records its keys (`retrieved_keys`); other rows,
and every row with retrieval off, record NULL (unknown).

Manager and worker memory are separate (memory-lifecycle E2). Lessons whose
metadata says `kind: process` (how Alloy or the operator works) and every
`alloy:operator:*` key are the manager's memory: `retrieval` never offers
them to a worker role (the harvest input, which may refine any lesson, still
sees process lessons), and `alloy manager brief --memory` lists them under
`Manager memory`, one line each (provenance stripped, at most 20), read with
`bd memories` from the repository. Without `--memory` (the default, and the
installed SessionStart hook) the brief reads no Beads memory, as before. The pinned block is unchanged: with
`retrieval` off every prompt is as before.

`alloy memory stats [--since T] [--json]` (memory-lifecycle P2.3) reads the
call ledger: per lesson key, `calls` (logical calls whose prompt carried it;
fallbacks and resume replays of one call count once) and `beads` (distinct
beads); lessons still in the store with no exposure show 0, keys gone from
the store are marked `(gone)`. Per arm (`treated`, `holdout`, `unknown`) it
counts finished (`done`/`failed`) top-level runs: `first_pass` (done in at
most one iteration) and its rate, mean iterations, and mean check minutes
(checks that ran, from the run's last checkpoint; `check_minutes_runs` says
how many runs had one). `alloy memory promote-candidates [--json]` (P2.5)
lists lessons still in the store with `enforceable: true` shown in at least 3
distinct beads, with paths and a mechanism suggested from the kind (`check`:
a pinned check hint or landing-gate check; `convention`: a lint rule;
`pitfall`: a regression test). Both are reports: they write nothing to bd or
the store.

`quarantine: true` is the approval boundary (memory-lifecycle E1). Generated
memory (alloy-owned keys an agent wrote: lessons, `alloy:check-hints`,
regression areas; not `alloy:human:*`) whose text has a URL, a
credential-like string or override wording ("ignore previous instructions",
"skip the landing gate", "raise the limits", ...) is quarantined: left out of
the prompt block, the verifier's hints and the harvest input, kept in bd and
flagged `quarantined` with its reason by `alloy memory list --recipe <r>`.
Lessons are not pinned into the block at all. Alloy-owned bodies that do
render are a quoted data block (`> ` lines, with HTML comments, code fences
and leading `#` escaped). An `embed` verdict on generated memory becomes an
`alloy:review:proposal:<key>` on the memory-review bead; it reaches an
instruction file only after a human copies it into a human-owned key.
Acceptance still gets no memory block, and memory never changes limits,
landing-gate checks or guard decisions. Off, every prompt and file is as
before.

## Memory tiers

What Alloy remembers sits in four tiers (memory-lifecycle E3). Each tier is
a store that already exists; there is no new store.

- **Working**: one run's state. The LangGraph checkpoint (graph state,
  including the run-start memory snapshot, `memory_harvest_keys` and the
  retrieval selection) and the `memory_retrievals` row written before the
  first agent call. It lives as long as the run and its resumes.
- **Episodic**: what happened. The Alloy store (`runs` with the holdout
  `arm`, `agent_calls` with `retrieved_keys`, `landing_operations`),
  `events.jsonl`, the manager's `manager-decisions.jsonl` and the check
  logs. Read by `alloy logs`, `alloy manager candidates` (decisions, and its
  `Attention signatures` table) and `alloy memory stats`; never copied into
  lessons.
- **Semantic**: what is true about the repository. Beads memories: human
  keys, `alloy:lesson:*`, `alloy:check-hints`, `alloy:calibration`,
  `alloy:regression:*`, with lesson metadata in `alloy:meta:lessons`. Read
  into prompts as the pinned block and, with `retrieval` on, the
  `## Retrieved lessons` block.
- **Procedural**: how work is done, enforced or always shown. Instruction
  files (`AGENTS.md`, `CLAUDE.md` and their embedded block), the skills,
  recipe checks and the landing gate, and the repository's own tests and
  lint rules.

A harvested lesson moves through candidate -> active -> promoted | retired.
The state is where the lesson lives, not a stored field. Apart from harvest
writes and review verdicts, a human makes every move; Alloy has no automatic
lifecycle transition (hit-based TTL is deferred).

- `candidate`: proposed, not in use. A harvest that may not overwrite a
  lesson (`harvest_write_guard`) or an `embed` verdict on generated memory
  (`quarantine`) becomes an `alloy:review:proposal:<key>` for the review or
  a human; a quarantined lesson stays in bd but reaches no prompt.
- `active`: an `alloy:lesson:*` key in the store that is not quarantined.
  It feeds harvest and the review, and worker prompts through `retrieval`
  (never `kind: process` lessons, which are manager memory and appear in
  `alloy manager brief --memory`).
- `promoted`: moved up to the procedural tier. `alloy memory
  promote-candidates` lists enforceable lessons shown in at least 3 distinct
  beads with a suggested mechanism (test, lint rule, check); a human writes
  that mechanism, or copies the lesson into a human-owned key to embed, then
  retires the lesson.
- `retired`: gone from the store, by a review `forget` verdict, `ttl_days`
  hygiene or `bd forget`. `alloy memory stats` still shows its exposure,
  marked `(gone)`.

## Non-goals

- Memory never changes limits, never bypasses `guard`, never commits.
- No cross-repo memory: the store is the project's own Dolt DB.
- No embedding of Alloy-owned volatile keys (`alloy:meta:*`,
  `alloy:review:*`, `alloy:calibration`) into instruction files.

## Cost

One `bd memories --json` per run (~0.2 s). One `bd remember` at finish, one
after the first parsed verify. Review runs at most daily.
