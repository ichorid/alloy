"""Per-call outcome links: what the next step said about an agent call.

`derive_outcomes` is a pure function over ledger rows (runs, agent_calls,
check_runs, landing_operations); `refresh_bead` persists its answer into
`agent_calls.outcome / bounced / rework` for one bead and is called after a
run of the bead finishes or is hand-landed. `alloy stats models` derives on
the fly, so rows written before the columns existed are covered too.

Per role (docs/stats.md):

- tests: the tests_review verdicts that followed (before the next tests
  call); bounced = any said `revise`.
- implement: the executed checks between this call and the next implement
  call (landing gate included); bounced = any failed or timed out. Without
  check_runs rows (history) bounced = another implement call followed in the
  run (outcome `next-implement`). rework as for the judge, per run.
- verifier: an `action=stop` call takes the next acceptance decision;
  bounced = `verify_more`. A `run` call is `ran-check` (no bounce).
- judge: outcome = the decision; for `done`, rework = the run was
  cancelled, the bead got a later run, or it was hand-landed afterwards.
- every other role: outcome = its own decision/verdict/action/severity.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from typing import Any, Iterable

from alloy.models import utcnow

log = logging.getLogger("alloy.call_outcomes")

Outcome = tuple[str | None, int | None, int | None]
"""(outcome, bounced, rework)."""

_TERMINAL = {"done", "failed", "cancelled"}
_FAILING_CHECKS = {"fail", "timeout"}
_EXECUTED_CHECKS = {"pass", "fail", "timeout"}


def _structured(call: dict[str, Any]) -> dict[str, Any]:
    raw = call.get("structured_json")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _verdict(call: dict[str, Any]) -> str | None:
    data = _structured(call)
    for key in ("decision", "verdict", "action", "severity"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _key(call: dict[str, Any]) -> tuple[str, int]:
    return (str(call.get("started_at") or ""), int(call.get("id") or 0))


def _group(rows: Iterable[dict[str, Any]], key: str) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row[key]].append(row)
    return grouped


class _Ledger:
    """The rows `derive_outcomes` reads, indexed."""

    def __init__(self, runs, calls, checks, landings) -> None:
        self.runs = {run["run_id"]: run for run in runs}
        self.runs_by_bead = _group(self.runs.values(), "bead_id")
        self.landed: dict[str, list[str]] = defaultdict(list)
        for op in landings:
            self.landed[op["bead_id"]].append(str(op.get("created_at") or ""))
        self.calls_by_run = _group(calls, "run_id")
        self.checks_by_run = _group(checks, "run_id")

    def rework_after(self, run: dict[str, Any] | None, after: str) -> int | None:
        """1 when the run did not land as is (cancelled, failed, a later run of
        the bead, a hand landing after `after`), 0 when it landed, else None."""
        if run is None:
            return None
        if run.get("status") in ("cancelled", "failed"):
            return 1
        later = any(
            other["run_id"] != run["run_id"] and str(other.get("started_at") or "") > after
            for other in self.runs_by_bead.get(run["bead_id"], ())
        )
        if later or any(stamp > after for stamp in self.landed.get(run["bead_id"], ())):
            return 1
        return 0 if run.get("status") == "done" else None


def _tests_outcome(later: list[dict[str, Any]], terminal: bool, default: Outcome) -> Outcome:
    reviews = []
    for nxt in later:
        if nxt.get("role") == "tests":
            break
        if nxt.get("role") == "tests_review" and _verdict(nxt):
            reviews.append(_verdict(nxt))
    if reviews:
        revise = "revise" in reviews
        return ("revise" if revise else reviews[0], int(revise), None)
    return ("no-review", None, None) if terminal else default


def _implement_outcome(
    ledger: _Ledger, run: dict[str, Any] | None, ended: str, later: list[dict[str, Any]], checks: list[dict[str, Any]]
) -> Outcome:
    terminal = run is not None and run.get("status") in _TERMINAL
    run_end = str((run or {}).get("ended_at") or (run or {}).get("updated_at") or "9999")
    nxt_impl = next((n for n in later if n.get("role") == "implement"), None)
    window_end = str(nxt_impl.get("started_at")) if nxt_impl else run_end
    window = [c for c in checks if ended <= str(c.get("started_at") or "") < window_end]
    rework = ledger.rework_after(run, run_end) if terminal else None
    if window:
        failed = any(c.get("outcome") in _FAILING_CHECKS for c in window)
        return ("check-failed" if failed else "checks-passed", int(failed), rework)
    if nxt_impl is not None:
        return ("next-implement", 1, rework)
    if terminal:
        status = run.get("status")
        return (f"run-{status}", 0 if status == "done" else None, rework)
    return (None, None, None)


def _verifier_outcome(call: dict[str, Any], later: list[dict[str, Any]], default: Outcome) -> Outcome:
    action = _structured(call).get("action")
    if action == "run":
        return ("ran-check", None, None)
    if action != "stop":
        return default
    for nxt in later:
        if nxt.get("role") in ("implement", "verifier"):
            break
        if nxt.get("role") == "acceptance":
            decision = _verdict(nxt)
            if decision:
                return (decision, int(decision == "verify_more"), None)
            break
    return ("stop", None, None)


def derive_outcomes(
    runs: Iterable[dict[str, Any]],
    calls: Iterable[dict[str, Any]],
    checks: Iterable[dict[str, Any]] = (),
    landings: Iterable[dict[str, Any]] = (),
) -> dict[int, Outcome]:
    """call id -> (outcome, bounced, rework) for every call given."""
    ledger = _Ledger(runs, calls, checks, landings)
    out: dict[int, Outcome] = {}
    for run_id, run_calls in ledger.calls_by_run.items():
        run = ledger.runs.get(run_id)
        ordered = sorted(run_calls, key=_key)
        executed = sorted(
            (c for c in ledger.checks_by_run.get(run_id, ()) if c.get("outcome") in _EXECUTED_CHECKS),
            key=lambda c: str(c.get("started_at") or ""),
        )
        terminal = run is not None and run.get("status") in _TERMINAL
        for index, call in enumerate(ordered):
            role = call.get("role") or ""
            later = ordered[index + 1 :]
            ended = str(call.get("ended_at") or call.get("started_at") or "")
            default: Outcome = (_verdict(call), None, None)
            if role == "tests":
                result = _tests_outcome(later, terminal, default)
            elif role == "implement":
                result = _implement_outcome(ledger, run, ended, later, executed)
            elif role == "verifier":
                result = _verifier_outcome(call, later, default)
            elif role == "judge" and default[0] == "done":
                result = ("done", None, ledger.rework_after(run, ended))
            else:
                result = default
            out[int(call["id"])] = result
    return out


# -- persistence --------------------------------------------------------------


def _rows(conn, sql: str, params: Iterable[Any]) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]


def _table_exists(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def load_for_beads(conn, bead_ids: list[str]) -> tuple[list, list, list, list]:
    """(runs, calls, checks, landings) of the given beads."""
    if not bead_ids:
        return [], [], [], []
    marks = ",".join("?" for _ in bead_ids)
    runs = _rows(conn, f"SELECT * FROM runs WHERE bead_id IN ({marks})", bead_ids)
    run_ids = [run["run_id"] for run in runs]
    if not run_ids:
        return runs, [], [], []
    run_marks = ",".join("?" for _ in run_ids)
    calls = _rows(
        conn,
        "SELECT id, run_id, bead_id, role, started_at, ended_at, structured_json, outcome, bounced, rework"
        f" FROM agent_calls WHERE run_id IN ({run_marks})",
        run_ids,
    )
    checks = (
        _rows(conn, f"SELECT run_id, started_at, outcome FROM check_runs WHERE run_id IN ({run_marks})", run_ids)
        if _table_exists(conn, "check_runs")
        else []
    )
    landings = _rows(conn, f"SELECT bead_id, created_at FROM landing_operations WHERE bead_id IN ({marks})", bead_ids)
    return runs, calls, checks, landings


def persist(conn, calls: list[dict[str, Any]], derived: dict[int, Outcome]) -> int:
    """Write changed outcomes; the number of rows written."""
    now = utcnow().isoformat()
    written = 0
    for call in calls:
        value = derived.get(int(call["id"]))
        if value is None:
            continue
        if (call.get("outcome"), call.get("bounced"), call.get("rework")) == value:
            continue
        conn.execute(
            "UPDATE agent_calls SET outcome = ?, bounced = ?, rework = ?, outcome_at = ? WHERE id = ?",
            (*value, now, call["id"]),
        )
        written += 1
    return written


def refresh_beads(store: Any, bead_ids: Iterable[str]) -> int:
    """Re-derive and persist outcomes of every call of these beads. Never raises."""
    ids = sorted({b for b in bead_ids if b})
    try:
        with store.connect() as conn:
            runs, calls, checks, landings = load_for_beads(conn, ids)
            return persist(conn, calls, derive_outcomes(runs, calls, checks, landings))
    except Exception:
        log.warning("could not refresh call outcomes for %s", ", ".join(ids), exc_info=True)
        return 0
