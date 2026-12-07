"""Beads is the durable project graph and the source of truth for executable work.

Alloy reads readiness and writes execution status back; it never keeps a second
copy of the task list. Per-task workflow detail belongs in LangGraph, not here --
what lands on the bead is status plus a handful of pointers (run id, worktree,
branch, stage).
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from alloy import lanes
from alloy.models import COMPLEXITY_LEVELS, Complexity, ProjectSnapshot
from alloy.paths import project_brief_source

log = logging.getLogger(__name__)
_memories_unavailable_logged = False

BD_BINARY = "bd"
READY_REFETCH_MAX = 5000
"""Past this many rows a default-lane `ready` refetch asks bd for everything."""

# Lifecycle Alloy drives the bead through. `open` is Beads' own "ready".
STATUS_READY = "open"
STATUS_IMPLEMENTING = "implementing"
STATUS_WAITING_HUMAN = "waiting-human"
STATUS_REVIEW_READY = "review-ready"
STATUS_FAILED = "failed"
STATUS_DONE = "closed"

CUSTOM_STATUSES = "implementing:wip,waiting-human:frozen,review-ready:active,failed:active"

# Metadata keys Alloy owns on a bead. Namespaced so humans and other tools can
# tell at a glance what is Alloy's.
META_RECIPE = "alloy_recipe"
META_RUN_ID = "alloy_run_id"
# The assignee a takeover claim stamps (`claim(..., fence_assignee=...)`): bd
# can compare-and-set the assignee together with the status, not metadata, so
# this is the owner change a later status write can be fenced on atomically.
OWNER_ASSIGNEE_PREFIX = "alloy:"


def is_alloy_assignee(assignee: str | None) -> bool:
    """True for an assignee Alloy itself may have left: none at all, or the
    `alloy:<run>` stamp of a takeover claim. Anything else is a human's (or
    another tool's) assignment, which Alloy never overwrites and a hand
    landing closes only when the operator names it (`--allow-assigned`)."""
    return not assignee or assignee.startswith(OWNER_ASSIGNEE_PREFIX)


META_WORKTREE = "alloy_worktree"
META_BRANCH = "alloy_branch"
META_STAGE = "alloy_stage"
META_TEST_CMD = "alloy_test_cmd"
"""Optional operator hint for the verifier (e.g. `pytest -q tests/oauth`). Alloy
never runs it by itself; the verifier decides which checks to run."""
META_COMPLEXITY = "alloy_complexity"
META_COMPLEXITY_ESTIMATED = "alloy_complexity_estimated"
META_DISCOVERED_IN_RUN = "alloy_discovered_in_run"
META_LAND_STATE = "alloy_land_state"
META_LAND_SHA = "alloy_land_sha"
META_LAND_REPAIR = "alloy_land_repair"
META_MANUAL = "alloy_manual"
"""Flag: a human-operated bead (a checklist, a merge gate, a tracking epic).
Alloy never dispatches, runs or lands it, whatever `alloy_recipe` says."""
META_LAND_ATTEMPTS = "alloy_land_attempts"
"""How many land runs in a row have failed; reset when the bead lands."""
META_BUDGET_LANDED = "alloy_budget_landed"
"""Flag: the run hit a budget limit but was landed as done because every
check was green on an unchanged tree; audit with `bd list --label budget-landed`."""

TRUTHY_METADATA = frozenset({"1", "true", "yes", "on"})


def metadata_flag(metadata: dict[str, Any], key: str) -> bool:
    """Parse a bead metadata value as a boolean flag (`True`, `"true"`, `"1"`, ...)."""
    value = metadata.get(key)
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in TRUTHY_METADATA


# Labels on beads Alloy files itself. `human` is Beads' own convention, so
# `bd human list` surfaces needs-human bugs without any Alloy-specific query.
LABEL_BUG = "alloy-bug"
LABEL_HUMAN = "human"
LABEL_NEEDS_SPEC = "alloy-needs-spec"
"""The refine role found no testable goal in the bead (see `workflow_nodes.refine`)."""
META_REFINED = "alloy_refined"
"""The refine role's decision for this bead; set once, so later runs skip it."""
META_KNOWN_RED = "alloy_known_red"
META_FLAKY = "alloy_flaky"
"""On a bug Alloy filed for pre-existing failing tests: the test ids, space
separated. A run of that bug first reruns them and closes it when they pass
(see `known_red.already_fixed`)."""
# A bead Alloy finished through a budget-stop auto-land (see META_BUDGET_LANDED).
LABEL_BUDGET_LANDED = "budget-landed"
# Labels that mark a bead as human-operated, like META_MANUAL.
MANUAL_LABELS = frozenset({"manual", "merge-gate"})

