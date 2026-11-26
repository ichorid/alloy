"""Manager ledger commands preserve operator entries across invocations."""

from __future__ import annotations

import json
import multiprocessing
from datetime import datetime
from time import monotonic

import pytest
from typer.testing import CliRunner

from alloy.cli import app


def _manager(*args: str):
    return CliRunner().invoke(app, ["manager", *args], catch_exceptions=False)


def _run_manager(*args: str) -> str:
    result = _manager(*args)
    assert result.exit_code == 0, result.output
    return result.stdout


@pytest.fixture
def ledger_options(tmp_path, alloy_home) -> tuple[str, ...]:
    return ("--repo", str(tmp_path), "--root", str(alloy_home))


def _open_entries(options: tuple[str, ...]) -> list[dict]:
    return json.loads(_run_manager("list", "--json", *options))


def _stored_records(value):
    """Walk ledger records without assuming a top-level file layout."""
    if isinstance(value, dict):
        if "id" in value:
            yield value
        else:
            for child in value.values():
                yield from _stored_records(child)
    elif isinstance(value, list):
        for child in value:
            yield from _stored_records(child)


def test_list_json_shows_focus_promises_and_owner_questions_with_timestamps(ledger_options):
    focus = "Review the rollout"
    promise = "Send the revised checklist"
    question = "Which deployment window works?"

    _run_manager("focus", focus, *ledger_options)
    _run_manager("promise", promise, *ledger_options)
    _run_manager("ask-owner", "release-7", question, *ledger_options)

    entries = _open_entries(ledger_options)
    assert len(entries) == 3
    by_id = {entry["id"]: entry for entry in entries}
    assert len(by_id) == 3
    assert promise in by_id["p1"].values()
    assert question in by_id["q1"].values()
    assert "release-7" in by_id["q1"].values()
    (focus_id,) = by_id.keys() - {"p1", "q1"}
    assert isinstance(focus_id, str) and focus_id
    assert focus in by_id[focus_id].values()
    for entry in entries:
        datetime.fromisoformat(entry["created_at"])


def test_done_hides_the_promise_and_preserves_its_history_and_id(ledger_options, alloy_home):
    _run_manager("promise", "Publish the release notes", *ledger_options)
    (original,) = _open_entries(ledger_options)
    assert original["id"] == "p1"

    _run_manager("done", "p1", *ledger_options)
    assert _open_entries(ledger_options) == []

    _run_manager("promise", "Collect release feedback", *ledger_options)
    (remaining,) = _open_entries(ledger_options)
    assert remaining["id"] == "p2"
    assert "Collect release feedback" in remaining.values()

    state = json.loads((alloy_home / "manager-state.json").read_text(encoding="utf-8"))
    (closed,) = (entry for entry in _stored_records(state) if entry["id"] == "p1")
    assert "Publish the release notes" in closed.values()
    assert closed["created_at"] == original["created_at"]
    assert datetime.fromisoformat(closed["closed_at"]) >= datetime.fromisoformat(closed["created_at"])


def test_done_reports_an_unknown_id(ledger_options):
    result = _manager("done", "p999", *ledger_options)

    assert result.exit_code != 0
    assert "p999" in result.stderr, result.output


def test_promise_lists_its_prerequisite_bead(ledger_options):
    _run_manager("promise", "Notify the release owner", "--after", "release-7", *ledger_options)

    (entry,) = _open_entries(ledger_options)
    assert entry["after"] == "release-7"
    assert "Notify the release owner" in entry.values()


@pytest.mark.parametrize("contents", ["{", "42"], ids=["malformed-json", "invalid-ledger"])
def test_list_reports_a_corrupt_ledger_without_a_traceback(ledger_options, alloy_home, contents):
    (alloy_home / "manager-state.json").write_text(contents, encoding="utf-8")

    result = _manager("list", "--json", *ledger_options)

    assert result.exit_code != 0
    diagnostic = result.stderr.lower()
    assert "manager-state.json" in diagnostic, result.output
    assert any(word in diagnostic for word in ("corrupt", "invalid", "malformed", "parse", "decode")), result.output
    assert "traceback" not in result.output.lower()


def test_plain_list_uses_the_selected_repos_ledger_without_initialization(tmp_path, alloy_home, monkeypatch):
    monkeypatch.delenv("ALLOY_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    repo = tmp_path / "release-project"
    repo.mkdir()
    options = ("--repo", str(repo))

    _run_manager("promise", "Announce rollout", *options)

    listing = _run_manager("list", *options)
    assert "Announce rollout" in listing
    assert "p1" in listing
    state_root = repo / ".alloy"
    assert (state_root / "manager-state.json").is_file()
    assert not (state_root / "alloy.db").exists()
    assert not (tmp_path / ".alloy" / "manager-state.json").exists()


def _write_promises(options, batch, start_together):
    for text in batch:
        start_together.wait()
        _run_manager("promise", text, *options)


def test_concurrent_promise_writers_preserve_every_entry_with_a_distinct_id(ledger_options):
    batches = [[f"Promise {worker}-{entry}" for entry in range(5)] for worker in range(4)]
    context = multiprocessing.get_context("spawn")
    start_together = context.Barrier(len(batches), timeout=15)
    workers = []
    try:
        for batch in batches:
            worker = context.Process(target=_write_promises, args=(ledger_options, batch, start_together))
            worker.start()
            workers.append(worker)
        deadline = monotonic() + 30
        for worker in workers:
            worker.join(timeout=max(0, deadline - monotonic()))
        exit_codes = [worker.exitcode for worker in workers]
        assert None not in exit_codes, "Concurrent promise commands did not finish within 30 seconds"
        assert exit_codes == [0] * len(batches), "Concurrent promise commands failed"
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.kill()
            worker.join(timeout=5)

    entries = _open_entries(ledger_options)
    assert len(entries) == 20
    assert len({entry["id"] for entry in entries}) == 20
    texts = {text for batch in batches for text in batch}
    listed_texts = set()
    for entry in entries:
        (text,) = (text for text in texts if text in entry.values())
        listed_texts.add(text)
    assert listed_texts == texts
