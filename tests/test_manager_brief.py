"""SessionStart briefs show the manager state needed to resume supervision."""

from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest
from typer.testing import CliRunner

import alloy.cli as cli_module
from alloy.cli import app
from alloy.engine import Engine
from alloy.events import EventLog
from alloy.manager_memory import DecisionLog, Pending, signature
from alloy.models import utcnow

FOOTER = "Memory informs; the guard decides."


@pytest.fixture
def cli(monkeypatch):
    def unexpected_engine(*args, **kwargs):
        pytest.fail("The manager brief must not initialize an Engine")

    monkeypatch.setattr(Engine, "__init__", unexpected_engine)
    # The manager-memory section reads `bd memories`; these tests are about
    # the ledger and the feed (tests/test_manager_memory.py covers memory).
    monkeypatch.setattr(cli_module, "_brief_memories", lambda repo: {})
    runner = CliRunner()

    def invoke(*args, stdin=None):
        result = runner.invoke(app, list(args), input=stdin, catch_exceptions=False)
        assert result.exit_code == 0, result.output
        return result.stdout

    return invoke


def _heading(stdout, label):
    match = re.search(rf"^[ \t]*(?:#+[ \t]+)?(?:{label})\b", stdout, re.IGNORECASE | re.MULTILINE)
    assert match is not None, f"Missing section matching {label!r} in:\n{stdout}"
    return match.start()


def test_brief_shows_ordered_sections_with_recent_attention_and_recall(cli, tmp_path):
    repo = tmp_path / "project"
    root = repo / ".alloy"
    options = ("--root", str(root))
    cli("manager", "focus", "Review the rollout", *options)
    cli("manager", "promise", "Notify the release owner", *options)
    cli("manager", "ask-owner", "rollout", "Which window works?", *options)
    closed = cli("manager", "promise", "Send the completed report", *options).strip()
    cli("manager", "done", closed, *options)
    snapshot_promise = "Archive the deployment checklist"
    snapshot_promise_id = cli("manager", "promise", snapshot_promise, *options).strip()
    cli("manager", "snapshot", *options)
    cli("manager", "done", snapshot_promise_id, *options)

    now = utcnow()
    feed = EventLog(root / "events.jsonl")
    current = feed.emit(
        "failed",
        bead="recent-failure",
        run="current-run",
        reason="Check exited 127",
        ts=(now - timedelta(minutes=110)).isoformat(),
    )
    feed.emit("needs-human", bead="recent-question", ts=(now - timedelta(minutes=15)).isoformat())
    feed.emit("stalled", bead="stale-stall", ts=(now - timedelta(minutes=130)).isoformat())
    feed.emit("done", bead="routine-completion", ts=(now - timedelta(minutes=5)).isoformat())

    journal = DecisionLog(root / "manager-decisions.jsonl")
    past = Pending((now - timedelta(days=2)).isoformat(), "earlier-failure", "previous-run", signature(current))
    journal.append(past, "resume", "Install the missing tool", None, {})
    for bead, age, why in (
        ("unexplained-resume", timedelta(hours=23), None),
        ("resume-with-empty-reason", timedelta(hours=2), ""),
        ("resume-with-whitespace-reason", timedelta(hours=3), " \t "),
        ("stale-resume", timedelta(hours=25), None),
        ("resume-with-reason", timedelta(hours=1), "The check passed"),
    ):
        journal.append(Pending((now - age).isoformat(), bead, None, None), "resume", why, None, {})

    event_lines = cli("events", "--root", str(root), "--attention", "--since", "2h", "--recall").splitlines()
    recall_lines = [line.strip() for line in event_lines if "seen 1× before" in line or "earlier-failure" in line]
    assert len(recall_lines) == 2
    stdout = cli("manager", "brief", "--repo", str(repo))

    sections = [
        (r"focus", ("Review the rollout",)),
        (r"(?:open )?promises", ("Notify the release owner",)),
        (r"(?:open )?(?:owner )?questions", ("Which window works?",)),
        (r"(?:recent )?attention events", ("recent-failure", "recent-question", *recall_lines)),
        (
            r"decisions without (?:--)?why|unexplained decisions",
            ("unexplained-resume", "resume-with-empty-reason", "resume-with-whitespace-reason"),
        ),
        (r"(?:latest )?pre[ -]?compact snapshot", ()),
        (r"re-arm", ("alloy events --follow --attention --recall", "7,37 * * * *", "23 */2 * * *")),
    ]
    starts = [_heading(stdout, label) for label, _ in sections]
    assert starts == sorted(set(starts))
    for (_, expected), start, end in zip(sections, starts, [*starts[1:], len(stdout)]):
        for text in expected:
            assert text in stdout[start:end]

    snapshot_start, rearm_start = starts[-2:]
    snapshot_section = stdout[snapshot_start:rearm_start]
    assert snapshot_promise not in stdout[:snapshot_start]
    assert snapshot_promise in snapshot_section or re.search(
        r"\b2\s+(?:open\s+)?promises\b|\bpromises\s*[:=]\s*2\b", snapshot_section, re.IGNORECASE
    ), snapshot_section

    for excluded in (
        "stale-stall",
        "routine-completion",
        "stale-resume",
        "resume-with-reason",
        "Send the completed report",
    ):
        assert excluded not in stdout
    assert stdout.splitlines()[-1] == FOOTER


