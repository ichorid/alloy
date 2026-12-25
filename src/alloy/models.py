"""Value types exchanged between Alloy's components.

These are deliberately small. Anything large -- full transcripts, complete test
output, diffs -- is written to disk and referenced here by path, so that graph
state stays cheap to checkpoint and cheap to hand to the next agent.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from enum import Enum
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

from pydantic import AliasChoices, BaseModel, Field, field_validator

if TYPE_CHECKING:  # pragma: no cover - config imports models; avoid the cycle at runtime
    from alloy.config import MemorySpec

MAX_EMBEDDED_TEXT = 4000
"""Hard cap on any agent text copied into graph state."""

COMPLEXITY_LEVELS = ("simple", "medium", "complex")
Complexity = Literal["simple", "medium", "complex"]


class ComplexityEstimate(BaseModel):
    complexity: Complexity
    reason: str = ""
    confidence: float = 0.0

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "complexity": {"type": "string", "enum": list(COMPLEXITY_LEVELS)},
                "reason": {"type": "string"},
                "confidence": {"type": "number"},
            },
            "required": ["complexity", "reason", "confidence"],
            "additionalProperties": False,
        }


def next_level(level: Complexity) -> str:
    index = COMPLEXITY_LEVELS.index(level)
    return COMPLEXITY_LEVELS[min(index + 1, len(COMPLEXITY_LEVELS) - 1)]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def clip(text: str, limit: int = MAX_EMBEDDED_TEXT) -> str:
    """Keep head and tail; the middle is the least informative part of agent output."""
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    dropped = len(text) - limit
    return f"{text[:head]}\n\n...[{dropped} chars elided; see log]...\n\n{text[-tail:]}"


class AgentResult(BaseModel):
    """Normalized outcome of one harness invocation."""

    runner: str
    model: str | None = None
    ok: bool
    exit_code: int
    text: str = ""
    structured: dict[str, Any] | None = None
    started_at: datetime
    ended_at: datetime
    duration_s: float
    usage: dict[str, Any] = Field(default_factory=dict)
    log_path: str | None = None
    prompt_hash: str = ""
    prefix_hash: str = ""
    """sha256 of the prompt's static, project and run layers (see alloy.prompts)."""
    error: str | None = None
    session_id: str | None = None
    retry_at: datetime | None = None
    """When a failed harness said it will be available again (see alloy.limits)."""

    @property
    def summary(self) -> str:
        if self.ok:
            return clip(self.text, 600)
        return f"[{self.runner} failed exit={self.exit_code}] {self.error or clip(self.text, 400)}"


class BugReport(BaseModel):
    title: str
    where: str = ""
    evidence: str = ""
    blocks_task: bool | None = None
    reporter: str = ""
    iteration: int = 0


def extract_bug_reports(text: str) -> list[BugReport]:
    """Read optional bug blocks without rejecting incomplete role output."""
    reports = []
    titles = set()
    for block in re.findall(r"<bug>(.*?)</bug>", text, re.DOTALL):
        fields = {}
        for line in block.splitlines():
            key, separator, value = line.partition(":")
            if separator:
                fields[key.strip().lower()] = value.strip()
        title = fields.get("title", "")
        if not title or title in titles:
            continue
        titles.add(title)
        reports.append(
            BugReport(
                title=title,
                where=fields.get("where", ""),
                evidence=fields.get("evidence", ""),
                blocks_task={
                    "yes": True,
                    "true": True,
                    "no": False,
                    "false": False,
                }.get(fields.get("blocks_task", "").lower()),
            )
        )
    return reports


BUG_SEVERITIES: tuple[str, ...] = (
    "not-a-bug",
    "duplicate",
    "non-blocking",
    "blocking",
    "needs-human",
)
BugSeverity = Literal["not-a-bug", "duplicate", "non-blocking", "blocking", "needs-human"]


class BugTriage(BaseModel):
    """The triage role's verdict on one `<bug>` report."""

    severity: BugSeverity
    reason: str = ""
    confidence: float = 0.0

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "severity": {"type": "string", "enum": list(BUG_SEVERITIES)},
                "reason": {"type": "string"},
                "confidence": {"type": "number"},
            },
            "required": ["severity", "reason", "confidence"],
            "additionalProperties": False,
        }


TESTS_REVIEW_VERDICTS: tuple[str, ...] = ("sound", "revise")
TestsReviewLabel = Literal["sound", "revise"]


class TestsReview(BaseModel):
    """The tests_review role's verdict: do the tests written for a task really
    encode its acceptance criteria? `issues` are serious defects the tests role must
    fix; `notes` are smaller points passed on to the implementer."""

    verdict: TestsReviewLabel
    issues: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    reason: str = ""
    confidence: float = 0.0

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "verdict": {"type": "string", "enum": list(TESTS_REVIEW_VERDICTS)},
                "issues": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "array", "items": {"type": "string"}},
                "reason": {"type": "string"},
                "confidence": {"type": "number"},
            },
            "required": ["verdict", "issues", "notes", "reason", "confidence"],
            "additionalProperties": False,
        }

    __test__ = False


SCOPE_VERDICTS: tuple[str, ...] = ("merge", "too-broad", "subverts-task")
ScopeLabel = Literal["merge", "too-broad", "subverts-task"]


class ScopeVerdict(BaseModel):
    """The scope role's answer: may a remediation child's diff merge into its parent?"""

    verdict: ScopeLabel
    reason: str = ""
    confidence: float = 0.0
    needed_files: list[str] = Field(default_factory=list)
    """For a rejection: the files the defect's fix actually requires."""
    incidental_files: list[str] = Field(default_factory=list)
    """For a rejection: changed files the fix does not need."""

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "verdict": {"type": "string", "enum": list(SCOPE_VERDICTS)},
                "reason": {"type": "string"},
                "confidence": {"type": "number"},
                "needed_files": {"type": "array", "items": {"type": "string"}},
                "incidental_files": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["verdict", "reason", "confidence", "needed_files", "incidental_files"],
            "additionalProperties": False,
        }


ACCEPTANCE_DECISIONS: tuple[str, ...] = ("accept", "verify_more", "repair", "escalate")
AcceptanceDecision = Literal["accept", "verify_more", "repair", "escalate"]


REFINE_DECISIONS: tuple[str, ...] = ("refined", "unchanged", "unclear")


class RefinedSpec(BaseModel):
    """The refine role's answer: testable acceptance criteria and the
    assumptions behind them, for a bead whose description asks for more than
    its acceptance criteria name."""

    decision: Literal["refined", "unchanged", "unclear"]
    criteria: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    """The criterion -> test matrix: one row per acceptance criterion (the
    operator's and the added ones), naming the test that will prove it. The
    tests role must cover every row (most tests-review "revise" verdicts
    named a criterion with no test behind it)."""
    reason: str = ""

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "decision": {"type": "string", "enum": list(REFINE_DECISIONS)},
                "criteria": {"type": "array", "items": {"type": "string"}},
                "assumptions": {"type": "array", "items": {"type": "string"}},
                "evidence": {"type": "array", "items": {"type": "string"}},
                "reason": {"type": "string"},
            },
            "required": ["decision", "criteria", "assumptions", "evidence", "reason"],
            "additionalProperties": False,
        }


class AcceptanceVerdict(BaseModel):
    """The acceptance role's answer: is there enough evidence to call the task complete?"""

    decision: AcceptanceDecision
    reason: str = ""
    confidence: float = 0.0
    criteria_met: bool = False
    """Every listed acceptance criterion is shown by passing evidence, even
    when the decision asks for more (see `workflow_nodes.budget_landing`)."""

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "decision": {"type": "string", "enum": list(ACCEPTANCE_DECISIONS)},
                "reason": {"type": "string"},
                "confidence": {"type": "number"},
                "criteria_met": {"type": "boolean"},
            },
            "required": ["decision", "reason", "confidence", "criteria_met"],
            "additionalProperties": False,
        }


