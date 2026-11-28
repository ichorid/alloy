"""Store-level tests for the execution-monitor data layer (alloy-626).

Covers: `inflight_calls` tracking, `Store.finish_call`'s one-transaction
guarantee, `Store.reconcile_inflight`, `agent_calls.structured_json`, usage
aggregation (`token_totals`/`token_totals_by_role`), repo-scoped
`active_runs`/`all_runs`, and `Store.run_status_totals`.

None of this calls a real model or a real CLI harness -- everything here talks
directly to a throwaway sqlite file via `Store`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from alloy.models import AgentResult, utcnow
from alloy.store import RUN_CANCELLED, RUN_CLAIMING, RUN_RUNNING, ActiveRunExists, Store


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "alloy.db")


def _make_run(store: Store, run_id: str, *, repo: Path | str = "/repo", pid: int | None = None) -> None:
    store.create_run(
        run_id=run_id,
        bead_id=f"bead-{run_id}",
        thread_id=run_id,
        recipe="tdd-loop",
        repo=Path(repo),
        worktree=None,
        branch=None,
        log_dir=None,
    )
    if pid is not None:
        store.update_run(run_id, pid=pid)


def _insert_inflight(
    store: Store,
    call_id: str,
    run_id: str,
    *,
    bead_id: str | None = None,
    role: str = "implement",
    runner: str = "codex",
    model: str | None = None,
) -> None:
    """Directly populates the `inflight_calls` table -- the schema this bead adds --
    without assuming a particular name for whatever method `RunContext.call` uses
    to insert it; that insertion path is covered separately in test_runtime.py."""
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO inflight_calls (call_id, run_id, bead_id, role, runner, model, started_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                call_id,
                run_id,
                bead_id or f"bead-{run_id}",
                role,
                runner,
                model,
                utcnow().isoformat(),
            ),
        )


def _agent_result(*, structured: dict | None = None, usage: dict | None = None) -> AgentResult:
    now = utcnow()
    return AgentResult(
        runner="codex",
        model=None,
        ok=True,
        exit_code=0,
        text="done",
        structured=structured,
        started_at=now,
        ended_at=now,
        duration_s=1.0,
        usage=usage or {},
        log_path="/tmp/log",
        prompt_hash="deadbeef",
    )


def _finish(store: Store, run_id: str, call_id: str, *, role: str, usage: dict) -> None:
    _insert_inflight(store, call_id, run_id, role=role)
    store.finish_call(
        call_id,
        run_id=run_id,
        bead_id=f"bead-{run_id}",
        role=role,
        iteration=0,
        result=_agent_result(usage=usage),
    )


def dead_pid() -> int:
    """The pid of a process that has exited and been reaped."""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait(timeout=30)
    return process.pid


# -- schema -------------------------------------------------------------


def test_inflight_calls_table_exists_with_call_id_primary_key_and_run_id_index(
    store: Store,
):
    with store.connect() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(inflight_calls)")}
        pk_columns = {row["name"] for row in conn.execute("PRAGMA table_info(inflight_calls)") if row["pk"]}
        indexes = {row["name"] for row in conn.execute("PRAGMA index_list(inflight_calls)")}
    assert {
        "call_id",
        "run_id",
        "bead_id",
        "role",
        "runner",
        "model",
        "started_at",
    } <= columns
    assert pk_columns == {"call_id"}
    assert indexes  # at least the run_id index from the plan doc


def test_inflight_calls_has_a_nullable_pid_column(store: Store):
    """alloy-c5v.2: the harness pid the row was spawned with, so a dead run's
    orphaned process group can still be found and killed."""
    with store.connect() as conn:
        info = {row["name"]: row for row in conn.execute("PRAGMA table_info(inflight_calls)")}
    assert "pid" in info
    assert info["pid"]["notnull"] == 0


def test_agent_calls_has_a_nullable_structured_json_column(store: Store):
    with store.connect() as conn:
        info = {row["name"]: row for row in conn.execute("PRAGMA table_info(agent_calls)")}
    assert "structured_json" in info
    assert info["structured_json"]["notnull"] == 0


# -- active_calls ---------------------------------------------------------


def test_active_calls_filters_by_run_id(store: Store):
    _make_run(store, "run-1")
    _make_run(store, "run-2")
    _insert_inflight(store, "call-1", "run-1")
    _insert_inflight(store, "call-2", "run-1")
    _insert_inflight(store, "call-3", "run-2")

    calls = store.active_calls("run-1")

    assert {c["call_id"] for c in calls} == {"call-1", "call-2"}


def test_active_calls_with_no_run_id_returns_everything(store: Store):
    _make_run(store, "run-1")
    _make_run(store, "run-2")
    _insert_inflight(store, "call-1", "run-1")
    _insert_inflight(store, "call-2", "run-2")

    assert {c["call_id"] for c in store.active_calls()} == {"call-1", "call-2"}


def test_active_calls_is_empty_when_nothing_is_in_flight(store: Store):
    assert store.active_calls() == []
    _make_run(store, "run-1")
    assert store.active_calls("run-1") == []


# -- finish_call ------------------------------------------------------------


def test_finish_call_deletes_the_inflight_row_and_inserts_an_agent_calls_row(
    store: Store,
):
    _make_run(store, "run-1")
    _insert_inflight(store, "call-1", "run-1", role="implement", runner="codex")

    store.finish_call(
        "call-1",
        run_id="run-1",
        bead_id="bead-run-1",
        role="implement",
        iteration=2,
        result=_agent_result(),
    )

    assert store.active_calls("run-1") == []
    calls = store.agent_calls("run-1")
    assert len(calls) == 1
    assert calls[0]["role"] == "implement"
    assert calls[0]["iteration"] == 2
    assert store.get_run("run-1")["agent_calls"] == 1


def test_finish_call_writes_both_statements_over_a_single_connection(store: Store, monkeypatch):
    """The plan requires the delete-from-inflight and insert-into-agent_calls to
    happen in one transaction, closing the polling-window gap a two-connection
    implementation would leave. Assert this structurally: exactly one call to
    `store.connect()` is made by `finish_call`."""
    _make_run(store, "run-1")
    _insert_inflight(store, "call-1", "run-1")

    connect_invocations = []
    real_connect = store.connect

    @contextmanager
    def counting_connect():
        connect_invocations.append(1)
        with real_connect() as conn:
            yield conn

    monkeypatch.setattr(store, "connect", counting_connect)

    store.finish_call(
        "call-1",
        run_id="run-1",
        bead_id="bead-run-1",
        role="implement",
        iteration=0,
        result=_agent_result(),
    )

    assert len(connect_invocations) == 1


def test_structured_json_round_trips_a_judges_confidence(store: Store):
    _make_run(store, "run-1")
    _insert_inflight(store, "call-1", "run-1", role="judge")
    decision = {
        "decision": "retry",
        "reason": "flaky test",
        "next_instructions": "",
        "confidence": 0.42,
    }

    store.finish_call(
        "call-1",
        run_id="run-1",
        bead_id="bead-run-1",
        role="judge",
        iteration=0,
        result=_agent_result(structured=decision),
    )

    row = store.agent_calls("run-1")[0]
    assert json.loads(row["structured_json"]) == decision


def test_structured_json_is_null_when_the_call_had_no_structured_output(store: Store):
    _make_run(store, "run-1")
    _insert_inflight(store, "call-1", "run-1")

    store.finish_call(
        "call-1",
        run_id="run-1",
        bead_id="bead-run-1",
        role="implement",
        iteration=0,
        result=_agent_result(structured=None),
    )

    row = store.agent_calls("run-1")[0]
    assert row["structured_json"] is None


# -- set_call_pid ---------------------------------------------------------


def test_set_call_pid_records_the_pid_on_the_inflight_row(store: Store):
    _make_run(store, "run-1")
    _insert_inflight(store, "call-1", "run-1")

    store.set_call_pid("call-1", 12345)

    assert store.active_calls("run-1")[0]["pid"] == 12345


def test_a_freshly_inserted_inflight_row_has_no_pid_until_set(store: Store):
    _make_run(store, "run-1")
    _insert_inflight(store, "call-1", "run-1")

    assert store.active_calls("run-1")[0]["pid"] is None


# -- reconcile_inflight -------------------------------------------------


def test_reconcile_inflight_removes_rows_for_dead_pid_runs_and_keeps_live_ones(
    store: Store,
):
    _make_run(store, "dead-run", pid=dead_pid())
    _make_run(store, "live-run")  # create_run defaults pid to this test process, which is alive
    _insert_inflight(store, "call-dead", "dead-run")
    _insert_inflight(store, "call-live", "live-run")

    removed = store.reconcile_inflight()

    assert {c["call_id"] for c in removed} == {"call-dead"}
    assert {c["call_id"] for c in store.active_calls()} == {"call-live"}


def test_reconcile_inflight_is_a_no_op_when_nothing_is_stale(store: Store):
    _make_run(store, "live-run")
    _insert_inflight(store, "call-live", "live-run")

    assert store.reconcile_inflight() == []
    assert {c["call_id"] for c in store.active_calls()} == {"call-live"}


def test_reconcile_inflight_kills_the_process_group_of_a_dead_runs_recorded_harness_pid(
    store: Store,
):
    """journal 9: when the run itself is dead, its harness's process group
    is orphaned and nothing else knows to stop it. reconcile_inflight must
    kill it -- not just delete the bookkeeping row."""
    import subprocess
    import sys
    import time

    from alloy.procs import pid_alive

    _make_run(store, "dead-run", pid=dead_pid())
    harness = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        _insert_inflight(store, "call-dead", "dead-run")
        store.set_call_pid("call-dead", harness.pid)

        removed = store.reconcile_inflight()

        assert {c["call_id"] for c in removed} == {"call-dead"}
        deadline = time.monotonic() + 5
        while pid_alive(harness.pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not pid_alive(harness.pid)
        assert store.active_calls() == []
    finally:
        if pid_alive(harness.pid):
            harness.kill()
        harness.wait(timeout=10)


def test_reconcile_inflight_does_not_touch_the_harness_pid_of_a_live_run(store: Store):
    """A recorded harness pid must only be killed once the owning run is
    confirmed dead -- a live run's in-flight harness is left alone."""
    import subprocess
    import sys

    from alloy.procs import pid_alive

    _make_run(store, "live-run")  # create_run defaults pid to this test process, which is alive
    harness = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        _insert_inflight(store, "call-live", "live-run")
        store.set_call_pid("call-live", harness.pid)

        removed = store.reconcile_inflight()

        assert removed == []
        assert pid_alive(harness.pid)
        assert {c["call_id"] for c in store.active_calls()} == {"call-live"}
    finally:
        harness.kill()
        harness.wait(timeout=10)


