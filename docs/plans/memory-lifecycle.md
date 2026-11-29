# Memory lifecycle: make accumulated lessons work for the agents

Status: rev 3 (2026-11-28, adds section 8 from Astra round 2; round 2 verdict was REJECT with 8 PARTLY and implementation gaps, folded in below). Rev 1 was rejected by Astra (15 findings, all but the tooling note
verified or accepted); this revision restructures the work. Owner approved the whole plan;
items deferred below are deferred on Astra's evidence and listed with their trigger to return.

Related earlier work, not repeated here: `docs/plans/project-memory.md` (threads 1-4),
`docs/plans/manager-memory.md`. Open beads this plan reconciles with (do not duplicate):
`alloy-jda` (review with a failed reviewer empties embedded lessons: IN scope, phase 1),
`alloy-31o` (proposal review: unchanged, human), `alloy-mof.9` (recurring lessons -> invariant
beads, memory pruning: stays manual; this plan feeds it with data, it does not implement it).

## 1. Problem, with numbers (re-verified 2026-11-28)

Tentura store: 183 renderable keys (29 human, 150 `alloy:lesson:*`, 4 other `alloy:*`) plus 3
never rendered (`alloy:calibration`, `alloy:meta:embed`, `alloy:meta:last-review`).

Verified mechanisms (file refs are to src/alloy):
1. `ProjectMemory.selected()` sorts `(cap_group, key)`, cuts to `max_items` (12), stops at the
   first entry over `max_chars` (4800). Today: 12 human keys render; 17 human rules and all
   lessons are outside. The block goes to every role except `acceptance`
   (`role_prompts.py` acceptance prompt is assembled without the project layer).
2. Lessons are read by `harvest_prompt` (all 150 bodies, ~228k chars, unranked) and by the
   review; they reach worker roles only when selection capacity allows, which is never today.
3. `memory_pinned_checks` reads the exact key `check-hints`; it does not exist. The 22
   `check-hints-*` keys are ordinary block entries.
4. `format_check_hints` (`models.py`, capped at 8, deduplicated) records every runnable check,
   landing-gate suites included, so `*-affected` / `server-unit` are offered to the verifier.
5. Harvest writes with `bd remember`, which replaces the body of an existing key; the write
   uses the run-start snapshot (`workflow_nodes.py` harvest write path). One key already holds
   an unrelated body.
6. Review: `memory_review_prompt` clips to 12,000 chars; maintenance is applied between runs;
   the last review was 2026-11-17 (cause not established: do not assume starvation until
   measured, see 3.1 P0). When the reviewer fails the embed set is rebuilt from `embed`
   verdicts only and ends empty (`alloy-jda`).
7. No exposure or outcome data exists for lessons.
8. `reconcile._cancel_run` books a run of a bead that was hand-landed as CANCELLED with no
   decision record; `candidates()` (`manager_memory.py`) groups decisions only. 
   `needs-human:max_wall_time` occurred 69 times (8 since 2026-11-20).

Measurements (dated; causal reading is a hypothesis): 1,089 harvest calls, 95% scope `repo`;
~384 writes over 319 keys, 169 gone; prompt `prefix_hash` per role: implement 10 distinct over
461 calls, tests 7/500, judge 3/243 (hash also depends on repository context, so it is not a
clean cache metric).

## 2. Principles

- Retrieve by relevance and scope; never dump the store.
- Pinned layer unchanged when the feature is off (byte-identical legacy path); retrieved text
  only in the task layer.
- Generated content is never pinned or embedded without human approval; suspicious entries are
  quarantined, never silently rewritten.
- Memory never changes limits, acceptance, required checks or gate decisions (existing tested
  rule, `tests/test_memory_injection.py`).
- Every behaviour change that alters prompts or writes has its own recipe knob; pure
  bug fixes and reports do not.
- Measure with a fixed holdout, but treat <30 beads as a smoke test, not proof.
- Schema changes are additive and versioned; historical rows read as "unknown".