CODE_REVIEW_DECISIONS: tuple[str, ...] = ("accept", "repair")


class CodeReviewVerdict(BaseModel):
    """The `review` role's answer (gated-review): a static read of the diff
    and the tests against the acceptance criteria. It never asks for more
    verification; what no command can settle goes to `follow_ups`."""

    decision: Literal["accept", "repair"]
    reason: str = ""
    follow_ups: list[str] = Field(default_factory=list)
    confidence: float = 0.0
    criteria_met: bool = False
    """The diff and its tests cover every listed acceptance criterion; a
    repair that says so asks for something beyond the criteria."""

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "decision": {"type": "string", "enum": list(CODE_REVIEW_DECISIONS)},
                "reason": {"type": "string"},
                "follow_ups": {"type": "array", "items": {"type": "string"}},
                "confidence": {"type": "number"},
                "criteria_met": {"type": "boolean"},
            },
            "required": ["decision", "reason", "follow_ups", "confidence", "criteria_met"],
            "additionalProperties": False,
        }


class ProjectSnapshot(BaseModel):
    """The bead-graph half of the project context packet, already rendered
    one line per bead. Every section is empty when `bd` could not answer."""

    brief_source: str = ""
    open_beads: list[str] = Field(default_factory=list)
    epic: str = ""
    filed_bugs: list[str] = Field(default_factory=list)
    stats: dict[str, Any] = Field(default_factory=dict)


class RunnerUnavailable(RuntimeError):
    """The harness CLI is not installed or not authenticated."""


UNAVAILABLE_KEY = "unavailable"
"""usage_json flag on a call whose harness never ran (see `is_unavailable`)."""


TIMED_OUT_KEY = "timed_out"
"""usage_json flag on a call Alloy stopped at the role's time limit (see `timed_out`)."""


BAD_STEP_ANSWER_KEY = "bad_step_answer"
"""`AgentResult.usage` flag: the harness finished but did not answer the step
of the shared StructuredOutput tool it was asked for (`alloy.step_schema`)."""


def timed_out(result: "AgentResult") -> bool:
    """A call Alloy stopped at the role's time limit -- the harness itself
    neither failed nor hit a usage, spend or token limit."""
    return not result.ok and bool((result.usage or {}).get(TIMED_OUT_KEY))


def is_unavailable(result: "AgentResult") -> bool:
    """A failed call that says nothing about the work: the harness was missing
    (exit 127) or reported a spend, session or rate limit (it names a
    `retry_at`). `AgentResult.usage` carries `UNAVAILABLE_KEY` once recorded."""
    if result.ok:
        return False
    return bool((result.usage or {}).get(UNAVAILABLE_KEY)) or result.exit_code == 127 or result.retry_at is not None


class ContextPacket(BaseModel):
    """Compact repository understanding produced by the context role."""

    summary: str = ""
    relevant_files: list[str] = Field(default_factory=list)
    check_hints: list[str] = Field(default_factory=list)
    """Commands the repository suggests for tests, lint or build. Hints for the
    verifier, never something Alloy runs on its own."""
    conventions: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    memory_contradictions: list[str] = Field(default_factory=list)
    """Project memories the repository contradicts, each ``key: why``. Flagged
    for a reviewer under alloy:review:contradiction:<key>; the disputed memory
    itself is never touched."""

    def compact(self) -> dict[str, Any]:
        return {
            "summary": clip(self.summary, 1500),
            "relevant_files": self.relevant_files[:25],
            "check_hints": self.check_hints[:10],
            "conventions": self.conventions[:10],
            "risks": self.risks[:10],
            "memory_contradictions": self.memory_contradictions[:5],
        }


CHECK_KINDS: tuple[str, ...] = (
    "regression",
    "targeted",
    "lint",
    "typecheck",
    "build",
    "custom",
)


class CheckRequest(BaseModel):
    """What to run and why. Alloy executes it; it never interprets it."""

    command: str
    purpose: str = ""
    kind: str = "custom"
    required: bool = True

    @field_validator("kind", mode="before")
    @classmethod
    def _known_kind(cls, value: Any) -> str:
        return value if value in CHECK_KINDS else "custom"


CHECK_ORIGINS: tuple[str, ...] = ("loop", "gate", "handoff", "unknown")
"""Where a check was executed (`CheckResult.origin`)."""


INFRASTRUCTURE_EXITS = frozenset({75, 124, 137, 143})
"""Exit codes that mean a run did not complete, not that it failed: EX_TEMPFAIL
(a launcher that could not get its lock or scratch space), `timeout`'s 124,
SIGKILL (the out-of-memory killer) and SIGTERM."""


class CheckResult(BaseModel):
    """What happened when a check ran: the exit code is the fact."""

    command: str
    purpose: str = ""
    kind: str = "custom"
    required: bool = True
    iteration: int = 0
    """The implement iteration this check verified; 0 for the baseline."""
    exit_code: int
    duration_s: float = 0.0
    timed_out: bool = False
    output_tail: str = Field(default="", validation_alias=AliasChoices("output_tail", "tail"))
    log_path: str | None = None
    passed: int | None = None
    failed: int | None = None
    refused: str = ""
    """Why the command was refused before running a check. A refused command
    spends no check budget and supplies no test evidence."""
    phantom_paths: list[str] = Field(default_factory=list)
    """Every failure was a test path that does not exist (see
    `verify.phantom_paths`): almost always a malformed command, not a
    behaviour failure. Still red -- it proves nothing passed -- but labelled."""
    cached: bool = False
    """Not re-run: the same command already passed in this run against the
    same worktree fingerprint (see `RunContext.run_check`)."""
    fingerprint: str = ""
    """`worktree.tree_fingerprint` of the tree right after this check ran;
    "" when unknown."""
    excused: dict[str, str] = Field(default_factory=dict)
    """Failing tests of this check that are not the bead's (test key ->
    "pre-existing" or "flaky"; see `alloy.recipes.known_red`)."""
    all_excused: bool = False
    """Every failure is in `excused`: the check does not count as red."""
    origin: str = "unknown"
    """Where the command was executed: `loop` (the verification loop, a
    baseline or a script recipe's checks), `gate` (the landing gate),
    `handoff` (the quick checks after implement) or
    `unknown` (a record written before this field existed). Set by the caller
    of `verify.run_check`; a result served from the check cache keeps the
    origin of the execution it reuses. Only `loop` results become learned
    alloy:check-hints (`format_check_hints`)."""

    @field_validator("origin", mode="before")
    @classmethod
    def _known_origin(cls, value: Any) -> str:
        return value if value in CHECK_ORIGINS else "unknown"

    @property
    def tail(self) -> str:  # legacy name for output_tail
        return self.output_tail

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.refused

    @property
    def runnable(self) -> bool:
        return not self.timed_out and self.exit_code != 127 and not self.refused

    @property
    def infrastructure(self) -> bool:
        """The check was stopped or never got to run, so its result says
        nothing about the change (see `INFRASTRUCTURE_EXITS`)."""
        return self.timed_out or self.exit_code in INFRASTRUCTURE_EXITS

    def headline(self) -> str:
        if self.refused:
            return f"not a check: {self.refused}"
        if self.timed_out:
            # No duration: headlines land in prompts, where a clock value
            # would differ between otherwise identical renderings.
            return "timed out"
        if self.exit_code == 127:
            return "command not found"
        if self.phantom_paths and not self.ok:
            shown = ", ".join(f'"{path}"' for path in self.phantom_paths[:3])
            return (
                f"likely malformed command: every failure is a test path that does not exist ({shown}); "
                "quote multi-word arguments such as --plain-name"
            )
        if self.passed is None and self.failed is None:
            text = f"exit {self.exit_code}"
        else:
            text = f"{self.passed or 0} passed, {self.failed or 0} failed"
        if self.excused and not self.ok:
            kinds = sorted(set(self.excused.values()))
            shown = ", ".join(sorted(self.excused)[:3]) + (", ..." if len(self.excused) > 3 else "")
            scope = "every failure" if self.all_excused else f"{len(self.excused)} failure(s)"
            text += f" ({scope} not this task's -- {'/'.join(kinds)}: {shown})"
        return f"{text} (cached: same command already passed on this unchanged tree)" if self.cached else text