# -- usage aggregation ----------------------------------------------------


def test_token_totals_sums_normalized_usage_including_a_totals_only_shape(store: Store):
    _make_run(store, "run-1")
    _finish(
        store,
        "run-1",
        "call-1",
        role="implement",
        usage={"input_tokens": 100, "output_tokens": 20},
    )
    _finish(
        store,
        "run-1",
        "call-2",
        role="implement",
        usage={"inputTokens": 50, "outputTokens": 5},
    )
    _finish(store, "run-1", "call-3", role="judge", usage={"input_tokens": 200})  # totals-only shape

    totals = store.token_totals("run-1")

    assert totals["input_tokens"] == 150  # totals-only record contributes 0, not None, to the sum
    assert totals["output_tokens"] == 25
    assert totals["total_tokens"] == 120 + 55 + 200


def test_token_totals_by_role_keeps_roles_separate(store: Store):
    _make_run(store, "run-1")
    _finish(
        store,
        "run-1",
        "call-1",
        role="implement",
        usage={"input_tokens": 100, "output_tokens": 20},
    )
    _finish(
        store,
        "run-1",
        "call-2",
        role="implement",
        usage={"inputTokens": 50, "outputTokens": 5},
    )
    _finish(store, "run-1", "call-3", role="judge", usage={"input_tokens": 200})

    by_role = store.token_totals_by_role("run-1")

    assert by_role["implement"]["input_tokens"] == 150
    assert by_role["implement"]["output_tokens"] == 25
    assert by_role["implement"]["total_tokens"] == 175
    assert by_role["judge"]["input_tokens"] == 0
    assert by_role["judge"]["output_tokens"] == 0
    assert by_role["judge"]["total_tokens"] == 200


