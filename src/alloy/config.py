"""Recipe configuration.

Graph *logic* is Python. YAML only answers "which harness plays which role, and
what are the hard limits" -- the things worth changing without editing code.
There is deliberately no DSL here.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import yaml

from alloy.models import COMPLEXITY_LEVELS, _load_calibration
from alloy.sandbox import SandboxSpec

log = logging.getLogger(__name__)

BUILTIN_RECIPE_DIR = Path(__file__).parent / "recipes"

DEFAULT_ROLE_TIMEOUT_MIN = 20.0

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

# Cursor has no effort knob: the effort lives in the model id (glm-5.2-high).
_RUNNERS_WITHOUT_EFFORT = ("cursor", "cursor-plan")


@dataclass(frozen=True)
class RoleSpec:
    runner: str
    model: str | None = None
    timeout_minutes: float = DEFAULT_ROLE_TIMEOUT_MIN
    fallback: "RoleSpec | None" = None
    """Used when the primary runner is unavailable or exits non-zero.

    A fallback is a whole RoleSpec (runner, model, timeout, and possibly its
    own fallback), so `implement: {runner: astra, fallback: {runner:
    claude-write, model: fable}}` hands the same prompt to Claude when the
    Codex CLI is missing, rate-limited, or times out.
    """
    tiered: bool = False
    effort: str | None = None
    """Reasoning effort for this entry (claude ``--effort``, codex
    ``model_reasoning_effort``). Per entry, not a global default, so a tier can
    pair a cheap model with low effort and its fallback with high."""
    panel: "tuple[RoleSpec, ...]" = ()
    """Independent members that all run for this role (tests_review only). Each
    is one whole RoleSpec; `fallback` then applies to the panel as a whole, used
    only when no member produced a usable answer."""

    @property
    def timeout(self) -> timedelta:
        return timedelta(minutes=self.timeout_minutes)

    @property
    def label(self) -> str:
        label = f"{self.runner}:{self.model}" if self.model else self.runner
        return f"{label}@{self.effort}" if self.effort else label

    @classmethod
    def parse(cls, raw: Any, *, default_runner: str = "claude") -> "RoleSpec":
        if isinstance(raw, str):
            return cls(runner=raw)
        raw = raw or {}
        fallback_raw = raw.get("fallback")
        effort = raw.get("effort")
        if effort is not None and effort not in EFFORT_LEVELS:
            raise ConfigError(f"invalid effort {effort!r}; expected one of {', '.join(EFFORT_LEVELS)}")
        return cls(
            runner=raw.get("runner", default_runner),
            model=raw.get("model"),
            timeout_minutes=float(raw.get("timeout_minutes", DEFAULT_ROLE_TIMEOUT_MIN)),
            fallback=cls.parse(fallback_raw, default_runner=default_runner) if fallback_raw else None,
            tiered=bool(raw.get("tiered", False)),
            effort=effort,
            panel=tuple(cls.parse(item, default_runner=default_runner) for item in (raw.get("panel") or [])),
        )


@dataclass(frozen=True)
class ComplexitySpec:
    routing: str = "shadow"
    escalate_after_retries: int = 2
    tiers: dict[str, RoleSpec] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: dict[str, Any] | None) -> "ComplexitySpec":
        raw = raw or {}
        routing = raw.get("routing", "shadow")
        if routing not in ("shadow", "live"):
            raise ConfigError(f"invalid complexity routing: {routing!r}")
        try:
            retries = int(raw.get("escalate_after_retries", 2))
        except (TypeError, ValueError) as exc:
            raise ConfigError("complexity escalate_after_retries must be an integer") from exc
        tiers = {}
        for level, entries in (raw.get("tiers") or {}).items():
            if level not in COMPLEXITY_LEVELS:
                raise ConfigError(f"unknown complexity tier: {level!r}")
            if not isinstance(entries, list) or not entries:
                raise ConfigError(f"complexity tier {level!r} must be a non-empty list")
            chain = None
            for entry in reversed(entries):
                if not isinstance(entry, dict):
                    raise ConfigError(f"complexity tier {level!r} entries must be mappings")
                spec = RoleSpec.parse(entry)
                if spec.effort and spec.runner in _RUNNERS_WITHOUT_EFFORT:
                    raise ConfigError(
                        f"complexity tier {level!r}: runner {spec.runner!r} has no effort "
                        "knob; encode it in the model id instead"
                    )
                chain = replace(spec, fallback=chain)
            tiers[level] = chain
        return cls(routing=routing, escalate_after_retries=retries, tiers=tiers)


DEFAULT_CHEAP_ROLES: tuple[str, ...] = (
    "verifier",
    "acceptance",
    "harvest",
    "triage",
    "estimate",
    "judge",
    "review",
)
"""Roles whose calls spend `limits.max_cheap_agent_calls` instead of
`limits.max_agent_calls`: short, bounded calls that a long verify loop makes
many of, and that should not starve the implementer of budget."""


def _tier_map(raw: dict[str, Any], key: str) -> dict[str, int]:
    by_tier: dict[str, int] = {}
    for level, value in (raw.get(key) or {}).items():
        if level not in COMPLEXITY_LEVELS:
            raise ConfigError(f"unknown {key} tier: {level!r}")
        by_tier[level] = int(value)
    return by_tier


@dataclass(frozen=True)
class Limits:
    """Hard stops Alloy enforces itself. An agent can never opt out of these."""

    max_iterations: int = 5
    max_consiliums: int = 1
    max_review_rounds: int = 2
    """gated-review only: how many times the `review` role may send a done
    run back to implement. A repair past this is accepted and recorded as a
    follow-up, never parked."""
    max_wall_time_minutes: float = 90.0
    max_agent_calls: int = 20
    max_agent_calls_by_tier: dict[str, int] = field(default_factory=dict)
    max_cheap_agent_calls: int = 40
    """Ceiling on calls of `cheap_roles`; they never count toward
    `max_agent_calls`, and the rest never count toward this one."""
    max_cheap_agent_calls_by_tier: dict[str, int] = field(default_factory=dict)
    cheap_roles: tuple[str, ...] = DEFAULT_CHEAP_ROLES
    timeout_resumes: int = 1
    """How many times a call stopped at its role's time limit continues its
    own session (warm prompt cache, its edits still in the tree) before the
    chain moves on to the fallback. 0 = fall back at once, as before."""
    job_wait_minutes: float = 20.0
    """Longest single `alloy job wait` of an agent (and, for Claude Code,
    its shell-tool timeout): short enough that each return from a wait finds
    the agent's prompt cache (about 30 min) still warm. See alloy.jobs."""
    job_abandon_minutes: float = 45.0
    """A job nobody has waited on for this long is killed as abandoned --
    the backstop for an agent call whose end Alloy never saw."""

    @classmethod
    def parse(cls, raw: dict[str, Any] | None) -> "Limits":
        raw = raw or {}
        defaults = cls()
        cheap_roles = raw.get("cheap_roles", defaults.cheap_roles)
        if isinstance(cheap_roles, str) or not all(isinstance(role, str) for role in cheap_roles or ()):
            raise ConfigError(f"limits.cheap_roles must be a list of role names: {cheap_roles!r}")
        job_wait = float(raw.get("job_wait_minutes", defaults.job_wait_minutes))
        job_abandon = float(raw.get("job_abandon_minutes", defaults.job_abandon_minutes))
        if not 0 < job_wait < job_abandon:
            raise ConfigError(
                f"limits: need 0 < job_wait_minutes ({job_wait:g}) < job_abandon_minutes ({job_abandon:g}), "
                "or a job is killed as abandoned between two waits"
            )
        return cls(
            max_iterations=int(raw.get("max_iterations", defaults.max_iterations)),
            max_consiliums=int(raw.get("max_consiliums", defaults.max_consiliums)),
            max_review_rounds=max(0, int(raw.get("max_review_rounds", defaults.max_review_rounds))),
            max_wall_time_minutes=float(raw.get("max_wall_time_minutes", defaults.max_wall_time_minutes)),
            max_agent_calls=int(raw.get("max_agent_calls", defaults.max_agent_calls)),
            max_agent_calls_by_tier=_tier_map(raw, "max_agent_calls_by_tier"),
            max_cheap_agent_calls=int(raw.get("max_cheap_agent_calls", defaults.max_cheap_agent_calls)),
            max_cheap_agent_calls_by_tier=_tier_map(raw, "max_cheap_agent_calls_by_tier"),
            cheap_roles=tuple(cheap_roles or ()),
            timeout_resumes=max(0, int(raw.get("timeout_resumes", defaults.timeout_resumes))),
            job_wait_minutes=job_wait,
            job_abandon_minutes=job_abandon,
        )

    def is_cheap_role(self, role: str) -> bool:
        """`critic:codex`-style names match on the part before the colon."""
        return role in self.cheap_roles or role.split(":", 1)[0] in self.cheap_roles