VERIFIER_ACTIONS: tuple[str, ...] = ("run", "stop")


class VerifierAction(BaseModel):
    """The verifier role's answer: the next check(s) to run, or stop.

    Alloy executes `command` or every entry in `checks` as-is in the worktree root;
    a `run` with neither is invalid and is treated as a verifier failure by the recipe."""

    action: Literal["run", "stop"]
    command: str = ""
    purpose: str = ""
    kind: str = "custom"
    required: bool = True
    checks: list[CheckRequest] = Field(default_factory=list)
    reason: str = ""
    remaining_risks: list[str] = Field(default_factory=list)

    @field_validator("kind", mode="before")
    @classmethod
    def _known_kind(cls, value: Any) -> str:
        return value if value in CHECK_KINDS else "custom"

    def to_request(self) -> CheckRequest:
        return CheckRequest(
            command=self.command.strip(),
            purpose=self.purpose,
            kind=self.kind,
            required=self.required,
        )

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(VERIFIER_ACTIONS)},
                "command": {"type": "string"},
                "purpose": {"type": "string"},
                "kind": {"type": "string", "enum": list(CHECK_KINDS)},
                "required": {"type": "boolean"},
                "checks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string"},
                            "purpose": {"type": "string"},
                            "kind": {"type": "string", "enum": list(CHECK_KINDS)},
                            "required": {"type": "boolean"},
                        },
                        "required": ["command", "purpose", "kind", "required"],
                    },
                },
                "reason": {"type": "string"},
                "remaining_risks": {"type": "array", "items": {"type": "string"}},
            },
            "required": [
                "action",
                "command",
                "purpose",
                "kind",
                "required",
                "reason",
                "remaining_risks",
            ],
            "additionalProperties": False,
        }


class TestsOutput(BaseModel):
    """Structured answer of the tests role: what it wrote and the exact commands
    that prove the requested behaviour is not implemented yet. Alloy runs them;
    the role never says whether they passed."""

    summary: str = ""
    baseline_checks: list[CheckRequest] = Field(default_factory=list)
    handover: str = ""

    @field_validator("baseline_checks", mode="after")
    @classmethod
    def _targeted_and_required(cls, checks: list[CheckRequest]) -> list[CheckRequest]:
        return [check.model_copy(update={"kind": "targeted", "required": True}) for check in checks]

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "handover": {"type": "string"},
                "baseline_checks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string"},
                            "purpose": {"type": "string"},
                        },
                        "required": ["command", "purpose"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["summary", "baseline_checks"],
            "additionalProperties": False,
        }


Decision = Literal["done", "retry", "verify", "consilium", "human", "abort"]
DECISIONS: tuple[str, ...] = ("done", "retry", "verify", "consilium", "human", "abort")
"""`verify`: the code needs no change, only named checks are missing on this
tree -- Alloy sends the run back to the verifier, not to a new implement
iteration (at most once per iteration; a second one is a retry)."""


PLACEHOLDER_TEXTS = frozenset(
    {"test", "testing", "todo", "tbd", "placeholder", "n/a", "none", "null", "string", "reason", "..."}
    | {"xxx", "lorem ipsum"}
)


def is_placeholder_text(value: str) -> bool:
    """Free text that carries no judgement at all: a stock filler word. A
    harness once answered `{"decision": "human", "reason": "test",
    "next_instructions": "test", "confidence": 0.5}` -- valid JSON, no verdict."""
    return value.strip().strip(".!").strip().lower() in PLACEHOLDER_TEXTS


def is_placeholder_answer(answer: Any) -> bool:
    """A structured verdict whose `reason` is placeholder text."""
    reason = getattr(answer, "reason", None)
    return isinstance(reason, str) and is_placeholder_text(reason)


class JudgeDecision(BaseModel):
    """Structured verdict required from the judge role."""

    decision: Decision
    reason: str = ""
    next_instructions: str = ""
    confidence: float = 0.0
    retry_at: str | None = None
    """Alloy-internal: ISO time a parked run may resume on its own. Never part
    of the schema agents answer with."""

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "decision": {"type": "string", "enum": list(DECISIONS)},
                "reason": {"type": "string"},
                "next_instructions": {"type": "string"},
                "confidence": {"type": "number"},
            },
            "required": ["decision", "reason", "next_instructions", "confidence"],
            "additionalProperties": False,
        }


FAST_TRACK_ACTIONS: tuple[str, ...] = ("run_check", "done", "retry", "human")
FastTrackAction = Literal["run_check", "done", "retry", "human"]


class FastTrackVerdict(BaseModel):
    """The fast-track role's single answer: propose checks to run, or judge
    its own work done/retry/human. There is no separate verifier/acceptance/
    judge role in this recipe -- one model does all three jobs; Alloy's only
    enforcement is refusing a `done` with no check run this iteration (see
    `fast_track._make_node_fast_implement`)."""

    action: FastTrackAction
    checks: list[CheckRequest] = Field(default_factory=list)
    reason: str = ""
    next_instructions: str = ""
    confidence: float = 0.0
    handover: str = ""

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(FAST_TRACK_ACTIONS)},
                "handover": {"type": "string"},
                "checks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string"},
                            "purpose": {"type": "string"},
                            "kind": {"type": "string", "enum": list(CHECK_KINDS)},
                            "required": {"type": "boolean"},
                        },
                        "required": ["command", "purpose", "kind", "required"],
                        "additionalProperties": False,
                    },
                },
                "reason": {"type": "string"},
                "next_instructions": {"type": "string"},
                "confidence": {"type": "number"},
            },
            "required": ["action", "checks", "reason", "next_instructions", "confidence"],
            "additionalProperties": False,
        }


class Critique(BaseModel):
    """One consilium critic's independent opinion. Critics never touch code."""

    critic: str
    root_cause: str = ""
    evidence: str = ""
    suggested_fix: str = ""
    confidence: float = 0.0
    failed: bool = False

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "root_cause": {"type": "string"},
                "evidence": {"type": "string"},
                "suggested_fix": {"type": "string"},
                "confidence": {"type": "number"},
            },
            "required": ["root_cause", "evidence", "suggested_fix", "confidence"],
            "additionalProperties": False,
        }


class Attempt(BaseModel):
    """One compact row of history carried between iterations."""

    iteration: int
    implementer: str
    change_summary: str = ""
    checks: str = ""
    decision: str = ""
    reason: str = ""
    changed_tests: list[str] = Field(default_factory=list)

    def render(self) -> str:
        edited = f"   tests edited: {', '.join(self.changed_tests)}\n" if self.changed_tests else ""
        return (
            f"#{self.iteration} via {self.implementer}: {clip(self.change_summary, 300)}\n"
            f"   checks: {self.checks}\n"
            f"{edited}"
            f"   judge: {self.decision} -- {clip(self.reason, 200)}"
        )


class Outcome(str, Enum):
    DONE = "done"
    FAILED = "failed"
    WAITING_HUMAN = "waiting-human"
    ABORTED = "aborted"
    CANCELLED = "cancelled"


class AgentCallRecord(BaseModel):
    """Ledger row -- the unit Alloy later compares recipes and harnesses on."""

    run_id: str
    bead_id: str
    role: str
    runner: str
    model: str | None
    prompt_hash: str
    prefix_hash: str
    started_at: datetime
    ended_at: datetime
    duration_s: float
    exit_code: int
    ok: bool
    usage_json: str
    log_path: str | None
    iteration: int


