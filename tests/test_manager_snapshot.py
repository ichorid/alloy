"""The PreCompact CLI preserves open manager work and unexplained decisions."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from alloy.cli import app
from alloy.engine import Engine

SNAPSHOT = "manager-precompact.json"
JOURNAL = "manager-decisions.jsonl"


@pytest.fixture
def manager(monkeypatch):
    def unexpected_engine(*args, **kwargs):
        pytest.fail("The PreCompact hook must not initialize an Engine")

    monkeypatch.setattr(Engine, "__init__", unexpected_engine)
    runner = CliRunner()

    def invoke(*args, stdin=None):
        result = runner.invoke(app, ["manager", *args], input=stdin, catch_exceptions=False)
        assert result.exit_code == 0, result.output
        return result.stdout

    return invoke


def _decision(identifier, *, ts="2000-01-01T12:00:00+00:00", why=None):
    return {
        "id": identifier,
        "ts": ts,
        "bead": "release-7",
        "run": None,
        "signature": None,
        "action": "resume",
        "why": why,
        "guidance": None,
        "extra": {},
    }


def _append_decisions(root, *decisions):
    with (root / JOURNAL).open("a", encoding="utf-8") as journal:
        for decision in decisions:
            journal.write(json.dumps(decision) + "\n")


def _records(snapshot):
    # The snapshot contract names the record types but leaves their array keys open.
    return [record for value in snapshot.values() if isinstance(value, list) for record in value]


def _collection_containing(snapshot, identifier):
    (collection,) = (
        value
        for value in snapshot.values()
        if isinstance(value, list) and any(record["id"] == identifier for record in value)
    )
    return collection


def _assert_summary(stdout, *, promises, questions, decisions):
    (summary,) = stdout.splitlines()
    counts = [
        (r"(?:open\s+)?promises?", promises),
        (r"(?:open\s+)?(?:owner\s+)?questions?", questions),
        (r"(?:unexplained\s+)?decisions?(?:\s+(?:without|missing)\s+(?:a\s+)?(?:--why|why|rationale))?", decisions),
    ]
    for category, count in counts:
        count_first = rf"\b{count}\s+{category}\b"
        label_first = rf"\b{category}\s*[:=]\s*{count}\b"
        assert re.search(rf"{count_first}|{label_first}", summary, re.IGNORECASE), summary


def test_first_snapshot_reports_open_work_and_only_unexplained_decisions(manager, tmp_path):
    options = ("--root", str(tmp_path))
    promise = manager("promise", "Notify the release owner", "--after", "release-7", *options).strip()
    question = manager("ask-owner", "release-7", "Which window works?", *options).strip()
    closed_promise = manager("promise", "Send the announcement", *options).strip()
    closed_question = manager("ask-owner", "release-7", "Who will send it?", *options).strip()
    manager("done", closed_promise, *options)
    manager("done", closed_question, *options)
    focus = manager("focus", "Review the rollout", *options).strip()
    unexplained = [_decision("null"), _decision("empty", why=""), _decision("blank", why=" \t")]
    _append_decisions(tmp_path, *unexplained, _decision("explained", why="The checks passed"))

    stdout = manager("snapshot", *options)

    _assert_summary(stdout, promises=1, questions=1, decisions=3)
    snapshot = json.loads((tmp_path / SNAPSHOT).read_text(encoding="utf-8"))
    assert datetime.fromisoformat(snapshot["ts"]).utcoffset() is not None
    (open_promise,) = _collection_containing(snapshot, promise)
    assert open_promise["text"] == "Notify the release owner"
    assert open_promise["after"] == "release-7"
    (open_question,) = _collection_containing(snapshot, question)
    assert open_question["text"] == "Which window works?"
    assert open_question["bead"] == "release-7"
    decisions = _collection_containing(snapshot, unexplained[0]["id"])
    assert sorted(decisions, key=lambda record: record["id"]) == sorted(unexplained, key=lambda record: record["id"])
    recorded_ids = {record["id"] for record in _records(snapshot)}
    assert recorded_ids.isdisjoint({closed_promise, closed_question, focus, "explained"})


def test_next_snapshot_atomically_replaces_the_file_with_decisions_after_the_saved_timestamp(manager, tmp_path):
    options = ("--root", str(tmp_path))
    path = tmp_path / SNAPSHOT
    first_decision = _decision("first")
    _append_decisions(tmp_path, first_decision)
    manager("snapshot", *options)

    with path.open(encoding="utf-8") as original_file:
        first = json.load(original_file)
        assert _records(first) == [first_decision]
        cutoff = datetime.fromisoformat(first["ts"])
        # The offsets put these stamps in a different order when compared as strings.
        older = (cutoff - timedelta(seconds=1)).astimezone(timezone(timedelta(hours=12)))
        newer = (cutoff + timedelta(microseconds=1)).astimezone(timezone(timedelta(hours=-12)))
        new_decision = _decision("new", ts=newer.isoformat())
        _append_decisions(
            tmp_path,
            _decision("backdated", ts=older.isoformat()),
            _decision("at-cutoff", ts=first["ts"]),
            new_decision,
            _decision("new-explained", ts=newer.isoformat(), why="The rollout was approved"),
        )

        stdout = manager("snapshot", *options)

        assert path.stat().st_ino != os.fstat(original_file.fileno()).st_ino
        original_file.seek(0)
        assert json.load(original_file) == first

    second = json.loads(path.read_text(encoding="utf-8"))
    assert datetime.fromisoformat(second["ts"]) > cutoff
    assert _records(second) == [new_decision]
    _assert_summary(stdout, promises=0, questions=0, decisions=1)


def test_snapshot_for_repo_without_an_alloy_root_succeeds_without_creating_any_paths(manager, tmp_path, monkeypatch):
    repo = tmp_path / "release-project"
    repo.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ALLOY_ROOT", raising=False)
    before = set(tmp_path.rglob("*"))

    manager("snapshot", "--repo", str(repo))

    assert set(tmp_path.rglob("*")) == before


@pytest.mark.parametrize(
    ("options", "set_environment", "expected"),
    [
        pytest.param(("root", "repo"), True, "root", id="root-over-repo"),
        pytest.param(("repo",), True, "repo", id="repo-over-environment"),
        pytest.param((), True, "environment", id="environment-over-cwd"),
        pytest.param((), False, "cwd", id="cwd-fallback"),
    ],
)
def test_snapshot_uses_the_highest_priority_root(manager, tmp_path, monkeypatch, options, set_environment, expected):
    cwd = tmp_path / "caller"
    repo = tmp_path / "release-project"
    roots = {
        "root": tmp_path / "explicit-state",
        "repo": repo / ".alloy",
        "environment": tmp_path / "environment-state",
        "cwd": cwd / ".alloy",
    }
    for root in roots.values():
        root.mkdir(parents=True)
    monkeypatch.chdir(cwd)
    if set_environment:
        monkeypatch.setenv("ALLOY_ROOT", str(roots["environment"]))
    else:
        monkeypatch.delenv("ALLOY_ROOT", raising=False)
    locations = {"root": roots["root"], "repo": repo}
    args = [argument for option in options for argument in (f"--{option}", str(locations[option]))]

    manager("snapshot", *args)

    assert {name for name, root in roots.items() if (root / SNAPSHOT).is_file()} == {expected}


@pytest.mark.parametrize("agent", [None, "implement"], ids=["no-marker", "alloy-role"])
def test_hook_mode_writes_no_snapshot_outside_the_manager_session(manager, tmp_path, monkeypatch, agent):
    if agent is None:
        monkeypatch.delenv("ALLOY_AGENT", raising=False)
    else:
        monkeypatch.setenv("ALLOY_AGENT", agent)

    manager("snapshot", "--hook", "--root", str(tmp_path))

    assert not (tmp_path / "manager-precompact.json").exists()
    monkeypatch.setenv("ALLOY_AGENT", "manager")
    manager("snapshot", "--hook", "--root", str(tmp_path))
    assert (tmp_path / "manager-precompact.json").exists()


def test_hook_mode_writes_no_snapshot_when_a_subagent_of_the_manager_compacts(manager, tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOY_AGENT", "manager")

    manager("snapshot", "--hook", "--root", str(tmp_path), stdin=json.dumps({"agent_id": "a1b2"}))

    assert not (tmp_path / "manager-precompact.json").exists()