## 3. Work breakdown

### Phase 0: safe fixes and visibility (first delivery)

P0.1 `alloy-jda`: when the reviewer fails or returns no verdict for an entry, the embed set is
left unchanged, and the review is not marked complete (distinguish "attempted" from
"completed" in `alloy:meta:last-review`). Tests: failed reviewer, missing verdict for one
entry, failure in the last batch, oversized entry; AGENTS.md/CLAUDE.md block untouched.
P0.2 Gate-origin filter for learned hints: record, per executed check, whether it ran as a loop
check or as a landing-gate check; `format_check_hints` ignores gate-origin results (not string
matching of commands). Test with wrapper/whitespace variants; landing gate still executes.
P0.3 Explicit hand landing: `alloy manager land <bead> --why "<text>" [--commit <sha>]`
(commit defaults to the newest commit whose message names the bead and that is on the current
branch, and must be given if none or several). It validates the bead has a run in a
needs-human/stalled/failed state or is open/in-progress, then in one transaction: writes the
decision record `action=hand-land` with the signature of the bead's last attention event,
emits one `hand-landed` terminal event (mapped to `landed` in the outcome table), closes the
bead and reconciles. `reconcile._cancel_run` checks for an existing land record and does not
book `cancelled` then. Idempotent (a second call is a no-op); a crash between steps is
recovered by the next `alloy reconcile`. No inference from `bd close` or commit-message grep.
P0.4 Candidates report events: `alloy manager candidates` gets a second table of attention
signatures (count, distinct beads, latest reason), reported separately from decision outcomes
so landing-rate semantics do not change.
P0.5 Config schema: `MemorySpec.parse` validates new nested keys (booleans, finite scores,
positive bounded caps, `holdout_percent` 0..100, siblings under `memory:` consistently);
old recipes parse unchanged. Tests for malformed and old configs. This lands before any
recipe generated with new keys.

### Phase 1: write side and review

P1.1 Review sees the store: byte-budget whole entries per batch (reserve space for the
prompt), track coverage per entry, preserve embeddings of unreviewed entries, only entries
changed since their last review are re-sent; near-duplicate (token Jaccard) clusters are
reported to the reviewer as advisory input, never routed to automatic `forget`.
Maintenance stays idle-only (`project-memory.md` design). First investigate and measure why
the last review did not run before changing the guard (log the skip reason per tick).
P1.2 Harvest write safety: a write to an existing key is applied only if (a) the body the
agent saw equals the stored body at write time (version check) and (b) the agent was shown
that body; otherwise the lesson is stored as an `alloy:review:proposal:<key>` for human or
review handling. No `supersedes` waiver, no overlap heuristic. Test: negation change,
unrelated overlap, omitted target body, concurrent update.
P1.3 Harvest input bounded: key list plus the top-k (k=8) lessons by the P2.1 selector
instead of all bodies; until P2.1 exists, a plain recency cap.

### Phase 2: retrieval, exposure, holdout