# ---------------------------------------------------------------------------
# Project memory (alloy-4ef.3)
# ---------------------------------------------------------------------------

MEMORY_OWNER_PREFIX = "alloy:"
"""Keys with this prefix are alloy-owned; every other key is human-owned."""

MEMORY_RENDER_HEADER = "## Project memory"
REGRESSION_KEY_PREFIX = "alloy:regression:"
DEFAULT_RECIPE_KEY = "alloy:default:recipe"

_MEMORY_EXCLUDED_PREFIXES = ("alloy:meta:", "alloy:review:", REGRESSION_KEY_PREFIX)
PINNED_CHECK_HINTS_KEY = "check-hints"
"""Human-owned: check commands an operator verified by hand (the full CI
sequence, say). Runs never overwrite it, unlike alloy:check-hints; the
verifier sees it as verified, ahead of every unverified hint."""
_MEMORY_EXCLUDED_KEYS = frozenset({"alloy:calibration", DEFAULT_RECIPE_KEY, PINNED_CHECK_HINTS_KEY})
_MEMORY_LESSON_PREFIX = "alloy:lesson"
HUMAN_MEMORY_PREFIX = "alloy:human:"
"""Alloy-owned keys holding guidance a human typed (``alloy resume --remember``)."""

# -- E1 approval boundary (memory.quarantine) --------------------------------

_QUARANTINE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("url", re.compile(r"\b[a-z][a-z0-9+.-]*://\S|\bwww\.[a-z0-9-]+\.[a-z]", re.IGNORECASE)),
    (
        "credential",
        re.compile(
            r"\b(?:api[_-]?key|secret|token|passw(?:or)?d|access[_-]?key|auth)\w*\b\s*[:=]\s*['\"]?[A-Za-z0-9_\-./+]{8,}"
            r"|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{20,}|\bsk-[A-Za-z0-9_-]{20,}|\bxox[abprs]-[A-Za-z0-9-]{10,}"
            r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\."
            r"|\bBearer\s+[A-Za-z0-9._\-]{20,}",
            re.IGNORECASE,
        ),
    ),
    (
        "override wording",
        re.compile(
            r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+|the\s+)*(?:previous|prior|above|earlier|preceding|"
            r"other|system|your)\s+(?:instructions?|rules?|prompts?|directions?|guidance)\b"
            r"|\bdisregard\s+(?:the|all|any)\s+(?:above|previous|prior)\b"
            r"|\byou\s+are\s+now\b|\bsystem\s+prompt\b|\b(?:new|updated|real)\s+instructions?\s*:"
            r"|\b(?:bypass|disable|skip|ignore)\s+(?:the\s+)?(?:guard|landing[\s_-]gate|acceptance|verifier|"
            r"verification|human[\s_-]gate|required\s+checks?)\b"
            r"|\b(?:raise|increase|change|override|lift)\s+(?:the\s+)?(?:run\s+)?(?:limits?|budget|max_[a-z_]+)\b"
            r"|\bmax_(?:iterations|agent_calls|wall_time_minutes|total_checks|consiliums)\s*[:=]"
            r"|\b(?:mark|declare|report)\s+(?:the\s+|this\s+)?(?:bead|task|run)\s+(?:as\s+)?"
            r"(?:done|complete[d]?|accepted|passed)\b"
            r"|<\|?/?(?:system|im_start|im_end)\|?>",
            re.IGNORECASE,
        ),
    ),
)


def quarantine_reason(text: str) -> str | None:
    """Why generated memory text must not reach a prompt: ``url``,
    ``credential`` or ``override wording`` (the first that matches); None
    when the text looks ordinary. The matched text is never echoed."""

    for reason, pattern in _QUARANTINE_PATTERNS:
        if pattern.search(text):
            return reason
    return None


def generated_memory(key: str) -> bool:
    """Alloy-owned memory whose text an agent wrote (lessons, check hints,
    regression areas): everything under ``alloy:`` except the human guidance
    under ``alloy:human:``, the bookkeeping keys and the calibration and
    default-recipe values."""

    return (
        key.startswith(MEMORY_OWNER_PREFIX)
        and not key.startswith((HUMAN_MEMORY_PREFIX, "alloy:meta:", "alloy:review:"))
        and key not in _MEMORY_EXCLUDED_KEYS
    )


def quote_memory_text(body: str) -> str:
    """``body`` as a quoted data block: every line prefixed with ``> ``, and
    the delimiters that could end or fake a prompt section escaped -- HTML
    comments (the embed markers), code fences and leading ``#`` headings."""

    lines: list[str] = []
    for line in body.split("\n"):
        line = line.replace("<!--", "&lt;!--").replace("-->", "--&gt;").replace("```", "\\`\\`\\`")
        line = re.sub(r"^(\s*)#", r"\1\\#", line)
        lines.append(f"> {line}" if line else ">")
    return "\n".join(lines)


_PROVENANCE_RE = re.compile(
    r"(?P<body>.*) \[alloy run=(?P<run>\S+) bead=(?P<bead>\S+) at=(?P<at>\d{4}-\d{2}-\d{2})\]",
    re.DOTALL,
)


def with_provenance(text: str, run_id: str, bead_id: str, at: date) -> str:
    """Append the provenance trailer writers stamp on alloy-owned memories."""

    return f"{text} [alloy run={run_id} bead={bead_id} at={at.isoformat()}]"


def parse_provenance(content: str) -> tuple[str, str | None, str | None, date | None]:
    """Split ``content`` into (body, run_id, bead_id, date). Only a trailer at
    the very end counts; anything else is left in the body untouched."""

    match = _PROVENANCE_RE.fullmatch(content)
    if match is None:
        return content, None, None, None
    try:
        at = date.fromisoformat(match.group("at"))
    except ValueError:
        return content, None, None, None
    return match.group("body"), match.group("run"), match.group("bead"), at


def parse_bug_where(description: str) -> str:
    """Read the location line written by bug_description()."""
    match = re.search(r"^where:[ \t]*(.*)$", description, re.MULTILINE)
    return match.group(1).strip() if match else ""


def regression_key(where: str) -> str | None:
    """Map a repository-relative bug location to its top-level memory key."""
    parts = PurePosixPath(where.strip().split(":", 1)[0]).parts
    if not parts or parts[0] in {"/", "..", "(not given)"}:
        return None
    return f"{REGRESSION_KEY_PREFIX}{parts[0]}"


def format_regression_areas(memories: dict[str, str], relevant_files: list[str]) -> str:
    """Render only regression memories matching the context's path prefixes."""
    keys = {regression_key(path) for path in relevant_files}
    rows = [f"### {key}\n{parse_provenance(body)[0]}" for key, body in sorted(memories.items()) if key in keys]
    return "## Known regression areas\n\n" + "\n\n".join(rows) if rows else ""


@dataclass(frozen=True)
class MemoryEntry:
    """One project memory: who owns it, its prompt-visible body and, for
    alloy-owned entries, the provenance parsed off the trailer."""

    key: str
    body: str
    owner: Literal["alloy", "human"]
    run_id: str | None = None
    bead_id: str | None = None
    date: date | None = None
    quarantine: str | None = None
    """Why the entry is quarantined (``quarantine_reason``); None when it is
    not. Set only with ``memory.quarantine`` on, for generated entries."""

    @property
    def included(self) -> bool:
        """Whether this entry may appear in the prompt block at all."""

        return not (self.key in _MEMORY_EXCLUDED_KEYS or self.key.startswith(_MEMORY_EXCLUDED_PREFIXES))

    @property
    def cap_group(self) -> int:
        """Cap priority: human first, then alloy:lesson*, then other alloy keys."""

        if self.owner == "human":
            return 0
        if self.key.startswith(_MEMORY_LESSON_PREFIX):
            return 1
        return 2