DEFAULT_TIER_AGENT_CALL_MULTIPLIER = 1.5
"""Calibration mean multiplier behind the per-tier agent-call ceiling."""


def resolve_max_agent_calls(config: "RecipeConfig", complexity: str | None, calibration_body: str = "") -> int:
    """Agent-call ceiling for a run of the given complexity tier.

    The flat ``limits.max_agent_calls`` is the floor. A known tier raises it
    to whichever is higher: the recipe's explicit
    ``limits.max_agent_calls_by_tier`` value, or
    DEFAULT_TIER_AGENT_CALL_MULTIPLIER x the stored alloy:calibration
    mean_agent_calls for that tier. A run without a complexity estimate yet
    gets the flat limit.
    """
    limits = config.limits
    if complexity not in COMPLEXITY_LEVELS:
        return limits.max_agent_calls
    ceiling = max(
        limits.max_agent_calls,
        limits.max_agent_calls_by_tier.get(complexity, limits.max_agent_calls),
    )
    entry = _load_calibration(calibration_body).get(complexity) or {}
    mean = float(entry.get("mean_agent_calls", 0.0) or 0.0)
    if mean > 0:
        ceiling = max(ceiling, math.ceil(mean * DEFAULT_TIER_AGENT_CALL_MULTIPLIER))
    return ceiling


def resolve_max_cheap_agent_calls(config: "RecipeConfig", complexity: str | None) -> int:
    """Cheap-role call ceiling for a run of the given complexity tier: the flat
    ``limits.max_cheap_agent_calls``, raised (never lowered) by the tier's
    ``limits.max_cheap_agent_calls_by_tier`` value."""
    limits = config.limits
    if complexity not in COMPLEXITY_LEVELS:
        return limits.max_cheap_agent_calls
    return max(
        limits.max_cheap_agent_calls,
        limits.max_cheap_agent_calls_by_tier.get(complexity, limits.max_cheap_agent_calls),
    )


@dataclass(frozen=True)
class ConsiliumSpec:
    critics: tuple[RoleSpec, ...] = ()
    synthesizer: RoleSpec = field(default_factory=lambda: RoleSpec("claude"))

    @classmethod
    def parse(cls, raw: dict[str, Any] | None) -> "ConsiliumSpec":
        raw = raw or {}
        critics = tuple(RoleSpec.parse(item) for item in (raw.get("critics") or []))
        return cls(critics=critics, synthesizer=RoleSpec.parse(raw.get("synthesizer")))