def test_token_totals_for_a_run_with_no_calls_is_all_zero(store: Store):
    _make_run(store, "run-1")

    totals = store.token_totals("run-1")

    assert totals["input_tokens"] == 0
    assert totals["output_tokens"] == 0
    assert totals["total_tokens"] == 0


def test_token_totals_cost_usd_is_none_when_no_call_reported_a_cost(store: Store):
    _make_run(store, "run-1")
    _finish(
        store,
        "run-1",
        "call-1",
        role="implement",
        usage={"input_tokens": 100, "output_tokens": 20},
    )
    _finish(store, "run-1", "call-2", role="judge", usage={"input_tokens": 200})

    assert store.token_totals("run-1")["cost_usd"] is None
    assert store.token_totals_by_role("run-1")["judge"]["cost_usd"] is None


def test_token_totals_cost_usd_sums_only_the_reported_costs(store: Store):
    _make_run(store, "run-1")
    _finish(
        store,
        "run-1",
        "call-1",
        role="implement",
        usage={"input_tokens": 100, "output_tokens": 20, "total_cost_usd": 0.25},
    )
    _finish(
        store,
        "run-1",
        "call-2",
        role="implement",
        usage={"input_tokens": 50, "output_tokens": 5},
    )
    _finish(
        store,
        "run-1",
        "call-3",
        role="judge",
        usage={"input_tokens": 10, "output_tokens": 1, "total_cost_usd": 0.5},
    )

    by_role = store.token_totals_by_role("run-1")

    assert store.token_totals("run-1")["cost_usd"] == pytest.approx(0.75)
    assert by_role["implement"]["cost_usd"] == pytest.approx(0.25)
    assert by_role["judge"]["cost_usd"] == pytest.approx(0.5)


# -- repo scoping and lifetime totals -------------------------------------


def test_active_runs_filters_by_repo(store: Store, tmp_path: Path):
    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    _make_run(store, "run-a", repo=repo_a)
    _make_run(store, "run-b", repo=repo_b)

    assert [r["run_id"] for r in store.active_runs(repo=repo_a)] == ["run-a"]
    assert [r["run_id"] for r in store.active_runs(repo=repo_b)] == ["run-b"]


def test_active_runs_with_no_repo_preserves_current_global_behaviour(store: Store, tmp_path: Path):
    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    _make_run(store, "run-a", repo=repo_a)
    _make_run(store, "run-b", repo=repo_b)

    assert {r["run_id"] for r in store.active_runs()} == {"run-a", "run-b"}


def test_all_runs_filters_by_repo(store: Store, tmp_path: Path):
    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    _make_run(store, "run-a", repo=repo_a)
    _make_run(store, "run-b", repo=repo_b)

    assert [r["run_id"] for r in store.all_runs(repo=repo_a)] == ["run-a"]


def test_all_runs_with_no_repo_preserves_current_global_behaviour(store: Store, tmp_path: Path):
    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    _make_run(store, "run-a", repo=repo_a)
    _make_run(store, "run-b", repo=repo_b)

    assert {r["run_id"] for r in store.all_runs()} == {"run-a", "run-b"}


def test_run_status_totals_counts_the_whole_table_not_a_default_page(store: Store, tmp_path: Path):
    repo = tmp_path / "repo"
    for i in range(150):  # bigger than all_runs' default limit=100
        run_id = f"run-{i}"
        _make_run(store, run_id, repo=repo)
        store.finish_run(run_id, status="done", outcome="done")

    other_repo = tmp_path / "other-repo"
    _make_run(store, "other-run", repo=other_repo)
    store.finish_run("other-run", status="failed", outcome="failed")

    totals = store.run_status_totals(repo)

    assert totals == {"done": 150}