P2.1 Metadata sidecar: lifecycle metadata (`kind`, `paths`, `roles`, `enforceable`, exposure
counters) lives in one excluded key `alloy:meta:lessons` (versioned JSON, v1), keyed by lesson
key. The legacy provenance trailer is not changed (no reader/writer skew). Defaults for
lessons without metadata (`kind=unknown`). Round-trip through review/update/export tested.
P2.2 Retrieval: `ProjectMemory.retrieve(brief, paths, role, k, max_chars, min_score)` over a
single immutable snapshot taken at run start; selection happens once per run per role at
`initial_state` (no iteration-2 reselection); the checkpoint stores selected keys, bodies,
versions and the settings used, with defaults for old checkpoints; both the tdd and fast-track
graphs read it. Rendered in the task layer as a quoted data block (E1). Disabled = legacy path,
byte-identical. Enabled mode documents the transition. Knob `memory.retrieval`.
P2.3 Exposure log: additive DB migration; per agent call the retrieved keys; arm column
(`holdout|treated|unknown`); historical rows `unknown`. Exposure kinds: call exposure and
distinct-bead exposure. Reuse evidence is out of scope (deferred). `alloy memory stats`
prints both.
P2.4 Holdout: `memory.holdout_percent`, fixed versioned hash of bead id, assignment persisted
on the run row and kept across reroutes/resumes; the evaluation corpus is frozen while a
measurement window runs and no lesson is promoted or embedded during it. Replay of retrieval
over past runs is documented as relevance inspection only (the corpus is today's).
P2.5 Promotion report: `alloy memory promote-candidates` (report only): lessons exposed in
>=3 distinct beads or in clusters of >=3 with `enforceable=true`, with the suggested
mechanism. Feeds `alloy-mof.9`; files nothing.

### Phase 3: safety and separation

E1 Approval boundary: generated content (alloy-owned) reaches an instruction file (embed) or
the pinned layer only through the existing human proposal path; the `embed` verdict for
alloy-owned keys becomes a proposal. Suspicious text (URLs, credentials, override wording) is
quarantined (excluded from rendering, listed in `alloy memory list`), not rewritten. Delimiters
in lesson text are escaped in the quoted block. Tests: a malicious memory cannot change
acceptance, required checks, limits or gate decisions; acceptance still gets no memory block.
E2 Separation: lessons with `kind=process` and `alloy:operator:*` are excluded from worker
retrieval and shown in `alloy manager brief`. Test that exclusion actually applies.
E3 Tiers documented in `project-memory.md` (working, episodic, semantic, procedural) with the
lesson lifecycle candidate -> active -> promoted | retired. No new store.

### Tentura configuration (after P0.1/P0.2/P0.5 are live)

T1 Classify the 22 `check-hints-*` keys: loop-appropriate runnable commands (targeted only;
no landing-only suites) go into the pinned key `check-hints`; prose folds into at most 8 human
keys of 300-500 chars; keys every role must see keep the `0-` prefix; `bd forget` the stale DI
lesson. Verify with `ProjectMemory.selected()`.
T2 `gen_recipes.py`: `memory.harvest_min_confidence: 0.85` (validated by P0.5), regenerate
recipes, `load_recipe` validates. After P1.1: one manual `alloy memory review`.
T3 After P2 is validated offline: enable `memory.retrieval` with `holdout_percent: 20`.

## 4. Deferred, with the reason and the trigger to return

- Automatic `alloy manager promote` artifact writer (B3): needs P0.3/P0.4 data first; return
  after 3 recurring signatures show the report is not enough.
- Concurrent maintenance during runs: needs version-checked writes and scheduler/CLI
  coordination; return only if P1.1's skip log shows starvation.
- Hit-based TTL and automatic lifecycle transitions: need P2.3 data and a defined recurrence
  window; return after the first measurement window.
- Automatic fuzzy deletion of near-duplicates: never; advisory only.
- Reuse evidence (did the agent apply the lesson): no reliable signal yet.

## 5. Order, restart and observation

1. P0.1-P0.5 with tests; then P1; then P2; then P3; T1/T2 after P0, T3 last.
2. Alloy code is not hot-reloaded. Before a phase takes effect in Tentura: `alloy stop`
   (graceful) in a gap between beads, wait for "stopped" and no `alloy run` in `ps`, run the
   Alloy suite with the alloy.slice limits, restart via `scripts/alloy-startup start`
   (also restart any scheduler running on the Alloy repo itself), verify `alloy status`.
3. Observation window: >=10 beads as a smoke test, then continue to >=30 for any claim.
   Track: check minutes per run and landing-gate returns (from `agent_calls`/check logs),
   `needs-human:max_wall_time` per 10 runs, `analyze-baseline` / `transaction-inventory`
   mentions in judge/verifier/triage output, retrieval hit sizes, harvest writes and
   proposals per week, review completion, store size, cache usage (prompt token/cache fields
   in `usage_json`, not `prefix_hash` counts).
4. Manager promises p1 and p4 stay open until the window is read.

## 6. Verification

Unit tests per item next to the code. Specific: legacy render byte-identical with every new
knob off; provenance trailer old/new parse; old DB opens and migrates; old checkpoint resumes
under both graphs; reconcile of a hand-landed bead emits exactly one terminal event; review
failure leaves embeds; harvest conflict becomes a proposal; holdout assignment stable across
reroute; config parse of malformed/old recipes. Full Alloy suite with the alloy.slice limits
(`systemd-run --user --scope --slice=alloy.slice nice -n 19 chrt --idle 0 ionice -c 3`), run
only when no bead is running or targeted. `tests/test_docs.py` stays green; the skill,
AGENTS.md and CLAUDE.md are updated for each new command.

## 7. Non-goals

Embeddings or a vector store; automatic filing of beads from lessons; changing limits or
acceptance from memory; moving episodic data into lessons; Cursor-specific work; Tentura
product code.

## 8. Implementation contracts and order (rev 3, from Astra round 2)

Order change: E1 (approval boundary, quarantine) lands before P1.1 (expanded review) and
before any embed of generated content; E2 (process/operator separation) lands before
retrieval is enabled. P1.3 depends on P2.2's selector, not P2.1; until then it is a plain
recency cap. All of retrieval, exposure, holdout and safety may land disabled, but every one
must be ready before Tentura item T3.

Must land in one change each: (a) P0.1 completion semantics + compatible readers +
scheduler/embed handling; (b) P0.2 origin model + execution/cache/checkpoint propagation +
hint filtering; (c) P0.3 durable operation + outbox/recovery + run transition + event
deduplication + outcome/promise consumers; (d) P2.1 metadata schema + protected readers/writers
+ conflict recovery; (e) P2.2 both graph/state contracts + resume; P2.3 migration + writers.

P0.1: keep `alloy:meta:last-review` an ISO date meaning "last COMPLETED review" (current
reader accepts only that); record attempts in a separate excluded key
`alloy:meta:review-attempt`. Scheduler counters and the embed step respect failure.
P0.2: add `CheckResult.origin` (`loop|gate|unknown`, default `unknown` for old records),
set in `verify.run_check`'s caller, preserved through the runtime cache (a cached result keeps
its execution origin; current use is separate), serialized in checkpoints. Learned hints
(`format_check_hints`) accept `loop` origin only. Tests: gate->loop and loop->gate cache hits,
old record without origin.
P0.3: a durable `landing_operation` row (operation id = bead id + sha) in the Alloy store,
state machine `started -> decided -> closed -> reconciled`; each step idempotent; recovery
scans unfinished operations at startup and in `alloy reconcile` even after the bead is
closed. Completed-operation identity is checked before eligibility validation; a retry with a
different sha is refused with the recorded sha shown; live run owners are rejected. The run
transitions to `done` through the existing path (single terminal event; no second `done`),
`hand-landed` is an outcome alias projected from the operation and deduplicated in the events
file and decision journal; `hand-landed` is added to promise handling
(`manager_memory.py` terminal set). The Beads status change goes through the existing outbox.
P2.1: sidecar `alloy:meta:lessons` v1 JSON, bounded (<= 64 KiB, below the 128 KiB argument
limit; over the bound the oldest `unknown`-kind entries are dropped); no exposure counters
(derived from the call ledger); protected from review rewriting (excluded from the review
input and from `apply` forgets/overwrites); written only through one function doing
read-compare-write with a retry and a recorded body-version; partial body/sidecar writes
recover by treating missing metadata as `kind=unknown`. Metadata is produced by harvest
(`kind`, `paths`, `roles`, `enforceable`) and validated (enums, glob length caps).
P2.2: the initial selection is persisted durably before dispatch (store row keyed by run id);
a run without it, or a checkpoint without the new fields, is `legacy/no-retrieval` and never
reads live memory; `paths` at initialization come from the bead brief only (no diff paths).
P2.3: extend `MIGRATIONS` and the explicit agent_calls insert; nullable columns
(`retrieved_keys`, `arm`), `NULL` = unknown; stable attempt identity per call so fallback and
resume replays are not double counted; the run arm is inherited on reroute.
Holdout: the control arm gets exactly the legacy memory block (pinned layer as today) and no
retrieved block; cross-arm interference through shared code changes is acknowledged and
analysed at the bead level.
Switches: `memory.retrieval.enabled`, `memory.holdout_percent`, `memory.harvest_write_guard`
(P1.2), `memory.review_batching` (P1.1), `memory.quarantine` (E1); P0 items are bug fixes or
reports without switches. Section 2's "every behaviour change has a switch" is read that way.
Harvest conflict (P1.2): the stored-body check is compare-before-write; a lost race becomes a
proposal. A contradictory replacement is always a proposal for the review role (never an
automatic overwrite).