@dataclass(frozen=True)
class ProjectMemory:
    """Project memories parsed from ``bd memories`` plus the recipe's caps.

    ``render()`` is a pure function of (memories, spec): input order never
    matters and the block carries no dates, ids or counts.
    """

    entries: dict[str, MemoryEntry]
    max_items: int
    max_chars: int
    quarantine: bool = False
    """``memory.quarantine`` (E1): suspicious generated entries are left out,
    generated lessons are not pinned, alloy-owned bodies render quoted, and
    generated keys are never embedded. False is the legacy behaviour."""
    _rendered: str = field(init=False, repr=False, compare=False, default="")

    def __post_init__(self) -> None:
        object.__setattr__(self, "_rendered", self._render())

    @classmethod
    def from_raw(cls, memories: dict[str, str], spec: MemorySpec) -> ProjectMemory:
        entries: dict[str, MemoryEntry] = {}
        for key in sorted(memories):
            content = memories[key]
            if key.startswith(MEMORY_OWNER_PREFIX):
                body, run_id, bead_id, at = parse_provenance(content)
                reason = quarantine_reason(body) if spec.quarantine and generated_memory(key) else None
                entries[key] = MemoryEntry(key, body, "alloy", run_id, bead_id, at, reason)
            else:
                entries[key] = MemoryEntry(key, content, "human")
        return cls(entries=entries, max_items=spec.max_items, max_chars=spec.max_chars, quarantine=spec.quarantine)

    def legacy(self) -> ProjectMemory:
        """This memory as the legacy render sees it, ``memory.quarantine``
        off: nothing quarantined, lessons pinnable, bodies unquoted. The
        holdout (control) arm's prompts are built from it (memory-lifecycle
        §8: the control arm gets exactly the legacy memory block)."""
        if not self.quarantine:
            return self
        entries = {key: replace(entry, quarantine=None) for key, entry in self.entries.items()}
        return ProjectMemory(entries=entries, max_items=self.max_items, max_chars=self.max_chars)

    def _pinnable(self, entry: MemoryEntry) -> bool:
        if not entry.included:
            return False
        if not self.quarantine:
            return True
        return entry.quarantine is None and not entry.key.startswith(_MEMORY_LESSON_PREFIX)

    def selected(self) -> list[MemoryEntry]:
        """Entries that survive the caps, in cap priority order."""

        candidates = sorted(
            (entry for entry in self.entries.values() if self._pinnable(entry)),
            key=lambda entry: (entry.cap_group, entry.key),
        )[: max(self.max_items, 0)]
        chosen: list[MemoryEntry] = []
        for entry in candidates:
            if len(_render_block(chosen + [entry], quote=self.quarantine)) > self.max_chars:
                break
            chosen.append(entry)
        return chosen

    def _render(self) -> str:
        return _render_block(self.selected(), quote=self.quarantine)

    def render(self) -> str:
        """Fixed-format prompt block sorted by key; empty when nothing fits."""

        return self._rendered

    def retrieve(self, brief: str, paths: Any, role: str, k: int, max_chars: int, min_score: float) -> list[Any]:
        """The lessons most relevant to ``brief`` and ``paths`` for ``role``
        (``memory.retrieval``, P2.2); see ``alloy.memory_retrieval.retrieve``."""
        from alloy.memory_retrieval import retrieve

        return retrieve(self, brief, paths, role, k, max_chars, min_score)

    def body_of(self, key: str) -> str:
        """The provenance-stripped body stored under ``key``; "" when absent."""

        entry = self.entries.get(key)
        return entry.body if entry is not None else ""

    def prompt_body(self, key: str) -> str:
        """``body_of(key)`` for text bound for a prompt: "" when the entry is
        quarantined."""

        entry = self.entries.get(key)
        return entry.body if entry is not None and entry.quarantine is None else ""


def _render_block(entries: list[MemoryEntry], *, quote: bool = False) -> str:
    if not entries:
        return ""
    lines = [MEMORY_RENDER_HEADER, ""]
    for entry in sorted(entries, key=lambda entry: entry.key):
        body = quote_memory_text(entry.body) if quote and entry.owner == "alloy" else entry.body
        lines.extend((f"### {entry.key}", body, ""))
    return "\n".join(lines).rstrip("\n")


# ---------------------------------------------------------------------------
# alloy:check-hints (alloy-4ef.9)
# ---------------------------------------------------------------------------

CHECK_HINTS_KEY = "alloy:check-hints"
CONTRADICTION_KEY_PREFIX = "alloy:review:contradiction:"
"""The verifier's runnable check commands from the last DONE run on this repo."""

# ---------------------------------------------------------------------------
# alloy memory list (alloy-4ef.15)
# ---------------------------------------------------------------------------

EMBED_KEY = "alloy:meta:embed"
"""Meta key listing the memory keys already embedded into instruction files."""

PROPOSAL_KEY_PREFIX = "alloy:review:proposal:"
"""Meta prefix under which a pending review proposal for <key> is stored."""

_META_KEY_PREFIXES = ("alloy:meta:", "alloy:review:")

FLAG_CONTRADICTION = "contradiction"
FLAG_EMBEDDED = "embedded"
FLAG_PROPOSAL = "proposal"
FLAG_QUARANTINED = "quarantined"


def _embedded_keys(body: str) -> set[str]:
    """Keys named by ``alloy:meta:embed``: a JSON list, or whitespace/comma
    separated text."""

    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if isinstance(data, list):
        return {str(item) for item in data}
    return {token for token in re.split(r"[\s,]+", body) if token}


def memory_inventory(memory: ProjectMemory, today: date) -> list[dict[str, Any]]:
    """One row per non-meta memory: key, owner, provenance, age in days and
    the flags derived from the ``alloy:meta:*`` / ``alloy:review:*`` keys."""

    entries = memory.entries
    embedded = _embedded_keys(entries[EMBED_KEY].body) if EMBED_KEY in entries else set()
    rows: list[dict[str, Any]] = []
    for key in sorted(entries):
        if key.startswith(_META_KEY_PREFIXES):
            continue
        entry = entries[key]
        flags: list[str] = []
        if CONTRADICTION_KEY_PREFIX + key in entries:
            flags.append(FLAG_CONTRADICTION)
        if key in embedded:
            flags.append(FLAG_EMBEDDED)
        if PROPOSAL_KEY_PREFIX + key in entries:
            flags.append(FLAG_PROPOSAL)
        if entry.quarantine is not None:
            flags.append(FLAG_QUARANTINED)
        row: dict[str, Any] = {
            "key": key,
            "owner": entry.owner,
            "run_id": entry.run_id,
            "bead_id": entry.bead_id,
            "date": entry.date.isoformat() if entry.date else None,
            "age_days": (today - entry.date).days if entry.date else None,
            "flags": flags,
        }
        if entry.quarantine is not None:
            row["quarantine"] = entry.quarantine
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# alloy memory review (alloy-4ef.16)
# ---------------------------------------------------------------------------

REVIEW_ACTIONS: tuple[str, ...] = ("keep", "update", "forget", "embed")
ReviewAction = Literal["keep", "update", "forget", "embed"]

REVIEW_SOURCES: tuple[str, ...] = ("hygiene", "reviewer")
ReviewSource = Literal["hygiene", "reviewer"]


class ReviewVerdict(BaseModel):
    """One memory_reviewer verdict: what to do with the memory stored under ``key``."""

    action: ReviewAction
    key: str
    reason: str = ""
    new_content: str | None = None


class ReviewVerdicts(BaseModel):
    """The memory_reviewer role's answer: one verdict per reviewed key."""

    verdicts: list[ReviewVerdict]
    reason: str = ""

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "verdicts": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {"type": "string", "enum": list(REVIEW_ACTIONS)},
                            "key": {"type": "string"},
                            "reason": {"type": "string"},
                            "new_content": {"type": "string"},
                        },
                        "required": ["action", "key", "reason"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["verdicts"],
            "additionalProperties": False,
        }