def test_run_status_totals_is_scoped_to_the_given_repo(store: Store, tmp_path: Path):
    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    _make_run(store, "a-done", repo=repo_a)
    store.finish_run("a-done", status="done", outcome="done")
    _make_run(store, "b-failed", repo=repo_b)
    store.finish_run("b-failed", status="failed", outcome="failed")

    assert store.run_status_totals(repo_a) == {"done": 1}
    assert store.run_status_totals(repo_b) == {"failed": 1}


# -- schema evolution -------------------------------------------------------


def test_opening_store_against_a_pre_existing_db_without_the_new_schema_does_not_fail(
    tmp_path: Path,
):
    """Simulates an `alloy.db` created before this bead: `agent_calls` exists but
    has no `structured_json` column, and `inflight_calls` does not exist at all.
    Opening it with the upgraded `Store` must not raise, and the new columns/
    tables must actually be usable afterward."""
    import sqlite3

    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE runs (
            run_id         TEXT PRIMARY KEY,
            bead_id        TEXT NOT NULL,
            thread_id      TEXT NOT NULL,
            recipe         TEXT NOT NULL,
            repo           TEXT NOT NULL,
            worktree       TEXT,
            branch         TEXT,
            status         TEXT NOT NULL,
            stage          TEXT,
            iteration      INTEGER NOT NULL DEFAULT 0,
            consiliums     INTEGER NOT NULL DEFAULT 0,
            agent_calls    INTEGER NOT NULL DEFAULT 0,
            tests_summary  TEXT,
            started_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL,
            ended_at       TEXT,
            outcome        TEXT,
            outcome_reason TEXT,
            log_dir        TEXT,
            pid            INTEGER
        );
        CREATE TABLE agent_calls (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id       TEXT NOT NULL,
            bead_id      TEXT NOT NULL,
            role         TEXT NOT NULL,
            runner       TEXT NOT NULL,
            model        TEXT,
            prompt_hash  TEXT NOT NULL,
            started_at   TEXT NOT NULL,
            ended_at     TEXT NOT NULL,
            duration_s   REAL NOT NULL,
            exit_code    INTEGER NOT NULL,
            ok           INTEGER NOT NULL,
            usage_json   TEXT NOT NULL DEFAULT '{}',
            log_path     TEXT,
            iteration    INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.commit()
    conn.close()

    store = Store(db_path)  # must not raise on an old, column-missing schema

    _make_run(store, "r1", repo=tmp_path)
    _insert_inflight(store, "call-1", "r1")
    store.finish_call(
        "call-1",
        run_id="r1",
        bead_id="bead-r1",
        role="implement",
        iteration=0,
        result=_agent_result(structured={"decision": "done"}),
    )

    row = store.agent_calls("r1")[0]
    assert json.loads(row["structured_json"]) == {"decision": "done"}


def test_opening_store_against_an_inflight_calls_table_without_pid_adds_the_column(
    tmp_path: Path,
):
    """Simulates an `alloy.db` created before alloy-c5v.2: `inflight_calls`
    exists but predates the `pid` column. Opening it must not raise, and
    `set_call_pid` must work afterward -- this is what makes the migration
    additive rather than a fresh-table-only fix."""
    import sqlite3

    db_path = tmp_path / "old_inflight.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE runs (
            run_id         TEXT PRIMARY KEY,
            bead_id        TEXT NOT NULL,
            thread_id      TEXT NOT NULL,
            recipe         TEXT NOT NULL,
            repo           TEXT NOT NULL,
            worktree       TEXT,
            branch         TEXT,
            status         TEXT NOT NULL,
            stage          TEXT,
            iteration      INTEGER NOT NULL DEFAULT 0,
            consiliums     INTEGER NOT NULL DEFAULT 0,
            agent_calls    INTEGER NOT NULL DEFAULT 0,
            tests_summary  TEXT,
            started_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL,
            ended_at       TEXT,
            outcome        TEXT,
            outcome_reason TEXT,
            log_dir        TEXT,
            pid            INTEGER
        );
        CREATE TABLE inflight_calls (
            call_id      TEXT PRIMARY KEY,
            run_id       TEXT NOT NULL,
            bead_id      TEXT NOT NULL,
            role         TEXT NOT NULL,
            runner       TEXT NOT NULL,
            model        TEXT,
            started_at   TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    store = Store(db_path)  # must not raise on an inflight_calls table missing `pid`

    _make_run(store, "r1", repo=tmp_path)
    _insert_inflight(store, "call-1", "r1")
    store.set_call_pid("call-1", 4242)

    assert store.active_calls("r1")[0]["pid"] == 4242


# -- alloy-0uc.8: parent/child run linkage ---------------------------------


def test_runs_table_has_parent_run_id_column(store: Store):
    with store.connect() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
    assert "parent_run_id" in columns


def test_runs_table_has_retry_at_column(store: Store):
    """alloy-5wb.4: scheduled harness auto-resume time for waiting-human runs."""
    with store.connect() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
    assert "retry_at" in columns


def test_children_of_lists_direct_child_runs(store: Store):
    _make_run(store, "parent")
    _make_run(store, "child-a")
    _make_run(store, "child-b")
    store.update_run("child-a", parent_run_id="parent")
    store.update_run("child-b", parent_run_id="parent")

    child_ids = sorted(run["run_id"] for run in store.children_of("parent"))
    assert child_ids == ["child-a", "child-b"]


def test_call_count_include_children_sums_child_agent_calls(store: Store):
    _make_run(store, "parent")
    _make_run(store, "child")
    store.update_run("child", parent_run_id="parent")
    for index in range(2):
        _finish(store, "parent", f"parent-{index}", role="context", usage={})
    for index in range(3):
        _finish(store, "child", f"child-{index}", role="implement", usage={})

    assert store.call_count("parent") == 2
    assert store.call_count("child") == 3
    assert store.call_count("parent", include_children=True) == 5


# -- claiming runs (the claim/create_run race fix) -------------------------


def _make_claiming_run(store: Store, run_id: str, *, bead_id: str | None = None, pid: int | None = None) -> None:
    store.create_claiming_run(
        run_id=run_id,
        bead_id=bead_id or f"bead-{run_id}",
        thread_id=run_id,
        recipe="tdd-loop",
        repo=Path("/repo"),
        worktree=None,
        branch=None,
        log_dir=None,
    )
    if pid is not None:
        store.update_run(run_id, pid=pid)


def test_create_claiming_run_inserts_a_row_in_claiming_status(store: Store):
    from alloy.store import RUN_CLAIMING

    _make_claiming_run(store, "r1")

    record = store.get_run("r1")
    assert record["status"] == RUN_CLAIMING
    assert record["worktree"] is None


def test_discard_claiming_run_deletes_the_row(store: Store):
    _make_claiming_run(store, "r1")

    store.discard_claiming_run("r1")

    assert store.get_run("r1") is None


def test_discard_claiming_run_never_deletes_a_promoted_row(store: Store):
    """A row that already left `claiming` must survive a stale discard call
    (e.g. a lost-race path racing against a concurrent promotion)."""
    from alloy.store import RUN_RUNNING

    _make_claiming_run(store, "r1")
    store.update_run("r1", status=RUN_RUNNING)

    store.discard_claiming_run("r1")

    assert store.get_run("r1") is not None
    assert store.get_run("r1")["status"] == RUN_RUNNING


def test_stuck_claiming_runs_only_returns_rows_with_a_dead_pid(store: Store):
    import os

    _make_claiming_run(store, "alive", pid=os.getpid())
    _make_claiming_run(store, "dead", pid=dead_pid())

    stuck_ids = {run["run_id"] for run in store.stuck_claiming_runs()}

    assert stuck_ids == {"dead"}


def test_stuck_claiming_runs_omits_rows_already_promoted_to_running(store: Store):
    from alloy.store import RUN_RUNNING

    _make_claiming_run(store, "r1", pid=dead_pid())
    store.update_run("r1", status=RUN_RUNNING)

    assert store.stuck_claiming_runs() == []


def test_orphaned_runs_omits_child_while_parent_still_running(store: Store):
    import os

    from alloy.store import RUN_RUNNING

    _make_run(store, "parent", pid=os.getpid())
    _make_run(store, "child", pid=dead_pid())
    store.update_run("child", parent_run_id="parent")
    assert store.get_run("parent")["status"] == RUN_RUNNING

    orphan_ids = {run["run_id"] for run in store.orphaned_runs()}
    assert "child" not in orphan_ids

    store.update_run("parent", pid=dead_pid())
    orphan_ids = {run["run_id"] for run in store.orphaned_runs()}
    assert "child" in orphan_ids


# -- prefix_hash schema (alloy-4ef.6) -----------------------------------------


def test_agent_calls_has_a_nullable_prefix_hash_column(store: Store):
    with store.connect() as conn:
        info = {row["name"]: row for row in conn.execute("PRAGMA table_info(agent_calls)")}
    assert "prefix_hash" in info
    assert info["prefix_hash"]["notnull"] == 0


def test_opening_store_migrates_legacy_db_and_records_prefix_hash_on_new_calls(
    tmp_path: Path,
):
    """An alloy.db from the previous schema gains prefix_hash; new calls populate it."""
    import sqlite3

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE runs (
            run_id         TEXT PRIMARY KEY,
            bead_id        TEXT NOT NULL,
            thread_id      TEXT NOT NULL,
            recipe         TEXT NOT NULL,
            repo           TEXT NOT NULL,
            worktree       TEXT,
            branch         TEXT,
            status         TEXT NOT NULL,
            stage          TEXT,
            iteration      INTEGER NOT NULL DEFAULT 0,
            consiliums     INTEGER NOT NULL DEFAULT 0,
            agent_calls    INTEGER NOT NULL DEFAULT 0,
            tests_summary  TEXT,
            started_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL,
            ended_at       TEXT,
            outcome        TEXT,
            outcome_reason TEXT,
            log_dir        TEXT,
            pid            INTEGER
        );
        CREATE TABLE agent_calls (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id       TEXT NOT NULL,
            bead_id      TEXT NOT NULL,
            role         TEXT NOT NULL,
            runner       TEXT NOT NULL,
            model        TEXT,
            prompt_hash  TEXT NOT NULL,
            started_at   TEXT NOT NULL,
            ended_at     TEXT NOT NULL,
            duration_s   REAL NOT NULL,
            exit_code    INTEGER NOT NULL,
            ok           INTEGER NOT NULL,
            usage_json   TEXT NOT NULL DEFAULT '{}',
            log_path     TEXT,
            iteration    INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.commit()
    conn.close()

    store = Store(db_path)
    _make_run(store, "r1", repo=tmp_path)
    _insert_inflight(store, "call-1", "r1", role="implement")
    store.finish_call(
        "call-1",
        run_id="r1",
        bead_id="bead-r1",
        role="implement",
        iteration=0,
        result=_agent_result(),
    )

    row = store.agent_calls("r1")[0]
    assert row["prefix_hash"]


async def test_logs_json_includes_prefix_hash_for_agent_calls(
    beads_project,
    alloy_home,
    fake_harnesses,
    monkeypatch,
):
    """`alloy logs --json` surfaces prefix_hash recorded in the ledger."""
    from conftest import (
        bd_create,
        context_entry,
        implement_entry,
        judge_entry,
        write_tests_entry,
    )
    from support import load_config
    from typer.testing import CliRunner

    from alloy.cli import app
    from alloy.engine import Engine

    def script():
        return {
            "context": context_entry(),
            "tests": write_tests_entry(),
            "implement": [implement_entry(succeed=True)],
            "judge": [judge_entry("done")],
        }

    engine = Engine.open(beads_project, alloy_home)
    monkeypatch.setattr(engine, "load_config", lambda name: load_config())
    fake_harnesses.configure(script())
    bead_id = bd_create(beads_project, "add slugify", alloy_recipe="tdd-loop")
    await engine.run(bead_id)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "logs",
            bead_id,
            "--json",
            "--repo",
            str(beads_project),
            "--root",
            str(alloy_home),
        ],
    )
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["calls"]
    assert all(call.get("prefix_hash") for call in payload["calls"])


