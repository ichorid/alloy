"""Pipeline buffers (alloy.pipeline): bounded speculative worktrees, the
transplant onto the primary checkout, and their garbage collection.

The scheduler-level behaviour (a speculative run overlapping a landing gate,
crash recovery of a run in flight) is in test_pipeline_scheduler.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

from alloy import pipeline as pl
from alloy.models import utcnow
from alloy.store import Store


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True, text=True).stdout.strip()


def commit(repo: Path, path: str, content: str, message: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def worktrees(repo: Path) -> list[str]:
    lines = git(repo, "worktree", "list", "--porcelain").splitlines()
    return [line.split(" ", 1)[1] for line in lines if line.startswith("worktree ")]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "alloy-root"
    path.mkdir()
    return path


@pytest.fixture
def store(root: Path) -> Store:
    return Store(root / "alloy.db")


def buffers(project: Path, root: Path, store: Store, **settings) -> pl.Buffers:
    return pl.Buffers(repo=project, root=root, store=store, settings=pl.PipelineSettings(depth=2, **settings))


# -- settings -------------------------------------------------------------------


def test_depth_one_is_off_and_needs_no_buffer():
    assert not pl.PipelineSettings().enabled
    assert pl.PipelineSettings().slots == 0
    assert pl.PipelineSettings(depth=2).slots == 1
    with pytest.raises(ValueError):
        pl.PipelineSettings(depth=0)
    with pytest.raises(ValueError):
        pl.PipelineSettings(depth=pl.MAX_DEPTH + 1)


def test_reading_the_registry_never_creates_its_tables(store: Store):
    registry = pl.Registry(store)
    assert registry.exists() is False
    assert registry.slots() == []
    assert registry.runs() == []
    with store.connect() as conn:
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert not {name for name in names if name.startswith("pipeline")}


# The tables exactly as Alloy 34a071ca created them: the live lane databases
# have these, and must upgrade in place on the next restart.
_OLD_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS pipeline_slots (
        slot INTEGER PRIMARY KEY,
        path TEXT NOT NULL,
        state TEXT NOT NULL,
        role TEXT,
        bead_id TEXT,
        run_id TEXT,
        base_commit TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        last_used_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS pipeline_runs (
        run_id TEXT PRIMARY KEY,
        bead_id TEXT NOT NULL,
        slot INTEGER,
        head_run_id TEXT,
        head_bead_id TEXT,
        base_commit TEXT,
        started_at TEXT NOT NULL,
        waiting_since TEXT,
        wait_s REAL NOT NULL DEFAULT 0,
        sessions_json TEXT NOT NULL DEFAULT '[]',
        promoted_at TEXT,
        promoted_base TEXT,
        ended_at TEXT,
        outcome TEXT,
        reason TEXT
    )""",
)


def test_an_old_pipeline_runs_table_gains_the_parked_columns_in_place(store: Store):
    with store.connect() as conn:
        for statement in _OLD_SCHEMA:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO pipeline_runs (run_id, bead_id, slot, base_commit, started_at, wait_s, ended_at, outcome, reason) "
            "VALUES ('old', 't-1', 1, 'abc', '2026-12-11T10:00:00+00:00', 12.5, '2026-12-11T10:05:00+00:00', "
            "'aborted', 'pipeline: refused')"
        )
    registry = pl.Registry(store)
    assert "parked_patch" not in registry.run("old"), "a read never migrates"

    registry.update_run("old", parked_patch="/root/parked/t-1-pipeline-0123.patch", parked_base="abc")
    registry.start_run("new", bead_id="t-2", slot=1, head_run_id="h", head_bead_id="t-0", base="def")

    old = registry.run("old")
    assert old["parked_patch"] == "/root/parked/t-1-pipeline-0123.patch" and old["parked_base"] == "abc"
    assert (old["wait_s"], old["outcome"], old["reason"]) == (12.5, "aborted", "pipeline: refused")
    new = registry.run("new")
    assert new["parked_patch"] is None and new["parked_base"] is None
    # A second writer (another process, the same upgrade) finds the columns there.
    pl.Registry(store).update_run("new", parked_patch="p2", parked_base="def")
    assert registry.run("new")["parked_patch"] == "p2"


def test_a_new_registry_has_the_parked_columns(store: Store):
    pl.Registry(store).start_run("r", bead_id="t-1", slot=1, head_run_id=None, head_bead_id=None, base="abc")
    with store.connect() as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(pipeline_runs)")}
    assert {"parked_patch", "parked_base"} <= columns


# -- buffers ---------------------------------------------------------------------


def test_acquire_creates_a_detached_worktree_at_the_base_and_registers_it(project, root, store):
    base = git(project, "rev-parse", "HEAD")
    branches = git(project, "branch", "--list")
    pool = buffers(project, root, store)

    index, path = pool.acquire("t-1", base)

    assert path == root / "pipeline" / "slot-1" and index == 1
    assert git(path, "rev-parse", "HEAD") == base
    detached = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=str(path), capture_output=True)
    assert detached.returncode != 0, "a buffer never sits on a branch"
    assert git(project, "branch", "--list") == branches
    slot = pl.Registry(store).slot(1)
    assert slot["state"] == pl.SLOT_SPECULATIVE and slot["bead_id"] == "t-1" and slot["path"] == str(path)
    assert str(path) in worktrees(project)