@dataclass(frozen=True)
class VerificationSpec:
    """Limits and command restrictions for verification."""

    max_checks_per_iteration: int = 5
    max_total_checks: int = 20
    max_command_timeout_minutes: float = 15.0
    max_baseline_repairs: int = 2
    max_test_reviews: int = 1
    min_acceptance_confidence: float = 0.6
    rerun_tests: str | None = None
    """Command template with `{files}` (e.g. `pytest -q {files}`) that runs
    just the given test files. Set, a red check's failing tests outside the
    bead's diff get one isolated rerun (flaky) and one rerun on the base
    commit (pre-existing); see `alloy.recipes.known_red`."""
    base_setup: str | None = None
    """Run in the base-commit worktree before `rerun_tests` there."""
    gate_only: tuple[re.Pattern[str], ...] = ()
    """Regexes for commands reserved for the landing gate."""
    queue_wait: re.Pattern[str] | None = None
    """Matches the line a project's test launcher prints while it waits for
    other runs; group 1 is the seconds waited so far. That time is added to
    the check's timeout, so a check is stopped for its own work only (see
    `verify.QueueWait`)."""

    @classmethod
    def parse(cls, raw: dict[str, Any] | None, *, legacy: dict[str, Any] | None = None) -> "VerificationSpec":
        """`legacy` is the deprecated `verify:` mapping; only its
        `timeout_minutes` still means anything."""
        raw = raw or {}
        legacy = legacy or {}
        defaults = cls()
        timeout = raw.get("max_command_timeout_minutes")
        if timeout is None:
            timeout = legacy.get("timeout_minutes", defaults.max_command_timeout_minutes)
        patterns = raw.get("gate_only", [])
        if not isinstance(patterns, list) or not all(isinstance(pattern, str) and pattern for pattern in patterns):
            raise ConfigError("verification.gate_only must be a list of non-empty regex strings")
        try:
            gate_only = tuple(re.compile(pattern) for pattern in patterns)
        except re.error as exc:
            raise ConfigError(f"invalid verification.gate_only regex: {exc}") from exc
        queue_wait = raw.get("queue_wait")
        if queue_wait is not None:
            try:
                queue_wait = re.compile(queue_wait)
            except (re.error, TypeError) as exc:
                raise ConfigError(f"invalid verification.queue_wait regex: {exc}") from exc
            if queue_wait.groups != 1:
                raise ConfigError("verification.queue_wait needs exactly one group: the seconds waited so far")
        return cls(
            max_checks_per_iteration=int(raw.get("max_checks_per_iteration", defaults.max_checks_per_iteration)),
            max_total_checks=int(raw.get("max_total_checks", defaults.max_total_checks)),
            max_command_timeout_minutes=float(timeout),
            max_baseline_repairs=int(raw.get("max_baseline_repairs", defaults.max_baseline_repairs)),
            max_test_reviews=int(raw.get("max_test_reviews", defaults.max_test_reviews)),
            min_acceptance_confidence=float(raw.get("min_acceptance_confidence", defaults.min_acceptance_confidence)),
            rerun_tests=_rerun_template(raw),
            base_setup=str(raw["base_setup"]) if raw.get("base_setup") else None,
            gate_only=gate_only,
            queue_wait=queue_wait,
        )


def _rerun_template(raw: dict[str, Any]) -> str | None:
    template = raw.get("rerun_tests")
    if raw.get("base_setup") and not template:
        raise ConfigError(f"verification has base_setup without rerun_tests: {raw!r}")
    if not template:
        return None
    if "{files}" not in str(template):
        raise ConfigError(f"verification.rerun_tests must contain {{files}}: {template!r}")
    return str(template)


def _strict_bool(raw: Any, where: str) -> bool:
    if not isinstance(raw, bool):
        raise ConfigError(f"invalid {where}: {raw!r}; expected true or false")
    return raw


