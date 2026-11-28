# Manager memory

Memory for the supervising agent (usually Claude Code running the
`alloy-manager` skill). Worker memory (`bd remember`, `alloy:lesson:*`,
`alloy memory review`) stays as it is. This plan adds what the manager lacks:
intent that survives restarts and compaction, a journal of its decisions
joined to what happened next, and recall of past decisions at the moment an
event arrives.

Principle: anything that can run without a model runs inside `alloy` or a
Claude Code hook. The model only diagnoses and writes one `--why` line.
Memory informs; the guard decides: nothing remembered authorizes an
owner-only decision (product, security, spend), raises a limit, skips a check
or passes a human gate.

## Pieces

1. **Signature** (`alloy.manager_memory.signature(event)`): a deterministic,
   short label for the shape of an attention event, computed from the event
   record only. `needs-human` reuses `metrics_command.needs_human_cause`.
   `failed` and `stalled` use the event kind, `stage`/`cause` when present,
   and a normalized reason class (exit code, `command not found`, role
   timeout `exit -1`). Bead ids, run ids, paths and numbers never change the
   signature.
2. **Decision journal** `<root>/manager-decisions.jsonl`: one JSON line per
   manager action, appended with a single `O_APPEND` write like
   `events.jsonl`. `alloy resume`, `alloy cancel` and `alloy reroute` append
   a record (`ts`, `id`, `bead`, `run`, `action`, `why`, `guidance`,
   `signature` of the latest attention event for that bead). `--why` is
   optional; a record without it is flagged by `brief` and `snapshot`.
   The signature and timestamp are captured before the action runs (resume
   awaits the whole run, which emits its own events) and the record is
   appended after it.
3. **Outcome** is computed at read time, never written: the first terminal
   event (informational ones skipped) for the same bead after the decision
   maps `done`/`budget-landed` to `landed`, `cancelled` to `cancelled`,
   `failed`/`needs-human`/`stalled` to `failed-again`; another decision for
   the bead first is `superseded`; nothing later is `pending`.

Review (Codex Astra, 2026-11-26) shaped the bead texts: exit codes stay in
signatures, the ledger locks read-modify-write, promise-due is synthesized
before filtering and once per promise, recall only shows decisions older than
the event, hooks pass `--repo "$CLAUDE_PROJECT_DIR"` and an absolute alloy
path. The bead texts are authoritative where they are more precise.
4. **Recall** `alloy events --recall`: under each attention event, an
   indented `↳ seen N× before (sig=<sig>)` line and up to 3 most recent past
   decisions with that signature and their outcomes. With `--json`, a
   `recall` field instead. No match prints nothing extra.
5. **Ledger** `<root>/manager-state.json` via `alloy manager focus`,
   `promise "<text>" [--after <bead>]`, `ask-owner <bead> "<question>"`,
   `done <id>`, `list`.
6. **Promise due**: `alloy events` synthesizes a `promise-due` record right
   after a `done`, `budget-landed` or `cancelled` event for a bead an open
   promise names with `--after`; `--attention` includes `promise-due`.
7. **Brief** `alloy manager brief`: ledger, open promises, owner questions,
   attention events of the last 2 h with recall, decisions without `--why`
   in the last 24 h, latest pre-compact snapshot, the manager's own memory
   (`kind: process` lessons and `alloy:operator:*` keys, which worker
   retrieval never offers; `project-memory.md`), and the watches to re-arm
   (the Monitor command and the two cron schedules). Bounded output; exit 0
   and print nothing when there is no `.alloy` root.
8. **Snapshot** `alloy manager snapshot` (PreCompact hook) writes
   `<root>/manager-precompact.json`: open promises and decisions without
   `--why` since the previous snapshot.
9. **Hooks** `alloy manager install-hooks [--repo PATH]` merges into
   `<repo>/.claude/settings.json`: SessionStart (matcher
   `startup|resume|compact|clear`) runs `alloy manager brief`, PreCompact
   runs `alloy manager snapshot`. Idempotent; keeps existing hooks.
10. **Candidates** `alloy manager candidates [--min 3]`: signatures with at
    least `--min` decisions, their landed ratio, and the latest `why` and
    `guidance`, for promotion into `bd remember` or the skill's Lessons.
    A second table, "Attention signatures", groups `needs-human`, `failed`
    and `stalled` events by signature (e.g. `needs-human:max_wall_time`)
    with event count, distinct beads and latest reason, under the same
    `--min`; it never changes the decision rows or landing rates.
    `--attention` prints only that table (`--json` then emits its rows).
11. **Docs**: `alloy-manager` SKILL.md, AGENTS.md, CLAUDE.md.