def test_the_depth_bounds_how_many_buffers_exist(project, root, store):
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    pool.acquire("t-1", base)

    with pytest.raises(pl.BufferBusy):
        pool.acquire("t-2", base)

    assert len([p for p in worktrees(project) if p.startswith(str(root))]) == 1
    # A second scheduler object on the same root sees the same record.
    with pytest.raises(pl.BufferBusy):
        buffers(project, root, store).acquire("t-3", base)
    assert len(pl.Registry(store).slots()) == 1


def test_release_saves_the_work_and_leaves_a_clean_reusable_buffer(project, root, store):
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    pool.bind(index, "run-1")
    (path / "README.md").write_text("changed\n", encoding="utf-8")
    (path / "new_file.py").write_text("x = 1\n", encoding="utf-8")

    patch = pool.release(index)

    assert patch is not None and Path(patch).parent == root / "parked"
    text = Path(patch).read_text(encoding="utf-8")
    assert "new_file.py" in text and "README.md" in text
    assert git(path, "status", "--porcelain") == ""
    slot = pl.Registry(store).slot(index)
    assert slot["state"] == pl.SLOT_IDLE and slot["run_id"] is None

    later = commit(project, "other.txt", "o\n", "other")
    again, same = pool.acquire("t-2", later)
    assert (again, same) == (index, path)
    assert git(path, "rev-parse", "HEAD") == later
    assert not (path / "new_file.py").exists()


def test_release_keeps_ignored_build_output_for_the_next_bead(project, root, store):
    (project / ".gitignore").write_text("build/\n", encoding="utf-8")
    base = commit(project, ".gitignore", "build/\n", "ignore build")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    (path / "build").mkdir()
    (path / "build" / "cache.bin").write_text("warm", encoding="utf-8")

    assert pool.release(index) is None  # nothing but ignored output: no patch
    assert (path / "build" / "cache.bin").read_text(encoding="utf-8") == "warm"


def test_an_oversized_buffer_is_removed_on_release(project, root, store):
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store, slot_max_mib=0)
    index, path = pool.acquire("t-1", base)

    pool.release(index)

    assert not path.exists()
    assert pl.Registry(store).slot(index) is None
    assert str(path) not in worktrees(project)


def test_sweep_removes_stale_idle_buffers_and_unregistered_directories(project, root, store):
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store, slot_idle_hours=1)
    index, path = pool.acquire("t-1", base)
    pool.release(index)
    stale = (utcnow() - timedelta(hours=2)).isoformat()
    pl.Registry(store).update_slot(index, last_used_at=stale)
    stray = root / "pipeline" / "slot-7"
    git(project, "worktree", "add", "--detach", str(stray), base)
    junk = root / "pipeline" / "not-a-worktree"
    junk.mkdir()

    actions = pool.sweep(live_run_ids=set())

    assert not path.exists() and not stray.exists() and not junk.exists()
    assert [p for p in worktrees(project) if p.startswith(str(root))] == []
    assert pl.Registry(store).slots() == []
    assert len(actions) == 3


def test_sweep_never_touches_a_buffer_whose_run_is_live(project, root, store):
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store, slot_idle_hours=0)
    index, path = pool.acquire("t-1", base)
    pool.bind(index, "live-run")
    (path / "wip.py").write_text("work in progress\n", encoding="utf-8")

    pool.sweep(live_run_ids={"live-run"})

    assert (path / "wip.py").exists()
    assert pl.Registry(store).slot(index)["run_id"] == "live-run"


def test_depth_one_sweep_removes_every_buffer(project, root, store):
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    pool.release(index)
    off = pl.Buffers(repo=project, root=root, store=store, settings=pl.PipelineSettings(depth=1))

    off.sweep(live_run_ids=set())

    assert not path.exists()
    assert not (root / "pipeline").exists()
    assert [p for p in worktrees(project) if p.startswith(str(root))] == []


def test_is_buffer_path(root):
    assert pl.is_buffer_path(root, root / "pipeline" / "slot-1")
    assert pl.is_buffer_path(root, str(root / "pipeline" / "slot-1"))
    assert not pl.is_buffer_path(root, root.parent)
    assert not pl.is_buffer_path(root, None)
    assert not pl.is_buffer_path(root, "")


# -- transplant ------------------------------------------------------------------


def _staged(project: Path, root: Path, store: Store) -> tuple[pl.Buffers, int, Path, str]:
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    (path / "tests").mkdir(exist_ok=True)
    (path / "tests" / "test_new.py").write_text("def test_new():\n    assert False\n", encoding="utf-8")
    (path / "README.md").write_text("# project\nmore\n", encoding="utf-8")
    return pool, index, path, base


def test_transplant_moves_the_buffer_work_into_a_clean_primary_checkout(project, root, store):
    _pool, _index, path, base = _staged(project, root, store)

    result = pl.transplant(project, path, base, root / "pipeline" / "t.patch")

    assert result.ok, result.reason
    assert result.base == base
    assert sorted(result.files) == ["README.md", "tests/test_new.py"]
    assert (project / "tests" / "test_new.py").read_text(encoding="utf-8").startswith("def test_new")
    assert (project / "README.md").read_text(encoding="utf-8") == "# project\nmore\n"
    assert git(project, "rev-parse", "HEAD") == base, "a transplant never commits"
    assert "?? tests/test_new.py" in git(project, "status", "--porcelain", "--untracked-files=all")