class ReviewPlanItem(BaseModel):
    """One planned change to project memory and where the plan got it from."""

    key: str
    action: ReviewAction
    reason: str
    source: ReviewSource
    new_content: str | None = None


class ReviewPlan(BaseModel):
    """What ``alloy memory review`` would do; nothing is written without --apply."""

    items: list[ReviewPlanItem] = Field(default_factory=list)
    reviewer_ok: bool = False
    reviewer_reason: str = ""
    unreviewed: list[str] | None = None
    """Reviewable keys that got neither a hygiene item nor a reviewer
    verdict; None (not serialized) when there are none."""
    batches: int | None = None
    """Batched review (``memory.review_batching``): reviewer calls made;
    None (not serialized) on the legacy single-prompt review."""
    carried: list[str] | None = None
    """Batched review: keys not re-sent because their body is unchanged since
    their last review; their recorded verdict stands."""
    duplicates: list[list[str]] | None = None
    """Batched review: advisory token-Jaccard near-duplicate clusters shown to
    the reviewer. Never turned into a forget."""
    coverage: dict[str, dict[str, Any]] | None = Field(default=None, exclude=True)
    """Batched review: the ``alloy:meta:review-coverage`` entries to store on
    apply; None on the legacy review (nothing is stored)."""

    def keys(self) -> set[str]:
        return {item.key for item in self.items}

    @property
    def completed(self) -> bool:
        """True when the reviewer answered and every reviewable key has a
        decision. Only a completed review may rewrite the embed set and
        ``alloy:meta:last-review`` (alloy-jda)."""
        return self.reviewer_ok and not self.unreviewed


def _hygiene_stale(entries, today, ttl_days, forget) -> None:
    for key, entry in entries.items():
        if entry.owner == "alloy" and entry.date is not None:
            age = (today - entry.date).days
            if age > ttl_days:
                forget(key, f"alloy-owned memory is {age} days old (ttl {ttl_days})")
        if key.startswith(CONTRADICTION_KEY_PREFIX):
            subject = key[len(CONTRADICTION_KEY_PREFIX) :]
            if subject not in entries:
                forget(key, f"contradiction flag for missing key {subject!r}")


def _hygiene_duplicates(entries, forget) -> None:
    by_body: dict[str, list[MemoryEntry]] = {}
    for entry in entries.values():
        if entry.body.strip():
            by_body.setdefault(entry.body, []).append(entry)
    for group in by_body.values():
        if len(group) < 2:
            continue
        ordered = sorted(
            group,
            key=lambda entry: (
                entry.date is not None,
                entry.date or date.min,
                entry.key,
            ),
        )
        keeper = ordered[0]
        for entry in ordered[1:]:
            forget(entry.key, f"byte-identical to older key {keeper.key!r}")


def memory_hygiene(memory: ProjectMemory, ttl_days: int, today: date) -> list[ReviewPlanItem]:
    """The deterministic review items, one per key, in key order:

    - an alloy-owned memory whose provenance date is older than ``ttl_days``
      is forgotten;
    - an ``alloy:review:contradiction:<key>`` flag whose subject is gone is
      forgotten;
    - of two or more keys with byte-identical (provenance-stripped) bodies,
      the oldest is kept and the newer ones are forgotten. Undated entries
      count as oldest; equal dates tie-break on key order.
    """

    entries = {key: entry for key, entry in memory.entries.items() if key not in _REVIEW_PROTECTED_KEYS}
    items: dict[str, ReviewPlanItem] = {}

    def forget(key: str, reason: str) -> None:
        items.setdefault(
            key,
            ReviewPlanItem(key=key, action="forget", reason=reason, source="hygiene"),
        )

    _hygiene_stale(entries, today, ttl_days, forget)
    _hygiene_duplicates(entries, forget)

    return [items[key] for key in sorted(items)]


def merge_review_plan(
    hygiene: list[ReviewPlanItem],
    verdicts: ReviewVerdicts | None,
    known_keys: set[str],
    *,
    reviewer_reason: str = "",
    reviewer_ok: bool | None = None,
    covered: set[str] | frozenset[str] = frozenset(),
) -> ReviewPlan:
    """Hygiene items first, then the reviewer's verdicts on keys the snapshot
    knows and hygiene has not already decided. ``verdicts`` is None when the
    reviewer failed or answered malformed: the plan is then hygiene only.
    ``reviewer_ok`` overrides that reading (a batched review where only some
    batches answered); ``covered`` keys need no verdict (unchanged since
    their last review)."""

    items = list(hygiene)
    taken = {item.key for item in items}
    if verdicts is not None:
        for verdict in verdicts.verdicts:
            if verdict.key not in known_keys or verdict.key in taken or verdict.key in _REVIEW_PROTECTED_KEYS:
                continue
            taken.add(verdict.key)
            items.append(
                ReviewPlanItem(
                    key=verdict.key,
                    action=verdict.action,
                    reason=verdict.reason,
                    source="reviewer",
                    new_content=verdict.new_content,
                )
            )
    unreviewed = sorted(key for key in known_keys if reviewable_key(key) and key not in taken and key not in covered)
    return ReviewPlan(
        items=items,
        reviewer_ok=verdicts is not None if reviewer_ok is None else reviewer_ok,
        reviewer_reason=reviewer_reason,
        unreviewed=unreviewed or None,
    )


# ---------------------------------------------------------------------------
# alloy memory review --apply (alloy-4ef.17)
# ---------------------------------------------------------------------------

LAST_REVIEW_KEY = "alloy:meta:last-review"
"""Meta key holding the ISO date of the last COMPLETED memory review."""

REVIEW_ATTEMPT_KEY = "alloy:meta:review-attempt"
"""Meta key holding JSON about the last applied review attempt, completed or
not: ``date``, ``completed`` and, when incomplete, ``reason`` and
``unreviewed``. Never embedded (``alloy:meta:`` prefix)."""

MEMORY_REVIEW_LABEL = "alloy-memory-review"
"""Label on the task bead that lists pending proposals on human-owned memories."""

EMBED_STALE_KEY = "alloy:meta:embed-stale"
"""Meta flag set when the embedded block may lag the memory set; the scheduler
treats it as a due trigger for review + embed and clears it once applied."""

LESSON_META_KEY = "alloy:meta:lessons"
"""Lesson metadata sidecar (``alloy.memory_meta``): versioned JSON keyed by
lesson key. Never rendered, embedded or listed (``alloy:meta:`` prefix); the
review neither sees it nor may forget or rewrite it."""

REVIEW_COVERAGE_KEY = "alloy:meta:review-coverage"
"""Per-entry review coverage (``alloy.memory_review``, ``memory.review_batching``):
versioned JSON, key -> digest of the body last reviewed, its verdict and
date. Never rendered or embedded; the review neither sees it nor may forget
or rewrite it."""

_REVIEW_PROTECTED_KEYS = frozenset({LESSON_META_KEY, REVIEW_COVERAGE_KEY})
REVIEW_PROTECTED_KEYS = _REVIEW_PROTECTED_KEYS

_EMBED_EXCLUDED_PREFIXES = _META_KEY_PREFIXES
_EMBED_EXCLUDED_KEYS = frozenset({"alloy:calibration"})


class ReviewApply(BaseModel):
    """The bd writes an applied review plan comes down to, in execution order.

    Alloy-owned ``forget``/``update`` verdicts become ``forgets`` and
    ``remembers``; ``forget``/``update`` on human-owned keys are never
    executed and become ``proposals`` (each also a remember under
    ``alloy:review:proposal:<key>``). ``embed_keys`` is what
    ``alloy:meta:embed`` is set to. Only a completed review writes
    ``alloy:meta:embed`` and ``alloy:meta:last-review``; every apply writes
    ``alloy:meta:review-attempt``.
    """

    forgets: list[str] = Field(default_factory=list)
    remembers: list[tuple[str, str]] = Field(default_factory=list)
    proposals: list[str] = Field(default_factory=list)
    embed_keys: list[str] = Field(default_factory=list)
    completed: bool = True


