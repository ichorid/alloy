"""Pipelined dispatch end to end: real git, real bd, fake harnesses.

Bead A runs in the primary checkout; while its landing gate holds (a check
that waits for a sentinel file), bead B runs speculatively in a buffer
worktree until its first check, then moves into the checkout after A lands.
docs/pipeline.md describes the rules these tests pin down."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import bd_create, context_entry, judge_entry

import alloy
from alloy import beads as bd
from alloy import pipeline as pl
from alloy.engine import Engine, EngineError
from alloy.scheduler import Scheduler
from alloy.store import RUN_CANCELLED, RUN_DONE, RUN_RUNNING

TDD_LOOP = Path(alloy.__file__).parent / "recipes" / "tdd-loop.yaml"
PY = sys.executable


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True, text=True).stdout.strip()


def write_recipe(repo: Path, gate_cmd: str, *, name: str = "pipe", extra: str = "") -> None:
    text = TDD_LOOP.read_text(encoding="utf-8").replace("name: tdd-loop\n", f"name: {name}\ngraph: tdd-loop\n", 1)
    text += (
        "\nlanding_gate:\n"
        "  - paths: ['**']\n"
        f"    checks: [{{cmd: {json.dumps(gate_cmd)}, purpose: 'slow gate', timeout_minutes: 5}}]\n"
    )
    text += extra
    target = repo / ".alloy" / "recipes" / f"{name}.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def gate_command(tmp_path: Path) -> tuple[str, Path]:
    sentinel = tmp_path / "gate-open"
    waiter = tmp_path / "wait_gate.py"
    waiter.write_text(
        f"import os, sys, time\nwhile not os.path.exists({str(sentinel)!r}):\n    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    return f"{PY} {waiter} && {PY} -m pytest -q", sentinel


def writes_tests(name: str, *, extra_write: list[dict] | None = None) -> dict:
    return {
        "text": f"Added tests/test_{name}.py.",
        "write": [
            {
                "path": f"tests/test_{name}.py",
                "content": f"from mypkg.{name} import value\n\n\ndef test_{name}():\n    assert value() == 1\n",
            },
            *(extra_write or []),
        ],
        "structured": {
            "summary": f"tests for {name}",
            "baseline_checks": [{"command": f"{PY} -m pytest -q tests/test_{name}.py", "purpose": f"{name} is red"}],
        },
    }


def implement_entry(name: str, *, extra_write: list[dict] | None = None) -> dict:
    return {
        "text": f"Implemented mypkg/{name}.py.",
        "write": [{"path": f"mypkg/{name}.py", "content": "def value():\n    return 1\n"}, *(extra_write or [])],
    }


def two_bead_script(tests: list[dict], implement: list[dict]) -> dict:
    return {
        "context": context_entry(),
        "tests": tests,
        "implement": implement,
        "judge": [judge_entry("done")],
    }


async def until(predicate, *, timeout: float = 60.0, what: str = "") -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what or predicate}")
        await asyncio.sleep(0.05)


def stage_of(engine: Engine, bead_id: str) -> str | None:
    run = engine.store.latest_run_for_bead(bead_id)
    return run.get("stage") if run else None


def pipeline_worktrees(repo: Path, root: Path) -> list[str]:
    lines = git(repo, "worktree", "list", "--porcelain").splitlines()
    return [line.split(" ", 1)[1] for line in lines if line.startswith("worktree ") and str(root) in line]


@pytest.fixture
def setup(beads_project, alloy_home, fake_harnesses, tmp_path):
    gate, sentinel = gate_command(tmp_path)
    write_recipe(beads_project, gate)
    engine = Engine.open(beads_project, alloy_home)
    scheduler = Scheduler(engine=engine, poll_seconds=0.05, pipeline=pl.PipelineSettings(depth=2))
    return engine, scheduler, sentinel


# -- depth 1 is today's scheduler -------------------------------------------------------


async def test_depth_one_never_speculates_or_creates_pipeline_state(beads_project, alloy_home, fake_harnesses):
    fake_harnesses.configure(two_bead_script([writes_tests("a")], [implement_entry("a")]))
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="tdd-loop")
    bd_create(beads_project, "B", priority=1, alloy_recipe="tdd-loop")
    engine = Engine.open(beads_project, alloy_home)
    scheduler = Scheduler(engine=engine, poll_seconds=0.05)

    assert await scheduler.maybe_speculate() is None
    assert await scheduler.tick() is True
    assert await scheduler.recover() == []

    assert engine.beads.show(bead_a).status == bd.STATUS_DONE
    assert not (alloy_home / "pipeline").exists()
    assert pl.Registry(engine.store).exists() is False


# -- the happy path ----------------------------------------------------------------------


async def test_a_speculative_run_overlaps_the_landing_gate_and_lands_after_the_head(
    setup, beads_project, fake_harnesses
):
    engine, scheduler, sentinel = setup
    fake_harnesses.configure(
        two_bead_script([writes_tests("a"), writes_tests("b")], [implement_entry("a"), implement_entry("b")])
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")
    branches = git(beads_project, "branch", "--list")

    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its landing gate")
    handle = await scheduler.maybe_speculate()

    assert handle is not None and handle.bead_id == bead_b
    assert await scheduler.maybe_speculate() is None, "one speculative run at a time"
    await until(lambda: handle.at_boundary, what="B at its transplant point")
    slot = handle.path
    assert slot is not None and pl.is_buffer_path(engine.paths.root, slot)
    tests_b = [c for c in fake_harnesses.calls_for("tests") if "tests for b" in json.dumps(c) or c["cwd"] == str(slot)]
    assert tests_b and tests_b[-1]["cwd"] == str(slot), "B's tests role ran in the buffer"
    assert (slot / "tests" / "test_b.py").exists() and not (beads_project / "tests" / "test_b.py").exists()
    b_run = engine.store.latest_run_for_bead(bead_b)
    assert b_run["stage"] == pl.STAGE_WAIT and b_run["worktree"] == str(slot)
    assert _checks_of(engine, b_run["run_id"]) == [], "no check runs before the transplant"
    assert not head.done(), "A is still in its gate"

    sentinel.touch()
    assert await asyncio.wait_for(head, 60) is True
    a_run = engine.store.latest_run_for_bead(bead_a)
    assert a_run["status"] == RUN_DONE

    assert await asyncio.wait_for(scheduler.tick(), 120) is True

    b_run = engine.store.get_run(b_run["run_id"])
    assert b_run["status"] == RUN_DONE, b_run.get("outcome_reason")
    assert engine.beads.show(bead_a).status == bd.STATUS_DONE
    assert engine.beads.show(bead_b).status == bd.STATUS_DONE
    log = git(beads_project, "log", "--format=%s", "-2").splitlines()
    assert log[0].startswith(f"{bead_b}:") and log[1].startswith(f"{bead_a}:")
    files_b = git(beads_project, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert sorted(files_b) == ["mypkg/b.py", "tests/test_b.py"]
    assert b_run["worktree"] == str(beads_project) and b_run["base_commit"] == a_run["committed_sha"]
    implement_b = fake_harnesses.calls_for("implement")[-1]
    assert implement_b["cwd"] == str(beads_project), "B carried on in the primary checkout"
    later = [c for c in fake_harnesses.calls if c["cwd"] == str(beads_project) and c["role"] != "harvest"]
    assert not any(c.get("resume") or c.get("fork") for c in later[-6:] if c["role"] in ("implement", "verifier"))
    for check in _checks_of(engine, b_run["run_id"]):
        assert check["started_at"] >= a_run["ended_at"], "B ran no check while A was landing"
    # Bounded buffers, nothing leaked.
    assert git(beads_project, "status", "--porcelain") == ""
    assert git(beads_project, "branch", "--list") == branches
    assert git(beads_project, "for-each-ref", "refs/alloy") == ""
    assert pipeline_worktrees(beads_project, engine.paths.root) == [str(slot)]
    assert git(slot, "status", "--porcelain") == ""
    slots = pl.Registry(engine.store).slots()
    assert [(s["slot"], s["state"], s["run_id"]) for s in slots] == [(1, pl.SLOT_IDLE, None)]
    row = pl.Registry(engine.store).run(b_run["run_id"])
    assert row["promoted_at"] and row["wait_s"] > 0
    events = [e for e in engine.store.events.read() if e.get("event") == pl.EVENT_PIPELINE]
    assert [e["action"] for e in events if e["action"] in ("speculate", "promoted")] == ["speculate", "promoted"]


def _checks_of(engine: Engine, run_id: str) -> list[dict]:
    with engine.store.connect() as conn:
        rows = conn.execute("SELECT * FROM check_runs WHERE run_id = ? ORDER BY started_at", (run_id,)).fetchall()
    return [dict(row) for row in rows]


async def test_a_transplant_conflict_gives_the_bead_back_and_it_runs_again_in_place(
    setup, beads_project, fake_harnesses
):
    engine, scheduler, sentinel = setup
    readme_a = {"path": "README.md", "content": "# project\nA was here\n"}
    readme_b = {"path": "README.md", "content": "# project\nB was here\n"}
    fake_harnesses.configure(
        two_bead_script(
            [writes_tests("a"), writes_tests("b", extra_write=[readme_b]), writes_tests("b")],
            [implement_entry("a", extra_write=[readme_a]), implement_entry("b")],
        )
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")

    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its gate")
    handle = await scheduler.maybe_speculate()
    await until(lambda: handle.at_boundary, what="B at its transplant point")
    sentinel.touch()
    assert await asyncio.wait_for(head, 60) is True

    # The transplant is refused; the same tick then runs B again, in place.
    assert await asyncio.wait_for(scheduler.tick(), 120) is True

    speculative = engine.store.get_run(handle.run_id)
    assert speculative["status"] == RUN_CANCELLED
    assert speculative["outcome_reason"].startswith(pl.REASON_PREFIX)
    assert "README.md" in speculative["outcome_reason"]
    parked = list((engine.paths.root / "parked").glob(f"{bead_b}-pipeline-*.patch"))
    assert parked and "B was here" in parked[0].read_text(encoding="utf-8")
    assert git(handle.path, "status", "--porcelain") == ""
    assert scheduler.speculative is None
    assert engine.beads.show(bead_b).status == bd.STATUS_DONE
    assert git(beads_project, "status", "--porcelain") == ""
    assert "A was here" in (beads_project / "README.md").read_text(encoding="utf-8")
    final = engine.store.latest_run_for_bead(bead_b)
    assert final["worktree"] == str(beads_project) and final["run_id"] != handle.run_id


def _pipeline_events(engine: Engine, action: str) -> list[dict]:
    return [e for e in engine.store.events.read() if e.get("event") == pl.EVENT_PIPELINE and e.get("action") == action]


@pytest.mark.parametrize(
    ("kind", "head_write", "spec_write", "overlap"),
    [
        # A commit since the base changed a file the bead changed too.
        (
            "overlap",
            {"path": "README.md", "content": "# project\nA\n"},
            {"path": "README.md", "content": "# B\n"},
            ["README.md"],
        ),
        # No shared file, but the patch cannot apply: the head made `notes` a
        # file, the bead adds `notes/b.md`.
        ("apply", {"path": "notes", "content": "A's notes\n"}, {"path": "notes/b.md", "content": "B\n"}, []),
    ],
)
async def test_a_refused_transplant_emits_a_refused_event_with_class_and_spend(
    setup, beads_project, fake_harnesses, kind, head_write, spec_write, overlap
):
    engine, scheduler, sentinel = setup
    fake_harnesses.configure(
        two_bead_script(
            [writes_tests("a"), writes_tests("b", extra_write=[spec_write]), writes_tests("b")],
            [implement_entry("a", extra_write=[head_write]), implement_entry("b")],
        )
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")

    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its gate")
    handle = await scheduler.maybe_speculate()
    await until(lambda: handle.at_boundary, what="B at its transplant point")
    sentinel.touch()
    assert await asyncio.wait_for(head, 60) is True
    assert await asyncio.wait_for(scheduler.tick(), 120) is True

    [event] = _pipeline_events(engine, "refused")
    assert event["bead"] == bead_b and event["run"] == handle.run_id
    assert event["class"] == kind
    assert event["files"] == overlap
    assert spec_write["path"] in event["buffer_files"] and "tests/test_b.py" in event["buffer_files"]
    assert event["head"] == bead_a and event["head_run"] == engine.store.latest_run_for_bead(bead_a)["run_id"]
    assert event["head_red_checks"] == 0
    assert event["discovered_from_head"] is False
    calls = engine.store.agent_calls(handle.run_id)
    assert calls and event["pre_calls"] == len(calls)
    assert event["pre_agent_s"] == pytest.approx(sum(c["duration_s"] for c in calls), abs=0.051)
    assert event["pre_uncached_in"] > 0 and event["pre_out"] > 0
    assert event["pre_cost_usd"] == pl.call_spend(calls)["pre_cost_usd"]
    assert event["wait_s"] > 0
    assert event["parked"] and Path(event["parked"]).is_file()
    assert spec_write["content"] in Path(event["parked"]).read_text(encoding="utf-8")
    assert _pipeline_events(engine, "given-back") == []


async def test_a_speculative_run_that_ends_before_its_first_check_emits_a_given_back_event(
    setup, beads_project, fake_harnesses
):
    engine, scheduler, sentinel = setup
    cannot = {"text": "cannot write the tests", "exit": 1, "write": [{"path": "notes/b.md", "content": "draft\n"}]}
    script = two_bead_script([writes_tests("a"), *[cannot] * 6], [implement_entry("a")])
    # Every fallback runner of the tests role fails for B as well.
    script.update({f"tests@{runner}": [cannot] * 6 for runner in ("claude", "codex", "freehand", "pi")})
    fake_harnesses.configure(script)
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")

    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its gate")
    handle = await scheduler.maybe_speculate()
    await asyncio.wait_for(asyncio.shield(handle.task), 60)
    sentinel.touch()
    assert await asyncio.wait_for(head, 60) is True

    assert engine.store.get_run(handle.run_id)["outcome_reason"].startswith(pl.REASON_PREFIX)
    [event] = _pipeline_events(engine, "given-back")
    assert event["bead"] == bead_b and event["run"] == handle.run_id
    assert event["class"] == "waiting-human"
    assert event["files"] == [] and "notes/b.md" in event["buffer_files"]
    assert event["head"] == bead_a and event["head_red_checks"] == 0
    assert event["pre_calls"] == len(engine.store.agent_calls(handle.run_id)) > 0
    assert event["parked"] and "draft" in Path(event["parked"]).read_text(encoding="utf-8")
    assert _pipeline_events(engine, "refused") == []


async def test_a_given_back_run_records_its_parked_patch_and_base(setup, beads_project, fake_harnesses):
    engine, scheduler, sentinel = setup
    cannot = {"text": "cannot write the tests", "exit": 1, "write": [{"path": "notes/b.md", "content": "draft\n"}]}
    script = two_bead_script([writes_tests("a"), *[cannot] * 6], [implement_entry("a")])
    script.update({f"tests@{runner}": [cannot] * 6 for runner in ("claude", "codex", "freehand", "pi")})
    fake_harnesses.configure(script)
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")

    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its gate")
    handle = await scheduler.maybe_speculate()
    await asyncio.wait_for(asyncio.shield(handle.task), 60)
    sentinel.touch()
    assert await asyncio.wait_for(head, 60) is True

    row = pl.Registry(engine.store).run(handle.run_id)
    assert row["parked_patch"] and Path(row["parked_patch"]).is_file()
    assert "draft" in Path(row["parked_patch"]).read_text(encoding="utf-8")
    assert row["parked_base"] == handle.base
    [event] = _pipeline_events(engine, "given-back")
    assert event["parked"] == row["parked_patch"]


async def test_a_promoted_run_that_lands_closes_its_pipeline_record(setup, beads_project, fake_harnesses):
    """A promoted run that leaves the scheduler's hands before it ends -- here
    its implementer fails, so it waits for a human, and `alloy resume` lands
    it -- still closes its `pipeline_runs` row when it lands."""
    engine, scheduler, sentinel = setup
    broken = {"text": "harness outage", "exit": 1}
    script = two_bead_script([writes_tests("a"), writes_tests("b")], [implement_entry("a"), *[broken] * 6])
    script.update({f"implement@{runner}": [broken] * 6 for runner in ("claude", "codex", "freehand", "pi")})
    fake_harnesses.configure(script)
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")

    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its gate")
    handle = await scheduler.maybe_speculate()
    await until(lambda: handle.at_boundary, what="B at its transplant point")
    sentinel.touch()
    assert await asyncio.wait_for(head, 60) is True
    assert await asyncio.wait_for(scheduler.tick(), 120) is True
    assert engine.store.get_run(handle.run_id)["status"] == "waiting-human"
    record = pl.Registry(engine.store).run(handle.run_id)
    assert record["promoted_at"] and record["ended_at"] is None, "still open while it waits"

    fake_harnesses.reset_calls()
    fake_harnesses.configure(two_bead_script([writes_tests("b")], [implement_entry("b")]))
    result = await asyncio.wait_for(engine.resume(bead_b), 120)

    assert result.run_id == handle.run_id and engine.store.get_run(handle.run_id)["status"] == RUN_DONE
    record = pl.Registry(engine.store).run(handle.run_id)
    assert record["ended_at"] and record["outcome"] == RUN_DONE


def test_every_terminal_booking_of_a_promoted_run_closes_its_pipeline_record(beads_project, alloy_home):
    """Whoever books the run (a resumed run, an adopted orphan, `alloy
    cancel`, a hand landing), its open pipeline record closes with it; an unpromoted one is
    left to the pipeline's own booking (`book_abort`, outcome `aborted`)."""
    engine = Engine.open(beads_project, alloy_home)
    registry = pl.Registry(engine.store)
    for run_id, promoted in (("promoted", True), ("unpromoted", False), ("hand-landed", True)):
        engine.store.create_run(
            run_id=run_id,
            bead_id=f"t-{run_id}",
            thread_id=run_id,
            recipe="tdd-loop",
            repo=beads_project,
            worktree=str(beads_project),
            branch="",
            log_dir=None,
        )
        registry.start_run(run_id, bead_id=f"t-{run_id}", slot=1, head_run_id="h", head_bead_id="t-h", base="x")
        if promoted:
            registry.update_run(run_id, promoted_at="2026-12-12T09:00:00+00:00", promoted_base="y")
        if run_id == "hand-landed":
            fields = {"status": RUN_DONE, "outcome": "done", "outcome_reason": "hand-landed on abc: fixed"}
            assert engine.store.book_landed_run(engine.store.get_run(run_id), fields)
        else:
            engine.store.finish_run(run_id, status=RUN_CANCELLED, outcome="cancelled", reason="cancelled by operator")

    landed = registry.run("hand-landed")
    assert landed["ended_at"] and (landed["outcome"], landed["reason"]) == (RUN_DONE, "hand-landed on abc: fixed")
    promoted = registry.run("promoted")
    assert promoted["ended_at"]
    assert (promoted["outcome"], promoted["reason"]) == (RUN_CANCELLED, "cancelled by operator")
    assert registry.run("unpromoted")["ended_at"] is None