def test_transplant_onto_a_base_that_moved_elsewhere(project, root, store):
    _pool, _index, path, base = _staged(project, root, store)
    head = commit(project, "mypkg/other.py", "y = 2\n", "head lands")

    result = pl.transplant(project, path, base, root / "pipeline" / "t.patch")

    assert result.ok, result.reason
    assert result.base == head
    assert (project / "tests" / "test_new.py").exists()
    assert (project / "mypkg" / "other.py").exists()


def test_transplant_refuses_when_the_base_moved_a_file_the_bead_touched(project, root, store):
    _pool, _index, path, base = _staged(project, root, store)
    commit(project, "README.md", "# project\nupstream\n", "head touches README")

    result = pl.transplant(project, path, base, root / "pipeline" / "t.patch")

    assert not result.ok
    assert "README.md" in result.reason
    assert git(project, "status", "--porcelain") == "", "a refused transplant leaves the checkout alone"


def test_transplant_refuses_a_dirty_primary_checkout(project, root, store):
    _pool, _index, path, base = _staged(project, root, store)
    (project / "stray.txt").write_text("someone's draft\n", encoding="utf-8")

    result = pl.transplant(project, path, base, root / "pipeline" / "t.patch")

    assert not result.ok and "stray.txt" in result.reason
    assert not (project / "tests" / "test_new.py").exists()


def test_transplant_refuses_a_rewritten_base(project, root, store):
    _pool, _index, path, base = _staged(project, root, store)
    git(project, "commit", "-q", "--amend", "-m", "rewritten")

    result = pl.transplant(project, path, base, root / "pipeline" / "t.patch")

    assert not result.ok and "ancestor" in result.reason


def test_undo_transplant_restores_the_primary_checkout(project, root, store):
    _pool, _index, path, base = _staged(project, root, store)
    patch = root / "pipeline" / "t.patch"
    assert pl.transplant(project, path, base, patch).ok

    assert pl.undo_transplant(project, patch) is True

    assert git(project, "status", "--porcelain") == ""


def test_an_empty_buffer_transplants_as_a_no_op(project, root, store):
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    _index, path = pool.acquire("t-1", base)

    result = pl.transplant(project, path, base, root / "pipeline" / "t.patch")

    assert result.ok and result.files == []
    assert git(project, "status", "--porcelain") == ""


def test_transplant_marks_the_buffer_before_it_touches_the_checkout(project, root, store):
    _pool, _index, path, base = _staged(project, root, store)
    seen: list[bool] = []

    def before_apply() -> None:
        seen.append((project / "tests" / "test_new.py").exists())

    assert pl.transplant(project, path, base, root / "pipeline" / "t.patch", before_apply=before_apply).ok
    assert seen == [False]


# -- selection helpers ---------------------------------------------------------------


def test_predicted_paths_reads_path_like_tokens_from_the_bead_text():
    text = (
        "Fix `packages/client/lib/features/x/ui/screen.dart` and the server's\n"
        "packages/server/lib/api/router.dart; see docs/plan.md. Not a path: e.g. v1.2 or foo.bar"
    )
    assert pl.predicted_paths(text) == {
        "packages/client/lib/features/x/ui/screen.dart",
        "packages/server/lib/api/router.dart",
        "docs/plan.md",
    }


def test_overlap_matches_files_and_directories():
    changed = ["packages/server/lib/api/router.dart", "README.md"]
    assert pl.overlapping({"packages/server/lib/api/router.dart"}, changed) == ["packages/server/lib/api/router.dart"]
    assert pl.overlapping({"packages/server/lib/api"}, changed) == ["packages/server/lib/api"]
    assert pl.overlapping({"packages/client/lib/x.dart"}, changed) == []