Memory write lock (review rounds 4-5). The guarded harvest write (`memory.harvest_write_guard`),
the `alloy:meta:lessons` sidecar writer and an applied review take one `flock`
(`alloy.memory_lock`). Its identity is the Beads database `bd context --json` names, not the
checkout: `<beads dir>/alloy-memory-write.lock` for an embedded database (bd's own
`.beads/.gitignore` ignores `*.lock`; nothing is added to the checkout), a file under the
user's `~/.alloy/locks` (home from the password database, never `$XDG_RUNTIME_DIR`, `$TMPDIR`
or `$HOME`) keyed by project id and database name for a server database, and
`<repo>/.alloy/locks/memory-write.lock` only when bd definitely names no database (no bd
binary, "no .beads directory found"). A discovery that errors or times out is retried, then
raises `MemoryLockUnavailable`; it is never cached and never falls back to another lock. The
guarded harvest write then skips its write and stores the lesson as a proposal. Acquisition
gives up after 120 s with `MemoryLockTimeout` (a `MemoryLockUnavailable`), so a suspended
holder cannot block writers forever. An applied review takes the lock only when a knob whose
writers share it is on (`review_batching`, `harvest_write_guard`, `quarantine`,
`lesson_metadata`); with every knob off it writes exactly as before, with no lock lookup and
no lock file, and the rebase of an existing `alloy:meta:lessons` sidecar also runs without
the lock (compare-before-write kept).
Legacy runs (P2.2), precisely: with `memory.retrieval.enabled`, the legacy check (a persisted
legacy marker, or a recovered run without a selection, which gets the marker) comes before
any memory read in both graphs' `initial_state`; such a run renders no memory block at all.
The check fails closed: a store lookup that still fails after three tries counts as legacy
(no memory read, no block). A holdout (control-arm) run, which persists no selection by
design, is not legacy for this check: on every start, a checkpointless recovery included, it
reads memory and gets the legacy block. With retrieval off every run reads the run-start
snapshot as before.
Exposure (P2.3): a call records the lesson keys its session actually holds. A cold call holds
its own task layer's keys; an implementer or verifier branched from (or resumed into) the
tests session is sent a prompt without a task layer and holds the tests role's keys, which
the `tests_session` record carries; a session record without them is unknown (`NULL`).
Hand landing (P0.3) fencing: a `status`/`close` outbox row puts the assignee seen at its
ownership read into the same `bd update` CAS as the status, and a takeover claim (bead
already `implementing`) stamps `alloy:<run>` as the assignee in its claim CAS, so a takeover
after that read makes the close lose. Ordinary claims leave the assignee alone. The close is that single CAS and nothing else:
it never moves the bead through an intermediate status, so it never puts a bead back to an
earlier status after another writer's update. Only a foreign *close* racing the stale
landing is tested (`test_a_foreign_close_is_never_lost`); other terminal updates are not
claimed safe (see Known limitations). A bead assigned to anyone but Alloy (an assignee other
than none or an `alloy:<run>` stamp) is refused by `alloy manager land` with an error naming
the assignee, unless `--allow-assigned <assignee>` names that assignee exactly; a mismatch is
refused too. Every landing outbox row carries the allowed name, and delivery checks it against
the assignee its ownership read saw, which is the assignee the close CAS asserts, so the check
and the close are one `bd update`. A same-store claim is excluded atomically by the landing/claim
exclusion in Alloy's own store (a started landing refuses the claim, a live claim refuses
the landing). A human reassignment after the read changes the assignee and makes the close
lose. Such a lost close is never consumed (review round 8, cluster H): when the row's fence
or its lost CAS is down to an assignee the landing does not allow, delivery keeps the row
queued and records that assignee on the operation (`blocked_assignee`), so the landing stays
unfinished and claims stay excluded. A plain `alloy manager land` retry refuses with an
error naming the assignee; a retry with `--allow-assigned <that assignee>` (exactly; for an
operation the pre-fix delivery stranded with no queued row, the assignee bd shows) lets the
queued close through or re-queues it. `alloy manager land <bead> --abort --why ...` cancels
any landing short of `reconciled` (refused once bd says closed): its queued rows are dropped,
the run gets back the fields recorded before the landing booked it done (only while it is
still exactly as the landing left it), a delivered stage or note is undone by an
owner-fenced outbox row, a `hand-land-abort` decision is journaled, and the operation becomes
`aborted` under the id `<bead>@<sha>~aborted@<time>`, releasing the claim exclusion and
freeing the id for a later landing. A repeat abort is a no-op. `alloy reconcile` reports a
blocked landing with both commands and never applies it. What stays open is listed under
Known limitations.