# -- run-row CAS (`expect`) and the exclusive claim --------------------------


def _claiming(store: Store, run_id: str, bead_id: str = "bead-x", *, exclusive: bool = False) -> None:
    store.create_claiming_run(
        run_id=run_id,
        bead_id=bead_id,
        thread_id=run_id,
        recipe="tdd-loop",
        repo=Path("/repo"),
        worktree=None,
        branch=None,
        log_dir=None,
        exclusive=exclusive,
    )


def test_update_run_with_a_stale_expectation_writes_nothing_not_even_its_outbox(store: Store):
    _make_run(store, "r1", pid=dead_pid())
    taken_over_by = dead_pid()
    store.update_run("r1", pid=taken_over_by)  # someone else adopted it first

    ok = store.update_run(
        "r1",
        bead_id="bead-r1",
        outbox=[("status", {"status": "closed", "if_status": "implementing"})],
        expect={"status": RUN_RUNNING, "pid": taken_over_by + 1},
        status="done",
    )

    assert ok is False
    assert store.get_run("r1")["status"] == RUN_RUNNING
    assert store.pending_bd_updates() == []


def test_update_run_expect_matches_null_with_is(store: Store):
    _make_run(store, "r1")
    store.update_run("r1", pid=None, status="waiting-human")

    assert store.update_run("r1", expect={"status": "waiting-human", "pid": None}, status=RUN_RUNNING) is True
    assert store.get_run("r1")["status"] == RUN_RUNNING