def test_available_memory_reads_meminfo(tmp_path: Path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 64000000 kB\nMemAvailable:    2097152 kB\n", encoding="utf-8")
    assert pl.available_mib(meminfo) == 2048
    assert pl.available_mib(tmp_path / "missing") is None


def test_checkout_changes_is_read_only(project):
    (project / "README.md").write_text("edited\n", encoding="utf-8")
    (project / "brand_new.py").write_text("", encoding="utf-8")
    index = project / ".git" / "index"
    before = index.stat().st_mtime_ns

    assert sorted(pl.checkout_changes(project)) == ["README.md", "brand_new.py"]
    assert index.stat().st_mtime_ns == before
    assert os.path.exists(index)


# -- review fixes (pipeline-review-astra) -----------------------------------------------


def test_transplant_moves_non_ascii_file_names(project, root, store):
    """Git quotes such names in its default output; the changed-set check
    compared them with the literal names and refused a clean transplant."""
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    _index, path = pool.acquire("t-1", base)
    (path / "tests").mkdir(exist_ok=True)
    (path / "tests" / "test_é.py").write_text("def test_e():\n    assert True\n", encoding="utf-8")
    (path / "docs ü").mkdir()
    (path / "docs ü" / "nöte.md").write_text("x\n", encoding="utf-8")

    result = pl.transplant(project, path, base, root / "pipeline" / "t.patch")

    assert result.ok, result.reason
    assert sorted(result.files) == ["docs ü/nöte.md", "tests/test_é.py"]
    assert (project / "tests" / "test_é.py").exists()
    assert sorted(pl.checkout_changes(project)) == ["docs ü/nöte.md", "tests/test_é.py"]


def test_a_buffer_whose_work_cannot_be_saved_is_quarantined_not_reset(project, root, store):
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    pool.bind(index, "run-1")
    (path / "README.md").write_text("precious\n", encoding="utf-8")
    (path / "new_file.py").write_text("x = 1\n", encoding="utf-8")
    (root / "parked").write_text("not a directory: every save fails\n", encoding="utf-8")

    assert pool.release(index) is None

    assert (path / "README.md").read_text(encoding="utf-8") == "precious\n", "the work was reset away"
    assert (path / "new_file.py").exists()
    slot = pl.Registry(store).slot(index)
    assert slot["state"] == pl.SLOT_QUARANTINED and slot["bead_id"] == "t-1"
    stalled = [e for e in store.events.read() if e.get("event") == "stalled" and e.get("stage") == "pipeline"]
    assert stalled and str(path) in stalled[-1]["reason"]
    with pytest.raises(pl.BufferBusy):
        pool.acquire("t-2", base)

    # Neither the sweep nor a depth-1 restart removes a quarantined buffer.
    pool.sweep(live_run_ids=set())
    pl.Buffers(repo=project, root=root, store=store, settings=pl.PipelineSettings(depth=1)).sweep(live_run_ids=set())
    assert (path / "new_file.py").exists()
    assert pl.Registry(store).slot(index)["state"] == pl.SLOT_QUARANTINED

    # Once the work can be saved, the next sweep saves it and frees the buffer.
    (root / "parked").unlink()
    pool.sweep(live_run_ids=set())
    saved = list((root / "parked").glob("t-1-pipeline-*.patch"))
    assert saved and "precious" in saved[0].read_text(encoding="utf-8")
    assert git(path, "status", "--porcelain") == ""
    assert pl.Registry(store).slot(index)["state"] == pl.SLOT_IDLE


def test_a_failed_diff_never_passes_for_an_empty_backup(project, root, store, monkeypatch):
    """An empty patch of a buffer that has changes must not be taken for
    'nothing to save'."""
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    (path / "README.md").write_text("precious\n", encoding="utf-8")
    monkeypatch.setattr(pl, "_backup_patch", lambda where: b"")

    assert pool.release(index) is None
    assert (path / "README.md").read_text(encoding="utf-8") == "precious\n"
    assert pl.Registry(store).slot(index)["state"] == pl.SLOT_QUARANTINED


def test_release_does_not_wait_for_a_slow_du(project, root, store, tmp_path, monkeypatch):
    import time

    slow = tmp_path / "slowbin"
    slow.mkdir()
    (slow / "du").write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    (slow / "du").chmod(0o755)
    monkeypatch.setenv("PATH", f"{slow}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(pl, "DU_TIMEOUT_S", 0.5)
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)

    started = time.monotonic()
    pool.release(index)

    assert time.monotonic() - started < 10
    assert path.exists(), "an unknown size keeps the buffer"
    assert pl.Registry(store).slot(index)["state"] == pl.SLOT_IDLE


# -- the suite guard: agents in a buffer cannot overlap the head's checks -----------------


def _fake_tool(bindir: Path, name: str, log: Path, *, hold_s: float = 0.0) -> None:
    import sys

    bindir.mkdir(parents=True, exist_ok=True)
    script = bindir / name
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        f"with open({str(log)!r}, 'a') as f: f.write(f'start {{time.time()}} {name} ' + ' '.join(sys.argv[1:]) + '\\n')\n"
        f"time.sleep({hold_s})\n"
        f"with open({str(log)!r}, 'a') as f: f.write(f'end {{time.time()}} {name}\\n')\n",
        encoding="utf-8",
    )
    script.chmod(0o755)


def _starts(log: Path) -> list[tuple[float, str]]:
    if not log.exists():
        return []
    rows = [line.split(" ", 3) for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("start ")]
    return [(float(row[1]), " ".join(row[2:])) for row in rows]