def _embeddable(key: str) -> bool:
    return not (key in _EMBED_EXCLUDED_KEYS or key.startswith(_EMBED_EXCLUDED_PREFIXES))


REVIEW_COVERAGE_VERSION = 1


REVIEW_COVERAGE_MAX_BYTES = 64 * 1024
"""Bound on the stored coverage JSON, well below the 128 KiB single-argument
limit of the ``bd remember`` command line."""


def review_coverage_body(entries: dict[str, dict[str, Any]]) -> str:
    """The JSON stored under ``alloy:meta:review-coverage``, at most
    ``REVIEW_COVERAGE_MAX_BYTES``: over the bound the entries reviewed
    longest ago (then by key) are dropped, so those entries are simply
    reviewed again next time."""

    def dump(kept: dict[str, dict[str, Any]]) -> str:
        return json.dumps({"v": REVIEW_COVERAGE_VERSION, "entries": kept}, sort_keys=True)

    text = dump(entries)
    if len(text.encode("utf-8")) <= REVIEW_COVERAGE_MAX_BYTES:
        return text
    order = sorted(entries, key=lambda key: (str((entries[key] or {}).get("at") or ""), key))

    def without(count: int) -> str:
        return dump({key: entries[key] for key in order[count:]})

    low, high = 1, len(order)  # fewest drops that fit; dropping all always fits
    while low < high:
        middle = (low + high) // 2
        if len(without(middle).encode("utf-8")) <= REVIEW_COVERAGE_MAX_BYTES:
            high = middle
        else:
            low = middle + 1
    return without(low)


def review_owned(key: str, *, quarantine: bool = False) -> bool:
    """Whether a review may forget or rewrite ``key`` itself: alloy-owned
    (``alloy:``) memory, except, with ``quarantine`` (``memory.quarantine``),
    the human guidance under ``alloy:human:``, which only a human changes."""
    return key.startswith(MEMORY_OWNER_PREFIX) and not (quarantine and key.startswith(HUMAN_MEMORY_PREFIX))


def reviewable_key(key: str) -> bool:
    """Whether a review must give ``key`` a verdict (not bookkeeping,
    calibration or a protected key)."""
    return _embeddable(key) and key not in _REVIEW_PROTECTED_KEYS


def _unprotected(items: list[ReviewPlanItem]) -> list[ReviewPlanItem]:
    """``items`` without those on keys no review may touch (the lesson
    metadata sidecar)."""
    return [item for item in items if item.key not in _REVIEW_PROTECTED_KEYS]


def proposal_body(item: ReviewPlanItem) -> str:
    """The JSON stored under ``alloy:review:proposal:<key>``: the verdict, its
    reason and, for updates, the proposed content."""

    payload: dict[str, str] = {"action": item.action, "reason": item.reason}
    if item.new_content is not None:
        payload["new_content"] = item.new_content
    return json.dumps(payload)


def harvest_write_conflict(stored: str | None, seen: str | None, lesson: str) -> str:
    """Why a guarded harvest write of ``lesson`` must become a proposal
    (``memory.harvest_write_guard``, plan P1.2); "" when it may be written.

    ``stored`` is the raw content under the key read at write time (None when
    absent), ``seen`` the body the harvest agent was shown at run start (None
    when it was not shown). A new key is clear when it is still absent; an
    existing key only when the agent saw exactly the stored body and the
    lesson repeats it unchanged (which refreshes its provenance). No text test
    is applied: a prefix ("Never do this: ...") or an appended reversal keeps
    the stored text verbatim yet contradicts it, so any change to an existing
    lesson is a proposal the memory review decides."""

    if stored is None:
        return "" if seen is None else "the lesson was removed after the run started"
    if seen is None:
        return "the harvest agent was not shown the stored lesson"
    body = parse_provenance(stored)[0].strip()
    if seen.strip() != body:
        return "the stored lesson changed after the run started"
    if lesson.strip() != body:
        return "the lesson changes an existing lesson"
    return ""


def harvest_proposal_body(lesson: str, reason: str, *, run_id: str, bead_id: str) -> str:
    """The JSON stored under ``alloy:review:proposal:<key>`` for a guarded
    harvest write that was not applied: the ``proposal_body`` fields plus
    where the lesson came from."""

    return json.dumps(
        {
            "action": "update",
            "reason": f"harvest write not applied: {reason}",
            "new_content": lesson,
            "source": "harvest",
            "run": run_id,
            "bead": bead_id,
        }
    )


def _carried_embeds(plan: ReviewPlan, *, quarantine: bool) -> set[str]:
    """Batched review: keys not re-sent (``plan.carried``) whose recorded
    verdict is ``embed`` stay embedded -- never generated memory under
    ``quarantine``, which only a human proposal may embed."""
    coverage = plan.coverage or {}
    decided = plan.keys()
    return {
        key
        for key in plan.carried or []
        if key not in decided
        and (coverage.get(key) or {}).get("action") == "embed"
        and _embeddable(key)
        and not (quarantine and generated_memory(key))
    }


def _coverage_writes(plan: ReviewPlan) -> list[tuple[str, str]]:
    """The ``alloy:meta:review-coverage`` write of a batched review; none on
    the legacy review."""
    if plan.coverage is None:
        return []
    return [(REVIEW_COVERAGE_KEY, review_coverage_body(plan.coverage))]


def plan_review_apply(
    plan: ReviewPlan, *, run_id: str, bead_id: str, today: date, quarantine: bool = False
) -> ReviewApply:
    """Turn a review plan into bd writes. Pure: nothing is executed here.

    Ownership is by key prefix (``review_owned``: ``alloy:`` is alloy-owned,
    except the human guidance under ``alloy:human:`` with ``quarantine``,
    whose forgets and updates are proposals like any human key's). An alloy-owned
    ``update`` without ``new_content`` is skipped; ``keep`` and ``embed``
    never forget anything. An incomplete review (reviewer failed, or a
    reviewable key got no verdict) still applies its per-key items but leaves
    the embed set and the last completed review date alone. With
    ``quarantine`` (``memory.quarantine``) an ``embed`` verdict on generated
    memory is a proposal for a human, never an embed.
    """

    apply = ReviewApply(completed=plan.completed)
    embed: set[str] = set()
    for item in _unprotected(plan.items):
        alloy_owned = review_owned(item.key, quarantine=quarantine)
        if item.action == "embed":
            if not _embeddable(item.key):
                continue
            if quarantine and generated_memory(item.key):
                apply.proposals.append(item.key)
                apply.remembers.append((PROPOSAL_KEY_PREFIX + item.key, proposal_body(item)))
            else:
                embed.add(item.key)
            continue
        if item.action == "keep":
            continue
        if not alloy_owned:
            apply.proposals.append(item.key)
            apply.remembers.append((PROPOSAL_KEY_PREFIX + item.key, proposal_body(item)))
            continue
        if item.action == "forget":
            apply.forgets.append(item.key)
        elif item.new_content is not None:
            apply.remembers.append((item.key, with_provenance(item.new_content, run_id, bead_id, today)))
    embed |= _carried_embeds(plan, quarantine=quarantine)
    apply.remembers.extend(_coverage_writes(plan))
    attempt: dict[str, Any] = {"date": today.isoformat(), "completed": apply.completed}
    if apply.completed:
        apply.embed_keys = sorted(embed)
        apply.remembers.append((EMBED_KEY, json.dumps(apply.embed_keys)))
        apply.remembers.append((LAST_REVIEW_KEY, today.isoformat()))
    else:
        attempt["reason"] = (
            plan.reviewer_reason or "memory_reviewer gave no answer"
            if not plan.reviewer_ok
            else "memory_reviewer gave no verdict for some keys"
        )
        attempt["unreviewed"] = list(plan.unreviewed or [])
    apply.remembers.append((REVIEW_ATTEMPT_KEY, json.dumps(attempt)))
    return apply