def test_finish_run_that_loses_its_cas_is_not_counted_as_finished(store: Store):
    _make_run(store, "r1")
    store.update_run("r1", status=RUN_CANCELLED)
    before = store.finished_runs_since_last_review()

    ok = store.finish_run("r1", status="done", outcome="done", expect={"status": RUN_RUNNING})

    assert ok is False
    assert store.get_run("r1")["status"] == RUN_CANCELLED
    assert store.finished_runs_since_last_review() == before


def test_promote_claiming_run_backfills_only_while_still_claiming(store: Store):
    _claiming(store, "r1")
    assert store.promote_claiming_run("r1", worktree="/wt") is True
    assert store.get_run("r1")["worktree"] == "/wt"

    _claiming(store, "r2", bead_id="bead-y")
    store.update_run("r2", status=RUN_CANCELLED)  # a cancel got there first
    assert store.promote_claiming_run("r2", worktree="/wt") is False
    assert store.get_run("r2")["status"] == RUN_CANCELLED
    assert store.get_run("r2")["worktree"] is None


@contextmanager
def _live_foreign_pid():
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        yield process.pid
    finally:
        process.kill()
        process.wait(timeout=30)


def test_an_exclusive_claim_is_refused_while_a_live_claimant_owns_the_bead(store: Store):
    _claiming(store, "first")
    with _live_foreign_pid() as pid:
        store.update_run("first", pid=pid)
        with pytest.raises(ActiveRunExists) as caught:
            _claiming(store, "second", exclusive=True)
    assert caught.value.record["run_id"] == "first"
    assert store.get_run("second") is None


def test_an_exclusive_claim_is_refused_while_a_dead_claim_is_unresolved(store: Store):
    """A dead `claiming` row's claim may have landed in bd: it must be
    resolved (promoted or discarded) before anyone else may claim."""
    _claiming(store, "first")
    store.update_run("first", pid=dead_pid())
    with pytest.raises(ActiveRunExists):
        _claiming(store, "second", exclusive=True)


def test_an_exclusive_claim_is_refused_while_a_live_run_owns_the_bead(store: Store):
    _claiming(store, "first")
    store.promote_claiming_run("first")
    with _live_foreign_pid() as pid:
        store.update_run("first", pid=pid)
        with pytest.raises(ActiveRunExists):
            _claiming(store, "second", exclusive=True)