def _bounded_int(raw: Any, where: str, low: int, high: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
        raise ConfigError(f"invalid {where}: {raw!r}; expected an integer {low}..{high}")
    return raw


def _bounded_score(raw: Any, where: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or not 0 <= raw <= 1:
        raise ConfigError(f"invalid {where}: {raw!r}; expected a finite number 0..1")
    return float(raw)


@dataclass(frozen=True)
class RetrievalSpec:
    """`memory.retrieval`: per-run selection of relevant lessons (off by default;
    off keeps the legacy memory block byte-identical)."""

    enabled: bool = False
    k: int = 3
    max_chars: int = 2400
    min_score: float = 0.2

    @classmethod
    def parse(cls, raw: Any) -> "RetrievalSpec":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ConfigError(f"memory.retrieval must be a mapping: {raw!r}")
        defaults = cls()
        unknown = raw.keys() - defaults.__dict__.keys()
        if unknown:
            raise ConfigError(f"unknown memory.retrieval keys: {', '.join(sorted(map(repr, unknown)))}")
        values = defaults.__dict__ | raw
        return cls(
            enabled=_strict_bool(values["enabled"], "memory.retrieval.enabled"),
            k=_bounded_int(values["k"], "memory.retrieval.k", 1, 10),
            max_chars=_bounded_int(values["max_chars"], "memory.retrieval.max_chars", 200, 8000),
            min_score=_bounded_score(values["min_score"], "memory.retrieval.min_score"),
        )


_MEMORY_SWITCHES = ("harvest_write_guard", "review_batching", "quarantine", "lesson_metadata", "harvest_bounded")
"""Memory-lifecycle switches under `memory:`; each defaults to false (legacy)."""


@dataclass(frozen=True)
class MemorySpec:
    enabled: bool = True
    max_items: int = 12
    max_chars: int = 4000
    ttl_days: int = 90
    harvest_min_confidence: float = 0.7
    review_every_days: int = 7
    review_every_runs: int = 20
    instruction_files: list[str] = field(default_factory=lambda: ["AGENTS.md", "CLAUDE.md"])
    retrieval: RetrievalSpec = field(default_factory=RetrievalSpec)
    holdout_percent: int = 0
    """Share of beads (0..100) held out of retrieval as the control arm."""
    harvest_write_guard: bool = False
    review_batching: bool = False
    quarantine: bool = False
    lesson_metadata: bool = False
    """P2.1: harvest classifies each repo lesson (kind, paths, roles,
    enforceable) into the ``alloy:meta:lessons`` sidecar."""
    harvest_bounded: bool = False
    """P1.3: harvest sees every lesson key but only the bodies of at most
    ``HARVEST_LESSON_K`` lessons the retrieval selector picks at run start."""

    @classmethod
    def parse(cls, raw: dict[str, Any] | None) -> "MemorySpec":
        if raw is not None and not isinstance(raw, dict):
            raise ConfigError(f"memory must be a mapping: {raw!r}")
        raw = raw or {}
        defaults = cls()
        unknown = raw.keys() - defaults.__dict__.keys()
        if unknown:
            raise ConfigError(f"unknown memory keys: {', '.join(sorted(map(repr, unknown)))}")
        values = defaults.__dict__ | raw
        values["retrieval"] = RetrievalSpec.parse(raw.get("retrieval"))
        values["holdout_percent"] = _bounded_int(values["holdout_percent"], "memory.holdout_percent", 0, 100)
        for name in _MEMORY_SWITCHES:
            values[name] = _strict_bool(values[name], f"memory.{name}")
        for name, default in defaults.__dict__.items():
            if type(default) in (int, float):
                try:
                    values[name] = type(default)(values[name])
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ConfigError(f"invalid memory.{name}: {values[name]!r}") from exc
        if not isinstance(values["enabled"], bool):
            raise ConfigError(f"invalid memory.enabled: {values['enabled']!r}")
        instruction_files = values["instruction_files"]
        if not isinstance(instruction_files, list) or not all(isinstance(path, str) for path in instruction_files):
            raise ConfigError(f"invalid memory.instruction_files: {instruction_files!r}")
        values["instruction_files"] = list(instruction_files)
        return cls(**values)


@dataclass(frozen=True)
class CommandSpec:
    """One operator-declared shell command (a `script` recipe's `prepare:` or
    `checks:` entry). Alloy runs it as written; no agent ever chooses it."""

    cmd: str
    purpose: str = ""
    timeout_minutes: float | None = None
    """None: `verification.max_command_timeout_minutes`."""
    rerun_on_base: str | None = None
    """Landing gate only: a command template (`{files}` becomes the failing
    test files, shell-quoted) that reruns a red check's failing tests on the
    run's base commit, in a temporary worktree. When every failing test fails
    there too, the failure is pre-existing and does not hold the bead (see
    alloy.recipes.landing_gate)."""
    base_setup: str | None = None
    """Landing gate only: run in that base worktree before `rerun_on_base`
    (code generation, dependency fetch). A red setup gives up the rerun."""

    @classmethod
    def parse(cls, raw: Any, *, where: str) -> "CommandSpec":
        if isinstance(raw, str):
            raw = {"cmd": raw}
        if not isinstance(raw, dict):
            raise ConfigError(f"{where} entries must be a command string or a mapping with 'cmd': {raw!r}")
        cmd = raw.get("cmd")
        if not isinstance(cmd, str) or not cmd.strip():
            raise ConfigError(f"{where} entry needs a non-empty 'cmd': {raw!r}")
        timeout = raw.get("timeout_minutes")
        try:
            timeout = float(timeout) if timeout is not None else None
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{where} entry has an invalid timeout_minutes: {timeout!r}") from exc
        optional: dict[str, str | None] = {}
        for key in ("rerun_on_base", "base_setup"):
            value = raw.get(key)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ConfigError(f"{where} entry has an invalid {key}: {value!r}")
            optional[key] = value.strip() if value else None
        if optional["base_setup"] and not optional["rerun_on_base"]:
            raise ConfigError(f"{where} entry has base_setup without rerun_on_base: {raw!r}")
        return cls(cmd=cmd.strip(), purpose=str(raw.get("purpose") or ""), timeout_minutes=timeout, **optional)


def _parse_commands(raw: Any, *, where: str) -> tuple[CommandSpec, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"recipe '{where}' must be a list of commands, got {raw!r}")
    return tuple(CommandSpec.parse(item, where=where) for item in raw)


@dataclass(frozen=True)
class LandingGateEntry:
    """One `landing_gate:` entry: when the bead's diff touches a path matching
    any of `paths` (globs relative to the repository; `**` spans directories,
    `*` stays within one), every one of `checks` must pass on the final tree
    before the bead may finish done."""

    paths: tuple[str, ...]
    checks: tuple[CommandSpec, ...]

    @classmethod
    def parse(cls, raw: Any, *, where: str = "landing_gate") -> "LandingGateEntry":
        if not isinstance(raw, dict):
            raise ConfigError(f"{where} entries must be mappings with 'paths' and 'checks': {raw!r}")
        paths = raw.get("paths")
        if isinstance(paths, str):
            paths = [paths]
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip() for p in paths):
            raise ConfigError(f"{where} entry needs a non-empty 'paths' list of globs: {raw!r}")
        checks = _parse_commands(raw.get("checks"), where=f"{where} checks")
        if not checks:
            raise ConfigError(f"{where} entry needs at least one entry in 'checks': {raw!r}")
        return cls(paths=tuple(p.strip() for p in paths), checks=checks)


@dataclass(frozen=True)
class GateOrderSpec:
    """`landing_gate_order:` -- run the selected landing-gate checks in the
    order a project's ranking file gives (alloy.recipes.gate_order): highest
    expected value of failing early (p_fail / cost) first. Without it, or when
    the file is missing, unreadable or older than `max_age_days`, the gate runs
    in recipe order, as before."""

    ranking: str
    """The ranking JSON, relative to the worktree (then the repository)."""
    max_age_days: float = 30.0

    @classmethod
    def parse(cls, raw: Any) -> "GateOrderSpec | None":
        if raw is None:
            return None
        if not isinstance(raw, dict) or not isinstance(raw.get("ranking"), str) or not raw["ranking"].strip():
            raise ConfigError(f"recipe 'landing_gate_order' needs a 'ranking' file path, got {raw!r}")
        try:
            max_age = float(raw.get("max_age_days", cls.max_age_days))
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"landing_gate_order.max_age_days must be a number: {raw!r}") from exc
        if max_age <= 0:
            raise ConfigError(f"landing_gate_order.max_age_days must be positive: {raw!r}")
        return cls(ranking=raw["ranking"].strip(), max_age_days=max_age)