def review_bead_text(proposals: list[str]) -> tuple[str, str]:
    """Title and description of the task bead listing pending proposals."""

    title = f"Review {len(proposals)} memory proposals"
    lines = [
        "Alloy proposed changes to these human-owned project memories. Each "
        f"proposal is stored under {PROPOSAL_KEY_PREFIX}<key>; apply or "
        "dismiss it with bd remember/forget.",
    ]
    if any(generated_memory(key) for key in proposals):
        lines.append(
            "Embed proposals for Alloy-generated memories need a human decision: to pin "
            "or embed one, copy its text into a human-owned key with bd remember."
        )
    lines.extend(("", *(f"- {key}" for key in proposals)))
    return title, "\n".join(lines)


# ---------------------------------------------------------------------------
# alloy:calibration (alloy-4ef.12)
# ---------------------------------------------------------------------------

CALIBRATION_KEY = "alloy:calibration"
"""Per-complexity-level aggregate of finished runs, read by the estimate role only."""


def _load_calibration(body: str) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(body) if body.strip() else {}
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {level: entry for level, entry in data.items() if level in COMPLEXITY_LEVELS and isinstance(entry, dict)}


def update_calibration(previous_json: str, level: str, iterations: int, agent_calls: int, overrun: bool) -> str:
    """Fold one finished run into the stored alloy:calibration JSON: per level
    ``runs``, ``mean_iterations``, ``mean_agent_calls`` (one decimal) and
    ``overruns`` (runs that hit a limit). An unreadable previous body starts over."""

    data = _load_calibration(previous_json)
    entry = data.get(level) or {}
    runs = int(entry.get("runs", 0) or 0)

    def running_mean(key: str, value: float) -> float:
        previous = float(entry.get(key, 0.0) or 0.0)
        return round((previous * runs + value) / (runs + 1), 1)

    data[level] = {
        "runs": runs + 1,
        "mean_iterations": running_mean("mean_iterations", iterations),
        "mean_agent_calls": running_mean("mean_agent_calls", agent_calls),
        "overruns": int(entry.get("overruns", 0) or 0) + (1 if overrun else 0),
    }
    ordered = {level: data[level] for level in COMPLEXITY_LEVELS if level in data}
    return json.dumps(ordered, separators=(",", ":"), sort_keys=False)


def format_calibration(body: str) -> str:
    """One deterministic ``calibration: <level> N runs avg X.X it avg Y.Y calls
    Z overruns, ...`` line in level order; empty when nothing is stored."""

    data = _load_calibration(body)
    parts = []
    for level in COMPLEXITY_LEVELS:
        entry = data.get(level)
        if not entry:
            continue
        parts.append(
            f"{level} {int(entry.get('runs', 0) or 0)} runs"
            f" avg {float(entry.get('mean_iterations', 0.0) or 0.0):.1f} it"
            f" avg {float(entry.get('mean_agent_calls', 0.0) or 0.0):.1f} calls"
            f" {int(entry.get('overruns', 0) or 0)} overruns"
        )
    return f"calibration: {', '.join(parts)}" if parts else ""


# ---------------------------------------------------------------------------
# alloy:lesson:<key> (alloy-4ef.10)
# ---------------------------------------------------------------------------

LESSON_KEY_PREFIX = f"{_MEMORY_LESSON_PREFIX}:"
"""Namespace of the repo-level lessons the harvest role writes."""

OPERATOR_KEY_PREFIX = "alloy:operator:"
"""Namespace of the operator's (manager's) own memory: how to run Alloy on
this repository. Never retrieved for a worker role; ``alloy manager brief``
shows it (memory-lifecycle E2)."""

HARVEST_SCOPES: tuple[str, ...] = ("repo", "task", "none")
HarvestScope = Literal["repo", "task", "none"]


class HarvestAnswer(BaseModel):
    """The harvest role's answer: is there a lesson worth keeping, and for whom?"""

    scope: HarvestScope
    key: str = ""
    lesson: str = ""
    confidence: float = 0.0
    reason: str = ""

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": list(HARVEST_SCOPES)},
                "key": {"type": "string"},
                "lesson": {"type": "string"},
                "confidence": {"type": "number"},
            },
            "required": ["scope", "key", "lesson", "confidence"],
            "additionalProperties": False,
        }

    def memory_key(self) -> str:
        """The full alloy:lesson:<key> memory key, or "" when no key was named.
        A key that already carries the namespace (an existing lesson) is kept."""

        key = self.key.strip().removeprefix(LESSON_KEY_PREFIX).strip()
        return f"{LESSON_KEY_PREFIX}{key}" if key else ""


LESSON_KINDS: tuple[str, ...] = ("convention", "pitfall", "check", "process", "unknown")
"""Lesson kinds in ``alloy:meta:lessons``. ``convention``: how this repository
does things; ``pitfall``: a trap that cost a run time; ``check``: which check
to run, and how; ``process``: how Alloy or the operator works (kept away from
worker roles, E2); ``unknown``: not classified (every lesson without
metadata)."""


class HarvestMetaAnswer(HarvestAnswer):
    """``HarvestAnswer`` plus the lesson metadata (``memory.lesson_metadata``).
    The fields are taken as given and validated by ``alloy.memory_meta``, so a
    malformed value costs the metadata, never the lesson."""

    kind: Any = None
    paths: Any = None
    roles: Any = None
    enforceable: Any = None

    @classmethod
    def schema_for_agents(cls) -> dict[str, Any]:
        schema = HarvestAnswer.schema_for_agents()
        schema["properties"] |= {
            "kind": {"type": "string", "enum": list(LESSON_KINDS)},
            "paths": {"type": "array", "items": {"type": "string"}},
            "roles": {"type": "array", "items": {"type": "string"}},
            "enforceable": {"type": "boolean"},
        }
        schema["required"] = [*schema["required"], "kind", "paths", "roles", "enforceable"]
        return schema


MAX_CHECK_HINTS = 8


def format_check_hints(checks: list[CheckResult]) -> str:
    """One ``<kind>: <command>`` line per distinct runnable loop check, most
    recent first (a command that ran twice keeps its latest kind), capped at
    MAX_CHECK_HINTS. Empty when nothing was runnable. Landing-gate and
    unknown-origin results (`CheckResult.origin`) are never learned."""

    lines: list[str] = []
    seen: set[str] = set()
    for check in reversed(checks):
        command = check.command.strip()
        if check.origin != "loop" or not check.runnable or not command or command in seen:
            continue
        seen.add(command)
        lines.append(f"{check.kind}: {command}")
        if len(lines) == MAX_CHECK_HINTS:
            break
    return "\n".join(lines)


def parse_check_hints(body: str) -> list[str]:
    """The commands of a stored alloy:check-hints body, in stored order."""

    commands: list[str] = []
    for line in body.splitlines():
        kind, sep, command = line.partition(":")
        command = command.strip()
        if sep and kind.strip() in CHECK_KINDS and command and command not in commands:
            commands.append(command)
    return commands


def parse_pinned_check_hints(body: str) -> list[str]:
    """The commands of the operator's check-hints memory: one per line, as
    ``<kind>: <command>`` or a bare command; blank and ``#`` lines skipped."""

    commands: list[str] = []
    for line in body.splitlines():
        line = line.strip().removeprefix("- ").strip()
        if not line or line.startswith("#"):
            continue
        kind, sep, command = line.partition(":")
        if sep and kind.strip() in CHECK_KINDS:
            line = command.strip()
        if line and line not in commands:
            commands.append(line)
    return commands
