"""alloy-cgf.7 (plan P1.1): the memory review sees the whole store.

Behind ``memory.review_batching``: whole entries go to the reviewer in
byte-budgeted batches, per-entry coverage (``alloy:meta:review-coverage``)
lets a review re-send only entries changed since their last review, the
embeddings of entries not re-sent are preserved, and token-Jaccard
near-duplicate clusters reach the reviewer as advisory input only.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from alloy.config import MemorySpec
from alloy.models import (
    EMBED_KEY,
    LAST_REVIEW_KEY,
    REVIEW_ATTEMPT_KEY,
    ProjectMemory,
    ReviewVerdicts,
    plan_review_apply,
    with_provenance,
)

TODAY = date(2026, 11, 28)
RUN_ID = "run-batch-1"
BEAD_ID = "alloy-cgf.7"
COVERAGE_KEY = "alloy:meta:review-coverage"


class FakeReviewer:
    """Stands in for ``classify``: answers each call from a script entry
    (a list of verdict dicts, or None for a failed call) and records the
    prompts it was given."""

    def __init__(self, script):
        self.script = list(script)
        self.prompts: list[str] = []

    async def __call__(self, ctx, role, spec, prompt, *, model_cls, default):
        self.prompts.append(prompt)
        entry = self.script.pop(0) if self.script else None
        if callable(entry):
            entry = entry(prompt)
        if entry is None:
            default.reason = "reviewer crashed"
            return default
        return ReviewVerdicts.model_validate({"verdicts": entry})


def keep_all(prompt: str) -> list[dict[str, str]]:
    """Keep every key whose heading appears in the batch prompt."""
    keys = [line[4:] for line in prompt.splitlines() if line.startswith("### ")]
    return [{"action": "keep", "key": key, "reason": "fine"} for key in keys]


def _ctx(tmp_path: Path, *, batching: bool = True, quarantine: bool = False):
    spec = MemorySpec(review_batching=batching, quarantine=quarantine)
    return SimpleNamespace(
        recipe=SimpleNamespace(memory=spec, role=lambda name: None),
        worktree=SimpleNamespace(path=tmp_path),
    )


def _memory(memories: dict[str, str], *, quarantine: bool = False) -> ProjectMemory:
    return ProjectMemory.from_raw(memories, MemorySpec(quarantine=quarantine))


async def _review(monkeypatch, tmp_path, memories, script, *, batching=True, budget=None):
    from alloy.recipes import tdd_loop

    reviewer = FakeReviewer(script)
    monkeypatch.setattr(tdd_loop, "classify", reviewer)
    if budget is not None:
        import alloy.memory_review as memory_review

        monkeypatch.setattr(memory_review, "REVIEW_BATCH_BYTES", budget)
    plan = await tdd_loop.review_memory(_ctx(tmp_path, batching=batching), _memory(memories), today=TODAY)
    return plan, reviewer


def _apply(plan, *, quarantine: bool = False):
    return plan_review_apply(plan, run_id=RUN_ID, bead_id=BEAD_ID, today=TODAY, quarantine=quarantine)


def _coverage_written(apply) -> dict[str, dict]:
    payload = json.loads(dict(apply.remembers)[COVERAGE_KEY])
    assert payload["v"] == 1
    return payload["entries"]


def _store_after(memories: dict[str, str], apply) -> dict[str, str]:
    """The bd memory store after ``apply`` is executed against ``memories``."""
    after = dict(memories)
    for key in apply.forgets:
        after.pop(key, None)
    after.update(dict(apply.remembers))
    return after


def _many(count: int, size: int = 300) -> dict[str, str]:
    return {f"rule-{n:02d}": f"rule {n} " + "w" * size for n in range(count)}


# -- legacy path is unchanged ------------------------------------------------


async def test_review_batching_off_sends_the_legacy_prompt_once(monkeypatch, tmp_path):
    from alloy.models import ReviewPlan, memory_hygiene
    from alloy.recipes.role_prompts import memory_review_prompt, repo_tree_summary

    memories = _many(80)
    plan, reviewer = await _review(monkeypatch, tmp_path, memories, [keep_all], batching=False)

    memory = _memory(memories)
    expected = memory_review_prompt(
        memory,
        ReviewPlan(items=memory_hygiene(memory, MemorySpec().ttl_days, TODAY)),
        embedded_block="",
        tree_summary=repo_tree_summary(tmp_path),
    )
    assert reviewer.prompts == [expected]
    assert plan.coverage is None
    assert "batches" not in plan.model_dump(exclude_none=True)
    assert "duplicates" not in plan.model_dump(exclude_none=True)
    assert COVERAGE_KEY not in dict(_apply(plan).remembers)


# -- byte-budgeted batches of whole entries ----------------------------------


def test_pack_batches_keeps_entries_whole_within_the_budget():
    from alloy.memory_review import pack_batches

    rows = [(f"k{n}", "x" * 100) for n in range(10)]
    batches = pack_batches(rows, budget=350)

    assert [key for batch in batches for key in batch] == [key for key, _ in rows]
    for batch in batches:
        assert sum(101 for _ in batch) <= 350
    assert len(batches) == 4


def test_pack_batches_puts_an_oversized_entry_alone():
    from alloy.memory_review import pack_batches

    rows = [("a", "x" * 50), ("huge", "y" * 1000), ("b", "z" * 50)]

    assert pack_batches(rows, budget=200) == [["a"], ["huge"], ["b"]]


async def test_batched_review_sends_every_entry_whole_across_batches(monkeypatch, tmp_path):
    memories = _many(80)
    plan, reviewer = await _review(monkeypatch, tmp_path, memories, [keep_all] * 20, budget=8000)

    assert len(reviewer.prompts) > 1
    assert plan.batches == len(reviewer.prompts)
    for key, body in memories.items():
        holding = [prompt for prompt in reviewer.prompts if f"### {key}\n" in prompt]
        assert len(holding) == 1, key
        assert body in holding[0]
    for prompt in reviewer.prompts:
        assert "elided" not in prompt
    assert plan.completed


async def test_oversized_entry_gets_its_own_batch_and_crowds_nothing_out(monkeypatch, tmp_path):
    memories = {
        "aaa-huge": "x" * 20000,
        "conv": "repo uses pathlib",
        "style": "prefer snake_case",
        "zzz-huge": "y" * 20000,
    }
    plan, reviewer = await _review(monkeypatch, tmp_path, memories, [keep_all] * 5, budget=8000)

    huge_prompts = [p for p in reviewer.prompts if "### aaa-huge" in p]
    assert len(huge_prompts) == 1
    assert "x" * 20000 in huge_prompts[0]
    assert "### conv" not in huge_prompts[0]
    assert any("### conv" in p and "### style" in p for p in reviewer.prompts)
    assert plan.completed
    assert plan.unreviewed is None


async def test_verdicts_for_keys_outside_the_batch_are_ignored(monkeypatch, tmp_path):
    memories = _many(40)
    first_keys: list[str] = []

    def first(prompt):
        keys = keep_all(prompt)
        first_keys.extend(item["key"] for item in keys)
        return keys + [{"action": "forget", "key": "rule-39", "reason": "not in this batch"}]

    plan, reviewer = await _review(monkeypatch, tmp_path, memories, [first, None, None, None, None], budget=6000)

    assert "rule-39" not in first_keys
    assert "rule-39" not in {item.key for item in plan.items}
    assert "rule-39" in (plan.unreviewed or [])


# -- missing verdicts and failed batches -------------------------------------


async def test_missing_verdict_in_a_batch_is_an_incomplete_review(monkeypatch, tmp_path):
    memories = {"conv": "repo uses pathlib", "style": "prefer snake_case", EMBED_KEY: json.dumps(["conv"])}
    plan, _ = await _review(
        monkeypatch, tmp_path, memories, [[{"action": "embed", "key": "conv", "reason": "durable"}]]
    )

    assert not plan.completed
    assert plan.unreviewed == ["style"]
    apply = _apply(plan)
    written = dict(apply.remembers)
    assert EMBED_KEY not in written
    assert LAST_REVIEW_KEY not in written
    coverage = _coverage_written(apply)
    assert coverage["conv"]["action"] == "embed"
    assert "style" not in coverage


async def test_final_batch_failure_keeps_earlier_verdicts_and_the_embed_set(monkeypatch, tmp_path):
    memories = {**_many(40), EMBED_KEY: json.dumps(["rule-39"]), LAST_REVIEW_KEY: "2026-11-01"}
    plan, reviewer = await _review(monkeypatch, tmp_path, memories, [keep_all] * 3 + [None], budget=6000)

    assert len(reviewer.prompts) == 4
    assert not plan.completed
    assert not plan.reviewer_ok
    assert plan.reviewer_reason == "reviewer crashed"
    last_batch = [line[4:] for line in reviewer.prompts[-1].splitlines() if line.startswith("### ")]
    assert plan.unreviewed == sorted(last_batch)
    reviewed = {item.key for item in plan.items if item.source == "reviewer"}
    assert reviewed == set(_many(40)) - set(last_batch)

    apply = _apply(plan)
    written = dict(apply.remembers)
    assert EMBED_KEY not in written
    assert LAST_REVIEW_KEY not in written
    assert json.loads(written[REVIEW_ATTEMPT_KEY])["completed"] is False
    assert set(_coverage_written(apply)) == reviewed


async def test_retry_after_a_failed_batch_resends_only_the_unreviewed(monkeypatch, tmp_path):
    memories = _many(40)
    plan, _ = await _review(monkeypatch, tmp_path, memories, [keep_all] * 3 + [None], budget=6000)
    after = _store_after(memories, _apply(plan))

    retry, reviewer = await _review(monkeypatch, tmp_path, after, [keep_all] * 4, budget=6000)

    sent = {line[4:] for prompt in reviewer.prompts for line in prompt.splitlines() if line.startswith("### ")}
    assert sent == set(plan.unreviewed or [])
    assert retry.completed


# -- coverage: only changed entries are re-sent ------------------------------


def _reviewed_store(memories: dict[str, str], verdicts: list[dict[str, str]]):
    """``memories`` after one completed batched review that gave ``verdicts``."""
    from alloy.memory_review import review_coverage_after

    memory = _memory(memories)
    from alloy.models import merge_review_plan

    plan = merge_review_plan([], ReviewVerdicts.model_validate({"verdicts": verdicts}), set(memory.entries))
    plan.coverage = review_coverage_after(memory, plan, {}, reviewed=set(memory.entries), today=TODAY)
    return _store_after(memories, _apply(plan))


async def test_unchanged_entries_are_not_resent_and_keep_their_embedding(monkeypatch, tmp_path):
    memories = {"conv": "repo uses pathlib", "style": "prefer snake_case", "extra": "use uv"}
    store = _reviewed_store(
        memories,
        [
            {"action": "embed", "key": "conv", "reason": "durable"},
            {"action": "keep", "key": "style", "reason": "fine"},
            {"action": "keep", "key": "extra", "reason": "fine"},
        ],
    )
    assert json.loads(store[EMBED_KEY]) == ["conv"]
    store["style"] = "prefer snake_case names everywhere"

    plan, reviewer = await _review(monkeypatch, tmp_path, store, [keep_all])

    assert len(reviewer.prompts) == 1
    assert "### style\n" in reviewer.prompts[0]
    assert "### conv\n" not in reviewer.prompts[0]
    assert "### extra\n" not in reviewer.prompts[0]
    assert plan.carried == ["conv", "extra"]
    assert plan.completed
    apply = _apply(plan)
    assert apply.embed_keys == ["conv"]
    assert set(_coverage_written(apply)) == {"conv", "style", "extra"}


async def test_nothing_changed_completes_without_calling_the_reviewer(monkeypatch, tmp_path):
    memories = {"conv": "repo uses pathlib", "style": "prefer snake_case"}
    store = _reviewed_store(
        memories,
        [
            {"action": "embed", "key": "conv", "reason": "durable"},
            {"action": "embed", "key": "style", "reason": "durable"},
        ],
    )

    plan, reviewer = await _review(monkeypatch, tmp_path, store, [])

    assert reviewer.prompts == []
    assert plan.completed
    assert plan.batches == 0
    apply = _apply(plan)
    assert apply.embed_keys == ["conv", "style"]
    assert dict(apply.remembers)[LAST_REVIEW_KEY] == TODAY.isoformat()


async def test_a_new_contradiction_flag_resends_its_subject(monkeypatch, tmp_path):
    memories = {"conv": "repo uses pathlib"}
    store = _reviewed_store(memories, [{"action": "keep", "key": "conv", "reason": "fine"}])
    store["alloy:review:contradiction:conv"] = "run x saw os.path"

    _, reviewer = await _review(monkeypatch, tmp_path, store, [keep_all])

    assert len(reviewer.prompts) == 1
    assert "### conv\n" in reviewer.prompts[0]


async def test_forgotten_entries_leave_coverage_and_updates_record_the_new_body(monkeypatch, tmp_path):
    lesson = with_provenance("old wording", RUN_ID, BEAD_ID, TODAY)
    memories = {"alloy:lesson:a": lesson, "alloy:lesson:b": with_provenance("b body", RUN_ID, BEAD_ID, TODAY)}
    plan, _ = await _review(
        monkeypatch,
        tmp_path,
        memories,
        [
            [
                {"action": "update", "key": "alloy:lesson:a", "reason": "clearer", "new_content": "new wording"},
                {"action": "forget", "key": "alloy:lesson:b", "reason": "stale"},
            ]
        ],
    )
    store = _store_after(memories, _apply(plan))
    assert set(_coverage_written(_apply(plan))) == {"alloy:lesson:a"}

    _, reviewer = await _review(monkeypatch, tmp_path, store, [])

    assert reviewer.prompts == []


async def test_coverage_key_is_never_sent_rendered_or_forgotten(monkeypatch, tmp_path):
    from alloy.memory_embed import render_embed_block

    memories = {"conv": "repo uses pathlib"}
    store = _reviewed_store(memories, [{"action": "keep", "key": "conv", "reason": "fine"}])
    store["conv"] = "repo uses pathlib everywhere"
    store[EMBED_KEY] = json.dumps(["conv", COVERAGE_KEY])

    plan, reviewer = await _review(
        monkeypatch,
        tmp_path,
        store,
        [[{"action": "keep", "key": "conv", "reason": "ok"}, {"action": "forget", "key": COVERAGE_KEY, "reason": "x"}]],
    )

    assert COVERAGE_KEY not in reviewer.prompts[0]
    assert COVERAGE_KEY not in {item.key for item in plan.items}
    assert COVERAGE_KEY not in _apply(plan).forgets
    assert COVERAGE_KEY not in render_embed_block(_memory(store), MemorySpec())
    assert COVERAGE_KEY not in _memory(store).render()


# -- advisory near-duplicates ------------------------------------------------

NEAR_A = "run the targeted pytest file before the full suite and read the failure output carefully"
NEAR_B = "run the targeted pytest file before the full suite and read the failure output very carefully"


def test_near_duplicate_clusters_use_token_jaccard():
    from alloy.memory_review import near_duplicate_clusters

    clusters = near_duplicate_clusters(
        {"alloy:lesson:a": NEAR_A, "alloy:lesson:b": NEAR_B, "conv": "repo uses pathlib for every path"}
    )

    assert clusters == [["alloy:lesson:a", "alloy:lesson:b"]]


def _near_duplicate_store() -> dict[str, str]:
    return {
        "alloy:lesson:a": with_provenance(NEAR_A, RUN_ID, BEAD_ID, TODAY),
        "alloy:lesson:b": with_provenance(NEAR_B, RUN_ID, BEAD_ID, TODAY),
        "conv": "repo uses pathlib",
    }


async def test_near_duplicates_are_advisory_input_to_the_reviewer(monkeypatch, tmp_path):
    plan, reviewer = await _review(monkeypatch, tmp_path, _near_duplicate_store(), [keep_all])

    assert plan.duplicates == [["alloy:lesson:a", "alloy:lesson:b"]]
    prompt = reviewer.prompts[0]
    assert "near-duplicates (advisory" in prompt
    assert "- alloy:lesson:a, alloy:lesson:b" in prompt
    assert _apply(plan).forgets == []


@pytest.mark.parametrize("script", [[None], [[]]], ids=["failed", "no-verdicts"])
async def test_near_duplicates_are_never_forgotten_automatically(monkeypatch, tmp_path, script):
    plan, _ = await _review(monkeypatch, tmp_path, _near_duplicate_store(), script)

    assert plan.duplicates == [["alloy:lesson:a", "alloy:lesson:b"]]
    assert all(item.action != "forget" for item in plan.items)
    assert _apply(plan).forgets == []