@dataclass(frozen=True)
class HandoffSpec:
    """`handoff:` -- quick checks Alloy runs right after every implement call
    of a tdd-loop recipe, before the verifier (alloy.recipes.handoff). A red
    one goes back to the implementer's own session inside the same iteration."""

    checks: tuple[LandingGateEntry, ...] = ()
    """`{paths, checks}` entries, selected by the diff as in `landing_gate:`."""
    max_repairs: int = 2
    """Repair calls per iteration; what is still red then goes to the verifier."""

    @classmethod
    def parse(cls, raw: Any) -> "HandoffSpec":
        if raw is None:
            return cls()
        if not isinstance(raw, dict) or not isinstance(raw.get("checks"), list):
            raise ConfigError(f"recipe 'handoff' needs a 'checks' list of {{paths, checks}} entries, got {raw!r}")
        unknown = raw.keys() - {"checks", "max_repairs"}
        if unknown:
            raise ConfigError(f"unknown handoff keys: {', '.join(sorted(map(repr, unknown)))}")
        return cls(
            checks=tuple(LandingGateEntry.parse(item, where="handoff") for item in raw["checks"]),
            max_repairs=_bounded_int(raw.get("max_repairs", cls.max_repairs), "handoff.max_repairs", 1, 5),
        )


def _parse_landing_gate(raw: Any) -> tuple[LandingGateEntry, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"recipe 'landing_gate' must be a list of {{paths, checks}} entries, got {raw!r}")
    return tuple(LandingGateEntry.parse(item) for item in raw)


@dataclass(frozen=True)
class EscalateSpec:
    """fast-track's `escalate:` block: when to hand a mis-sized bead to a
    fuller recipe, exactly as `alloy reroute <bead> <to>` would."""

    to: str
    after_iterations: int | None = None
    """Reroute once this many implement rounds ended without done (retry)."""
    when_packages_touched_over: int | None = None
    """Reroute once the diff touches more distinct `package_roots` than this."""
    package_roots: tuple[str, ...] = ()
    """Globs naming one package root each (`packages/*`): a changed path inside
    a matching directory counts toward that root."""

    @classmethod
    def parse(cls, raw: Any) -> "EscalateSpec | None":
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ConfigError(f"recipe 'escalate' must be a mapping, got {raw!r}")
        unknown = raw.keys() - {"to", "after_iterations", "when_packages_touched_over", "package_roots"}
        if unknown:
            raise ConfigError(f"unknown escalate keys: {', '.join(sorted(map(repr, unknown)))}")
        to = raw.get("to")
        if not isinstance(to, str) or not to.strip():
            raise ConfigError(f"escalate needs 'to': the recipe to reroute the bead to, got {to!r}")
        try:
            after = int(raw["after_iterations"]) if raw.get("after_iterations") is not None else None
            over = int(raw["when_packages_touched_over"]) if raw.get("when_packages_touched_over") is not None else None
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"escalate thresholds must be integers: {raw!r}") from exc
        if after is None and over is None:
            raise ConfigError("escalate needs a trigger: after_iterations and/or when_packages_touched_over")
        roots = raw.get("package_roots") or []
        if isinstance(roots, str):
            roots = [roots]
        if not isinstance(roots, list) or not all(isinstance(root, str) and root.strip() for root in roots):
            raise ConfigError(f"escalate package_roots must be a list of globs, got {roots!r}")
        if over is not None and not roots:
            raise ConfigError("escalate when_packages_touched_over needs package_roots (e.g. ['packages/*'])")
        return cls(
            to=to.strip(),
            after_iterations=after,
            when_packages_touched_over=over,
            package_roots=tuple(root.strip().strip("/") for root in roots),
        )


@dataclass(frozen=True)
class PipelineSpec:
    """`pipeline:` -- whether a bead of this recipe may run speculatively in a
    pipeline buffer while another bead lands (docs/pipeline.md). Only read when
    the scheduler runs with `--pipeline-depth 2`.

    speculative: false keeps this recipe's beads out of the buffer: they only
        ever start in the primary checkout, after the run before them landed.
    """

    speculative: bool = True

    @classmethod
    def parse(cls, raw: Any) -> "PipelineSpec":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ConfigError(f"recipe 'pipeline' must be a mapping, got {raw!r}")
        unknown = raw.keys() - {"speculative"}
        if unknown:
            raise ConfigError(f"unknown pipeline keys: {', '.join(sorted(map(repr, unknown)))}")
        speculative = raw.get("speculative", True)
        if not isinstance(speculative, bool):
            raise ConfigError(f"pipeline.speculative must be true or false, got {speculative!r}")
        return cls(speculative=speculative)