def test_a_transplant_names_the_class_of_its_refusal(beads_project, alloy_home):
    """`TransplantResult.kind` says why, so nobody parses the reason text."""
    engine = Engine.open(beads_project, alloy_home)
    base = git(beads_project, "rev-parse", "HEAD")
    pool = pl.Buffers(
        repo=beads_project, root=engine.paths.root, store=engine.store, settings=pl.PipelineSettings(depth=2)
    )
    _index, slot = pool.acquire("t-b", base)
    (slot / "README.md").write_text("# B\n", encoding="utf-8")
    patch = engine.paths.root / "transplant-test.patch"

    (beads_project / "stray.txt").write_text("draft\n", encoding="utf-8")
    dirty = pl.transplant(beads_project, slot, base, patch)
    assert (dirty.ok, dirty.kind) == (False, pl.REFUSED_DIRTY)
    (beads_project / "stray.txt").unlink()

    (beads_project / "README.md").write_text("# A\n", encoding="utf-8")
    git(beads_project, "commit", "-qam", "A")
    moved = pl.transplant(beads_project, slot, base, patch)
    assert (moved.ok, moved.kind, moved.files) == (False, pl.REFUSED_OVERLAP, ["README.md"])
    assert moved.buffer_files == ["README.md"]

    git(beads_project, "reset", "-q", "--hard", base)
    git(beads_project, "commit", "-q", "--allow-empty", "-m", "elsewhere")
    rewritten = pl.transplant(beads_project, slot, "0" * 40, patch)
    assert (rewritten.ok, rewritten.kind) == (False, pl.REFUSED_NOT_ANCESTOR)

    missing = pl.transplant(beads_project, slot.parent / "slot-9", base, patch)
    assert (missing.ok, missing.kind, missing.buffer_files) == (False, pl.REFUSED_ERROR, [])


