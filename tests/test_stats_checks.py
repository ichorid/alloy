"""Statistics on check commands: every execution is a `check_runs` row with
its real duration, outcome, stage, tree fingerprint and change area."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from support import load_config, make_bead, make_harness
from test_fast_track import done_entry, run_check_entry

from alloy.check_stats import (
    AREA_BOTH,
    AREA_CLIENT,
    AREA_MIGRATIONS,
    AREA_NONE,
    AREA_OTHER,
    AREA_SERVER,
    classify_area,
    classify_command,
)
from alloy.config import RecipeConfig, load_recipe
from alloy.models import CheckRequest
from alloy.runtime import RunContext
from alloy.store import Store
from alloy.worktree import tree_fingerprint


def _rows(store: Store, run_id: str | None = None) -> list[dict]:
    with store.connect() as conn:
        where, params = ("WHERE run_id = ?", (run_id,)) if run_id else ("", ())
        return [dict(r) for r in conn.execute(f"SELECT * FROM check_runs {where} ORDER BY id", params)]


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "alloy.db")


@pytest.fixture
def ctx(project: Path, tmp_path: Path, store: Store) -> RunContext:
    store.create_run(
        run_id="run-1",
        bead_id="t-1",
        thread_id="run-1",
        recipe="tdd-loop",
        repo=project,
        worktree=project,
        branch="",
        log_dir=tmp_path / "logs",
    )
    head = (
        __import__("subprocess")
        .run(["git", "rev-parse", "HEAD"], cwd=project, capture_output=True, text=True, check=True)
        .stdout.strip()
    )
    return RunContext(
        bead=make_bead(),
        recipe=load_config(),
        run_id="run-1",
        worktree=SimpleNamespace(path=project, base_commit=head),
        worktrees=None,
        registry=None,
        store=store,
        checkpointer=None,
        log_dir=tmp_path / "logs",
    )


# -- classification -------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        ("./scripts/run_tests.sh server-affected", "affected-suite"),
        ("scripts/run_tests.sh client-affected", "affected-suite"),
        ("./scripts/run_tests.sh server-unit", "unit-suite"),
        ("./scripts/run_tests.sh client-all", "all-suite"),
        ("./scripts/run_tests.sh client-gates", "gates"),
        ("./scripts/run_tests.sh server-files test/a_test.dart", "targeted-test"),
        ("scripts/run_tests.sh server-files test/data/x_pg_test.dart", "pg"),
        ("cd packages/server && dart test --tags pg test/x_test.dart", "pg"),
        ("cd packages/server && TENTURA_PG_TESTS_REQUIRED=1 dart test test/x.dart", "pg"),
        ("cd packages/server && dart test --exclude-tags pg", "unit-suite"),
        ("cd packages/client && flutter test test/features/a_test.dart", "targeted-test"),
        ("cd packages/client && flutter test --dart-define=ENV=test", "all-suite"),
        ("python -m pytest tests/test_store.py -q", "targeted-test"),
        ("python -m pytest -q", "all-suite"),
        ("bash scripts/check-analyze-baseline.sh packages/client", "analyze"),
        (
            "./scripts/run_with_test_cleanup.sh --timeout 10m -- ./scripts/check-custom-lints.sh packages/client",
            "analyze",
        ),
        ("ruff check src", "analyze"),
        ("python3 scripts/check_repo_files_tags.py", "other"),
        ("", "other"),
    ],
)
def test_commands_are_classified_by_kind(command, kind):
    assert classify_command(command) == kind


@pytest.mark.parametrize(
    ("paths", "area"),
    [
        ([], AREA_NONE),
        (["packages/client/lib/a.dart"], AREA_CLIENT),
        (["packages/server/lib/a.dart", "docs/x.md"], AREA_SERVER),
        (["packages/client/lib/a.dart", "packages/server/lib/b.dart"], AREA_BOTH),
        (["packages/server/lib/data/database/migration/m0365.dart"], AREA_MIGRATIONS),
        (
            ["packages/client/lib/a.dart", "packages/server/lib/data/database/migration/_migrations.dart"],
            AREA_MIGRATIONS,
        ),
        (["README.md"], AREA_OTHER),
    ],
)
def test_changed_paths_are_classified_by_area(paths, area):
    assert classify_area(paths) == area


# -- recording ------------------------------------------------------------------


async def test_a_passing_check_is_recorded_with_its_duration_and_fingerprint(ctx, store, project):
    before = tree_fingerprint(project)
    result = await ctx.run_check(CheckRequest(command="sleep 0.3; exit 0", kind="targeted", purpose="p"), origin="loop")

    [row] = _rows(store)
    assert row["outcome"] == "pass" and row["exit_code"] == 0
    assert 250 <= row["duration_ms"] <= 5000
    assert row["duration_ms"] == int(round(result.duration_s * 1000))
    assert row["started_at"] < row["ended_at"]
    assert row["fingerprint"] == before and row["fingerprint_after"] == result.fingerprint
    assert row["stage"] == "loop" and row["origin"] == "loop" and row["run_stage"] == "starting"
    assert row["bead_id"] == "t-1" and row["run_id"] == "run-1"
    assert row["log_path"] == result.log_path and Path(row["log_path"]).exists()
    assert row["source"] == "live" and row["estimated"] == 0
    assert row["area"] == AREA_NONE  # nothing changed since the base commit
    assert row["kind"] == "other" and row["request_kind"] == "targeted" and row["purpose"] == "p"


async def test_a_failing_check_is_recorded_as_fail_and_the_area_follows_the_diff(ctx, store, project):
    (project / "packages" / "server").mkdir(parents=True)
    (project / "packages" / "server" / "a.dart").write_text("x", encoding="utf-8")
    await ctx.run_check(CheckRequest(command="cd . && exit 3"), origin="loop")

    [row] = _rows(store)
    assert row["outcome"] == "fail" and row["exit_code"] == 3 and row["timed_out"] == 0
    assert row["area"] == AREA_SERVER


async def test_a_timed_out_check_is_recorded_as_timeout_with_the_time_it_took(ctx, store):
    await ctx.run_check(CheckRequest(command="sleep 30 && exit 0"), timeout_s=0.5, origin="loop")

    [row] = _rows(store)
    assert row["outcome"] == "timeout" and row["timed_out"] == 1 and row["exit_code"] == -1
    assert 400 <= row["duration_ms"] < 20000


async def test_cached_and_refused_checks_are_recorded_without_spent_time(ctx, store):
    await ctx.run_check(CheckRequest(command="cd . && true"), origin="loop")
    await ctx.run_check(CheckRequest(command="cd . && true"), origin="loop")
    await ctx.run_check(CheckRequest(command="alloy job wait 3"), origin="loop")

    first, cached, refused = _rows(store)
    assert first["outcome"] == "pass"
    assert cached["outcome"] == "skipped-cached" and cached["duration_ms"] == 0
    assert cached["fingerprint"] == first["fingerprint"]
    assert refused["outcome"] == "not-a-check" and refused["duration_ms"] == 0


async def test_a_cancelled_check_is_recorded_as_interrupted(ctx, store):
    task = asyncio.ensure_future(ctx.run_check(CheckRequest(command="sleep 30 && exit 0"), origin="loop"))
    await asyncio.sleep(1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    [row] = _rows(store)
    assert row["outcome"] == "interrupted" and row["exit_code"] is None
    assert row["duration_ms"] >= 500


async def test_the_stage_follows_the_run_stage_and_origin(ctx, store):
    ctx.set_stage("baseline")
    await ctx.run_check(CheckRequest(command="cd . && exit 1"), origin="loop")
    ctx.set_stage("verify", iteration=2)
    await ctx.run_check(CheckRequest(command="cd . && exit 2"), origin="loop")
    ctx.set_stage("landing-gate", iteration=2)
    await ctx.run_check(CheckRequest(command="cd . && exit 4"), origin="gate")

    rows = _rows(store)
    assert [r["stage"] for r in rows] == ["baseline", "verifier", "landing-gate"]
    assert [r["iteration"] for r in rows] == [0, 2, 2]


async def test_a_broken_statistics_table_never_breaks_the_check(ctx, store):
    with store.connect() as conn:
        conn.execute("DROP TABLE check_runs")
    result = await ctx.run_check(CheckRequest(command="cd . && true"), origin="loop")
    assert result.ok


async def test_known_red_reruns_are_recorded_as_known_red(ctx, store, project):
    from alloy.recipes.known_red import passing_on_rerun

    ctx.recipe = replace(ctx.recipe, verification=replace(ctx.recipe.verification, max_command_timeout_minutes=1))
    await passing_on_rerun(ctx, "ls {files} >/dev/null 2>&1; true", [("tests/test_a.py", "tests/test_a.py::test_x")])

    [row] = _rows(store)
    assert row["stage"] == "known-red" and row["outcome"] == "pass"


async def test_a_single_file_rerun_that_fails_again_is_not_called_flaky(ctx, store, project):
    """Dart omits the file path when one file runs. The rerun's failure must be
    keyed to that file, or it never matches the original failure and a real
    regression is excused as passing on rerun (tentura-gate analysis, 2026-12-11)."""
    from alloy.recipes.known_red import failure_key, passing_on_rerun

    ctx.recipe = replace(ctx.recipe, verification=replace(ctx.recipe.verification, max_command_timeout_minutes=1))
    failing = ("test/architecture/a_test.dart", "pg test bodies leave provisioning to suite setup")
    output = "00:07 +9 -1: " + failing[1] + " [E]\\n00:07 +9 -1: Some tests failed.\\n"
    template = "echo {files} >/dev/null; printf '" + output + "'; false"

    passed = await passing_on_rerun(ctx, template, [failing])

    assert failure_key(failing) not in passed


async def test_a_rerun_that_failed_without_parsable_output_excuses_nothing(ctx, store, project):
    """A nonzero rerun the parser cannot read (crash, missing database, timeout) proves nothing, so no
    test may count as having passed on it."""
    from alloy.recipes.known_red import failure_key, passing_on_rerun

    ctx.recipe = replace(ctx.recipe, verification=replace(ctx.recipe.verification, max_command_timeout_minutes=1))
    failing = ("test/a_test.dart", "some test")

    passed = await passing_on_rerun(ctx, "echo {files} >/dev/null; echo 'Postgres not reachable'; false", [failing])

    assert failure_key(failing) not in passed


async def test_a_failed_rerun_still_clears_a_test_that_ran_green_in_a_file_it_could_parse(ctx, store, project):
    """The file's other test failed in the rerun and was parsed, so the parser works for that file and the
    test missing from the failures did pass."""
    from alloy.recipes.known_red import failure_key, passing_on_rerun

    ctx.recipe = replace(ctx.recipe, verification=replace(ctx.recipe.verification, max_command_timeout_minutes=1))
    flaky, real = ("test/a_test.dart", "flaky one"), ("test/a_test.dart", "real one")
    output = "00:01 +1 -1: test/a_test.dart: real one [E]\\n00:01 +1 -1: Some tests failed.\\n"
    template = "echo {files} >/dev/null; printf '" + output + "'; false"

    passed = await passing_on_rerun(ctx, template, [flaky, real])

    assert failure_key(flaky) in passed
    assert failure_key(real) not in passed


# -- landing gate ------------------------------------------------------------------

GATE_FILE = "mypkg/gate.txt"
PROBE = "test -f mypkg/__init__.py"


async def test_every_landing_gate_command_is_recorded_individually(project, alloy_home, fake_harnesses):
    from conftest import IMPLEMENTATION

    landing_gate = RecipeConfig.parse(
        {
            "name": "x",
            "landing_gate": [
                {
                    "paths": ["mypkg/**"],
                    "checks": [
                        {"cmd": "sleep 0.2; true", "purpose": "suite one"},
                        {"cmd": "sleep 0.1; echo two", "purpose": "suite two"},
                    ],
                }
            ],
        }
    ).landing_gate
    config = replace(load_recipe("fast-track"), landing_gate=landing_gate)
    fake_harnesses.configure(
        {
            "implement": [
                run_check_entry(PROBE, write=[{"path": "mypkg/__init__.py", "content": IMPLEMENTATION}]),
                done_entry(reason="verified"),
            ]
        }
    )
    harness = make_harness(
        project,
        alloy_home,
        bead=make_bead(metadata={"alloy_recipe": "fast-track"}),
        config=config,
        recipe_name="fast-track",
    )
    final = await harness.start()
    assert final["outcome"] == "done"

    rows = _rows(Store(alloy_home / "alloy.db"))
    gate = [r for r in rows if r["stage"] == "landing-gate"]
    assert [r["command"] for r in gate] == ["sleep 0.2; true", "sleep 0.1; echo two"]
    assert [r["purpose"] for r in gate] == ["suite one", "suite two"]
    assert all(r["outcome"] == "pass" and r["origin"] == "gate" for r in gate)
    assert gate[0]["duration_ms"] >= 150 and gate[1]["duration_ms"] >= 50
    assert all(r["area"] == AREA_OTHER for r in gate)  # mypkg/ is neither client nor server
    loop = [r for r in rows if r["stage"] == "loop"]
    assert loop and loop[0]["command"] == PROBE