@dataclass(frozen=True)
class DispatchSpec:
    """`dispatch:` -- the scheduler's policy for beads of this recipe (and for
    a run of this recipe that holds the queue). Everything is off by default.

    require_test_cmd: a ready bead without `alloy_test_cmd` metadata is not
        dispatched; it gets the `alloy-needs-test-cmd` label instead, and the
        queue moves on to the next ready bead.
    stale_base_upstream: an upstream ref (`origin/main`). A ready bead whose
        own id or epic root id appears in a commit subject on that ref but not
        in the primary checkout's HEAD is not dispatched (`alloy-stale-base`
        label): its work, or part of it, already landed elsewhere and the
        checkout must be rebased first. The scheduler fetches the ref's remote
        at most every `fetch_minutes`.
    park_after_human_minutes: a run of this recipe that has waited this long
        at the human gate and holds the queue is parked -- its uncommitted
        work saved as a patch under `<alloy root>/parked/` and stashed, the
        bead set to `deferred`, then the run cancelled -- so the next bead can
        run. A stop whose diff the judge already called complete (a red landing
        gate, or a limit after a `done` verdict) is never parked.
    hold_skip_after_minutes: `hold_policy: {skip_after_minutes: N}` -- the
        scheduler moves past a run at the human gate that has held at least
        one ready bead for N minutes, the same way as a park, unless the held
        bead is a repair blocker of the ready ones (a review-ready bead's
        `alloy_land_repair`, or a known-red bug) or its diff was already
        called complete. Off by default; exclusive with
        park_after_human_minutes (docs/downtime-analysis-2026-12.md).
    """

    require_test_cmd: bool = False
    stale_base_upstream: str | None = None
    fetch_minutes: float = 15.0
    park_after_human_minutes: float | None = None
    hold_skip_after_minutes: float | None = None

    @classmethod
    def parse(cls, raw: Any) -> "DispatchSpec":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ConfigError(f"recipe 'dispatch' must be a mapping, got {raw!r}")
        known = {"require_test_cmd", "stale_base_upstream", "fetch_minutes", "park_after_human_minutes", "hold_policy"}
        unknown = raw.keys() - known
        if unknown:
            raise ConfigError(f"unknown dispatch keys: {', '.join(sorted(map(repr, unknown)))}")
        require = raw.get("require_test_cmd", False)
        if not isinstance(require, bool):
            raise ConfigError(f"dispatch.require_test_cmd must be true or false, got {require!r}")
        upstream = raw.get("stale_base_upstream")
        if upstream is not None and (not isinstance(upstream, str) or "/" not in upstream.strip()):
            raise ConfigError(f"dispatch.stale_base_upstream must be a <remote>/<branch> ref, got {upstream!r}")
        try:
            fetch = float(raw.get("fetch_minutes", 15.0))
            park = raw.get("park_after_human_minutes")
            park = float(park) if park is not None else None
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"dispatch minutes must be numbers: {raw!r}") from exc
        if park is not None and park <= 0:
            raise ConfigError(f"dispatch.park_after_human_minutes must be positive, got {park!r}")
        skip = _parse_hold_policy(raw.get("hold_policy"))
        if skip is not None and park is not None:
            raise ConfigError(
                "dispatch: set either hold_policy.skip_after_minutes or park_after_human_minutes, not both"
            )
        return cls(
            require_test_cmd=require,
            stale_base_upstream=upstream.strip() if upstream else None,
            fetch_minutes=fetch,
            park_after_human_minutes=park,
            hold_skip_after_minutes=skip,
        )


def _parse_hold_policy(raw: Any) -> float | None:
    """`hold_policy: {skip_after_minutes: N}` -> N (None when absent)."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"skip_after_minutes"}:
        raise ConfigError(f"dispatch.hold_policy must be {{skip_after_minutes: <minutes>}}, got {raw!r}")
    try:
        minutes = float(raw["skip_after_minutes"])
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"dispatch.hold_policy.skip_after_minutes must be a number: {raw!r}") from exc
    if minutes <= 0:
        raise ConfigError(f"dispatch.hold_policy.skip_after_minutes must be positive, got {minutes!r}")
    return minutes


GATE_MODE_COUNT = "count"
GATE_MODE_MARKED = "marked"
DEFAULT_FOUNDATION_PATHS: tuple[str, ...] = (
    "**/migrations/**",
    "**/pubspec.yaml",
    "**/pubspec.lock",
    "**/*.arb",
    "**/di.dart",
    "**/pyproject.toml",
    "**/uv.lock",
    "**/package.json",
    "**/package-lock.json",
    "**/Cargo.toml",
    "**/Cargo.lock",
    "**/go.mod",
    "**/go.sum",
    ".github/workflows/**",
)
DEFAULT_WIRE_PATHS: tuple[str, ...] = (
    "**/*.graphql",
    "**/*.gql",
    "**/*.proto",
    "**/openapi*.yaml",
    "**/openapi*.yml",
    "**/openapi*.json",
    "**/schema.json",
)
DEFAULT_PACKAGE_ROOTS: tuple[str, ...] = ("packages", "apps", "libs", "services", "crates", "modules")
DEFAULT_NEUTRAL_PATHS: tuple[str, ...] = ("docs/**", "**/*.md", ".beads/**", "**/.beads.gate.lock*")


@dataclass(frozen=True)
class GateBatchSpec:
    """`gate_batching:` -- run the landing gate once per group of landings
    instead of once per bead (docs/plans/gate-batching.md). Off by default.

    enabled: a bead whose own checks are green may land (commit, close) with
        a `gate-pending` marker instead of running its landing gate; the
        scheduler runs the gate over the group between beads. `mode:` alone
        turns it on too.
    mode: `count` (a group closes after `batch_size` landings) or `marked`
        (landing groups by judgement: the bead's `alloy_gate` metadata
        `here` / `defer` / `auto`, and for `auto` the policy below).
    batch_size: `count` mode: pending landings that trigger the batch gate.
    max_group: `marked` mode: hard cap on a group's size.
    chain_cap: `marked` mode: longest dependency chain inside an epic that
        is deferred before its gate runs.
    gate_always: path globs; a bead touching one runs its full gate itself.
    foundation_paths: `auto`: shared foundations; a diff touching one gates now.
    wire_paths: `auto`: the public wire / schema; a diff touching one gates now.
    max_packages / max_files: `auto`: a diff wider than this gates now.
    small_files: `auto`: a diff of at most this many files in one package,
        no foundation path, by a bead of a `defer_complexity` level, defers.
    p_fail_high: `auto`: gate now when the landing-gate ranking
        (`landing_gate_order`) gives this diff at least this chance of a red.
    defer_complexity: the complexity levels the small-diff rule defers.
    package_roots: a path under one of these top-level directories counts as
        the package `<root>/<name>`; any other path as its top-level directory.
    neutral_paths: paths the size rules ignore (files and packages): docs a
        bead edits or cites next to its code, and bd's own database.
    base_env: the environment variable the batch gate sets to the last
        gate-green commit (also substituted for `{base}` in its commands):
        a project script that diffs against HEAD must honour it, or an
        affected-tests command selects nothing on a committed tree.
    """

    enabled: bool = False
    mode: str = GATE_MODE_COUNT
    batch_size: int = 3
    max_group: int = 7
    chain_cap: int = 5
    gate_always: tuple[str, ...] = ()
    foundation_paths: tuple[str, ...] = DEFAULT_FOUNDATION_PATHS
    wire_paths: tuple[str, ...] = DEFAULT_WIRE_PATHS
    max_packages: int = 3
    max_files: int = 15
    small_files: int = 4
    p_fail_high: float = 0.3
    defer_complexity: tuple[str, ...] = ("simple", "medium")
    package_roots: tuple[str, ...] = DEFAULT_PACKAGE_ROOTS
    neutral_paths: tuple[str, ...] = DEFAULT_NEUTRAL_PATHS
    base_env: str = "ALLOY_GATE_BASE"

    @property
    def marked(self) -> bool:
        return self.enabled and self.mode == GATE_MODE_MARKED

    @property
    def group_cap(self) -> int:
        """The size at which a group's gate runs whatever the marks say."""
        return self.max_group if self.mode == GATE_MODE_MARKED else self.batch_size

    @classmethod
    def parse(cls, raw: Any) -> "GateBatchSpec":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ConfigError(f"recipe 'gate_batching' must be a mapping, got {raw!r}")
        known = {f for f in cls.__dataclass_fields__}
        unknown = raw.keys() - known
        if unknown:
            raise ConfigError(f"unknown gate_batching keys: {', '.join(sorted(map(repr, unknown)))}")
        mode = raw.get("mode")
        if mode is not None and mode not in (GATE_MODE_COUNT, GATE_MODE_MARKED):
            raise ConfigError(f"gate_batching.mode must be 'count' or 'marked', got {mode!r}")
        enabled = raw.get("enabled", mode is not None)
        if not isinstance(enabled, bool):
            raise ConfigError(f"gate_batching.enabled must be true or false, got {enabled!r}")
        if mode is not None and not enabled:
            raise ConfigError("gate_batching: 'mode' turns batching on; drop it or 'enabled: false'")
        ints = {
            key: _positive_int(raw, key, getattr(cls, key))
            for key in ("batch_size", "max_group", "chain_cap", "max_packages", "max_files", "small_files")
        }
        p_fail = raw.get("p_fail_high", cls.p_fail_high)
        if isinstance(p_fail, bool) or not isinstance(p_fail, (int, float)) or not 0 < p_fail <= 1:
            raise ConfigError(f"gate_batching.p_fail_high must be a number in (0, 1], got {p_fail!r}")
        env = raw.get("base_env", "ALLOY_GATE_BASE")
        if not isinstance(env, str) or not env.strip().isidentifier():
            raise ConfigError(f"gate_batching.base_env must be an environment variable name, got {env!r}")
        return cls(
            enabled=enabled,
            mode=mode or GATE_MODE_COUNT,
            gate_always=_globs(raw, "gate_always", ()),
            foundation_paths=_globs(raw, "foundation_paths", DEFAULT_FOUNDATION_PATHS),
            wire_paths=_globs(raw, "wire_paths", DEFAULT_WIRE_PATHS),
            p_fail_high=float(p_fail),
            defer_complexity=_globs(raw, "defer_complexity", ("simple", "medium")),
            package_roots=_globs(raw, "package_roots", DEFAULT_PACKAGE_ROOTS),
            neutral_paths=_globs(raw, "neutral_paths", DEFAULT_NEUTRAL_PATHS),
            base_env=env,
            **ints,
        )