### Known limitations

- No storage-level compare-and-set for memories: `bd` has none, so the lock only serializes
  writers that take it. A writer that does not -- a direct `bd remember`/`bd forget` by a
  human or another tool, the legacy unguarded harvest write (`harvest_write_guard` off, the
  default), an Alloy on another machine sharing a server database -- can still land between
  our compare and our write. The read-back after the write catches only a rival that lands
  *after* our write; a rival value overwritten by ours is lost without a trace. This is a
  design limitation of Beads, not something the lock can fix.
- Stale landing close after a foreign takeover: Beads has no claim token, so the close can
  compare-and-set only the status and the assignee. A takeover by a *different* Alloy store
  (another Alloy home, which the landing/claim exclusion cannot see) between the landing's
  ownership read and its close CAS is missed in exactly two cases:
  1. the assignee is empty or Alloy-owned (`alloy:<run>`), and the foreign store's claim
     leaves the status and the assignee identical to what the read saw (for example a reopen
     followed by an ordinary claim, which does not stamp, back to the same status; or a
     foreign Alloy that does not stamp takeovers);
  2. the operator passed `--allow-assigned <human>` for a human-assigned bead: a takeover of
     it keeps the status `implementing` and never overwrites the human assignment. Without
     the flag such a bead is refused, so this case needs the operator to name the assignee
     on purpose.

  In those cases the stale close lands. The foreign run's own later close then finds the
  bead closed (tested). Any other later terminal update from it, such as `failed`, is
  consumed as a CAS conflict and the bead stays wrongly closed (not tested, not prevented).
  Same-store claims are always excluded.
- An abort racing the scheduler's general outbox drain (which does not take the landing's
  finish lock) can lose: a drain that already read the queued close before the abort dropped
  it may still close the bead. The abort then reports that bd closed the bead meanwhile, and
  `alloy reconcile` shows the closed bead's restored run as drift.
- Fix E's park-then-verify close (parking the bead at an intermediate status with an
  `alloy_settle` marker) was replaced by the single CAS in fix F before this branch was merged.
  E-era parked outbox rows never existed outside the `memlife` branch, so no migration handles
  them.