# -- operator actions ----------------------------------------------------------------------


async def test_cancel_of_the_speculative_run_frees_its_buffer_and_keeps_the_head(setup, beads_project, fake_harnesses):
    engine, scheduler, sentinel = setup
    fake_harnesses.configure(
        two_bead_script([writes_tests("a"), {**writes_tests("b"), "sleep": 30}], [implement_entry("a")])
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")

    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its gate")
    handle = await scheduler.maybe_speculate()
    await until(lambda: len(fake_harnesses.calls_for("tests")) == 2, what="B's tests call running")

    assert scheduler.request_cancel(bead_b) is True
    await asyncio.wait_for(asyncio.shield(handle.task), 30)

    run = engine.store.get_run(handle.run_id)
    assert run["status"] == RUN_CANCELLED and "cancelled by operator" in run["outcome_reason"]
    assert engine.beads.show(bead_b).status == bd.STATUS_READY
    assert scheduler.speculative is None
    assert git(handle.path, "status", "--porcelain") == ""
    sentinel.touch()
    assert await asyncio.wait_for(head, 60) is True
    assert engine.beads.show(bead_a).status == bd.STATUS_DONE


async def test_a_graceful_stop_parks_the_speculative_run_and_finishes_the_head(setup, beads_project, fake_harnesses):
    engine, scheduler, sentinel = setup
    fake_harnesses.configure(two_bead_script([writes_tests("a"), writes_tests("b")], [implement_entry("a")]))
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")

    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its gate")
    handle = await scheduler.maybe_speculate()
    await until(lambda: handle.at_boundary, what="B at its transplant point")

    scheduler.stop()
    await asyncio.wait_for(asyncio.shield(handle.task), 30)

    run = engine.store.get_run(handle.run_id)
    assert run["status"] == RUN_CANCELLED and "stopping" in run["outcome_reason"]
    assert engine.beads.show(bead_b).status == bd.STATUS_READY
    sentinel.touch()
    assert await asyncio.wait_for(head, 60) is True
    assert engine.beads.show(bead_a).status == bd.STATUS_DONE
    assert pl.Registry(engine.store).slots()[0]["state"] == pl.SLOT_IDLE


# -- crash safety ----------------------------------------------------------------------------


def _start_scheduler_process(repo: Path, root: Path, log_path: Path, depth: int = 2) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(Path(alloy.__file__).parents[1])}
    return subprocess.Popen(
        [
            PY,
            "-m",
            "alloy.cli",
            "start",
            "--foreground",
            "--repo",
            str(repo),
            "--root",
            str(root),
            "--poll",
            "0.2",
            "--pipeline-depth",
            str(depth),
        ],
        stdout=log_path.open("wb"),
        stderr=subprocess.STDOUT,
        env=env,
        start_new_session=True,
    )