def _positive_int(raw: dict, key: str, default: int) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(f"gate_batching.{key} must be a positive integer, got {value!r}")
    return value


def _globs(raw: dict, key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if key not in raw:
        return default
    value = raw.get(key) or []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(g, str) and g.strip() for g in value):
        raise ConfigError(f"gate_batching.{key} must be a list of strings, got {value!r}")
    return tuple(g.strip() for g in value)


SCRIPT_GRAPH = "script"
"""The registered graph that runs `prepare:` and `checks:` with no agent."""


@dataclass(frozen=True)
class RecipeConfig:
    name: str
    roles: dict[str, RoleSpec]
    consilium: ConsiliumSpec
    limits: Limits
    verification: VerificationSpec = field(default_factory=VerificationSpec)
    runners: dict[str, dict[str, Any]] = field(default_factory=dict)
    source_path: Path | None = None
    complexity: ComplexitySpec = field(default_factory=ComplexitySpec)
    memory: MemorySpec = field(default_factory=MemorySpec)
    sandbox: SandboxSpec = field(default_factory=SandboxSpec)
    """Per-run bubblewrap namespace with a private tmpfs /tmp (alloy.sandbox)."""
    branch_from_tests: bool = True
    """`sessions.branch_from_tests`: the implementer and the verifier each run
    in their own branch (fork) of the tests writer's session -- the agent that
    wrote the tests writes the code, with its context and prompt cache, and
    a separate branch of the same session checks it (see
    alloy.recipes.shared_verification.call_on_branch). False: both start cold
    with their own configured runners, as before."""
    graph: str | None = None
    """Registered graph (alloy.recipes.REGISTRY) this recipe runs; when unset,
    the graph is looked up by the recipe's own (file) name. Lets a project add
    a recipe under a new name (`graph: tdd-loop-complex-no-context`) instead of
    shadowing a built-in file."""
    prepare: tuple[CommandSpec, ...] = ()
    """`script` graph only: commands run once, in order, before the checks."""
    checks: tuple[CommandSpec, ...] = ()
    """`script` graph only: checks run one by one, in order, never chained."""
    landing_gate: tuple[LandingGateEntry, ...] = ()
    """Checks a bead must pass on its final tree before it finishes done,
    selected by the paths its diff touches (alloy.recipes.landing_gate).
    Empty: no gate, the run finishes as before."""
    handoff: HandoffSpec = field(default_factory=HandoffSpec)
    """Quick checks between implement and the verifier (see HandoffSpec).
    Empty: implement hands over directly, as before."""
    landing_gate_order: GateOrderSpec | None = None
    """How the selected landing-gate checks are ordered (None: recipe order)."""
    escalate: EscalateSpec | None = None
    """fast-track only: reroute a mis-sized bead to a fuller recipe. None: off."""
    dispatch: DispatchSpec = field(default_factory=DispatchSpec)
    """The scheduler's dispatch policy for this recipe's beads (see DispatchSpec)."""
    gate_batching: GateBatchSpec = field(default_factory=GateBatchSpec)
    """Batch the landing gate across landings (see GateBatchSpec). Off by default."""
    pipeline: PipelineSpec = field(default_factory=PipelineSpec)
    """Pipelined dispatch eligibility (see PipelineSpec)."""

    def role(self, name: str) -> RoleSpec:
        try:
            return self.roles[name]
        except KeyError as exc:
            raise ConfigError(f"recipe '{self.name}' has no role '{name}'") from exc

    def resolve_role(self, name: str, complexity: str | None) -> RoleSpec:
        spec = self.role(name)
        if not spec.tiered or self.complexity.routing != "live":
            return spec
        if complexity not in COMPLEXITY_LEVELS:
            raise ConfigError(f"tiered role '{name}' requires a known complexity level, got {complexity!r}")
        try:
            return self.complexity.tiers[complexity]
        except KeyError as exc:
            raise ConfigError(f"recipe '{self.name}' has no complexity tier '{complexity}'") from exc

    @classmethod
    def parse(cls, raw: dict[str, Any], *, source: Path | None = None) -> "RecipeConfig":
        roles_raw = raw.get("roles") or {}
        roles = {key: RoleSpec.parse(value) for key, value in roles_raw.items()}
        complexity = ComplexitySpec.parse(raw.get("complexity"))
        if any(spec.tiered for spec in roles.values()) and not complexity.tiers:
            raise ConfigError("tiered roles require complexity tiers")
        legacy_verify = raw.get("verify") or {}
        if legacy_verify:
            log.warning(
                "the 'verify:' block is deprecated: Alloy runs the checks the verifier "
                "names, not a fixed command; use 'verification:' for limits"
                + (" (verify.command is ignored)" if legacy_verify.get("command") else "")
            )
        graph = raw.get("graph")
        if graph is not None and (not isinstance(graph, str) or not graph.strip()):
            raise ConfigError(f"recipe 'graph' must be a registered graph name, got {graph!r}")
        sessions = raw.get("sessions") or {}
        if not isinstance(sessions, dict):
            raise ConfigError(f"recipe 'sessions' must be a mapping, got {sessions!r}")
        name = raw.get("name") or (source.stem if source else "unnamed")
        prepare = _parse_commands(raw.get("prepare"), where="prepare")
        checks = _parse_commands(raw.get("checks"), where="checks")
        if (graph.strip() if graph else name) == SCRIPT_GRAPH and not checks:
            raise ConfigError(f"recipe '{name}' runs the script graph but declares no 'checks'")
        landing_gate = _parse_landing_gate(raw.get("landing_gate"))
        if (graph.strip() if graph else name) == SCRIPT_GRAPH and landing_gate:
            raise ConfigError(
                f"recipe '{name}' runs the script graph, which has no landing gate: "
                "put those commands in its 'checks' instead of 'landing_gate'"
            )
        escalate = EscalateSpec.parse(raw.get("escalate"))
        if escalate is not None and escalate.to == name:
            raise ConfigError(f"recipe '{name}' cannot escalate to itself")
        return cls(
            name=name,
            dispatch=DispatchSpec.parse(raw.get("dispatch")),
            prepare=prepare,
            checks=checks,
            landing_gate=landing_gate,
            handoff=HandoffSpec.parse(raw.get("handoff")),
            landing_gate_order=GateOrderSpec.parse(raw.get("landing_gate_order")),
            gate_batching=GateBatchSpec.parse(raw.get("gate_batching")),
            pipeline=PipelineSpec.parse(raw.get("pipeline")),
            escalate=escalate,
            graph=graph.strip() if graph else None,
            branch_from_tests=bool(sessions.get("branch_from_tests", True)),
            roles=roles,
            complexity=complexity,
            consilium=ConsiliumSpec.parse(raw.get("consilium")),
            limits=Limits.parse(raw.get("limits")),
            verification=VerificationSpec.parse(raw.get("verification"), legacy=legacy_verify),
            memory=MemorySpec.parse(raw.get("memory")),
            sandbox=SandboxSpec.parse(raw.get("sandbox")),
            runners=dict(raw.get("runners") or {}),
            source_path=source,
        )