def test_brief_caps_a_busy_attention_feed_and_reports_dropped_lines(cli, tmp_path):
    busy_root = tmp_path / "busy"
    sample_root = tmp_path / "sample"
    event_count = 500
    feed = EventLog(busy_root / "events.jsonl")
    for index in range(event_count):
        feed.emit("failed", bead=f"bulk-check-{index:03}")
    EventLog(sample_root / "events.jsonl").emit("failed", bead="sample-check")

    stdout = cli("manager", "brief", "--root", str(busy_root))
    sample = cli("manager", "brief", "--root", str(sample_root))

    lines = stdout.splitlines()
    assert len(lines) <= 150
    assert lines[-1] == FOOTER
    visible_events = set(re.findall(r"\bbulk-check-\d{3}\b", stdout))
    assert 0 < len(visible_events) < event_count
    notice_pattern = re.compile(
        r"\b([1-9]\d*) +lines? +(?:were +)?(?:dropped|omitted|truncated)\b"
        r"|\b(?:dropped|omitted|truncated)\W+([1-9]\d*) +(?:more +)?lines?\b",
        re.IGNORECASE,
    )
    notices = [match for line in lines if (match := notice_pattern.search(line))]
    assert len(notices) == 1, "Expected one truncation notice with a count of dropped lines"
    (notice,) = notices

    # Each event has one line and no recall. The sample measures the surrounding brief lines.
    assert "sample-check" in sample
    untruncated_line_count = len(sample.splitlines()) + event_count - 1
    kept_line_count = len(lines) - 1  # The truncation notice is an added line.
    assert int(notice[1] or notice[2]) == untruncated_line_count - kept_line_count


def test_brief_omits_empty_sections_and_a_snapshot_over_a_day_old(cli, tmp_path):
    options = ("--root", str(tmp_path))
    promise = cli("manager", "promise", "Send the release summary", *options).strip()
    cli("manager", "snapshot", *options)
    cli("manager", "done", promise, *options)
    snapshot_path = tmp_path / "manager-precompact.json"
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    snapshot["ts"] = (utcnow() - timedelta(hours=25)).isoformat()
    snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")

    stdout = cli("manager", "brief", *options).strip()

    assert _heading(stdout, r"re-arm") == 0
    assert "alloy events --follow --attention --recall" in stdout
    assert "Send the release summary" not in stdout
    assert stdout.splitlines()[-1] == FOOTER


def test_brief_for_repo_without_state_is_silent_and_creates_no_files(cli, tmp_path, monkeypatch):
    repo = tmp_path / "project"
    repo.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ALLOY_ROOT", raising=False)
    monkeypatch.setenv("ALLOY_HOME", str(tmp_path / "shared-state"))
    before = set(tmp_path.rglob("*"))

    assert cli("manager", "brief", "--repo", str(repo)) == ""

    assert set(tmp_path.rglob("*")) == before


@pytest.mark.parametrize("explicit_root", [False, True], ids=["default-root", "explicit-root"])
def test_brief_is_silent_when_the_resolved_state_root_is_missing(cli, tmp_path, monkeypatch, explicit_root):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ALLOY_ROOT", raising=False)
    monkeypatch.setenv("ALLOY_HOME", str(tmp_path / "shared-state"))
    root = tmp_path / ("missing-state" if explicit_root else ".alloy")
    options = ("--root", str(root)) if explicit_root else ()

    assert cli("manager", "brief", *options) == ""
    assert not root.exists()