def test_an_exclusive_claim_is_allowed_past_terminal_and_dead_running_rows(store: Store):
    _claiming(store, "old")
    store.promote_claiming_run("old")
    store.update_run("old", status=RUN_CANCELLED)
    _claiming(store, "orphan")
    store.promote_claiming_run("orphan")
    store.update_run("orphan", pid=dead_pid())

    _claiming(store, "new", exclusive=True)

    assert store.get_run("new")["status"] == RUN_CLAIMING


# -- alloy-cgf.10: exposure columns, run arm, stable attempt identity -----


def _old_schema_db(path: Path) -> None:
    """An `alloy.db` from before alloy-cgf.10: no `runs.arm`, no
    `agent_calls.retrieved_keys` / `attempt_id`, with one historical run
    and one historical call already recorded."""
    import sqlite3

    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY, bead_id TEXT NOT NULL, thread_id TEXT NOT NULL,
            recipe TEXT NOT NULL, repo TEXT NOT NULL, worktree TEXT, branch TEXT,
            status TEXT NOT NULL, stage TEXT, iteration INTEGER NOT NULL DEFAULT 0,
            consiliums INTEGER NOT NULL DEFAULT 0, agent_calls INTEGER NOT NULL DEFAULT 0,
            tests_summary TEXT, started_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            ended_at TEXT, outcome TEXT, outcome_reason TEXT, log_dir TEXT, pid INTEGER
        );
        CREATE TABLE agent_calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, bead_id TEXT NOT NULL,
            role TEXT NOT NULL, runner TEXT NOT NULL, model TEXT, prompt_hash TEXT NOT NULL,
            started_at TEXT NOT NULL, ended_at TEXT NOT NULL, duration_s REAL NOT NULL,
            exit_code INTEGER NOT NULL, ok INTEGER NOT NULL, usage_json TEXT NOT NULL DEFAULT '{}',
            log_path TEXT, iteration INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO runs (run_id, bead_id, thread_id, recipe, repo, status, started_at, updated_at)
            VALUES ('old-run', 'bead-old', 'old-run', 'tdd-loop', '/repo', 'done',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO agent_calls (run_id, bead_id, role, runner, prompt_hash, started_at,
                                 ended_at, duration_s, exit_code, ok)
            VALUES ('old-run', 'bead-old', 'implement', 'codex', 'h',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', 1.0, 0, 1);
        """
    )
    conn.commit()
    conn.close()


def test_an_old_database_opens_and_gains_nullable_exposure_and_arm_columns(tmp_path: Path):
    db_path = tmp_path / "old.db"
    _old_schema_db(db_path)

    store = Store(db_path)

    with store.connect() as conn:
        runs = {row["name"]: row for row in conn.execute("PRAGMA table_info(runs)")}
        calls = {row["name"]: row for row in conn.execute("PRAGMA table_info(agent_calls)")}
    assert runs["arm"]["notnull"] == 0
    assert calls["retrieved_keys"]["notnull"] == 0
    assert calls["attempt_id"]["notnull"] == 0
    # Historical rows are unknown: NULL, never a guessed arm or key list.
    assert store.get_run("old-run")["arm"] is None
    old_call = store.agent_calls("old-run")[0]
    assert old_call["retrieved_keys"] is None
    assert old_call["attempt_id"] is None
    assert store.memory_exposure() == {}


def test_reopening_a_migrated_database_is_a_no_op(tmp_path: Path):
    db_path = tmp_path / "old.db"
    _old_schema_db(db_path)
    Store(db_path)
    store = Store(db_path)  # a second open must not try to add the columns again

    assert store.get_run("old-run")["arm"] is None


def _finish_exposed(
    store: Store,
    run_id: str,
    call_id: str,
    *,
    bead_id: str | None = None,
    retrieved_keys: list[str] | None = None,
    attempt_id: str | None = None,
    usage: dict | None = None,
) -> None:
    _insert_inflight(store, call_id, run_id, bead_id=bead_id)
    store.finish_call(
        call_id,
        run_id=run_id,
        bead_id=bead_id or f"bead-{run_id}",
        role="implement",
        iteration=0,
        result=_agent_result(usage=usage),
        retrieved_keys=retrieved_keys,
        attempt_id=attempt_id,
    )


def test_finish_call_writes_retrieved_keys_and_attempt_id(store: Store):
    _make_run(store, "r1")

    _finish_exposed(store, "r1", "c1", retrieved_keys=["lesson-a", "lesson-b"], attempt_id="att-1")

    row = store.agent_calls("r1")[0]
    assert json.loads(row["retrieved_keys"]) == ["lesson-a", "lesson-b"]
    assert row["attempt_id"] == "att-1"


def test_finish_call_without_exposure_leaves_the_columns_null(store: Store):
    """Legacy callers (no retrieval) write exactly what they wrote before."""
    _make_run(store, "r1")
    _finish(store, "r1", "c1", role="implement", usage={})

    row = store.agent_calls("r1")[0]
    assert row["retrieved_keys"] is None
    assert row["attempt_id"] is None


def test_an_empty_retrieval_is_recorded_as_known_empty_not_unknown(store: Store):
    _make_run(store, "r1")
    _finish_exposed(store, "r1", "c1", retrieved_keys=[], attempt_id="att-1")

    assert store.agent_calls("r1")[0]["retrieved_keys"] == "[]"


def test_a_new_run_has_no_arm_by_default(store: Store):
    _make_run(store, "r1")
    assert store.get_run("r1")["arm"] is None


def test_create_run_records_a_given_arm_and_rejects_an_unknown_one(store: Store):
    store.create_run(
        run_id="r1",
        bead_id="bead-x",
        thread_id="r1",
        recipe="tdd-loop",
        repo=Path("/repo"),
        worktree=None,
        branch=None,
        log_dir=None,
        arm="holdout",
    )
    assert store.get_run("r1")["arm"] == "holdout"
    with pytest.raises(ValueError):
        store.create_run(
            run_id="r2",
            bead_id="bead-x",
            thread_id="r2",
            recipe="tdd-loop",
            repo=Path("/repo"),
            worktree=None,
            branch=None,
            log_dir=None,
            arm="placebo",
        )


def test_unknown_arm_is_stored_as_null(store: Store):
    _make_run(store, "r1")
    assert store.set_run_arm("r1", "unknown") is None
    assert store.get_run("r1")["arm"] is None


def test_set_run_arm_is_write_once(store: Store):
    _make_run(store, "r1")

    assert store.set_run_arm("r1", "treated") == "treated"
    # A later assignment never flips an arm a run already has.
    assert store.set_run_arm("r1", "holdout") == "treated"
    assert store.get_run("r1")["arm"] == "treated"


def test_a_rerouted_beads_new_run_inherits_the_arm(store: Store):
    """Reroute cancels the run and the scheduler claims the bead afresh under
    a new run_id: the new row keeps the bead's arm."""
    _claiming(store, "first")
    store.set_run_arm("first", "holdout")
    store.update_run("first", status=RUN_CANCELLED)

    _claiming(store, "second", exclusive=True)

    assert store.get_run("second")["arm"] == "holdout"


def test_a_remediation_child_inherits_its_parents_arm(store: Store):
    _make_run(store, "parent")
    store.set_run_arm("parent", "treated")
    store.create_run(
        run_id="child",
        bead_id="bead-child",
        thread_id="child",
        recipe="tdd-loop",
        repo=Path("/repo"),
        worktree=None,
        branch=None,
        log_dir=None,
        parent_run_id="parent",
    )

    assert store.get_run("child")["arm"] == "treated"


def test_another_beads_arm_is_never_inherited(store: Store):
    _claiming(store, "a", bead_id="bead-a")
    store.set_run_arm("a", "holdout")

    _claiming(store, "b", bead_id="bead-b")

    assert store.get_run("b")["arm"] is None


def test_fallback_and_resume_replays_of_one_attempt_count_as_one_exposure(store: Store):
    _make_run(store, "r1")
    # Primary failed, fallback ran: one logical call, two ledger rows.
    _finish_exposed(store, "r1", "c1", retrieved_keys=["lesson-a"], attempt_id="att-1")
    _finish_exposed(store, "r1", "c2", retrieved_keys=["lesson-a"], attempt_id="att-1", usage={"chain_free": True})
    # The run crashed after the call landed; the resumed graph replays it.
    _finish_exposed(store, "r1", "c3", retrieved_keys=["lesson-a"], attempt_id="att-1")
    # A genuinely new call in the same run.
    _finish_exposed(store, "r1", "c4", retrieved_keys=["lesson-a", "lesson-b"], attempt_id="att-2")

    assert store.memory_exposure() == {
        "lesson-a": {"calls": 2, "beads": 1},
        "lesson-b": {"calls": 1, "beads": 1},
    }


def test_distinct_bead_exposure_counts_each_bead_once(store: Store):
    _make_run(store, "r1")
    _make_run(store, "r2")
    _finish_exposed(store, "r1", "c1", retrieved_keys=["lesson-a"], attempt_id="att-1")
    _finish_exposed(store, "r1", "c2", retrieved_keys=["lesson-a"], attempt_id="att-2")
    _finish_exposed(store, "r2", "c3", retrieved_keys=["lesson-a"], attempt_id="att-3")

    assert store.memory_exposure() == {"lesson-a": {"calls": 3, "beads": 2}}


def test_a_call_whose_harness_never_ran_is_not_an_exposure(store: Store):
    _make_run(store, "r1")
    _finish_exposed(store, "r1", "c1", retrieved_keys=["lesson-a"], attempt_id="att-1", usage={"unavailable": True})

    assert store.memory_exposure() == {}


def test_rows_without_an_attempt_id_each_count_once(store: Store):
    _make_run(store, "r1")
    _finish_exposed(store, "r1", "c1", retrieved_keys=["lesson-a"])
    _finish_exposed(store, "r1", "c2", retrieved_keys=["lesson-a"])

    assert store.memory_exposure() == {"lesson-a": {"calls": 2, "beads": 1}}


def test_memory_exposure_filters_by_repo(store: Store):
    _make_run(store, "r1", repo="/repo-a")
    _make_run(store, "r2", repo="/repo-b")
    _finish_exposed(store, "r1", "c1", retrieved_keys=["lesson-a"], attempt_id="att-1")
    _finish_exposed(store, "r2", "c2", retrieved_keys=["lesson-b"], attempt_id="att-2")

    assert store.memory_exposure(repo=Path("/repo-a")) == {"lesson-a": {"calls": 1, "beads": 1}}