async def test_a_killed_scheduler_leaks_no_buffer_branch_or_run(setup, beads_project, fake_harnesses, tmp_path):
    engine, _scheduler, sentinel = setup
    fake_harnesses.configure(
        two_bead_script([writes_tests("a"), writes_tests("b")], [implement_entry("a"), implement_entry("b")])
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")
    branches = git(beads_project, "branch", "--list")
    process = _start_scheduler_process(beads_project, engine.paths.root, tmp_path / "scheduler.log")
    try:
        await until(lambda: stage_of(engine, bead_b) == pl.STAGE_WAIT, timeout=120, what="B at its transplant point")
    finally:
        os.killpg(process.pid, signal.SIGKILL)  # no cleanup of any kind runs
        process.wait(timeout=30)
    spec = engine.store.latest_run_for_bead(bead_b)
    slot = Path(spec["worktree"])
    assert spec["status"] == RUN_RUNNING and pl.is_buffer_path(engine.paths.root, slot)
    assert (slot / "tests" / "test_b.py").exists()

    sentinel.touch()
    fake_harnesses.reset_calls()
    fake_harnesses.configure(two_bead_script([writes_tests("b")], [implement_entry("b")]))
    restarted = Scheduler(
        engine=Engine.open(beads_project, engine.paths.root), poll_seconds=0.05, pipeline=pl.PipelineSettings(depth=2)
    )
    recovered = await asyncio.wait_for(restarted.recover(), 120)

    assert bead_b not in recovered
    spec = engine.store.get_run(spec["run_id"])
    assert spec["status"] == RUN_CANCELLED and spec["outcome_reason"].startswith(pl.REASON_PREFIX)
    parked = list((engine.paths.root / "parked").glob(f"{bead_b}-pipeline-*.patch"))
    assert parked
    record = pl.Registry(engine.store).run(spec["run_id"])
    assert (record["parked_patch"], record["parked_base"]) == (str(parked[0]), spec["base_commit"])
    assert engine.beads.show(bead_a).status == bd.STATUS_DONE, "the head was adopted in place and landed"
    assert engine.beads.show(bead_b).status == bd.STATUS_READY
    assert git(beads_project, "status", "--porcelain") == ""
    assert git(beads_project, "branch", "--list") == branches
    assert git(beads_project, "for-each-ref", "refs/alloy") == ""
    assert pipeline_worktrees(beads_project, engine.paths.root) == [str(slot)]
    assert git(slot, "status", "--porcelain") == ""
    assert all(s["state"] == pl.SLOT_IDLE for s in pl.Registry(engine.store).slots())

    assert await asyncio.wait_for(restarted.tick(), 120) is True
    assert engine.beads.show(bead_b).status == bd.STATUS_DONE

    rolled_back = Scheduler(engine=Engine.open(beads_project, engine.paths.root), poll_seconds=0.05)
    await rolled_back.recover()
    assert pipeline_worktrees(beads_project, engine.paths.root) == []
    assert not (engine.paths.root / "pipeline").exists()


def test_an_interrupted_transplant_is_undone_on_recovery(beads_project, alloy_home, fake_harnesses):
    engine = Engine.open(beads_project, alloy_home)
    bead_id = bd_create(beads_project, "B", alloy_recipe="tdd-loop")
    base = git(beads_project, "rev-parse", "HEAD")
    settings = pl.PipelineSettings(depth=2)
    pool = pl.Buffers(repo=beads_project, root=engine.paths.root, store=engine.store, settings=settings)
    index, slot = pool.acquire(bead_id, base)
    engine.store.create_run(
        run_id="spec-run",
        bead_id=bead_id,
        thread_id="spec-run",
        recipe="tdd-loop",
        repo=beads_project,
        worktree=str(slot),
        branch="",
        log_dir=None,
    )
    engine.store.update_run("spec-run", pid=_dead_pid(), base_commit=base)
    engine.beads.claim(bead_id, expect=bd.STATUS_READY, run_id="spec-run")
    pool.bind(index, "spec-run")
    (slot / "tests").mkdir(exist_ok=True)
    (slot / "tests" / "test_b.py").write_text("def test_b():\n    assert False\n", encoding="utf-8")
    patch = pl.transplant_patch(engine.paths.root, "spec-run")

    def mark() -> None:
        pool.registry.update_slot(index, state=pl.SLOT_TRANSPLANTING)

    assert pl.transplant(beads_project, slot, base, patch, before_apply=mark).ok
    assert (beads_project / "tests" / "test_b.py").exists()  # crash here: applied, row not moved

    actions = pl.recover(engine, settings)

    assert any("undid" in action for action in actions)
    assert pl.checkout_changes(beads_project) == []
    run = engine.store.get_run("spec-run")
    assert run["status"] == RUN_CANCELLED
    assert engine.beads.show(bead_id).status == bd.STATUS_READY


def _dead_pid() -> int:
    process = subprocess.Popen([PY, "-c", "pass"])
    process.wait(timeout=30)
    return process.pid


def test_an_orphaned_speculative_run_is_never_adopted_in_place(beads_project, alloy_home):
    engine = Engine.open(beads_project, alloy_home)
    bead_id = bd_create(beads_project, "B", alloy_recipe="tdd-loop")
    slot = pl.buffer_dir(engine.paths.root) / "slot-1"
    engine.store.create_run(
        run_id="spec-run",
        bead_id=bead_id,
        thread_id="spec-run",
        recipe="tdd-loop",
        repo=beads_project,
        worktree=str(slot),
        branch="",
        log_dir=None,
    )
    engine.store.update_run("spec-run", pid=_dead_pid())
    engine.beads.claim(bead_id, expect=bd.STATUS_READY, run_id="spec-run")

    with pytest.raises(EngineError, match="pipeline buffer"):
        asyncio.run(engine.run(bead_id))
    with pytest.raises(EngineError, match="pipeline buffer"):
        asyncio.run(engine.resume(bead_id))


# -- selection -----------------------------------------------------------------------------


def test_the_speculative_pick_skips_what_must_not_run_beside_the_head(beads_project, alloy_home, tmp_path):
    gate, _sentinel = gate_command(tmp_path)
    write_recipe(beads_project, gate)
    write_recipe(beads_project, gate, name="solo", extra="pipeline:\n  speculative: false\n")
    engine = Engine.open(beads_project, alloy_home)
    scheduler = Scheduler(engine=engine, poll_seconds=0.05, pipeline=pl.PipelineSettings(depth=2))
    head = bd_create(beads_project, "head", priority=0, alloy_recipe="pipe")
    engine.store.create_run(
        run_id="head-run",
        bead_id=head,
        thread_id="head-run",
        recipe="pipe",
        repo=beads_project,
        worktree=str(beads_project),
        branch="",
        log_dir=None,
    )
    bd_create(beads_project, "manual", priority=1, alloy_recipe="pipe", alloy_manual="true")
    bd_create(beads_project, "known red", priority=1, alloy_recipe="pipe", alloy_known_red="tests/x.py::t")
    bd_create(beads_project, "opted out", priority=1, alloy_recipe="solo")
    touches = bd_create(beads_project, "touches the head's file", priority=1, alloy_recipe="pipe")
    subprocess.run(
        ["bd", "update", touches, "--description", "Fix mypkg/__init__.py"],
        cwd=str(beads_project),
        check=True,
        capture_output=True,
    )
    (beads_project / "mypkg" / "__init__.py").write_text("# head's edit\n", encoding="utf-8")
    eligible = bd_create(beads_project, "eligible", priority=2, alloy_recipe="pipe")

    picked = scheduler.next_speculative(head, "head-run")

    assert picked is not None and picked.id == eligible


def test_a_bug_the_head_filed_is_never_chosen_speculatively(beads_project, alloy_home, tmp_path):
    """The head's own red checks file bugs (`create_bug`, discovered-from the
    head, `alloy_discovered_in_run` = the head's run). The head often fixes
    them itself when its gate goes red, so such a bug never starts beside it;
    a bug another run filed still may."""
    gate, _sentinel = gate_command(tmp_path)
    write_recipe(beads_project, gate)
    engine = Engine.open(beads_project, alloy_home)
    scheduler = Scheduler(engine=engine, poll_seconds=0.05, pipeline=pl.PipelineSettings(depth=2))
    head = bd_create(beads_project, "head", priority=0, alloy_recipe="pipe")
    engine.store.create_run(
        run_id="head-run",
        bead_id=head,
        thread_id="head-run",
        recipe="pipe",
        repo=beads_project,
        worktree=str(beads_project),
        branch="",
        log_dir=None,
    )

    def file_bug(title: str, run_id: str, priority: int) -> str:
        return engine.beads.create_bug(
            title=title,
            description="a check went red",
            acceptance="the check passes",
            discovered_from=head,
            priority=priority,
            labels=[bd.LABEL_BUG],
            metadata={bd.META_DISCOVERED_IN_RUN: run_id, bd.META_RECIPE: "pipe"},
        )

    file_bug("the head's own bug", "head-run", 1)
    assert scheduler.next_speculative(head, "head-run") is None

    elsewhere = file_bug("a bug an earlier run filed", "earlier-run", 2)
    picked = scheduler.next_speculative(head, "head-run")

    assert picked is not None and picked.id == elsewhere


async def test_no_speculation_unless_the_head_is_in_its_landing_gate(setup, beads_project):
    engine, scheduler, _sentinel = setup
    head = bd_create(beads_project, "head", priority=0, alloy_recipe="pipe")
    bd_create(beads_project, "next", priority=1, alloy_recipe="pipe")
    engine.store.create_run(
        run_id="head-run",
        bead_id=head,
        thread_id="head-run",
        recipe="pipe",
        repo=beads_project,
        worktree=str(beads_project),
        branch="",
        log_dir=None,
    )
    scheduler._current_bead = head
    engine.store.update_run("head-run", stage="implement")
    assert await scheduler.maybe_speculate() is None

    scheduler.pipeline = pl.PipelineSettings(depth=2, min_available_mib=10**9)
    engine.store.update_run("head-run", stage="landing-gate")
    assert await scheduler.maybe_speculate() is None, "the memory guard holds speculation"
    assert not (engine.paths.root / "pipeline").exists()


# -- the transplant point -------------------------------------------------------------------


async def test_a_check_waits_at_the_transplant_point_until_promotion(project, alloy_home, tmp_path):
    """The scheduler-side rule: an unpromoted speculative run never starts a
    check; `run_check` waits and then runs in the primary checkout."""
    from support import make_harness

    from alloy.models import CheckRequest
    from alloy.worktree import Worktree

    ctx = make_harness(project, alloy_home).context(None)
    buffer = tmp_path / "buffer"
    git(project, "worktree", "add", "--detach", str(buffer), "HEAD")
    ctx.worktree = Worktree(ctx.bead.id, buffer, "", git(project, "rev-parse", "HEAD"))
    handle = pl.SpeculativeHandle(bead_id=ctx.bead.id, recipe="tdd-loop", store=ctx.store, run_id=ctx.run_id)
    ctx.pipeline = handle
    marker = tmp_path / "ran-in"
    task = asyncio.create_task(
        ctx.run_check(CheckRequest(command=f"pwd > {marker}", purpose="where", kind="targeted"), origin="loop")
    )
    await until(lambda: handle.at_boundary, what="the check to park")
    await asyncio.sleep(0.2)
    assert not marker.exists() and not task.done()

    handle.promote(Worktree(ctx.bead.id, project, "", ctx.worktree.base_commit), "in place now")
    result = await asyncio.wait_for(task, 30)

    assert result.ok
    assert marker.read_text(encoding="utf-8").strip() == str(project)
    assert ctx.worktree.path == project and ctx.checkout_note == "in place now"


# -- the head's gate goes red ----------------------------------------------------------------


async def test_a_red_gate_sends_the_head_back_and_the_speculative_run_waits_for_it(
    beads_project, alloy_home, fake_harnesses, tmp_path
):
    """A's landing gate fails once (a check that wants a marker the second
    implementation writes); A goes back to implement and lands later. B,
    parked at its transplant point all along, never lands first."""
    gate, sentinel = gate_command(tmp_path)
    marker = tmp_path / "gate_ok.py"
    marker.write_text(
        "import pathlib, sys\n"
        "p = pathlib.Path('mypkg/a.py')\n"
        "sys.exit(1 if p.exists() and '# gate-ok' not in p.read_text() else 0)\n",
        encoding="utf-8",
    )
    write_recipe(beads_project, gate.replace(" && ", f" && {PY} {marker} && ", 1))
    engine = Engine.open(beads_project, alloy_home)
    scheduler = Scheduler(engine=engine, poll_seconds=0.05, pipeline=pl.PipelineSettings(depth=2))
    fixed_a = {"text": "fixed", "write": [{"path": "mypkg/a.py", "content": "def value():\n    return 1  # gate-ok\n"}]}
    fake_harnesses.configure(
        two_bead_script([writes_tests("a"), writes_tests("b")], [implement_entry("a"), fixed_a, implement_entry("b")])
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")

    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its gate")
    handle = await scheduler.maybe_speculate()
    await until(lambda: handle.at_boundary, what="B at its transplant point")
    sentinel.touch()
    assert await asyncio.wait_for(head, 120) is True

    a_run = engine.store.latest_run_for_bead(bead_a)
    assert a_run["status"] == RUN_DONE
    assert len(fake_harnesses.calls_for("implement")) == 2, "A went back to implement after its red gate"
    assert "# gate-ok" in (beads_project / "mypkg" / "a.py").read_text(encoding="utf-8")
    b_run = engine.store.get_run(handle.run_id)
    assert b_run["status"] == RUN_RUNNING and b_run["stage"] == pl.STAGE_WAIT
    assert _checks_of(engine, handle.run_id) == []

    assert await asyncio.wait_for(scheduler.tick(), 120) is True
    assert engine.store.get_run(handle.run_id)["status"] == RUN_DONE
    log = git(beads_project, "log", "--format=%s", "-2").splitlines()
    assert log[0].startswith(f"{bead_b}:") and log[1].startswith(f"{bead_a}:")


async def test_a_red_head_touching_a_buffer_file_emits_overlap_detected(
    beads_project, alloy_home, fake_harnesses, tmp_path, monkeypatch
):
    """A's gate goes red and A goes back to implement, where it edits a file
    B's buffer changed too: the watcher reports the overlap at once
    (`overlap-detected`), and nothing is aborted -- the transplant rules still
    decide later."""
    import alloy.scheduler as scheduler_module

    monkeypatch.setattr(scheduler_module, "PIPELINE_OVERLAP_SECONDS", 0.0)
    gate, sentinel = gate_command(tmp_path)
    marker = tmp_path / "gate_ok.py"
    marker.write_text(
        "import pathlib, sys\n"
        "p = pathlib.Path('mypkg/a.py')\n"
        "sys.exit(1 if p.exists() and '# gate-ok' not in p.read_text() else 0)\n",
        encoding="utf-8",
    )
    write_recipe(beads_project, gate.replace(" && ", f" && {PY} {marker} && ", 1))
    engine = Engine.open(beads_project, alloy_home)
    scheduler = Scheduler(engine=engine, poll_seconds=0.05, pipeline=pl.PipelineSettings(depth=2))
    shared_b = {"path": "docs/shared.md", "content": "B's notes\n"}
    fixed_a = {
        "text": "fixed",
        "write": [
            {"path": "mypkg/a.py", "content": "def value():\n    return 1  # gate-ok\n"},
            {"path": "docs/shared.md", "content": "A's fix\n"},
        ],
    }
    fake_harnesses.configure(
        two_bead_script(
            [writes_tests("a"), writes_tests("b", extra_write=[shared_b])],
            [implement_entry("a"), fixed_a, implement_entry("b")],
        )
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")

    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its gate")
    handle = await scheduler.maybe_speculate()
    await until(lambda: handle.at_boundary, what="B at its transplant point")
    await scheduler.watch_head_overlap()
    assert _pipeline_events(engine, "overlap-detected") == [], "A still in its first gate: nothing to compare"

    sentinel.touch()
    while not head.done():
        await scheduler.watch_head_overlap()
        await asyncio.sleep(0.02)
    assert await head is True

    [event] = _pipeline_events(engine, "overlap-detected")
    assert event["bead"] == bead_b and event["run"] == handle.run_id
    assert event["files"] == ["docs/shared.md"]
    assert "docs/shared.md" in event["buffer_files"] and "tests/test_b.py" in event["buffer_files"]
    assert event["head"] == bead_a and event["head_run"] == handle.head_run_id
    assert event["head_stage"] and event["head_red_checks"] >= 1
    assert engine.store.get_run(handle.run_id)["status"] == RUN_RUNNING, "detection never aborts"
    assert scheduler.speculative is handle


# -- what holds the transplant ---------------------------------------------------------------


def test_the_transplant_waits_for_other_runs_and_a_clean_checkout(beads_project, alloy_home):
    engine = Engine.open(beads_project, alloy_home)
    scheduler = Scheduler(engine=engine, poll_seconds=0.05, pipeline=pl.PipelineSettings(depth=2))
    spec = bd_create(beads_project, "spec", alloy_recipe="tdd-loop")
    other = bd_create(beads_project, "other", alloy_recipe="tdd-loop")
    handle = pl.SpeculativeHandle(bead_id=spec, recipe="tdd-loop", store=engine.store)
    scheduler._spec = handle

    assert scheduler._promotion_blocker(handle) is None

    engine.store.create_run(
        run_id="human-run",
        bead_id=other,
        thread_id="human-run",
        recipe="tdd-loop",
        repo=beads_project,
        worktree=str(beads_project),
        branch="",
        log_dir=None,
    )
    engine.store.update_run("human-run", status="waiting-human", pid=None)
    assert scheduler._promotion_blocker(handle)[0] == "wait", "a run waiting for a human keeps the checkout"
    assert scheduler._dispatch_holder(other) is None, "the speculative run itself holds nothing"
    engine.store.update_run("human-run", status=RUN_CANCELLED)

    (beads_project / "stray.txt").write_text("draft\n", encoding="utf-8")
    action, why = scheduler._promotion_blocker(handle)
    assert action == "wait" and "stray.txt" in why
    (beads_project / "stray.txt").unlink()

    scheduler._stopping = True
    assert scheduler._promotion_blocker(handle)[0] == "abort"


# -- observability -------------------------------------------------------------------------


def test_stats_time_attributes_the_pipeline_wait_and_overlap_once(beads_project, alloy_home):
    from datetime import timedelta

    from alloy import stats_command
    from alloy.models import utcnow

    engine = Engine.open(beads_project, alloy_home)
    start = utcnow() - timedelta(hours=2)
    for run_id, offset, minutes, paused in (("head", 0, 60, 0.0), ("spec", 40, 50, 15 * 60.0)):
        engine.store.create_run(
            run_id=run_id,
            bead_id=f"t-{run_id}",
            thread_id=run_id,
            recipe="tdd-loop",
            repo=beads_project,
            worktree=str(beads_project),
            branch="",
            log_dir=None,
        )
        with engine.store.connect() as conn:
            conn.execute(
                "UPDATE runs SET started_at = ?, ended_at = ?, status = 'done', paused_s = ? WHERE run_id = ?",
                (
                    (start + timedelta(minutes=offset)).isoformat(),
                    (start + timedelta(minutes=offset + minutes)).isoformat(),
                    paused,
                    run_id,
                ),
            )
    since = start - timedelta(minutes=1)
    plain = stats_command.build("time", stats_command.load(engine.paths.alloy_db, None, since=since))
    assert "pipeline" not in plain

    registry = pl.Registry(engine.store)
    registry.start_run("spec", bead_id="t-spec", slot=1, head_run_id="head", head_bead_id="t-head", base="x")
    with engine.store.connect() as conn:
        conn.execute(
            "UPDATE pipeline_runs SET started_at = ?, wait_s = ?, promoted_at = ?, ended_at = ? WHERE run_id = 'spec'",
            ((start + timedelta(minutes=40)).isoformat(), 15 * 60.0, utcnow().isoformat(), utcnow().isoformat()),
        )
    report = stats_command.build("time", stats_command.load(engine.paths.alloy_db, None, since=since))

    assert report["wall_h"] == plain["wall_h"], "run wall time is unchanged"
    stages = {row["stage"]: row["hours"] for row in report["stages"]}
    assert stages["pipeline wait (speculative run at its transplant point)"] == 0.25
    assert stages["paused (waiting for a human)"] == 0.0
    assert report["pipeline"]["overlap_h"] == pytest.approx(20 / 60, abs=0.01)
    assert report["pipeline"]["lane_busy_h"] == pytest.approx(90 / 60, abs=0.01)
    assert report["pipeline"]["promoted"] == 1


def test_stats_time_measures_refusals_and_the_redo_after_them(beads_project, alloy_home):
    """One refused speculative run and the bead's next run (the redo): the
    pipeline block counts the refusal by class, the spend it threw away, the
    redo's spend and wall time up to its first check, its outcome, and how
    many of the parked patch's hunks the redo's commit carries."""
    from datetime import timedelta

    from alloy import stats_command
    from alloy.models import utcnow

    engine = Engine.open(beads_project, alloy_home)
    store = engine.store
    t0 = utcnow() - timedelta(hours=2)

    def at(minutes: float) -> str:
        return (t0 + timedelta(minutes=minutes)).isoformat()

    # The redo's landed commit: it repeats the parked work on mypkg/b.py, not on README.md.
    base = git(beads_project, "rev-parse", "HEAD")
    (beads_project / "mypkg" / "b.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    git(beads_project, "add", "-A")
    git(beads_project, "commit", "-qm", "t-b: redo")
    sha = git(beads_project, "rev-parse", "HEAD")
    git(beads_project, "reset", "-q", "--hard", base)
    parked = alloy_home / "parked" / "t-b-pipeline-0123456789ab.patch"
    parked.parent.mkdir(parents=True)
    parked.write_text(
        "diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n@@ -1 +1,2 @@\n # project\n+B was here\n"
        "diff --git a/mypkg/b.py b/mypkg/b.py\nnew file mode 100644\n--- /dev/null\n+++ b/mypkg/b.py\n"
        "@@ -0,0 +1,2 @@\n+def value():\n+    return 1\n",
        encoding="utf-8",
    )

    runs = (
        ("spec", 0, 5, "cancelled", "pipeline: could not move into the checkout: commits since ...", None),
        ("redo", 10, 40, "done", "", sha),
    )
    for run_id, start, end, status, reason, committed in runs:
        store.create_run(
            run_id=run_id,
            bead_id="t-b",
            thread_id=run_id,
            recipe="tdd-loop",
            repo=beads_project,
            worktree=str(beads_project),
            branch="",
            log_dir=None,
        )
        with store.connect() as conn:
            conn.execute(
                "UPDATE runs SET started_at = ?, ended_at = ?, status = ?, outcome_reason = ?, committed_sha = ? "
                "WHERE run_id = ?",
                (at(start), at(end), status, reason, committed, run_id),
            )
    calls = (
        ("spec", 1, 60.0, 0.10),
        ("spec", 3, 30.0, 0.05),
        ("redo", 11, 100.0, 0.20),
        ("redo", 12, 50.0, 0.04),
        ("redo", 20, 200.0, 0.50),  # after its first check: not counted
    )
    with store.connect() as conn:
        for run_id, minute, seconds, cost in calls:
            conn.execute(
                "INSERT INTO agent_calls (run_id, bead_id, role, runner, prompt_hash, started_at, ended_at, "
                "duration_s, exit_code, ok, usage_json) "
                "VALUES (?, 't-b', 'implement', 'claude', 'h', ?, ?, ?, 0, 1, ?)",
                (run_id, at(minute), at(minute + seconds / 60), seconds, json.dumps({"total_cost_usd": cost})),
            )
        for minute in (15, 30):
            conn.execute(
                "INSERT INTO check_runs (run_id, bead_id, stage, command, kind, started_at, outcome) "
                "VALUES ('redo', 't-b', 'loop', 'pytest', 'test', ?, 'passed')",
                (at(minute),),
            )
    registry = pl.Registry(store)
    registry.start_run("spec", bead_id="t-b", slot=1, head_run_id="head", head_bead_id="t-a", base=base)
    registry.record_parked("spec", str(parked), base)
    with store.connect() as conn:
        conn.execute(
            "UPDATE pipeline_runs SET started_at = ?, ended_at = ?, outcome = 'aborted' WHERE run_id = 'spec'",
            (at(0), at(5)),
        )
    store.events.emit(
        pl.EVENT_PIPELINE,
        bead="t-b",
        run="spec",
        reason="transplant refused (overlap)",
        action="refused",
        **{"class": "overlap", "pre_agent_s": 90.0, "pre_cost_usd": 0.15, "parked": str(parked)},
    )

    report = stats_command.build(
        "time",
        stats_command.load(store.path, alloy_home / "events.jsonl", since=t0 - timedelta(minutes=1)),
    )

    pipe = report["pipeline"]
    assert pipe["refused"] == {"overlap": 1} and pipe["given_back"] == {}
    assert pipe["wasted_pre_agent_s"] == 90.0 and pipe["wasted_pre_cost_usd"] == pytest.approx(0.15)
    [redo] = pipe["redos"]
    assert redo == {
        "bead": "t-b",
        "after_run": "spec",
        "class": "overlap",
        "run": "redo",
        "pre_check_agent_s": 150.0,
        "pre_check_cost_usd": pytest.approx(0.24),
        "to_first_check_s": 300.0,
        "outcome": "done",
        "hunk_reuse": 0.5,
    }
    assert pipe["hunk_reuse"] == 0.5


def test_status_shows_the_buffers_only_once_a_root_pipelined(beads_project, alloy_home):
    engine = Engine.open(beads_project, alloy_home)
    assert pl.status(engine) is None
    pool = pl.Buffers(
        repo=beads_project, root=engine.paths.root, store=engine.store, settings=pl.PipelineSettings(depth=2)
    )
    index, path = pool.acquire("t-x", git(beads_project, "rev-parse", "HEAD"))
    pool.bind(index, "run-x")

    status = pl.status(engine)

    assert status["slots"] == [
        {
            "slot": 1,
            "path": str(path),
            "state": pl.SLOT_SPECULATIVE,
            "bead": "t-x",
            "run": "run-x",
            "base": git(beads_project, "rev-parse", "HEAD"),
            "since": status["slots"][0]["since"],
        }
    ]


# -- fast-track: the implementer itself overlaps the gate -------------------------------------


def _verdict(action: str, *, command: str = "", write: list[dict] | None = None) -> dict:
    checks = [{"command": command, "purpose": "verify", "kind": "custom", "required": True}] if command else []
    entry = {
        "text": "Implemented the task.",
        "structured": {
            "action": action,
            "checks": checks,
            "reason": action,
            "next_instructions": "",
            "confidence": 0.9,
        },
    }
    if write:
        entry["write"] = write
    return entry


async def test_a_fast_track_bead_implements_in_the_buffer_and_checks_in_the_checkout(
    beads_project, alloy_home, fake_harnesses, tmp_path
):
    gate, sentinel = gate_command(tmp_path)
    write_recipe(beads_project, gate)
    fast = (Path(alloy.__file__).parent / "recipes" / "fast-track.yaml").read_text(encoding="utf-8")
    fast = fast.replace("name: fast-track\n", "name: fast\ngraph: fast-track\n", 1)
    fast += f"\nlanding_gate:\n  - paths: ['**']\n    checks: [{{cmd: {json.dumps(gate)}, purpose: 'slow gate'}}]\n"
    (beads_project / ".alloy" / "recipes" / "fast.yaml").write_text(fast, encoding="utf-8")
    engine = Engine.open(beads_project, alloy_home)
    scheduler = Scheduler(engine=engine, poll_seconds=0.05, pipeline=pl.PipelineSettings(depth=2))
    probe = "test -f mypkg/b.py"
    fake_harnesses.configure(
        {
            "context": context_entry(),
            "tests": [writes_tests("a")],
            "judge": [judge_entry("done")],
            "implement": [implement_entry("a")],
            # fast-track's implementer is freehand; the fake counts entries per role@runner.
            "implement@freehand": [
                _verdict("run_check", command=probe, write=[{"path": "mypkg/b.py", "content": "B = 1\n"}]),
                _verdict("done"),
                _verdict("run_check", command=probe),
                _verdict("done"),
            ],
        }
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="fast")

    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its gate")
    handle = await scheduler.maybe_speculate()
    assert handle is not None and handle.bead_id == bead_b
    await until(lambda: handle.at_boundary, what="B at its first check")
    first = [c for c in fake_harnesses.calls_for("implement") if c["runner"] == "freehand"][0]
    assert first["cwd"] == str(handle.path), "B's implementer ran in the buffer while A was in its gate"
    assert not (beads_project / "mypkg" / "b.py").exists()
    sentinel.touch()
    assert await asyncio.wait_for(head, 60) is True

    assert await asyncio.wait_for(scheduler.tick(), 120) is True
    run_b = engine.store.get_run(handle.run_id)
    assert engine.beads.show(bead_b).status == bd.STATUS_DONE, (
        run_b["outcome_reason"],
        [(c["role"], c["cwd"], c.get("resume"), c.get("fork")) for c in fake_harnesses.calls],
    )
    assert git(beads_project, "show", "--name-only", "--format=", "HEAD").splitlines() == ["mypkg/b.py"]
    later = [c for c in fake_harnesses.calls_for("implement") if c["runner"] == "freehand"][1:]
    assert later and all(call["cwd"] == str(beads_project) for call in later)
    assert not any(call.get("resume") or call.get("fork") for call in later), "no buffer session continued"


# -- review fixes (pipeline-review-astra) ----------------------------------------------------


async def _speculative_b_waits_after_a_landed(engine, scheduler, sentinel, bead_a) -> "pl.SpeculativeHandle":
    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its landing gate")
    handle = await scheduler.maybe_speculate()
    assert handle is not None
    await until(lambda: handle.at_boundary, what="B at its transplant point")
    sentinel.touch()
    assert await asyncio.wait_for(head, 60) is True
    return handle


async def test_a_cancel_during_the_transplant_never_resets_the_buffer_mid_apply(
    setup, beads_project, fake_harnesses, monkeypatch
):
    import threading

    engine, scheduler, sentinel = setup
    fake_harnesses.configure(
        two_bead_script(
            [writes_tests("a"), writes_tests("b"), writes_tests("b")], [implement_entry("a"), implement_entry("b")]
        )
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")
    handle = await _speculative_b_waits_after_a_landed(engine, scheduler, sentinel, bead_a)
    entered, go = threading.Event(), threading.Event()
    seen: dict = {}
    real = pl.transplant

    def paused_transplant(repo, buffer, base, patch, *, before_apply=None, exclude=()):
        def hook():
            if before_apply is not None:
                before_apply()
            entered.set()
            go.wait(30)

        result = real(repo, buffer, base, patch, before_apply=hook, exclude=exclude)
        seen["slot"] = pl.Registry(engine.store).slot(handle.slot)["state"]
        seen["status"] = engine.store.get_run(handle.run_id)["status"]
        seen["buffer work"] = (Path(buffer) / "tests" / "test_b.py").exists()
        return result

    monkeypatch.setattr(pl, "transplant", paused_transplant)
    tick = asyncio.create_task(scheduler.tick())
    await until(entered.is_set, what="the transplant to start applying")

    assert scheduler.request_cancel(bead_b) is True
    await asyncio.sleep(0.5)
    assert not handle.task.done(), "the run was torn down while its work was being applied"
    go.set()
    await asyncio.wait_for(tick, 120)

    assert seen == {"slot": pl.SLOT_TRANSPLANTING, "status": RUN_RUNNING, "buffer work": True}
    run = engine.store.get_run(handle.run_id)
    assert run["status"] == RUN_CANCELLED and "cancelled by operator" in run["outcome_reason"]
    parked = list((engine.paths.root / "parked").glob(f"{bead_b}-pipeline-*.patch"))
    assert parked and "test_b" in parked[0].read_text(encoding="utf-8")
    assert git(handle.path, "status", "--porcelain") == ""
    assert not pl.transplant_patch(engine.paths.root, handle.run_id).exists()
    assert git(beads_project, "status", "--porcelain") == ""


class _Killed(BaseException):
    """Stands in for a SIGKILL: no handler of the code under test runs."""


@pytest.mark.parametrize("kill_at", ["after-the-claim", "before-the-claim-is-promoted"])
async def test_a_speculative_run_killed_inside_its_claim_is_never_adopted_in_place(
    setup, beads_project, fake_harnesses, monkeypatch, kill_at
):
    from alloy.store import Store

    engine, scheduler, sentinel = setup
    sentinel.touch()  # an (unwanted) in-place adoption runs to its end instead of hanging in the gate
    fake_harnesses.configure(two_bead_script([writes_tests("b")], [implement_entry("b")]))
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")
    base = git(beads_project, "rev-parse", "HEAD")
    index, path = scheduler._pool().acquire(bead_b, base)
    handle = pl.SpeculativeHandle(bead_id=bead_b, recipe="pipe", store=engine.store, slot=index, path=path, base=base)

    def die(*args, **kwargs):
        raise _Killed()

    with monkeypatch.context() as patch:
        if kill_at == "after-the-claim":
            patch.setattr(pl.Registry, "start_run", die)
        else:
            patch.setattr(Store, "promote_claiming_run", die)
        with pytest.raises(_Killed):
            await engine.run_speculative(handle)
    orphan = engine.store.latest_run_for_bead(bead_b)
    engine.store.update_run(orphan["run_id"], pid=_dead_pid())
    # The head's unfinished edits, which an in-place adoption would absorb.
    (beads_project / "head_wip.py").write_text("half done\n", encoding="utf-8")
    head_before = git(beads_project, "rev-parse", "HEAD")

    with pytest.raises(EngineError, match="pipeline buffer"):
        await asyncio.wait_for(engine.run(bead_b), 120)
    recovered = await scheduler.recover()

    assert bead_b not in recovered
    orphan = engine.store.get_run(orphan["run_id"])
    assert orphan["status"] == RUN_CANCELLED and orphan["outcome_reason"].startswith(pl.REASON_PREFIX)
    assert engine.beads.show(bead_b).status == bd.STATUS_READY
    assert not [c for c in fake_harnesses.calls if c["cwd"] == str(beads_project)]
    assert git(beads_project, "rev-parse", "HEAD") == head_before, "B landed from the checkout"
    assert "?? head_wip.py" in git(beads_project, "status", "--porcelain").splitlines()


async def test_a_bookkeeping_error_after_the_promotion_never_demotes_the_run(
    setup, beads_project, fake_harnesses, monkeypatch
):
    import sqlite3

    engine, scheduler, sentinel = setup
    fake_harnesses.configure(
        two_bead_script([writes_tests("a"), writes_tests("b")], [implement_entry("a"), implement_entry("b")])
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")
    handle = await _speculative_b_waits_after_a_landed(engine, scheduler, sentinel, bead_a)
    real = pl.Registry.update_run

    def locked(self, run_id, **fields):
        if "promoted_at" in fields:
            raise sqlite3.OperationalError("database is locked")
        return real(self, run_id, **fields)

    monkeypatch.setattr(pl.Registry, "update_run", locked)

    assert await asyncio.wait_for(scheduler.tick(), 120) is True

    run = engine.store.get_run(handle.run_id)
    assert run["status"] == RUN_DONE, run.get("outcome_reason")
    assert engine.beads.show(bead_b).status == bd.STATUS_DONE
    assert git(beads_project, "status", "--porcelain") == ""
    assert scheduler.speculative is None


class _Heartbeat:
    """The longest stretch the event loop went without running a task."""

    def __init__(self) -> None:
        self.longest = 0.0
        self._task = asyncio.ensure_future(self._beat())

    async def _beat(self) -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.05)
            now = time.monotonic()
            self.longest = max(self.longest, now - last)
            last = now

    async def stop(self) -> float:
        await asyncio.sleep(0.3)  # let it notice a stall that just ended
        self._task.cancel()
        return self.longest


def _slow_release(monkeypatch, seconds: float = 3.0) -> None:
    real = pl.Buffers.release

    def slow(self, index, **kwargs):
        time.sleep(seconds)  # a `du` of a large warm buffer
        return real(self, index, **kwargs)

    monkeypatch.setattr(pl.Buffers, "release", slow)


async def test_the_buffer_release_after_a_promotion_runs_off_the_event_loop(
    setup, beads_project, fake_harnesses, monkeypatch
):
    engine, scheduler, sentinel = setup
    fake_harnesses.configure(
        two_bead_script([writes_tests("a"), writes_tests("b")], [implement_entry("a"), implement_entry("b")])
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")
    await _speculative_b_waits_after_a_landed(engine, scheduler, sentinel, bead_a)
    _slow_release(monkeypatch)

    beat = _Heartbeat()
    assert await asyncio.wait_for(scheduler.tick(), 120) is True

    assert await beat.stop() < 2.5, "the event loop stalled while the buffer was released"
    assert engine.beads.show(bead_b).status == bd.STATUS_DONE


async def test_the_buffer_release_after_an_abort_runs_off_the_event_loop(
    setup, beads_project, fake_harnesses, monkeypatch
):
    engine, scheduler, sentinel = setup
    fake_harnesses.configure(
        two_bead_script([writes_tests("a"), {**writes_tests("b"), "sleep": 30}], [implement_entry("a")])
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")
    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its gate")
    handle = await scheduler.maybe_speculate()
    await until(lambda: len(fake_harnesses.calls_for("tests")) == 2, what="B's tests call running")
    _slow_release(monkeypatch)

    beat = _Heartbeat()
    assert scheduler.request_cancel(bead_b) is True
    await asyncio.wait_for(asyncio.shield(handle.task), 30)

    assert await beat.stop() < 2.5, "the event loop stalled while the aborted run's buffer was released"
    assert engine.store.get_run(handle.run_id)["status"] == RUN_CANCELLED
    sentinel.touch()
    assert await asyncio.wait_for(head, 60) is True


async def test_an_agent_suite_in_the_buffer_waits_for_the_heads_gate_check(
    setup, beads_project, fake_harnesses, monkeypatch, tmp_path
):
    """Enforced, not only asked for in the prompt: a raw `flutter test` the
    speculative run's agent starts in its buffer waits while the head's
    landing-gate check holds the suite lock."""
    engine, scheduler, sentinel = setup
    assert engine.suite_lock is not None
    log = tmp_path / "flutter.log"
    tools = tmp_path / "realbin"
    tools.mkdir()
    (tools / "flutter").write_text(
        f"#!{PY}\nimport sys, time\nopen({str(log)!r}, 'a').write(f'{{time.time()}} ' + ' '.join(sys.argv[1:]) + '\\n')\n",
        encoding="utf-8",
    )
    (tools / "flutter").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")  # ahead of any real flutter
    fake_harnesses.configure(
        two_bead_script(
            [writes_tests("a"), {**writes_tests("b"), "sh": "flutter test"}], [implement_entry("a"), implement_entry("b")]
        )
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")

    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its landing gate")
    handle = await scheduler.maybe_speculate()
    assert handle is not None and handle.bead_id == bead_b
    await until(lambda: len(fake_harnesses.calls_for("tests")) == 2, what="B's tests call running")
    await asyncio.sleep(1.5)
    assert not log.exists(), "B's agent ran a suite while A's landing-gate check held the lock"

    sentinel.touch()
    assert await asyncio.wait_for(head, 60) is True
    await until(log.exists, what="B's suite to run once the gate let go")
    gate_ended = max(c["ended_at"] for c in _checks_of(engine, engine.store.latest_run_for_bead(bead_a)["run_id"]))
    from datetime import datetime

    started = float(log.read_text(encoding="utf-8").split()[0])
    assert started >= datetime.fromisoformat(gate_ended).timestamp() - 0.5
    assert await asyncio.wait_for(scheduler.tick(), 120) is True
    assert engine.beads.show(bead_b).status == bd.STATUS_DONE


def test_depth_one_takes_no_suite_lock(beads_project, alloy_home):
    engine = Engine.open(beads_project, alloy_home)
    Scheduler(engine=engine, poll_seconds=0.05)
    assert engine.suite_lock is None


# -- review round 2 ---------------------------------------------------------------------------


def _signalling_slow_release(monkeypatch, started, seconds: float = 2.0) -> list:
    finished: list = []
    real = pl.Buffers.release

    def slow(self, index, **kwargs):
        started.set()
        time.sleep(seconds)
        try:
            return real(self, index, **kwargs)
        finally:
            finished.append(index)

    monkeypatch.setattr(pl.Buffers, "release", slow)
    return finished


async def test_a_second_cancel_during_the_buffer_release_keeps_the_buffer_owned(
    setup, beads_project, fake_harnesses, monkeypatch
):
    import threading

    engine, scheduler, sentinel = setup
    fake_harnesses.configure(
        two_bead_script([writes_tests("a"), {**writes_tests("b"), "sleep": 30}], [implement_entry("a")])
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")
    head = asyncio.create_task(scheduler.tick())
    await until(lambda: stage_of(engine, bead_a) == "landing-gate", what="A in its gate")
    handle = await scheduler.maybe_speculate()
    await until(lambda: len(fake_harnesses.calls_for("tests")) == 2, what="B's tests call running")
    started = threading.Event()
    finished = _signalling_slow_release(monkeypatch, started)

    assert scheduler.request_cancel(bead_b) is True
    await until(started.is_set, what="the buffer release to start")
    handle.task.cancel()  # a second cancel (shutdown) while the release runs
    await asyncio.sleep(0.5)

    assert not finished
    assert scheduler.speculative is not None, "the buffer looks free while its release still runs"
    await asyncio.wait({handle.task}, timeout=30)
    assert finished and scheduler.speculative is None
    assert pl.Registry(engine.store).slot(handle.slot)["state"] == pl.SLOT_IDLE
    sentinel.touch()
    assert await asyncio.wait_for(head, 60) is True


async def test_stop_now_cancels_a_promoted_run_during_its_buffer_release(
    setup, beads_project, fake_harnesses, monkeypatch
):
    import threading

    engine, scheduler, sentinel = setup
    fake_harnesses.configure(
        two_bead_script([writes_tests("a"), writes_tests("b")], [implement_entry("a"), implement_entry("b")])
    )
    bead_a = bd_create(beads_project, "A", priority=0, alloy_recipe="pipe")
    bead_b = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")
    handle = await _speculative_b_waits_after_a_landed(engine, scheduler, sentinel, bead_a)
    started = threading.Event()
    _signalling_slow_release(monkeypatch, started)

    tick = asyncio.create_task(scheduler.tick())
    await until(started.is_set, what="the release after the promotion")
    assert handle.promoted is not None
    scheduler.stop(now=True)
    await asyncio.wait_for(tick, 60)

    assert handle.task.done()
    run = engine.store.get_run(handle.run_id)
    assert run["status"] != RUN_DONE, "stop --now let the promoted run carry on to the end"
    assert engine.beads.show(bead_b).status != bd.STATUS_DONE


# -- review round 3 ---------------------------------------------------------------------------


async def test_shutdown_style_cancellation_never_abandons_a_buffer_release(
    setup, beads_project, fake_harnesses, monkeypatch
):
    """`asyncio.run` cancels every task when the scheduler exits: the release
    must not look finished while its thread still works on the buffer, and
    stopping the pipeline waits for it."""
    import threading

    engine, scheduler, _sentinel = setup
    bead = bd_create(beads_project, "B", priority=1, alloy_recipe="pipe")
    index, path = scheduler._pool().acquire(bead, git(beads_project, "rev-parse", "HEAD"))
    (path / "wip.py").write_text("work\n", encoding="utf-8")
    started = threading.Event()
    finished = _signalling_slow_release(monkeypatch, started, seconds=1.5)
    current = asyncio.current_task()
    before = asyncio.all_tasks()

    caller = asyncio.ensure_future(scheduler._release_buffer(index))
    await until(started.is_set, what="the release thread to start")
    for _ in range(3):  # what asyncio.run does on exit, more than once for good measure
        for task in asyncio.all_tasks() - before - {current}:
            task.cancel()
        await asyncio.sleep(0.05)
    await asyncio.wait({caller}, timeout=30)

    assert finished, "the release looked finished while its thread still worked on the buffer"
    await asyncio.wait_for(scheduler._stop_pipeline(None), 30)
    assert pl.Registry(engine.store).slot(index)["state"] == pl.SLOT_IDLE


# -- review round 4 ---------------------------------------------------------------------------


def test_draining_a_finished_buffer_job_never_spins(beads_project, alloy_home):
    """A job whose worker finished but whose done-callback has not run yet
    must not keep the shutdown drain spinning (it never yields, so the
    callback never runs). Run in its own thread so a regression fails here
    instead of hanging the suite."""
    import threading

    engine = Engine.open(beads_project, alloy_home)
    scheduler = Scheduler(engine=engine, poll_seconds=0.05, pipeline=pl.PipelineSettings(depth=2))
    seen: dict = {}

    async def scenario() -> None:
        gate = threading.Event()
        job = scheduler._buffer_job(gate.wait)
        gate.set()
        time.sleep(0.3)  # the worker is done; its result reaches the loop as a callback
        await asyncio.sleep(0)  # that callback runs; the job's own done-callbacks are only queued
        seen["done, callback pending"] = job.done() and job in scheduler._buffer_jobs
        await scheduler._drain_buffer_jobs()
        seen["drained"] = True

    thread = threading.Thread(target=asyncio.run, args=(scenario(),), daemon=True)
    thread.start()
    thread.join(10)

    assert seen.get("done, callback pending"), f"the scenario did not set up the race: {seen}"
    assert not thread.is_alive() and seen.get("drained"), "the shutdown drain spins on a finished job"