class ConfigError(RuntimeError):
    pass


def recipe_search_path(alloy_root: Path | None = None, project: Path | None = None) -> list[Path]:
    """Later entries win: built-ins, then user overrides, then project-local."""
    paths = [BUILTIN_RECIPE_DIR]
    if alloy_root:
        paths.append(Path(alloy_root) / "recipes")
    if project:
        paths.append(Path(project) / ".alloy" / "recipes")
    return paths


def discover_recipes(alloy_root: Path | None = None, project: Path | None = None) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for directory in recipe_search_path(alloy_root, project):
        if not directory.is_dir():
            continue
        for candidate in sorted(directory.glob("*.y*ml")):
            found[candidate.stem] = candidate
    return found


def load_recipe(name: str, *, alloy_root: Path | None = None, project: Path | None = None) -> RecipeConfig:
    available = discover_recipes(alloy_root, project)
    path = available.get(name)
    if path is None:
        known = ", ".join(sorted(available)) or "(none)"
        raise ConfigError(f"unknown recipe '{name}'; available: {known}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"recipe file {path} must contain a mapping")
    raw.setdefault("name", name)
    config = RecipeConfig.parse(raw, source=path)
    if config.escalate is not None and config.escalate.to not in available:
        known = ", ".join(sorted(available))
        raise ConfigError(f"recipe '{name}' escalates to unknown recipe '{config.escalate.to}'; available: {known}")
    return config
