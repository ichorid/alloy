"""Lanes: two schedulers on one Beads database never take the same bead."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import bd_create
from typer.testing import CliRunner

from alloy import beads as bd
from alloy import lanes
from alloy.cli import app as cli_app
from alloy.engine import Engine
from alloy.monitor import build_snapshot
from alloy.monitor.snapshot import merge_snapshots
from alloy.scheduler import Scheduler, read_session

# -- labels -------------------------------------------------------------------


def test_a_bead_without_a_lane_label_is_in_the_default_lane():
    assert lanes.lane_of_labels([]) == lanes.DEFAULT_LANE == "main"
    assert lanes.lane_of_labels(["alloy-bug", "human"]) == "main"
    assert lanes.lane_of_labels(["lane:client", "x"]) == "client"
    assert lanes.lane_of({"labels": ["lane:client"]}) == "client"
    assert lanes.lane_of(SimpleNamespace(labels=None)) == "main"


def test_lane_names_are_validated_and_accept_the_label_form():
    assert lanes.normalize(None) == "main"
    assert lanes.normalize("lane:client") == "client"
    assert lanes.label_for("main") is None
    assert lanes.label_for("client") == "lane:client"
    with pytest.raises(lanes.LaneError):
        lanes.normalize("no spaces")


def test_with_lane_copies_the_parents_lane_label_only():
    assert lanes.with_lane(["alloy-bug"], SimpleNamespace(labels=["lane:client"])) == ["alloy-bug", "lane:client"]
    assert lanes.with_lane(["alloy-bug"], SimpleNamespace(labels=["other"])) == ["alloy-bug"]
    assert lanes.with_lane(["alloy-bug", "lane:client"], SimpleNamespace(labels=["lane:client"])) == [
        "alloy-bug",
        "lane:client",
    ]


def test_resolve_prefers_the_flag_then_the_env_then_the_recorded_lane(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    assert lanes.resolve(None, root, environ={}) == "main"
    (root / "scheduler.json").write_text(json.dumps({"pid": 1, "lane": "client"}), encoding="utf-8")
    assert lanes.resolve(None, root, environ={}) == "client"
    assert lanes.resolve(None, root, environ={"ALLOY_LANE": "server"}) == "server"
    assert lanes.resolve("main", root, environ={"ALLOY_LANE": "server"}) == "main"
    assert lanes.root_lane(root) == "client"


# -- bd ready -----------------------------------------------------------------


def _label(repo: Path, bead_id: str, label: str) -> None:
    subprocess.run(["bd", "label", "add", bead_id, label], cwd=str(repo), check=True, capture_output=True, text=True)


def test_ready_filters_by_lane(beads_project):
    plain = bd_create(beads_project, "plain", alloy_recipe="tdd-loop")
    client = bd_create(beads_project, "client", alloy_recipe="tdd-loop")
    _label(beads_project, client, "lane:client")
    beads = bd.BeadsClient(repo=beads_project)

    assert [b.id for b in beads.ready(lane="main")] == [plain]
    assert [b.id for b in beads.ready(lane="client")] == [client]
    assert {b.id for b in beads.ready()} == {plain, client}


def test_the_default_lane_keeps_its_limit_when_other_lanes_outrank_it(beads_project):
    """`main` filters after fetching: lane beads ahead of it in priority
    order must not use up the limit."""
    for index in range(3):
        bead_id = bd_create(beads_project, f"client {index}", priority=0, alloy_recipe="tdd-loop")
        _label(beads_project, bead_id, "lane:client")
    plain = bd_create(beads_project, "plain", priority=3, alloy_recipe="tdd-loop")
    beads = bd.BeadsClient(repo=beads_project)

    assert [b.id for b in beads.ready(lane="main", limit=1)] == [plain]
    assert len(beads.ready(lane="client", limit=2)) == 2


# -- the scheduler --------------------------------------------------------------


def _scheduler(beads_project: Path, root: Path, lane: str) -> Scheduler:
    return Scheduler(engine=Engine.open(beads_project, root), poll_seconds=0.01, once=True, lane=lane)


def test_each_scheduler_dispatches_only_its_own_lane(beads_project, alloy_home, tmp_path):
    plain = bd_create(beads_project, "plain", priority=3, alloy_recipe="tdd-loop")
    client = bd_create(beads_project, "client", priority=0, alloy_recipe="tdd-loop")
    _label(beads_project, client, "lane:client")

    main = _scheduler(beads_project, alloy_home, "main")
    second = _scheduler(beads_project, tmp_path / "root2", "client")

    assert main.next_task().id == plain
    assert second.next_task().id == client


def test_a_review_ready_bead_holds_only_its_own_lane(beads_project, alloy_home, tmp_path):
    held = bd_create(beads_project, "held", alloy_recipe="tdd-loop")
    _label(beads_project, held, "lane:client")
    plain = bd_create(beads_project, "plain", alloy_recipe="tdd-loop")
    client = bd_create(beads_project, "client", alloy_recipe="tdd-loop")
    _label(beads_project, client, "lane:client")
    main = _scheduler(beads_project, alloy_home, "main")
    second = _scheduler(beads_project, tmp_path / "root2", "client")
    main.engine.beads.set_status(held, bd.STATUS_REVIEW_READY)

    picked = main.next_task()
    assert picked is not None and picked.id == plain
    assert second.next_task() is None
    assert second._hold is not None and second._hold[0] == held


def test_a_main_review_ready_bead_does_not_hold_another_lane(beads_project, alloy_home, tmp_path):
    held = bd_create(beads_project, "held", alloy_recipe="tdd-loop")
    client = bd_create(beads_project, "client", alloy_recipe="tdd-loop")
    _label(beads_project, client, "lane:client")
    second = _scheduler(beads_project, tmp_path / "root2", "client")
    second.engine.beads.set_status(held, bd.STATUS_REVIEW_READY)

    picked = second.next_task()

    assert picked is not None and picked.id == client


def test_an_epic_child_takes_its_own_lane_not_the_epics(beads_project, alloy_home, tmp_path):
    proc = subprocess.run(
        ["bd", "create", "epic", "-t", "epic", "--silent"],
        cwd=str(beads_project),
        check=True,
        capture_output=True,
        text=True,
    )
    epic = proc.stdout.strip().splitlines()[-1].strip()
    child = bd_create(beads_project, "child", alloy_recipe="tdd-loop")
    subprocess.run(
        ["bd", "update", child, "--parent", epic], cwd=str(beads_project), check=True, capture_output=True, text=True
    )
    _label(beads_project, child, "lane:client")

    main = _scheduler(beads_project, alloy_home, "main")
    second = _scheduler(beads_project, tmp_path / "root2", "client")

    assert main.next_task() is None
    picked = second.next_task()
    assert picked is not None and picked.id == child


async def test_memory_maintenance_runs_only_in_the_default_lane(beads_project, tmp_path):
    second = _scheduler(beads_project, tmp_path / "root2", "client")

    assert await second._memory_maintenance() is False
    assert "lane" in (second.memory_skip_reason or "")


async def test_serve_records_the_lane_and_repo_in_scheduler_json(beads_project, tmp_path):
    root = tmp_path / "root2"
    second = _scheduler(beads_project, root, "client")

    await second.serve()

    raw = json.loads((root / "scheduler.json").read_text(encoding="utf-8"))
    assert raw["lane"] == "client"
    assert raw["repo"] == str(second.engine.repo)
    assert set(read_session(second.engine.paths)) == {"pid", "started_at", "ended_at"}
    assert lanes.root_lane(root) == "client"


def test_spawn_detached_passes_the_lane(monkeypatch, tmp_path):
    from alloy import scheduler as scheduler_module

    seen: dict = {}

    class FakePopen:
        def __init__(self, argv, **_kwargs):
            seen["argv"] = argv
            self.pid = 4242

    monkeypatch.setattr(scheduler_module.subprocess, "Popen", FakePopen)
    scheduler_module.spawn_detached(tmp_path, tmp_path / "root", 5.0, lane="client")

    argv = seen["argv"]
    assert argv[argv.index("--lane") + 1] == "client"


# -- bugs Alloy files -----------------------------------------------------------


class _RecordingBeads:
    def __init__(self) -> None:
        self.created: list[dict] = []

    def create_bug(self, **kwargs) -> str:
        self.created.append(kwargs)
        return "t-bug"

    def add_dependency(self, *_args) -> None:
        pass


def test_a_filed_bug_inherits_the_parents_lane():
    from alloy.models import BugReport, BugTriage
    from alloy.recipes.workflow_nodes import _file_follow_up, _make_node__file_bug

    beads = _RecordingBeads()
    ctx = SimpleNamespace(
        beads=beads,
        run_id="run-1",
        bead=bd.Bead(id="t-1", title="parent", labels=["lane:client", "issue-9"]),
    )

    _make_node__file_bug(ctx)(BugReport(title="broken"), BugTriage(severity="non-blocking"))
    _file_follow_up(ctx, "more")

    assert [call["labels"] for call in beads.created] == [
        [bd.LABEL_BUG, "lane:client"],
        [bd.LABEL_BUG, "lane:client"],
    ]


def test_a_bug_filed_from_the_default_lane_gets_no_lane_label():
    from alloy.models import BugReport, BugTriage
    from alloy.recipes.workflow_nodes import _make_node__file_bug

    beads = _RecordingBeads()
    ctx = SimpleNamespace(beads=beads, run_id="run-1", bead=bd.Bead(id="t-1", title="parent"))

    _make_node__file_bug(ctx)(BugReport(title="broken"), BugTriage(severity="non-blocking"))

    assert beads.created[0]["labels"] == [bd.LABEL_BUG]


# -- status, reconcile ------------------------------------------------------------


def test_status_json_names_the_scheduler_lane_and_each_beads_lane(beads_project, tmp_path):
    root = tmp_path / "root2"
    root.mkdir()
    (root / "scheduler.json").write_text(json.dumps({"pid": 1, "lane": "client"}), encoding="utf-8")
    plain = bd_create(beads_project, "plain", alloy_recipe="tdd-loop")
    client = bd_create(beads_project, "client", alloy_recipe="tdd-loop")
    _label(beads_project, client, "lane:client")

    result = CliRunner().invoke(cli_app, ["status", "--json", "--repo", str(beads_project), "--root", str(root)])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["scheduler"]["lane"] == "client"
    by_id = {row["bead"]: row for row in payload["beads"]}
    assert by_id[plain]["lane"] == "main"
    assert by_id[client]["lane"] == "client"
    # Each lane is its own queue.
    assert by_id[plain]["queue_position"] == 1
    assert by_id[client]["queue_position"] == 1


def test_reconcile_leaves_another_lanes_beads_alone(beads_project, alloy_home):
    from alloy.reconcile import reconcile

    client = bd_create(beads_project, "client", alloy_recipe="tdd-loop")
    _label(beads_project, client, "lane:client")
    engine = Engine.open(beads_project, alloy_home)
    engine.beads.set_status(client, bd.STATUS_IMPLEMENTING)

    assert [f for f in reconcile(engine) if f.bead == client] == []
    findings = reconcile(engine, [client], apply=True)
    assert len(findings) == 1 and findings[0].action is None
    assert "lane client" in findings[0].problem
    assert engine.beads.show(client).status == bd.STATUS_IMPLEMENTING


# -- monitor -----------------------------------------------------------------------


def _two_lane_project(beads_project: Path) -> tuple[str, str]:
    plain = bd_create(beads_project, "plain", alloy_recipe="tdd-loop")
    client = bd_create(beads_project, "client", alloy_recipe="tdd-loop")
    _label(beads_project, client, "lane:client")
    return plain, client


def test_snapshot_carries_the_lane_of_the_scheduler_and_each_queued_bead(beads_project, alloy_home):
    plain, client = _two_lane_project(beads_project)
    engine = Engine.open(beads_project, alloy_home)

    snapshot = build_snapshot(engine)

    assert snapshot["scheduler"]["lane"] == "main"
    assert snapshot["lane_filter"] is None
    lanes_by_id = {entry["bead_id"]: entry["lane"] for entry in snapshot["queue"]["ready"]}
    assert lanes_by_id == {plain: "main", client: "client"}
    assert snapshot["schedulers"] == [
        {"root": str(engine.paths.root), "repo": str(engine.repo), "lane": "main", "running": False, "pid": None}
    ]


def test_snapshot_lane_filter_keeps_one_lane(beads_project, alloy_home):
    _plain, client = _two_lane_project(beads_project)
    engine = Engine.open(beads_project, alloy_home)

    snapshot = build_snapshot(engine, lane="client")

    assert snapshot["lane_filter"] == "client"
    assert [entry["bead_id"] for entry in snapshot["queue"]["ready"]] == [client]
    assert snapshot["ready_count"] == 1


def test_run_entries_carry_their_beads_lane(beads_project, alloy_home):
    import os

    from alloy.store import RUN_RUNNING

    client = bd_create(beads_project, "client", alloy_recipe="tdd-loop")
    _label(beads_project, client, "lane:client")
    engine = Engine.open(beads_project, alloy_home)
    engine.store.create_run(
        run_id="run-c",
        bead_id=client,
        thread_id="run-c",
        recipe="tdd-loop",
        repo=engine.repo,
        worktree=None,
        branch=None,
        log_dir=None,
    )
    engine.store.update_run("run-c", status=RUN_RUNNING, pid=os.getpid())

    snapshot = build_snapshot(engine)

    assert snapshot["runs"][0]["lane"] == "client"
    assert build_snapshot(engine, lane="main")["runs"] == []


def test_merge_snapshots_unions_queues_and_lists_every_scheduler(beads_project, alloy_home, tmp_path):
    plain, client = _two_lane_project(beads_project)
    root2 = tmp_path / "root2"
    root2.mkdir()
    (root2 / "scheduler.json").write_text(
        json.dumps({"pid": 1, "started_at": None, "ended_at": None, "lane": "client", "repo": str(beads_project)}),
        encoding="utf-8",
    )
    first = build_snapshot(Engine.open(beads_project, alloy_home))
    second = build_snapshot(Engine.open(beads_project, root2))

    merged = merge_snapshots([first, second])

    assert [s["lane"] for s in merged["schedulers"]] == ["main", "client"]
    assert sorted(entry["bead_id"] for entry in merged["queue"]["ready"]) == sorted([plain, client])
    assert merged["ready_count"] == 2
    assert merged["root"] == first["root"]


def test_cli_monitor_once_shows_a_lane_column_and_both_roots(beads_project, alloy_home, tmp_path):
    plain, client = _two_lane_project(beads_project)
    root2 = tmp_path / "root2"
    root2.mkdir()
    (root2 / "scheduler.json").write_text(
        json.dumps({"pid": 1, "started_at": None, "ended_at": None, "lane": "client", "repo": str(beads_project)}),
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli_app,
        [
            "monitor",
            "--once",
            "--no-limits",
            "--repo",
            str(beads_project),
            "--roots",
            f"{alloy_home},{root2}",
        ],
        env={"COLUMNS": "160"},
    )

    assert result.exit_code == 0, result.output
    out = result.stdout
    assert "lane" in out
    assert "client" in out and plain in out and client in out


def test_cli_monitor_once_json_lane_filter(beads_project, alloy_home):
    _plain, client = _two_lane_project(beads_project)

    result = CliRunner().invoke(
        cli_app,
        ["monitor", "--once", "--json", "--lane", "client", "--repo", str(beads_project), "--root", str(alloy_home)],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["lane_filter"] == "client"
    assert [entry["bead_id"] for entry in payload["queue"]["ready"]] == [client]


def test_once_table_numbers_queued_beads_within_their_own_lane():
    from alloy.monitor.render import once_table

    snapshot = {
        "scheduler": {"running": False, "pid": None, "lane": "main"},
        "schedulers": [{"lane": "main"}, {"lane": "client"}],
        "runs": [],
        "queue": {
            "ready": [
                {"bead_id": "t-1", "lane": "client", "recipe": "tdd-loop", "complexity": None},
                {"bead_id": "t-2", "lane": "main", "recipe": "tdd-loop", "complexity": None},
                {"bead_id": "t-3", "lane": "client", "recipe": "tdd-loop", "complexity": None},
            ],
            "blocked": [],
        },
    }

    columns, rows = once_table(snapshot)

    assert columns[:2] == ("bead", "lane")
    tests_at = columns.index("tests")
    assert [(row[0], row[1], row[tests_at]) for row in rows] == [
        ("t-1", "client", "queued #1"),
        ("t-2", "main", "queued #1"),
        ("t-3", "client", "queued #2"),
    ]


def test_a_one_lane_snapshot_keeps_the_old_columns():
    from alloy.monitor.render import COLUMNS, lanes_in_play, once_table, visible_columns

    snapshot = {"scheduler": {"lane": "main"}, "schedulers": [{"lane": "main"}], "runs": [], "queue": {}}

    assert not lanes_in_play(snapshot)
    assert once_table(snapshot)[0] == COLUMNS
    assert visible_columns(200, snapshot) == COLUMNS
    assert visible_columns(200, {**snapshot, "lane_filter": "client"})[1] == "lane"


def test_events_from_a_non_main_root_carry_the_lane(tmp_path):
    from alloy.events import EventLog

    root = tmp_path / "root2"
    root.mkdir()
    (root / "scheduler.json").write_text(json.dumps({"pid": 1, "lane": "client"}), encoding="utf-8")
    EventLog(root / "events.jsonl").emit("failed", bead="t-1", run="r-1", reason="boom")

    plain = CliRunner().invoke(cli_app, ["events", "--root", str(root)])
    as_json = CliRunner().invoke(cli_app, ["events", "--json", "--root", str(root)])

    assert plain.exit_code == 0 and "lane=client" in plain.stdout
    assert json.loads(as_json.stdout.splitlines()[0])["lane"] == "client"