def test_brief_reports_a_corrupt_ledger_and_still_shows_attention(cli, tmp_path):
    (tmp_path / "manager-state.json").write_text("{broken json", encoding="utf-8")
    EventLog(tmp_path / "events.jsonl").emit("failed", bead="check-needing-attention")

    stdout = cli("manager", "brief", "--root", str(tmp_path))

    ledger = _heading(stdout, r"(?:manager )?ledger|focus")
    attention = _heading(stdout, r"(?:recent )?attention events")
    errors = [line for line in stdout[ledger:attention].splitlines() if re.search(r"error|invalid|corrupt", line, re.I)]
    assert len(errors) == 1
    assert "check-needing-attention" in stdout[attention:]
    assert stdout.splitlines()[-1] == FOOTER


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param(("root", "repo"), "root", id="root-over-repo"),
        pytest.param(("repo",), "repo", id="repo-over-environment"),
        pytest.param((), "environment", id="environment-over-cwd"),
        pytest.param((), "cwd", id="cwd-fallback"),
    ],
)
def test_brief_reads_from_the_same_root_as_snapshot(cli, tmp_path, monkeypatch, options, expected):
    cwd = tmp_path / "caller"
    repo = tmp_path / "project"
    roots = {
        "root": tmp_path / "explicit-state",
        "repo": repo / ".alloy",
        "environment": tmp_path / "environment-state",
        "cwd": cwd / ".alloy",
    }
    focus = {name: f"Resume work from {name} state" for name in roots}
    for name, root in roots.items():
        cli("manager", "focus", focus[name], "--root", str(root))
    monkeypatch.chdir(cwd)
    if expected == "cwd":
        monkeypatch.delenv("ALLOY_ROOT", raising=False)
    else:
        monkeypatch.setenv("ALLOY_ROOT", str(roots["environment"]))
    locations = {"root": roots["root"], "repo": repo}
    args = [value for option in options for value in (f"--{option}", str(locations[option]))]

    stdout = cli("manager", "brief", *args)

    assert {name for name, item in focus.items() if item in stdout} == {expected}


@pytest.mark.parametrize("agent", [None, "worker", "judge"], ids=["no-marker", "worker", "alloy-role"])
def test_hook_mode_prints_nothing_outside_the_manager_session(cli, tmp_path, monkeypatch, agent):
    options = ("--root", str(tmp_path))
    cli("manager", "promise", "Send the release summary", *options)
    if agent is None:
        monkeypatch.delenv("ALLOY_AGENT", raising=False)
    else:
        monkeypatch.setenv("ALLOY_AGENT", agent)

    assert cli("manager", "brief", "--hook", *options) == ""
    assert "Send the release summary" in cli("manager", "brief", *options)


def test_hook_mode_prints_the_brief_in_the_manager_session(cli, tmp_path, monkeypatch):
    options = ("--root", str(tmp_path))
    cli("manager", "promise", "Send the release summary", *options)
    monkeypatch.setenv("ALLOY_AGENT", "manager")

    stdout = cli("manager", "brief", "--hook", *options)

    assert "Send the release summary" in stdout
    assert stdout.strip().splitlines()[-1] == FOOTER


def test_hook_mode_stays_silent_in_a_subagent_of_the_manager(cli, tmp_path, monkeypatch):
    # Subagents share the manager's environment; Claude Code tells them apart
    # by `agent_id` in the hook input.
    options = ("--root", str(tmp_path))
    cli("manager", "promise", "Send the release summary", *options)
    monkeypatch.setenv("ALLOY_AGENT", "manager")
    subagent = json.dumps({"hook_event_name": "SessionStart", "source": "compact", "agent_id": "a1b2"})
    main_session = json.dumps({"hook_event_name": "SessionStart", "source": "compact"})

    assert cli("manager", "brief", "--hook", *options, stdin=subagent) == ""
    assert "Send the release summary" in cli("manager", "brief", "--hook", *options, stdin=main_session)
    assert "Send the release summary" in cli("manager", "brief", "--hook", *options, stdin="not json")