async def test_a_raw_suite_in_the_buffer_waits_for_the_held_gate_lock(tmp_path):
    import asyncio
    import sys
    import time

    lock = tmp_path / "suite.lock"
    log = tmp_path / "ran.log"
    tools = tmp_path / "realbin"
    for name in ("flutter", "dart"):
        _fake_tool(tools, name, log)
    tests = tmp_path / "buffer"
    tests.mkdir()
    (tests / "test_probe.py").write_text(
        "import time\n\n\ndef test_probe():\n"
        f"    open({str(log)!r}, 'a').write(f'start {{time.time()}} pytest\\n')\n",
        encoding="utf-8",
    )
    base = {**os.environ, "PATH": f"{tools}{os.pathsep}{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"}
    env = pl.guard_env(pl.write_guard(tmp_path / "guard"), lock, base_env=base)
    (tests / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    pytest_argv = ["-q", "-p", "no:cacheprovider", str(tests / "test_probe.py")]
    commands = [
        ["flutter", "test"],
        ["flutter", "--suppress-analytics", "test", "test/a_test.dart"],
        ["dart", "test"],
        ["pytest", *pytest_argv],
        [sys.executable, "-m", "pytest", *pytest_argv],
    ]

    async with pl.holding_suite_lock(lock):
        procs = [subprocess.Popen(argv, cwd=str(tests), env=env) for argv in commands]
        quick = subprocess.run(["flutter", "--version"], cwd=str(tests), env=env, timeout=30)
        assert quick.returncode == 0, "commands that are not suites are not held"
        await asyncio.sleep(2.0)
        assert [what for _, what in _starts(log)] == ["flutter --version"], "a suite ran beside the held gate lock"
        released = time.time()
    for proc in procs:
        assert proc.wait(timeout=60) == 0
    suites = [(at, what) for at, what in _starts(log) if what != "flutter --version"]
    assert len(suites) == len(commands)
    assert all(at >= released for at, _ in suites)


async def test_the_gate_lock_waits_for_an_agent_suite_that_holds_it(tmp_path):
    import asyncio
    import time

    lock = tmp_path / "suite.lock"
    log = tmp_path / "ran.log"
    tools = tmp_path / "realbin"
    _fake_tool(tools, "flutter", log, hold_s=1.5)
    env = pl.guard_env(
        pl.write_guard(tmp_path / "guard"),
        lock,
        base_env={**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"},
    )
    proc = subprocess.Popen(["flutter", "test"], cwd=str(tmp_path), env=env)
    deadline = time.monotonic() + 30
    while not _starts(log):
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)

    async with pl.holding_suite_lock(lock):
        assert "end" in log.read_text(encoding="utf-8"), "the gate check started while the agent's suite ran"
    assert proc.wait(timeout=30) == 0


async def test_xdist_workers_of_a_guarded_pytest_do_not_wait_for_their_own_lock(tmp_path):
    import sys

    tests = tmp_path / "buffer"
    tests.mkdir()
    for n in range(3):
        (tests / f"test_{n}.py").write_text(f"def test_{n}():\n    assert True\n", encoding="utf-8")
    (tests / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    env = pl.guard_env(pl.write_guard(tmp_path / "guard"), tmp_path / "suite.lock", base_env=dict(os.environ))
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-n", "2", "-p", "no:cacheprovider", str(tests)],
        cwd=str(tests),
        env=env,
        timeout=120,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# -- review round 2 -----------------------------------------------------------------------


def test_a_backup_missing_an_unreadable_file_quarantines_the_buffer(project, root, store):
    """A partial patch reverse-applies too; only full coverage counts."""
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    (path / "README.md").write_text("tracked edit\n", encoding="utf-8")
    secret = path / "unreadable.py"
    secret.write_text("work git cannot read\n", encoding="utf-8")
    secret.chmod(0)
    try:
        assert pool.release(index) is None
        assert secret.exists(), "the omitted file was cleaned away"
        assert (path / "README.md").read_text(encoding="utf-8") == "tracked edit\n"
        assert pl.Registry(store).slot(index)["state"] == pl.SLOT_QUARANTINED
    finally:
        secret.chmod(0o644)


def test_the_sweep_skips_a_buffer_whose_release_is_in_progress(project, root, store, monkeypatch):
    import threading

    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    pool.bind(index, "run-1")
    (path / "wip.py").write_text("x = 1\n", encoding="utf-8")
    entered, go = threading.Event(), threading.Event()
    resets: list[str] = []
    real_reset = pl.Buffers._reset

    def slow_reset(self, where, at):
        resets.append(threading.current_thread().name)
        if len(resets) == 1:
            entered.set()
            go.wait(30)
        return real_reset(self, where, at)

    monkeypatch.setattr(pl.Buffers, "_reset", slow_reset)
    first = threading.Thread(target=pool.release, args=(index,), name="first")
    first.start()
    assert entered.wait(30)
    try:
        actions = pl.Buffers(repo=project, root=root, store=store, settings=pl.PipelineSettings(depth=2)).sweep(
            live_run_ids=set()
        )
    finally:
        go.set()
        first.join(30)

    assert resets == ["first"], f"a second cleanup ran on the same buffer: {actions}"
    assert pl.Registry(store).slot(index)["state"] == pl.SLOT_IDLE
    assert len(list((root / "parked").glob("t-1-pipeline-*.patch"))) == 1


def _fake_wrapper(directory: Path, lane_lock: Path) -> Path:
    """A project test wrapper like Tentura's run_with_test_cleanup.sh: takes
    its own lane lock, marks it held (TENTURA_TEST_LOCK_HELD), then runs the
    command. With $HOLD_FILE set it signals that it holds the lock and waits
    for $GO_FILE before running the command."""
    import sys

    directory.mkdir(parents=True, exist_ok=True)
    wrapper = directory / "run_with_test_cleanup.sh"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import fcntl, os, subprocess, sys, time\n"
        f"fd = os.open({str(lane_lock)!r}, os.O_RDWR | os.O_CREAT)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "os.environ['TENTURA_TEST_LOCK_HELD'] = 'both'\n"
        "if os.environ.get('HOLD_FILE'):\n"
        "    open(os.environ['HOLD_FILE'], 'w').close()\n"
        "    while not os.path.exists(os.environ['GO_FILE']):\n"
        "        time.sleep(0.05)\n"
        "sys.exit(subprocess.call(sys.argv[2:]))\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


async def _wait_file(path: Path, timeout: float = 30) -> None:
    import asyncio
    import time

    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"timed out waiting for {path}"
        await asyncio.sleep(0.05)


async def test_the_guard_never_deadlocks_with_a_project_wrapper_lock_agent_first(tmp_path):
    """Order 1: the agent's wrapper holds its lane lock first; the head then
    takes the suite lock and its own wrapper waits for the lane lock. The
    agent's guarded flutter must not wait for the suite lock (a cycle): it
    refuses at once, the agent's wrapper lets go and the head's check runs."""
    import asyncio

    suite_lock, lane_lock, log = tmp_path / "suite.lock", tmp_path / "lane.lock", tmp_path / "ran.log"
    tools = tmp_path / "realbin"
    _fake_tool(tools, "flutter", log)
    wrapper = _fake_wrapper(tmp_path / "scripts", lane_lock)
    env = pl.guard_env(
        pl.write_guard(tmp_path / "guard"),
        suite_lock,
        base_env={**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"},
    )
    hold, go = tmp_path / "agent-holds-lane", tmp_path / "agent-go"
    agent = subprocess.Popen(
        [str(wrapper), "--", "flutter", "test"], env={**env, "HOLD_FILE": str(hold), "GO_FILE": str(go)}
    )
    await _wait_file(hold)
    async with pl.holding_suite_lock(suite_lock):
        head = await asyncio.create_subprocess_exec(str(wrapper), "--", "true", env=dict(os.environ))
        await asyncio.sleep(0.3)
        go.touch()
        try:
            assert await asyncio.wait_for(head.wait(), 20) == 0, "the head's check never got the lane lock"
        finally:
            if head.returncode is None:
                head.kill()
            if agent.poll() is None:
                agent.kill()
    assert agent.wait(timeout=20) != 0, "the agent's suite cannot run while the head's check holds the suite lock"
    assert "flutter" not in (log.read_text(encoding="utf-8") if log.exists() else "")


async def test_the_guard_never_deadlocks_with_a_project_wrapper_lock_head_first(tmp_path):
    """Order 2: the head holds the suite lock and its wrapper the lane lock;
    the agent's wrapper queues for the lane lock, and its guarded flutter
    runs once the head's check is over."""
    import asyncio
    import time

    suite_lock, lane_lock, log = tmp_path / "suite.lock", tmp_path / "lane.lock", tmp_path / "ran.log"
    tools = tmp_path / "realbin"
    _fake_tool(tools, "flutter", log)
    wrapper = _fake_wrapper(tmp_path / "scripts", lane_lock)
    env = pl.guard_env(
        pl.write_guard(tmp_path / "guard"),
        suite_lock,
        base_env={**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"},
    )
    hold, go = tmp_path / "head-holds-lane", tmp_path / "head-go"
    async with pl.holding_suite_lock(suite_lock):
        head = await asyncio.create_subprocess_exec(
            str(wrapper), "--", "true", env={**os.environ, "HOLD_FILE": str(hold), "GO_FILE": str(go)}
        )
        await _wait_file(hold)
        agent = subprocess.Popen([str(wrapper), "--", "flutter", "test"], env=env)
        await asyncio.sleep(0.5)
        go.touch()
        assert await asyncio.wait_for(head.wait(), 20) == 0
        head_done = time.time()
    assert agent.wait(timeout=20) == 0
    starts = _starts(log)
    assert starts and all(at >= head_done for at, _ in starts)


# -- review round 3 -----------------------------------------------------------------------


def _with_submodule(project: Path, tmp_path: Path) -> None:
    lib = tmp_path / "sublib"
    lib.mkdir()
    git(lib, "init", "-q")
    git(lib, "config", "user.email", "t@example.com")
    git(lib, "config", "user.name", "t")
    (lib / "lib.py").write_text("x = 1\n", encoding="utf-8")
    git(lib, "add", "-A")
    git(lib, "commit", "-qm", "lib")
    git(project, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "sub")
    git(project, "commit", "-qm", "add submodule")


def _init_submodule(path: Path) -> None:
    git(path, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q")


def test_a_buffer_with_a_dirty_submodule_is_quarantined_not_reset(project, root, store, tmp_path):
    """A patch holds only the submodule's gitlink, never the edits inside it."""
    _with_submodule(project, tmp_path)
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    _init_submodule(path)
    (path / "README.md").write_text("tracked edit\n", encoding="utf-8")
    (path / "sub" / "lib.py").write_text("x = 2  # the agent's edit inside the submodule\n", encoding="utf-8")

    assert pool.release(index) is None

    assert (path / "sub" / "lib.py").read_text(encoding="utf-8").startswith("x = 2"), "the submodule edit was lost"
    assert pl.Registry(store).slot(index)["state"] == pl.SLOT_QUARANTINED


def test_a_transplant_refuses_a_buffer_with_a_dirty_submodule(project, root, store, tmp_path):
    _with_submodule(project, tmp_path)
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    _index, path = pool.acquire("t-1", base)
    _init_submodule(path)
    (path / "sub" / "lib.py").write_text("x = 2\n", encoding="utf-8")
    (path / "tests").mkdir(exist_ok=True)
    (path / "tests" / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")

    result = pl.transplant(project, path, base, root / "pipeline" / "t.patch")

    assert not result.ok and "sub" in result.reason
    assert git(project, "status", "--porcelain") == "", "a refused transplant leaves the checkout alone"


_SLOW_RELEASE = """
import sys, time
from pathlib import Path
sys.path.insert(0, {src!r})
from alloy import pipeline as pl
from alloy.store import Store

real = pl.Buffers._reset
def slow(self, path, base):
    Path({started!r}).touch()
    time.sleep({seconds})
    return real(self, path, base)
pl.Buffers._reset = slow
pool = pl.Buffers(repo=Path({repo!r}), root=Path({root!r}), store=Store(Path({db!r})),
                  settings=pl.PipelineSettings(depth=2))
pool.release(1)
Path({done!r}).touch()
"""


def test_a_second_process_never_touches_a_buffer_another_process_is_releasing(project, root, store, tmp_path):
    """The old scheduler's release thread outlives its event loop (shutdown);
    the restarted scheduler's recovery and sweep must leave that buffer alone
    until it is done, and may clean it up once that process is gone."""
    import sys
    import time

    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    pool.bind(index, "run-1")
    (path / "wip.py").write_text("work\n", encoding="utf-8")
    started, done = tmp_path / "release-started", tmp_path / "release-done"
    script = _SLOW_RELEASE.format(
        src=str(Path(pl.__file__).parents[1]),
        started=str(started),
        done=str(done),
        seconds=3,
        repo=str(project),
        root=str(root),
        db=str(root / "alloy.db"),
    )
    old = subprocess.Popen([sys.executable, "-c", script])
    deadline = time.monotonic() + 30
    while not started.exists():
        assert time.monotonic() < deadline and old.poll() is None
        time.sleep(0.05)

    actions = pool.sweep(live_run_ids=set())
    actions += pl.Buffers(repo=project, root=root, store=store, settings=pl.PipelineSettings(depth=1)).sweep(
        live_run_ids=set()
    )

    assert old.poll() is None, "the first process should still be releasing"
    assert (path / "wip.py").exists() and path.exists(), f"a second process cleaned the buffer meanwhile: {actions}"
    assert old.wait(timeout=60) == 0 and done.exists()
    assert len(list((root / "parked").glob("t-1-pipeline-*.patch"))) == 1
    assert pl.Registry(store).slot(index)["state"] == pl.SLOT_IDLE
    # That process is gone now: the next depth-1 sweep may remove the buffer.
    pl.Buffers(repo=project, root=root, store=store, settings=pl.PipelineSettings(depth=1)).sweep(live_run_ids=set())
    assert not path.exists()


# -- review round 4 -----------------------------------------------------------------------


def test_a_staged_edit_restored_in_the_tree_is_saved_not_quarantined(project, root, store):
    """`git status` lists a path whose staged edit was restored in the tree,
    a HEAD-to-tree diff does not: the staged state is saved on its own and
    the buffer is released, not quarantined forever."""
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    original = (path / "README.md").read_text(encoding="utf-8")
    (path / "README.md").write_text("staged only\n", encoding="utf-8")
    git(path, "add", "README.md")
    (path / "README.md").write_text(original, encoding="utf-8")
    (path / "other.py").write_text("tree edit\n", encoding="utf-8")

    patch = pool.release(index)

    assert patch is not None and "other.py" in Path(patch).read_text(encoding="utf-8")
    staged = list((root / "parked").glob("t-1-pipeline-*.staged.patch"))
    assert staged and "staged only" in staged[0].read_text(encoding="utf-8")
    assert pl.Registry(store).slot(index)["state"] == pl.SLOT_IDLE
    assert git(path, "status", "--porcelain") == ""


def test_staged_only_work_is_saved_too(project, root, store):
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    (path / "README.md").write_text("staged and in the tree\n", encoding="utf-8")
    git(path, "add", "README.md")
    (path / "README.md").write_text("tree differs again\n", encoding="utf-8")

    patch = pool.release(index)

    assert patch is not None and "tree differs again" in Path(patch).read_text(encoding="utf-8")
    staged = list((root / "parked").glob("t-1-pipeline-*.staged.patch"))
    assert staged and "staged and in the tree" in staged[0].read_text(encoding="utf-8")


def test_retries_of_a_failing_backup_never_pile_up_patch_copies(project, root, store, monkeypatch):
    import time

    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    (path / "README.md").write_text("precious\n", encoding="utf-8")
    monkeypatch.setattr(pl, "_patch_files", lambda where, patch: set())  # validation fails after the write

    for _ in range(3):
        assert pool.release(index) is None
        time.sleep(1.1)  # a new timestamp each time

    assert pl.Registry(store).slot(index)["state"] == pl.SLOT_QUARANTINED
    assert len(list((root / "parked").glob("t-1-pipeline-*"))) <= 1
    assert (path / "README.md").read_text(encoding="utf-8") == "precious\n"


# -- review round 5 -----------------------------------------------------------------------


def _short_disk(monkeypatch):
    """Every patch write writes half its data, then fails like a full disk."""
    import errno

    def partial(descriptor, data):
        os.write(descriptor, bytes(data[: max(1, len(data) // 2)]))
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(pl, "_write_all", partial)


def test_a_backup_that_runs_out_of_disk_leaves_no_file_behind(project, root, store, monkeypatch):
    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    (path / "README.md").write_text("precious\n" * 200, encoding="utf-8")
    _short_disk(monkeypatch)

    assert pool.release(index) is None

    monkeypatch.undo()
    assert pl.Registry(store).slot(index)["state"] == pl.SLOT_QUARANTINED
    assert list((root / "parked").glob("*")) == []
    assert (path / "README.md").read_text(encoding="utf-8") == "precious\n" * 200


def test_a_truncated_patch_left_by_a_crash_is_rewritten(tmp_path):
    target = tmp_path / "parked" / "t-1-pipeline-abc.patch"
    target.parent.mkdir()
    content = b"diff --git a/x b/x\n" * 50
    target.write_bytes(content[:17])

    pl._write_once(target, content)

    assert target.read_bytes() == content
    assert [p.name for p in target.parent.iterdir()] == [target.name]


def test_a_complete_patch_with_the_same_hash_is_reused_without_writing(tmp_path, monkeypatch):
    target = tmp_path / "t-1-pipeline-abc.patch"
    content = b"diff --git a/x b/x\n"
    target.write_bytes(content)
    _short_disk(monkeypatch)

    pl._write_once(target, content)  # no write, so the full disk does not matter

    monkeypatch.undo()
    assert target.read_bytes() == content
    assert [p.name for p in tmp_path.iterdir()] == [target.name]


def test_a_temporary_left_by_a_killed_writer_is_removed(tmp_path):
    target = tmp_path / "t-1-pipeline-abc.patch"
    dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True, check=True)
    leftover = tmp_path / f".{target.name}.{int(dead.stdout)}.1.tmp"
    leftover.write_bytes(b"half")

    pl._write_once(target, b"whole\n")

    assert sorted(p.name for p in tmp_path.iterdir()) == [target.name]


# -- review round 6 -----------------------------------------------------------------------


def test_a_backup_whose_directory_cannot_be_synced_quarantines_the_buffer(project, root, store, monkeypatch):
    """The rename is durable only once `parked/` itself is synced: a failed
    directory fsync must stop the reset."""
    import stat as st

    real_fsync = os.fsync

    def failing_on_directories(fd):
        if st.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "Input/output error")
        return real_fsync(fd)

    base = git(project, "rev-parse", "HEAD")
    pool = buffers(project, root, store)
    index, path = pool.acquire("t-1", base)
    (path / "README.md").write_text("precious\n", encoding="utf-8")
    monkeypatch.setattr(os, "fsync", failing_on_directories)

    assert pool.release(index) is None

    monkeypatch.undo()
    assert pl.Registry(store).slot(index)["state"] == pl.SLOT_QUARANTINED
    assert (path / "README.md").read_text(encoding="utf-8") == "precious\n"


def test_a_stale_temporary_is_removed_even_when_its_pid_is_alive_and_the_patch_is_reused(tmp_path):
    target = tmp_path / "t-1-pipeline-abc.patch"
    target.write_bytes(b"whole\n")
    leftover = tmp_path / f".{target.name}.1.1.tmp"  # pid 1 is always alive, never the writer
    leftover.write_bytes(b"half")
    old = time.time() - 2 * 3600
    os.utime(leftover, (old, old))

    pl._write_once(target, b"whole\n")  # the reuse path

    assert sorted(p.name for p in tmp_path.iterdir()) == [target.name]


def test_repairing_a_truncated_patch_never_widens_its_mode(tmp_path):
    target = tmp_path / "t-1-pipeline-abc.patch"
    target.write_bytes(b"wh")
    target.chmod(0o600)
    fresh = tmp_path / "t-2-pipeline-def.patch"
    previous = os.umask(0o022)
    try:
        pl._write_once(target, b"whole\n")
        pl._write_once(fresh, b"whole\n")
    finally:
        os.umask(previous)

    assert target.read_bytes() == b"whole\n"
    assert target.stat().st_mode & 0o777 == 0o600
    assert fresh.stat().st_mode & 0o777 == 0o600


# -- review round 7 -----------------------------------------------------------------------


def test_a_failed_slot_lock_never_leaks_its_descriptor(root, monkeypatch):
    import errno
    import fcntl

    def no_locks(fd, operation):
        raise OSError(errno.ENOLCK, "No locks available")

    def open_descriptors() -> int:
        return len(os.listdir("/proc/self/fd"))

    before = open_descriptors()
    monkeypatch.setattr(fcntl, "flock", no_locks)
    for _ in range(3):
        with pytest.raises(OSError):
            with pl._buffer_guard(root, 1):
                pass
    monkeypatch.undo()

    assert open_descriptors() == before
    with pl._buffer_guard(root, 1):  # the guard is still usable afterwards
        pass


def test_call_spend_counts_uncached_input_whatever_the_runner():
    """Claude's `input_tokens` already leaves the cache out; OpenAI-style
    counts (codex, freehand) include it, so the cached count is taken off."""
    usages = [
        {"input_tokens": 100, "output_tokens": 20, "total_cost_usd": 0.01},  # claude
        {"input_tokens": 900, "cached_input_tokens": 800, "output_tokens": 90},  # codex
        {"inputTokens": 50, "outputTokens": 5, "cost_usd": 0.002},  # cursor-style keys
    ]
    calls = [
        *({"duration_s": d, "usage_json": json.dumps(u)} for d, u in zip((10.0, 5.5, 1.0), usages)),
        {"duration_s": 0.0, "usage_json": "not json"},
    ]

    assert pl.call_spend(calls) == {
        "pre_calls": 4,
        "pre_agent_s": 16.5,
        "pre_cost_usd": 0.012,
        "pre_uncached_in": 250,
        "pre_out": 115,
    }
    assert pl.call_spend([])["pre_calls"] == 0