CAS_CONFLICT_EXIT = 13


class BeadsError(RuntimeError):
    pass


class ClaimConflict(BeadsError):
    """Another worker changed the bead between read and write."""


class Bead(BaseModel):
    id: str
    title: str = ""
    description: str = ""
    design: str = ""
    acceptance_criteria: str = ""
    status: str = ""
    assignee: str | None = None
    priority: int = 2
    issue_type: str = "task"
    labels: list[str] = Field(default_factory=list)
    blocked_by: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def recipe(self) -> str | None:
        value = self.metadata.get(META_RECIPE)
        return str(value) if value else None

    @property
    def lane(self) -> str:
        """The lane this bead belongs to (`lane:<name>` label, else `main`)."""
        return lanes.lane_of_labels(self.labels)

    @property
    def check_hint(self) -> str | None:
        value = self.metadata.get(META_TEST_CMD)
        return str(value) if value else None

    @property
    def manual(self) -> bool:
        """Human-operated: a `manual`/`merge-gate` label or `alloy_manual` set.
        Such a bead is never Alloy's to run or land, even with a stray recipe."""
        return metadata_flag(self.metadata, META_MANUAL) or bool(MANUAL_LABELS.intersection(self.labels))

    @property
    def complexity_override(self) -> Complexity | None:
        value = self.metadata.get(META_COMPLEXITY)
        return value if value in COMPLEXITY_LEVELS else None

    def task_brief(self) -> str:
        """The human-authored part of the task, as agents should see it."""
        parts = [f"# {self.id}: {self.title}"]
        if self.description:
            parts.append(f"\n## Description\n{self.description}")
        if self.design:
            parts.append(f"\n## Design notes\n{self.design}")
        return "\n".join(parts)


