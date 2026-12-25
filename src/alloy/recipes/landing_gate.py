"""The landing gate: the last word before a bead finishes done.

A recipe's `landing_gate:` maps path globs to checks:

    landing_gate:
      - paths: ["packages/client/**"]
        checks: [{cmd: "./scripts/run_tests.sh client-gates", purpose: "client gates", timeout_minutes: 15}]
      - paths: ["packages/server/**"]
        checks: [{cmd: "./scripts/run_tests.sh server", purpose: "server suite", timeout_minutes: 30}]

When guard would finish a run as done (a final pass that came back done, or a
budget-landed stop), the graph goes through `landing_gate` instead: it takes
the paths the bead's diff touches relative to the run's base, selects every
entry whose globs match, and runs those checks on the final tree. Only the
run's own check cache can answer one without running it, and that cache is
keyed on the unchanged tree, so a pass from an earlier tree never counts.

A red check with `rerun_on_base` gets one more look first: Alloy reads the
failing test names from its log (dart/flutter `[E]` lines, pytest `FAILED`
lines), reruns just those test files on the run's base commit in a temporary
`git worktree`, and when every one of them fails there as well, the failure is
pre-existing -- journalled, noted on the bead, and the gate moves on. A test
that passes on the base, in a file the bead did not change, is run once more on
the final tree (up to twice); a pass there, or the run's earlier flaky
verdict or an open flaky alloy-bug for it, makes it flaky: journalled, filed
(deduplicated), and it does not hold the gate either. A load or compile failure, a
timeout, a log without test names, or a test that passes on the base and fails
again keeps the check red. Test files missing on the base (the bead added
them) are left out of the base rerun. The base result is kept per command for
the rest of the run; a later red reruns on the base only the test files that
result does not cover yet.

A check that was stopped before it finished (a timeout, no test lock, a killed
runner) and names no failing test says nothing about the change: it runs once
more on the same tree, and if it is stopped again the run parks at the human
gate, because an implementer cannot fix the machine.

All green: the run finishes. A red check sends the run back to `implement`
with the failure as its instructions -- a new iteration -- or, when a run
limit is already spent (a budget-landed stop included), parks it at the human
gate. Without `landing_gate` the graph has no such node and runs as before.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

from alloy.check_stats import record_disposition
from alloy.config import CommandSpec, LandingGateEntry
from alloy.models import CheckRequest, CheckResult, JudgeDecision, clip
from alloy.recipes.gate_order import load_ranking, order_checks
from alloy.recipes.known_red import (  # noqa: F401  (failing_tests, LOAD_FAILURE: re-exported)
    FLAKY,
    LOAD_FAILURE,
    failing_tests,
    failure_key,
    file_outside_bugs,
    find_flaky,
    read_log,
    rerun_on_base,
    same_on_base,
)
from alloy.recipes.role_prompts import log

GATE_OUTPUT_CHARS = 2000
LANDING_GATE_PURPOSE = "landing gate"


@lru_cache(maxsize=256)
def _glob_regex(glob: str) -> re.Pattern[str]:
    """`**` spans any number of directories (none included), `*` and `?`
    stay within one path segment."""
    pattern = ""
    index = 0
    while index < len(glob):
        if glob.startswith("**/", index):
            pattern += "(?:.*/)?"
            index += 3
        elif glob.startswith("/**", index) and index + 3 == len(glob):
            pattern += "(?:/.*)?"
            index += 3
        elif glob.startswith("**", index):
            pattern += ".*"
            index += 2
        elif glob[index] == "*":
            pattern += "[^/]*"
            index += 1
        elif glob[index] == "?":
            pattern += "[^/]"
            index += 1
        else:
            pattern += re.escape(glob[index])
            index += 1
    return re.compile(pattern)


def path_matches(path: str, glob: str) -> bool:
    return _glob_regex(glob.strip().lstrip("/")).fullmatch(path.strip().lstrip("/")) is not None


def gate_checks(entries: Iterable[LandingGateEntry], changed_paths: Iterable[str]) -> list[CommandSpec]:
    """Every check of every entry a changed path matches, in recipe order,
    each command once."""
    paths = list(changed_paths)
    selected: dict[str, CommandSpec] = {}
    for entry in entries:
        if any(path_matches(path, glob) for path in paths for glob in entry.paths):
            for spec in entry.checks:
                selected.setdefault(spec.cmd, spec)
    return list(selected.values())


async def run_gate_check(ctx, spec: CommandSpec, *, origin: str) -> CheckResult:
    """One operator-declared check on the current tree."""
    request = CheckRequest(command=spec.cmd, purpose=spec.purpose or LANDING_GATE_PURPOSE, kind="regression")
    timeout_s = spec.timeout_minutes * 60 if spec.timeout_minutes is not None else None
    return await ctx.run_check(request, timeout_s=timeout_s, origin=origin)


def incomplete(ctx, result: CheckResult) -> bool:
    """The check was stopped before it could say anything: an infrastructure
    exit or a timeout, and no failing test in what it printed until then."""
    return result.infrastructure and not failing_tests(read_log(result), roots=(ctx.worktree.path,))


async def excuse_known_red(
    ctx,
    spec: CommandSpec,
    result: CheckResult,
    memo: dict[str, Any],
    known_red: dict[str, str],
    *,
    where: str = LANDING_GATE_PURPOSE,
) -> str | None:
    """Why this red check does not hold the bead (every failure is
    pre-existing or flaky), after noting it on the bead and filing the flaky
    tests; None when the failure stands. Updates `memo` and `known_red`."""
    known, flaky = await _known_red(ctx, spec, result, memo, known_red, where=where)
    if known is None:
        return None
    log.warning("%s: %s", ctx.bead.id, known)
    if ctx.beads is not None:
        ctx.beads.note(ctx.bead.id, f"Alloy: the {known}.")
    fresh = {key: kind for key, kind in flaky.items() if key not in known_red}
    known_red.update(flaky)
    file_outside_bugs(ctx, fresh, result)
    return known


async def _known_red(
    ctx, spec: CommandSpec, result: CheckResult, memo: dict[str, Any], known: dict[str, str], *, where: str
) -> tuple[str | None, dict[str, str]]:
    """A journal line when every failing test of this red gate check either
    fails the same way on the run's base commit or, in a file the bead did not
    change, is known flaky or passes when run again; None when the failure stands. Also
    the flaky verdicts found (test key -> FLAKY)."""
    if not spec.rerun_on_base or not result.runnable:
        return None, {}
    worktree = ctx.worktree
    current = failing_tests(read_log(result), roots=(worktree.path,))
    if not current or any(name == LOAD_FAILURE for _, name in current):
        return None, {}
    if "{files}" in spec.rerun_on_base and any(file is None for file, _ in current):
        return None, {}
    files = sorted({file for file, _ in current if file})
    base = memo.get(spec.cmd)
    if base is None:
        base = await _rerun_on_base(ctx, spec, files)
        memo[spec.cmd] = base
    elif base.get("ran") and (uncovered := sorted(set(files) - set(base.get("files") or ()))):
        # A later red names test files the first base rerun did not run: run just those on the base.
        more = await _rerun_on_base(ctx, spec, uncovered)
        if more.get("ran"):
            base = {
                "ran": True,
                "files": sorted({*base.get("files", ()), *uncovered}),
                "failures": sorted({*base.get("failures", ()), *more.get("failures", ())}),
            }
            memo[spec.cmd] = base
    keys = sorted(failure_key(test) for test in current)
    # Red on the base under the same name and, when both logs have one, with the same failure detail.
    base_failures = same_on_base(ctx, result, keys, base) if base.get("ran") else set()
    missing = [key for key in keys if key not in base_failures]
    # A test that passes on the base may still be flaky rather than broken by this bead (bench full-11: four
    # gate rounds spent on one flaky test the check loop had already excused).
    changed = set(ctx.worktrees.changed_files(ctx.worktree))
    outside = [test for test in current if failure_key(test) in missing and test[0] and test[0] not in changed]
    flaky = {key: FLAKY for key in await find_flaky(ctx, spec.rerun_on_base, outside, known)}
    missing = [key for key in missing if key not in flaky]
    if missing:
        log.info("%s: gate check `%s` red beyond its base (%s)", ctx.bead.id, spec.cmd, missing[:3] or base.get("why"))
        return None, {}
    short = worktree.base_commit[:9]
    pre = [key for key in keys if key not in flaky]
    parts = []
    if pre:
        parts.append(f"fail the same way on the base commit {short} (pre-existing): {clip(', '.join(pre), 600)}")
    if flaky:
        parts.append(f"pass when run again (flaky): {clip(', '.join(sorted(flaky)), 600)}")
    return (
        f"{where} check {_label(spec)} failed only on tests that {'; or that '.join(parts)}; not this bead's failure"
    ), flaky


def _record_disposition(ctx, iteration: int, spec: CommandSpec, disposition: str, detail: str) -> None:
    """What the gate did with this red command (excused, returned, timeout): `alloy stats gate` shows it,
    so excused failures are not counted as send-backs. Statistics only; never raises."""
    store = getattr(ctx, "store", None)
    if store is None:
        return
    record_disposition(
        store,
        run_id=ctx.run_id,
        bead_id=ctx.bead.id,
        iteration=iteration,
        command=spec.cmd,
        disposition=disposition,
        detail=detail,
    )


async def _rerun_on_base(ctx, spec: CommandSpec, files: list[str]) -> dict[str, Any]:
    """Run the failing tests on the base commit in a throwaway worktree."""
    timeout_s = (spec.timeout_minutes or ctx.recipe.verification.max_command_timeout_minutes) * 60
    return await rerun_on_base(
        ctx, spec.rerun_on_base or "", files, base_setup=spec.base_setup, timeout_s=timeout_s, purpose="landing gate"
    )


def _ordered(ctx, selected: list[CommandSpec], changed: list[str], iteration: int) -> tuple[list[CommandSpec], str]:
    """`selected` in the order `landing_gate_order` asks for (recipe order as
    the fallback); the order and its reasons go to the log and the run's log
    dir (`landing-gate-order-<iteration>.log`) for the manager to audit."""
    spec = getattr(ctx.recipe, "landing_gate_order", None)
    roots = [Path(ctx.worktree.path), Path(ctx.worktrees.repo)]
    data, why_not = load_ranking(spec, roots)
    order = order_checks(selected, changed, data, why_not)
    report = order.report()
    log.info("%s: %s", ctx.bead.id, report)
    log_dir = getattr(ctx, "log_dir", None)
    if log_dir is not None:
        try:
            Path(log_dir).mkdir(parents=True, exist_ok=True)
            (Path(log_dir) / f"landing-gate-order-{iteration}.log").write_text(report + "\n", encoding="utf-8")
        except OSError:
            log.warning("could not write the landing gate order log", exc_info=True)
    summary = ", ".join(f"`{check.cmd}`" for check in order.checks)
    how = f"recipe order: {order.fallback}" if order.fallback else f"ranked p_fail/cost, {order.bucket}"
    return order.checks, f"landing gate order ({how}): {summary}"


def _label(spec: CommandSpec) -> str:
    return f"`{spec.cmd}` ({spec.purpose})" if spec.purpose else f"`{spec.cmd}`"


def _make_node_landing_gate(ctx):
    async def landing_gate(state: dict[str, Any]) -> dict[str, Any]:
        iteration = state.get("iteration", 0)
        ctx.set_stage("landing-gate", iteration=iteration)
        changed = ctx.worktrees.changed_files(ctx.worktree, keep_lockfiles=True)
        selected = gate_checks(ctx.recipe.landing_gate, changed)
        member = _batch_membership(ctx, state, changed, selected)
        if member is not None and member["deferred"]:
            log.info("%s: landing gate %s", ctx.bead.id, member["why"])
            return {
                "checks": [],
                "stage": "landing-gate",
                "landing_gate_route": "finish",
                "gate_pending": member,
                "journal": [f"iteration {iteration}: landing gate {member['why']}"],
            }
        records: list[dict[str, Any]] = []
        memo = dict(state.get("landing_gate_base_failures") or {})
        known_red = dict(state.get("known_red") or {})
        journal: list[str] = [f"iteration {iteration}: landing gate {member['why']}"] if member else []
        if member is not None and member.get("own_gate"):
            member = None  # a group of one: this run's own gate, no landing row
        if len(selected) > 1 and getattr(ctx.recipe, "landing_gate_order", None) is not None:
            selected, order_line = _ordered(ctx, selected, changed, iteration)
            journal.append(f"iteration {iteration}: {order_line}")
        for spec in selected:
            result = await run_gate_check(ctx, spec, origin="gate")
            result.iteration = iteration
            records.append(result.model_dump(mode="json"))
            if incomplete(ctx, result) and not ctx.wall_time_breach():
                _record_disposition(ctx, iteration, spec, "rerun", result.headline())
                again = f"landing gate check {_label(spec)} did not finish ({result.headline()}); running it again"
                log.warning("%s: %s", ctx.bead.id, again)
                journal.append(f"iteration {iteration}: the {again}")
                result = await run_gate_check(ctx, spec, origin="gate")
                result.iteration = iteration
                records.append(result.model_dump(mode="json"))
            if result.ok:
                continue
            known = await excuse_known_red(ctx, spec, result, memo, known_red)
            if known is not None:
                _record_disposition(ctx, iteration, spec, "excused", known)
                journal.append(f"iteration {iteration}: the {known}")
                continue
            failed = _gate_failed(ctx, state, spec, result)
            stopped = result.timed_out or incomplete(ctx, result)
            _record_disposition(ctx, iteration, spec, "timeout" if stopped else "returned", result.headline())
            failed["journal"] = journal + failed["journal"]
            return {"checks": records, "landing_gate_base_failures": memo, "known_red": known_red, **failed}
        if records:
            log.info("%s: landing gate green (%d check(s))", ctx.bead.id, len(records))
        return {
            "checks": records,
            "stage": "landing-gate",
            "landing_gate_route": "finish",
            "landing_gate_base_failures": memo,
            "known_red": known_red,
            "journal": journal,
            # While a gate batch is red the landing still joins it, so the
            # next batch gate covers it (alloy.gate_batch).
            **({"gate_pending": member} if member is not None else {}),
        }

    return landing_gate


def _batch_membership(ctx, state: dict[str, Any], changed: list[str], selected: list[CommandSpec]):
    """`gate_batching` (off by default): {paths, deferred, checks, why, ...}
    when this landing belongs to a gate group -- deferred (its gate runs with
    the group) or, while the batch is red, after its own gate; `own_gate` for
    a `marked` gate-now decision with nothing pending (a group of one); else
    None."""
    spec = getattr(ctx.recipe, "gate_batching", None)
    if spec is None or not spec.enabled:
        return None
    from alloy import gate_batch
    from alloy.beads import META_TEST_CMD

    repo = ctx.worktrees.repo
    trusted = ctx.bead.metadata.get(META_TEST_CMD, "")
    defer, why = gate_batch.defer_reason(
        ctx.recipe,
        changed,
        selected,
        store=ctx.store,
        repo=repo,
        budget_landed=bool(state.get("budget_landed")),
        trusted_command=trusted,
    )
    if defer and spec.marked:
        return {**_marked_membership(ctx, spec, changed, selected), "batch_size": spec.group_cap}
    if not defer and not gate_batch.is_red(ctx.store, repo):
        return None
    checks = [check.cmd for check in selected if gate_batch.can_batch(check, trusted, repo=repo)]
    return {"paths": list(changed), "deferred": defer, "checks": checks, "why": why, "batch_size": spec.group_cap}


def _complexity(bead) -> str | None:
    meta = getattr(bead, "metadata", None) or {}
    value = meta.get("alloy_complexity") or meta.get("alloy_complexity_estimated")
    return str(value) if value else None


def _marked_membership(ctx, spec, changed: list[str], selected: list[CommandSpec]) -> dict[str, Any]:
    """`mode: marked`: the bead's `alloy_gate` mark and, for `auto`, the
    policy decide (alloy.gate_policy). One journal line and one
    `gate_decisions` row per decision."""
    from alloy import gate_batch
    from alloy import gate_policy as gp

    store, repo, bead = ctx.store, ctx.worktrees.repo, ctx.bead
    rows = gate_batch.open_rows(store, repo)
    graph = None
    if ctx.beads is not None:
        try:
            graph = gp.BeadGraph.load(ctx.beads)
        except Exception:
            log.warning("%s: bead graph unreadable for the gate decision", bead.id, exc_info=True)
    place = gp.place_of(graph, bead.id, [r["bead_id"] for r in rows])
    metadata = (graph.rows.get(bead.id) or {}).get("metadata") if graph is not None else None
    mark = gp.mark_of(metadata if isinstance(metadata, dict) else bead.metadata)
    diff = gp.shape(spec, changed)
    p_fail = gp.p_fail(ctx.recipe, [Path(ctx.worktree.path), Path(repo)], selected, changed)
    est = gp.estimated_gate_seconds(store, [check.cmd for check in selected])
    decision = gp.decide(
        spec,
        mark=mark,
        diff=diff,
        complexity=_complexity(bead),
        p_fail=p_fail,
        pending=len(rows),
        chain_pending=sum(1 for r in rows if place.epic and r.get("epic") == place.epic),
        place=place,
    )
    action = gp.OWN_GATE if decision.gate_now and not rows else decision.action
    gate_batch.record_decision(
        store,
        repo=repo,
        run_id=getattr(ctx, "run_id", None),
        bead_id=bead.id,
        mode=spec.mode,
        mark=mark,
        action=action,
        rule=decision.rule,
        reason=decision.reason,
        files=diff.files,
        packages=len(diff.packages),
        p_fail=p_fail,
        est_gate_s=est,
        group_size=len(rows) + 1,
    )
    note = f"; {place.note}" if place.note else ""
    why = f"gate decision {action} ({decision.rule}): {decision.reason}; group of {len(rows) + 1}{note}"
    log.info("%s: %s", bead.id, why)
    if action == gp.OWN_GATE:
        return {"own_gate": True, "deferred": False, "why": why}
    return {
        "paths": list(changed),
        "deferred": True,
        "gate_request": decision.gate_now,
        "checks": [check.cmd for check in selected],
        "why": why,
        "epic": place.epic,
        "rule": decision.rule,
        "reason": decision.reason,
        "est_gate_s": est,
    }


def _gate_failed(ctx, state: dict[str, Any], spec: CommandSpec, result: CheckResult) -> dict[str, Any]:
    iteration = state.get("iteration", 0)
    summary = (
        f"landing gate check {_label(spec)} failed on the final tree "
        f"({result.headline()}; log: {result.log_path or '(no log)'})"
    )
    instructions = (
        f"The {summary}.\n{clip(result.output_tail, GATE_OUTPUT_CHARS)}\n\n"
        "This bead's diff touches the paths that check guards. Fix the cause without weakening, "
        "skipping or narrowing the check; the landing gate runs again before the bead can finish."
    )
    update: dict[str, Any] = {
        "stage": "landing-gate",
        "last_check": result.model_dump(mode="json"),
        "final_pass": False,
        "verify_route": None,
        "journal": [f"iteration {iteration}: the {summary}; fixing it is this task's own responsibility"],
    }
    if state.get("budget_landed") is not None:
        update["budget_landed"] = None
    breach = ctx.check_limits(state, include_iterations=True)
    if breach is None and state.get("budget_landed"):
        breach = state.get("limit_hit") or "a run budget"
    if breach is None and incomplete(ctx, result):
        log.warning("%s: %s twice on the same tree -- parking", ctx.bead.id, summary)
        return {
            **update,
            "landing_gate_route": "human_gate",
            "resume_to": "implement",
            "decision": JudgeDecision(
                decision="human",
                reason=f"infrastructure: the {summary}, twice on the same tree; it names no failing test",
                next_instructions=(
                    "The check never finished, so nothing is known to be wrong with the diff. Fix what stopped it "
                    "(test queue, machine load, services), then resume; the implementer runs again and the landing "
                    "gate after it."
                ),
            ).model_dump(),
        }
    if breach:
        log.warning("%s: %s; %s -- parking", ctx.bead.id, summary, breach)
        return {
            **update,
            "landing_gate_route": "human_gate",
            "limit_hit": breach,
            "resume_to": "implement",
            "decision": JudgeDecision(
                decision="human",
                reason=f"{summary}; Alloy stopped the loop: {breach}",
                next_instructions=instructions,
            ).model_dump(),
        }
    log.warning("%s: %s; back to implement", ctx.bead.id, summary)
    return {
        **update,
        "landing_gate_route": "implement",
        "instructions": instructions,
        "decision": JudgeDecision(decision="retry", reason=summary, next_instructions=instructions).model_dump(),
    }


def route_after_landing_gate(state: dict[str, Any]) -> str:
    return state.get("landing_gate_route") or "finish"