@dataclass
class BeadsClient:
    """Thin, synchronous wrapper over the `bd` CLI."""

    repo: Path
    binary: str = BD_BINARY
    timeout_s: float = 60.0
    env: dict[str, str] = field(default_factory=dict)
    _rows: dict[str, dict[str, Any]] | None = field(default=None, init=False, repr=False)
    _memo_memories: dict[str, str] | None = field(default=None, init=False, repr=False)

    # -- plumbing ---------------------------------------------------------

    def _run(self, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        import os

        try:
            proc = subprocess.run(
                [self.binary, *args],
                cwd=str(self.repo),
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
                env={**os.environ, **self.env},
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            # A timeout or a missing/unexecutable binary never reaches the
            # returncode check below -- without this, every caller's `except
            # BeadsError` (the one exception type this client promises) is
            # silently bypassed by exactly the outages it exists to catch.
            raise BeadsError(f"bd {' '.join(args)} could not run: {exc}") from exc
        if check and proc.returncode != 0:
            raise BeadsError(
                f"bd {' '.join(args)} failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
            )
        return proc

    @contextmanager
    def snapshot(self) -> Iterator[None]:
        """Serve tree reads from ONE `bd list --all` instead of a subprocess per question.

        Inside the block `epic_for`, `epic_root`, `children`, `open_descendants`,
        `list_by_status` and `memories` read that in-memory copy. Every `bd` call
        costs ~0.25s idle and seconds under Dolt contention, and the epic walks
        made one per bead per level. Reads only: enter it around a poll-time scan,
        never around code that writes beads and then re-reads them.
        """
        if self._rows is not None:  # already inside one
            yield
            return
        try:
            self._rows = {str(r.get("id")): r for r in self.all_rows()}
            yield
        finally:
            self._rows = None
            self._memo_memories = None

    def _json(self, args: list[str]) -> list[dict[str, Any]]:
        proc = self._run([*args, "--json"])
        payload = _first_json_value(proc.stdout)
        if payload is None:
            return []
        if isinstance(payload, dict):
            return [payload]
        return [row for row in payload if isinstance(row, dict)]

    # -- reads ------------------------------------------------------------

    def available(self) -> bool:
        import shutil

        return shutil.which(self.binary) is not None

    def show(self, bead_id: str) -> Bead:
        rows = self._json(["show", bead_id])
        if not rows:
            raise BeadsError(f"bead {bead_id} not found")
        return Bead.model_validate(rows[0])

    def ready(
        self,
        *,
        recipe: str | None = None,
        limit: int = 50,
        include_unassigned: bool = False,
        lane: str | None = None,
    ) -> list[Bead]:
        """Open beads with no active blockers, highest priority first.

        `lane` keeps one lane's beads (`alloy.lanes`); None keeps every lane.
        A named lane is a `--label lane:<name>` filter in bd itself. The
        default lane is every bead WITHOUT a `lane:*` label, which bd cannot
        express (`--exclude-label` takes exact names), so it is filtered here,
        refetching with a larger limit until `limit` default-lane beads are
        found or bd has nothing more -- lane beads ahead of them in priority
        order never use up the limit."""
        filters: list[str] = []
        if recipe:
            filters += ["--metadata-field", f"{META_RECIPE}={recipe}"]
        elif not include_unassigned:
            filters += ["--has-metadata-key", META_RECIPE]
        lane_label = lanes.label_for(lane) if lane is not None else None
        if lane_label is not None:
            filters += ["--label", lane_label]
        fetch = limit
        while True:
            rows = self._json(["ready", "--sort", "priority", "--limit", str(fetch), *filters])
            beads = [Bead.model_validate(row) for row in rows]
            if lane is None or lane_label is not None:
                break
            beads = [bead for bead in beads if lanes.lane_of(bead) == lanes.DEFAULT_LANE]
            if fetch <= 0 or len(beads) >= limit or len(rows) < fetch:
                break
            fetch = 0 if fetch * 4 > READY_REFETCH_MAX else fetch * 4  # 0 = unlimited
        beads.sort(key=lambda b: (b.priority, b.id))
        if lane_label is None and lane is not None and limit > 0:
            beads = beads[:limit]
        return beads

    def list_by_status(self, status: str) -> list[Bead]:
        if self._rows is not None:
            return [Bead.model_validate(r) for r in self._rows.values() if r.get("status") == status]
        rows = self._json(["list", "--status", status, "--limit", "0", "--flat"])
        return [Bead.model_validate(row) for row in rows]

    def alloy_beads(self) -> list[Bead]:
        """Every bead Alloy has ever touched or been assigned."""
        return self.with_metadata_key(META_RECIPE)

    def with_metadata_key(self, key: str) -> list[Bead]:
        """Every bead carrying `key`, whatever its status -- one bulk `bd
        list` call, not one `bd show` per bead. Bounded by how many beads
        actually still carry that key, which only shrinks as stale metadata
        gets cleaned up."""
        rows = self._json(["list", "--all", "--limit", "0", "--flat", "--has-metadata-key", key])
        return [Bead.model_validate(row) for row in rows]

    def all_rows(self) -> list[dict[str, Any]]:
        """Raw rows for every bead in one call (parent/issue_type included)."""
        return self._json(["list", "--all", "--limit", "0", "--flat"])

    def blocked(self) -> list[Bead]:
        rows = self._json(["blocked"])
        return [Bead.model_validate(row) for row in rows]

    def children(self, parent_id: str) -> list[Bead]:
        if self._rows is not None:
            return [Bead.model_validate(r) for r in self._rows.values() if _parent_id(r) == parent_id]
        rows = self._json(
            [
                "list",
                "--parent",
                parent_id,
                "--all",
                "--limit",
                "0",
                "--flat",
            ]
        )
        return [Bead.model_validate(row) for row in rows]

    def _show_rows(self, bead_id: str) -> list[dict[str, Any]]:
        if self._rows is not None:
            row = self._rows.get(bead_id)
            return [row] if row else []
        return self._json(["show", bead_id])

    def show_many(self, bead_ids: list[str]) -> dict[str, Bead]:
        """Resolve several ids at once: one `bd show` per id normally costs a
        subprocess each (idle ~0.25s, more under contention) -- call this
        inside a `snapshot()` block to serve every one of them from that single
        bulk fetch instead. Ids bd cannot find are simply absent from the
        result, same as a failed `show()` raising would otherwise signal.

        A miss against an active snapshot falls back to one live `bd show`:
        the snapshot is a point-in-time copy, so a bead created after it was
        taken (e.g. the caller's own second bulk call surfaced an id the
        first one predates) would otherwise be reported as not found even
        though bd can genuinely show it."""
        found: dict[str, Bead] = {}
        for bead_id in bead_ids:
            rows = self._show_rows(bead_id)
            if not rows and self._rows is not None:
                try:
                    rows = self._json(["show", bead_id])
                except BeadsError:
                    # Genuinely gone, not just stale in the snapshot -- `bd
                    # show` exits nonzero for a real miss. Without this, one
                    # deleted bead in the caller's id set aborts the whole
                    # call instead of leaving it absent from the result, same
                    # as a snapshot miss already does.
                    rows = []
            if rows:
                found[bead_id] = Bead.model_validate(rows[0])
        return found

    def epic_for(self, bead_id: str, *, max_depth: int = 3) -> str | None:
        """Return the nearest epic ancestor's id, or None when there isn't one."""
        current = bead_id
        for _ in range(max_depth):
            rows = self._show_rows(current)
            if not rows:
                break
            parent_id = _parent_id(rows[0])
            if not parent_id:
                break
            parent_rows = self._show_rows(parent_id)
            if not parent_rows:
                break
            parent = parent_rows[0]
            if parent.get("issue_type") == "epic":
                return str(parent.get("id") or "")
            current = parent_id
        return None

    def epic_root(self, bead_id: str) -> str | None:
        """Return the top-most epic ancestor's id, or None when there isn't one."""
        try:
            current = bead_id
            root_epic: str | None = None
            while True:
                rows = self._show_rows(current)
                if not rows:
                    break
                parent_id = _parent_id(rows[0])
                if not parent_id:
                    break
                parent_rows = self._show_rows(parent_id)
                if not parent_rows:
                    break
                parent = parent_rows[0]
                if parent.get("issue_type") == "epic":
                    root_epic = str(parent.get("id") or "")
                current = parent_id
            return root_epic
        except BeadsError:
            return None

    def open_descendants(self, epic_id: str) -> list[Bead]:
        """All non-closed descendants of an epic, recursing through sub-epics."""
        try:
            return self._open_descendants(epic_id)
        except BeadsError:
            return []

    def _open_descendants(self, epic_id: str) -> list[Bead]:
        result: list[Bead] = []
        for child in self.children(epic_id):
            if child.issue_type == "epic":
                result.extend(self._open_descendants(child.id))
            elif child.status != STATUS_DONE:
                result.append(child)
        return result

    # -- project memory ---------------------------------------------------

    def memories(self) -> dict[str, str]:
        """Read project memories, tolerating bd versions without this command."""
        if self._memo_memories is not None:
            return dict(self._memo_memories)
        result = self._read_memories()
        if self._rows is not None:
            self._memo_memories = result
        return dict(result)

    def _read_memories(self) -> dict[str, str]:
        global _memories_unavailable_logged

        proc = self._run(["memories", "--json"], check=False)
        if proc.returncode != 0:
            if "unknown command" in proc.stderr:
                if not _memories_unavailable_logged:
                    log.warning("bd memories is unavailable; returning no project memories")
                    _memories_unavailable_logged = True
                return {}
            raise BeadsError(
                f"bd memories --json failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
            )
        payload = _first_json_value(proc.stdout)
        if payload is None:
            return {}
        return {key: value for key, value in payload.items() if key != "schema_version"}

    def remember(self, key: str, content: str) -> None:
        self._run(["remember", content, "--key", key])

    def forget(self, key: str) -> None:
        self._run(["forget", key])

    # -- project context --------------------------------------------------

    def project_snapshot(self, bead_id: str, *, limit: int = 60) -> ProjectSnapshot:
        """The bead graph around `bead_id`, rendered for the scope and triage roles.

        Every `bd` failure (missing binary, unknown bead, no epic) degrades to
        an empty section: the packet informs a judgement, it never blocks one.
        """
        snapshot = ProjectSnapshot(brief_source=project_brief_source(self.repo) or "")

        rows: list[dict[str, Any]] = []
        for status in (STATUS_READY, STATUS_IMPLEMENTING):
            try:
                rows += self._json(["list", "--status", status, "--limit", "0", "--flat"])
            except Exception:
                log.debug(
                    "project_snapshot: bd list --status %s failed",
                    status,
                    exc_info=True,
                )
        snapshot.open_beads = [_render_bead_line(row) for row in rows[:limit]]

        try:
            snapshot.epic = self._epic_for(bead_id)
        except Exception:
            log.debug("project_snapshot: epic lookup for %s failed", bead_id, exc_info=True)

        try:
            bugs = self._json(["list", "--all", "--label", LABEL_BUG, "--limit", "0", "--flat"])
            snapshot.filed_bugs = [_render_bead_line(row) for row in bugs[:limit]]
        except Exception:
            log.debug("project_snapshot: bd list --label %s failed", LABEL_BUG, exc_info=True)

        try:
            payload = self._json(["stats"])
            summary = payload[0].get("summary") if payload else None
            snapshot.stats = dict(summary if isinstance(summary, dict) else (payload[0] if payload else {}))
        except Exception:
            log.debug("project_snapshot: bd stats failed", exc_info=True)
        return snapshot

    def _epic_for(self, bead_id: str, *, max_depth: int = 3) -> str:
        """Walk parent-child edges up from `bead_id` to the nearest epic
        (or the top-most parent when no ancestor is an epic)."""
        current = bead_id
        epic: dict[str, Any] | None = None
        for _ in range(max_depth):
            rows = self._json(["show", current])
            if not rows:
                break
            parent_id = _parent_id(rows[0])
            if not parent_id:
                break
            parent_rows = self._json(["show", parent_id])
            if not parent_rows:
                break
            epic = parent_rows[0]
            if epic.get("issue_type") == "epic":
                break
            current = parent_id
        if epic is None:
            return ""
        text = f"{epic.get('id', '')}: {epic.get('title', '')} [{epic.get('status', '')}]"
        description = str(epic.get("description") or "").strip()
        return f"{text}\n{description}" if description else text

    # -- writes -----------------------------------------------------------

    def ensure_statuses(self) -> None:
        """Register Alloy's execution statuses with Beads (idempotent)."""
        self._run(["config", "set", "status.custom", CUSTOM_STATUSES])

    def claim(
        self,
        bead_id: str,
        *,
        expect: str = STATUS_READY,
        run_id: str | None = None,
        fence_assignee: str | None = None,
    ) -> bool:
        """Move ready -> implementing, but only if nobody else got there first.

        `run_id`, when given, is stamped as `alloy_run_id` metadata in the
        *same* `bd update` call as the status CAS -- so the instant bd agrees
        the claim landed, it also already says which run owns it. Without
        this, two racing claimants' `claiming` rows are indistinguishable
        from bd's status alone, and a crash-recovery pass resolving one could
        silently promote the loser's row instead of the winner's.

        `fence_assignee` (the assignee the caller read, "" for none) also
        stamps `alloy:<run_id>` as the assignee, CAS'd on that read value: a
        takeover of a bead already `implementing` changes no status, so this
        is what lets a stale writer's status CAS (`set_status(...,
        if_assignee=...)`) see that the bead changed hands.

        Returns False on a lost race rather than raising, so the scheduler can
        simply try the next bead.
        """
        args = ["update", bead_id, "-s", STATUS_IMPLEMENTING, "--if-status", expect]
        if run_id is not None:
            args += ["--set-metadata", f"{META_RUN_ID}={run_id}"]
            if fence_assignee is not None:
                args += ["-a", f"{OWNER_ASSIGNEE_PREFIX}{run_id}", "--if-assignee", fence_assignee]
        proc = self._run(args, check=False)
        if proc.returncode == 0:
            return True
        if proc.returncode == CAS_CONFLICT_EXIT:
            return False
        raise BeadsError(f"claim of {bead_id} failed: {proc.stderr.strip()}")

    def set_status(
        self, bead_id: str, status: str, *, if_status: str | None = None, if_assignee: str | None = None
    ) -> bool:
        """`if_assignee` ("" = unassigned) is checked in the same `bd update`
        as `if_status`; either mismatch writes nothing and returns False."""
        args = ["update", bead_id, "-s", status]
        if if_status:
            args += ["--if-status", if_status]
        if if_assignee is not None:
            args += ["--if-assignee", if_assignee]
        proc = self._run(args, check=False)
        if proc.returncode == 0:
            return True
        if proc.returncode == CAS_CONFLICT_EXIT:
            return False
        raise BeadsError(f"status update of {bead_id} failed: {proc.stderr.strip()}")

    def set_metadata(self, bead_id: str, values: dict[str, Any]) -> None:
        if not values:
            return
        args = ["update", bead_id]
        for key, value in values.items():
            args += ["--set-metadata", f"{key}={value}"]
        self._run(args)

    def reopen_with_note(self, bead_id: str, note: str, metadata: dict[str, Any]) -> bool:
        """Atomically reopen a closed bead with its note and disposition."""
        args = ["update", bead_id, "-s", STATUS_READY, "--if-status", STATUS_DONE, "--append-notes", note]
        for key, value in metadata.items():
            args += ["--set-metadata", f"{key}={value}"]
        proc = self._run(args, check=False)
        if proc.returncode == CAS_CONFLICT_EXIT:
            return False
        if proc.returncode != 0:
            raise BeadsError(f"reopen of {bead_id} failed: {proc.stderr.strip()}")
        return True

    def set_acceptance(self, bead_id: str, text: str) -> None:
        """Replace the bead's acceptance criteria (the refine role appends a
        section; the operator's own text stays above it)."""
        self._run(["update", bead_id, "--acceptance", text])

    def unset_metadata(self, bead_id: str, keys: list[str]) -> None:
        if not keys:
            return
        args = ["update", bead_id]
        for key in keys:
            args += ["--unset-metadata", key]
        self._run(args, check=False)

    def note(self, bead_id: str, text: str, *, check: bool = False) -> None:
        """Append an execution note. Summaries only -- transcripts stay in logs/.

        Defaults to best-effort (`check=False`): most callers note something
        alongside other work and must not crash over a note failing. The
        outbox (`alloy.outbox`) passes `check=True` -- there, a silently
        swallowed failure would mark an undelivered row delivered forever.
        """
        self._run(["note", bead_id, text], check=check)

    def add_label(self, bead_id: str, label: str, *, check: bool = False) -> None:
        """Add one label; see `note`'s `check` docstring."""
        self._run(["label", "add", bead_id, label], check=check)

    def remove_label(self, bead_id: str, label: str, *, check: bool = False) -> None:
        """Remove one label; see `note`'s `check` docstring."""
        self._run(["label", "remove", bead_id, label], check=check)

    def close(self, bead_id: str, *, check: bool = False) -> None:
        """See `note`'s `check` docstring -- same reasoning applies here."""
        self._run(["close", bead_id], check=check)

    def create_bug(
        self,
        *,
        title: str,
        description: str,
        acceptance: str,
        discovered_from: str,
        priority: int | str,
        labels: list[str],
        metadata: dict[str, Any],
        claim: bool = False,
    ) -> str:
        """File a bug bead discovered while running `discovered_from`.

        The new bead is linked `discovered-from` the parent (which does not
        block it). Callers pass META_DISCOVERED_IN_RUN and no recipe, so the
        bug takes the scheduler's default; `claim=True` moves it straight to
        implementing so a polling scheduler cannot grab it before the parent's
        child run.
        """
        if str(priority).strip().upper() in ("0", "P0"):
            raise ValueError(
                "bug beads never get priority 0: an agent-filed bead must not outrank every human-prioritised bead"
            )
        body = f"{description}\n\nReported by Alloy while running bead {discovered_from}."
        args = [
            "create",
            title,
            "--type",
            "bug",
            "--silent",
            "--priority",
            str(priority),
            "--description",
            body,
            "--acceptance",
            acceptance,
            "--deps",
            f"discovered-from:{discovered_from}",
            "--metadata",
            json.dumps(metadata),
        ]
        if labels:
            args += ["--labels", ",".join(labels)]
        proc = self._run(args)
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        if not lines:
            raise BeadsError(f"bd create --silent returned no id: {proc.stderr.strip()}")
        new_id = lines[-1]
        if claim and not self.claim(new_id):
            raise BeadsError(f"could not claim freshly created bug bead {new_id}")
        return new_id

    def create_task(self, *, title: str, description: str, labels: list[str]) -> str:
        """Create a plain task bead and return its id."""
        args = ["create", title, "--type", "task", "--description", description]
        if labels:
            args += ["--labels", ",".join(labels)]
        args.append("--silent")
        proc = self._run(args)
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        if not lines:
            raise BeadsError(f"bd create --silent returned no id: {proc.stderr.strip()}")
        return lines[-1]

    def filed_bugs(self) -> list[dict[str, Any]]:
        """Every bead Alloy filed (`alloy-bug`), any status, as raw bd rows."""
        return self._json(["list", "--all", "--label", LABEL_BUG, "--limit", "0", "--flat"])

    def open_by_label(self, label: str) -> list[Bead]:
        """Open beads carrying `label`."""
        rows = self._json(["list", "--label", label, "--status", "open", "--limit", "0", "--flat"])
        return [Bead.model_validate(row) for row in rows]

    def add_dependency(self, bead_id: str, depends_on_id: str) -> None:
        """Make `bead_id` blocked by `depends_on_id` (bd's default `blocks` edge)."""
        self._run(["dep", "add", bead_id, depends_on_id])


def _parent_id(row: dict[str, Any]) -> str | None:
    """`bd show --json` exposes the parent both as a field and as a
    `parent-child` dependency; accept either."""
    parent = row.get("parent")
    if parent:
        return str(parent)
    for dep in row.get("dependencies") or []:
        if isinstance(dep, dict) and dep.get("dependency_type") == "parent-child":
            return str(dep.get("id") or dep.get("depends_on_id") or "") or None
    return None


def _render_bead_line(row: dict[str, Any]) -> str:
    return (
        f"{row.get('id', '?')} [{row.get('issue_type', 'task')} "
        f"P{row.get('priority', '?')} {row.get('status', '')}] {row.get('title', '')}"
    )


def _first_json_value(stdout: str) -> Any:
    """bd may print advisory banners before the JSON payload."""
    text = stdout.strip()
    if not text:
        return None
    for index, char in enumerate(text):
        if char in "[{":
            decoder = json.JSONDecoder()
            try:
                value, _ = decoder.raw_decode(text[index:])
            except ValueError:
                continue
            return value
    return None
