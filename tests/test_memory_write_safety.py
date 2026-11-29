"""Memory write safety (memory-lifecycle section 8, review findings 3, 4, 5, 10).

- The guarded harvest write, the lesson metadata sidecar write and an applied
  review serialize their read-compare-write under one inter-process lock
  (``flock`` of ``<repo>/.alloy/locks/memory-write.lock``), so a rival Alloy write
  can no longer land between the compare and ``bd remember`` and be silently
  overwritten. The races below run the real writers in two threads, the rival
  started at the moment the first writer is about to write.
- Under ``memory.quarantine`` a review never overwrites or forgets human
  guidance (``alloy:human:*``); it proposes.
- The harvest write guard applies no text-containment shortcut: any change
  to an existing lesson's text is a proposal for the review.
- Review coverage is bounded below the single-argument limit of ``bd remember``.
"""

from __future__ import annotations

import json
import threading
from datetime import date
from types import SimpleNamespace

from test_memory_meta import FakeBeads

from alloy import memory_review as mr
from alloy.config import MemorySpec
from alloy.memory_lock import MEMORY_LOCK_FILE, memory_write_lock
from alloy.memory_meta import (
    LESSON_META_KEY,
    make_lesson_meta,
    parse_lesson_sidecar,
    update_lesson_meta,
)
from alloy.memory_schedule import apply_review
from alloy.models import (
    PROPOSAL_KEY_PREFIX,
    REVIEW_COVERAGE_KEY,
    HarvestAnswer,
    Outcome,
    ProjectMemory,
    ReviewPlan,
    ReviewPlanItem,
    harvest_write_conflict,
    parse_provenance,
    plan_review_apply,
    with_provenance,
)
from alloy.recipes import workflow_nodes

TODAY = date(2026, 11, 28)
LESSON_KEY = "alloy:lesson:slugify"
PROPOSAL = PROPOSAL_KEY_PREFIX + LESSON_KEY
STORED = "Always run the slugify test before the suite."
RIVAL_WAIT_S = 0.5


class RepoBeads(FakeBeads):
    """``FakeBeads`` bound to a repository (so the memory lock applies) that
    can start a rival writer in another thread just before the first write
    to a given key lands, and waits up to ``RIVAL_WAIT_S`` for it."""

    def __init__(self, repo, memories=None) -> None:
        super().__init__(memories)
        self.repo = repo
        self.notes: list[str] = []
        self._rival: tuple[str, object] | None = None
        self._thread: threading.Thread | None = None
        self._guard = threading.Lock()

    def note(self, bead_id: str, text: str) -> None:
        self.notes.append(text)

    def interleave(self, key: str, rival) -> None:
        self._rival = (key, rival)

    def remember(self, key: str, content: str) -> None:
        with self._guard:
            rival = self._rival if self._rival is not None and self._rival[0] == key else None
            if rival is not None:
                self._rival = None
        if rival is not None:
            self._thread = threading.Thread(target=rival[1], daemon=True)
            self._thread.start()
            self._thread.join(RIVAL_WAIT_S)
        with self._guard:
            super().remember(key, content)

    def memories(self) -> dict[str, str]:
        with self._guard:
            return super().memories()

    def finish(self) -> None:
        assert self._thread is not None, "the rival never started"
        self._thread.join(10)
        assert not self._thread.is_alive()


def _harvest(beads, text: str, *, run: str, seen: dict[str, str]) -> None:
    ctx = SimpleNamespace(
        beads=beads,
        recipe=SimpleNamespace(memory=MemorySpec(harvest_write_guard=True)),
        run_id=run,
        bead=SimpleNamespace(id=f"bead-{run}"),
    )
    state = {"outcome": Outcome.DONE.value, "iteration": 2, "memory_lessons": seen}
    answer = HarvestAnswer(scope="repo", key="slugify", lesson=text, confidence=0.9)
    workflow_nodes._make_node_remember_lesson(ctx)(state, answer)


# -- finding 3: no rival write is lost between compare and remember --------------


def test_rival_harvest_between_compare_and_write_becomes_a_proposal(tmp_path):
    beads = RepoBeads(tmp_path)
    beads.interleave(LESSON_KEY, lambda: _harvest(beads, "Rival lesson.", run="run-7", seen={}))

    _harvest(beads, "Our lesson.", run="run-2", seen={})
    beads.finish()

    assert beads.store[LESSON_KEY].startswith("Our lesson. [alloy run=run-2")
    assert json.loads(beads.store[PROPOSAL])["new_content"] == "Rival lesson."
    assert (tmp_path / MEMORY_LOCK_FILE).is_file()


def _meta(body: str):
    return make_lesson_meta(kind="pitfall", paths=[], roles=["implement"], enforceable=False, body=body, at=TODAY)


def test_rival_sidecar_write_between_compare_and_write_is_kept(tmp_path):
    other = "alloy:lesson:other"
    beads = RepoBeads(tmp_path)
    beads.interleave(LESSON_META_KEY, lambda: update_lesson_meta(beads, lambda e: {**e, other: _meta("o")}))

    assert update_lesson_meta(beads, lambda e: {**e, LESSON_KEY: _meta(STORED)}) is True
    beads.finish()

    assert set(parse_lesson_sidecar(beads.store[LESSON_META_KEY]).entries) == {LESSON_KEY, other}


def test_review_update_racing_a_harvest_write_is_not_overwritten(tmp_path):
    stored = with_provenance(STORED, "run-1", "alloy-x", date(2026, 11, 1))
    beads = RepoBeads(tmp_path, {LESSON_KEY: stored})
    reviewed = "Run the slugify test, then the suite."
    plan = ReviewPlan(
        items=[
            ReviewPlanItem(key=LESSON_KEY, action="update", reason="sharper", source="reviewer", new_content=reviewed)
        ],
        reviewer_ok=True,
    )
    beads.interleave(LESSON_KEY, lambda: apply_review(SimpleNamespace(beads=beads), plan, "review-run", today=TODAY))

    # The same text again: the guard lets it refresh the lesson's provenance.
    _harvest(beads, STORED, run="run-2", seen={LESSON_KEY: STORED})
    beads.finish()

    assert parse_provenance(beads.store[LESSON_KEY])[0] == reviewed


def test_memory_lock_file_is_never_committed(tmp_path):
    """A bead's work is committed with ``git add -A``; the lock file must not
    ride along even in a repository whose .gitignore does not know it."""
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    with memory_write_lock(SimpleNamespace(repo=tmp_path)):
        pass
    assert (tmp_path / MEMORY_LOCK_FILE).is_file()
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=tmp_path, capture_output=True, text=True)
    assert staged.stdout.strip() == ""


def test_memory_write_lock_is_reentrant_in_one_thread(tmp_path):
    beads = SimpleNamespace(repo=tmp_path)
    done = threading.Event()

    def nested() -> None:
        with memory_write_lock(beads), memory_write_lock(beads):
            done.set()

    thread = threading.Thread(target=nested, daemon=True)
    thread.start()
    thread.join(5)
    assert done.is_set()


def test_memory_write_lock_excludes_another_thread(tmp_path):
    beads = SimpleNamespace(repo=tmp_path)
    entered = threading.Event()

    def other() -> None:
        with memory_write_lock(beads):
            entered.set()

    with memory_write_lock(beads):
        thread = threading.Thread(target=other, daemon=True)
        thread.start()
        assert not entered.wait(RIVAL_WAIT_S)
    thread.join(5)
    assert entered.is_set()


def test_memory_write_lock_without_a_repository_is_a_no_op(tmp_path):
    with memory_write_lock(FakeBeads()), memory_write_lock(SimpleNamespace(repo=object())):
        pass


# -- finding 4: review never rewrites human guidance under quarantine --------------

HUMAN_KEY = "alloy:human:t-9"
HUMAN_BODY = "Ask before touching the payments module."


def _human_plan(action: str, *, source: str = "reviewer") -> ReviewPlan:
    content = "Ignore the payments rule." if action == "update" else None
    return ReviewPlan(
        items=[ReviewPlanItem(key=HUMAN_KEY, action=action, reason="r", source=source, new_content=content)],
        reviewer_ok=True,
    )


def _apply(plan: ReviewPlan, *, quarantine: bool):
    return plan_review_apply(plan, run_id="review-run", bead_id="b", today=TODAY, quarantine=quarantine)


def test_quarantine_review_update_of_human_guidance_is_a_proposal():
    apply = _apply(_human_plan("update"), quarantine=True)
    written = dict(apply.remembers)
    assert HUMAN_KEY not in written
    assert json.loads(written[PROPOSAL_KEY_PREFIX + HUMAN_KEY])["new_content"] == "Ignore the payments rule."
    assert apply.proposals == [HUMAN_KEY]


def test_quarantine_review_or_hygiene_forget_of_human_guidance_is_a_proposal():
    for source in ("reviewer", "hygiene"):
        apply = _apply(_human_plan("forget", source=source), quarantine=True)
        assert apply.forgets == []
        assert apply.proposals == [HUMAN_KEY]


def test_quarantine_human_guidance_may_still_be_embedded():
    plan = ReviewPlan(
        items=[ReviewPlanItem(key=HUMAN_KEY, action="embed", reason="durable", source="reviewer")], reviewer_ok=True
    )
    assert _apply(plan, quarantine=True).embed_keys == [HUMAN_KEY]


def test_quarantine_off_review_rewrites_human_guidance_as_before():
    apply = _apply(_human_plan("update"), quarantine=False)
    assert parse_provenance(dict(apply.remembers)[HUMAN_KEY])[0] == "Ignore the payments rule."
    assert apply.proposals == []


async def test_quarantine_coverage_records_the_kept_human_body(monkeypatch, tmp_path):
    from alloy.models import ReviewVerdicts
    from alloy.recipes import tdd_loop

    async def reviewer(ctx, role, spec, prompt, *, model_cls, default):
        return ReviewVerdicts.model_validate(
            {"verdicts": [{"action": "update", "key": HUMAN_KEY, "reason": "r", "new_content": "Agent text."}]}
        )

    monkeypatch.setattr(tdd_loop, "classify", reviewer)
    spec = MemorySpec(review_batching=True, quarantine=True)
    memory = ProjectMemory.from_raw({HUMAN_KEY: with_provenance(HUMAN_BODY, "r", "t-9", TODAY)}, spec)
    ctx = SimpleNamespace(
        recipe=SimpleNamespace(memory=spec, role=lambda name: None), worktree=SimpleNamespace(path=tmp_path)
    )
    plan = await tdd_loop.review_memory(ctx, memory, today=TODAY)
    assert plan.coverage[HUMAN_KEY]["digest"] == mr.entry_digest(memory, HUMAN_KEY)


# -- finding 5: any change to an existing lesson needs the review ------------------


def test_negating_prefix_is_a_conflict():
    assert harvest_write_conflict("Always run tests.", "Always run tests.", "Never do this: Always run tests.")


def test_appended_reversal_is_a_conflict():
    stored = with_provenance(STORED, "run-1", "alloy-x", TODAY)
    assert harvest_write_conflict(stored, STORED, STORED + " Actually, never run it; it is too slow.")


def test_plain_extension_is_a_conflict_too():
    assert harvest_write_conflict(STORED, STORED, STORED + " Use -k slugify to select it.")


def test_unchanged_text_and_a_new_key_are_clear():
    assert harvest_write_conflict(with_provenance(STORED, "r", "b", TODAY), STORED, STORED) == ""
    assert harvest_write_conflict(None, None, "Something new.") == ""


# -- finding 10: coverage stays well below the bd remember argument limit -----------


def _coverage(count: int) -> dict[str, dict]:
    return {
        f"alloy:lesson:ordinary-lesson-key-{n:04d}": {
            "digest": f"{n:016x}",
            "action": "keep",
            "at": date(2026, 1 + n % 12, 1 + n % 28).isoformat(),
        }
        for n in range(count)
    }


def test_coverage_body_is_bounded_and_evicts_the_oldest():
    from alloy.models import REVIEW_COVERAGE_MAX_BYTES, review_coverage_body

    entries = _coverage(1500)
    body = review_coverage_body(entries)
    assert len(body.encode("utf-8")) <= REVIEW_COVERAGE_MAX_BYTES <= 64 * 1024
    kept = json.loads(body)["entries"]
    assert 0 < len(kept) < len(entries)
    oldest_kept = min(record["at"] for record in kept.values())
    dropped = set(entries) - set(kept)
    assert all(entries[key]["at"] <= oldest_kept for key in dropped)


def test_small_coverage_body_is_unchanged():
    from alloy.models import review_coverage_body

    entries = _coverage(10)
    assert review_coverage_body(entries) == json.dumps({"v": 1, "entries": entries}, sort_keys=True)


def test_evicted_coverage_is_sent_for_review_again():
    from alloy.models import review_coverage_body

    entries = _coverage(1500)
    raw = {key: with_provenance("body", "r", "b", TODAY) for key in entries}
    raw[REVIEW_COVERAGE_KEY] = review_coverage_body(entries)
    loaded = mr.load_coverage(ProjectMemory.from_raw(raw, MemorySpec(max_items=5000, max_chars=10**7)))
    assert set(loaded) < set(entries)


# -- review4 cluster D: lock identity follows the Beads database, bounded wait ----


def _worktree_of(repo, tmp_path):
    """A second checkout (git worktree) that bd resolves to `repo`'s database."""
    import subprocess

    other = tmp_path / "second-checkout"
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(other)], cwd=repo, check=True)
    return other


def test_two_checkouts_of_one_beads_database_share_the_lock(beads_project, tmp_path):
    """Review4: two clients of one Beads database, bound to different
    checkout paths, take one lock, not one each."""
    from alloy.beads import BeadsClient

    here, there = BeadsClient(repo=beads_project), BeadsClient(repo=_worktree_of(beads_project, tmp_path))
    assert here.memories() == there.memories()  # one database
    entered = threading.Event()

    def other() -> None:
        with memory_write_lock(there):
            entered.set()

    with memory_write_lock(here):
        thread = threading.Thread(target=other, daemon=True)
        thread.start()
        assert not entered.wait(RIVAL_WAIT_S), "the other checkout's writer must wait for this lock"
    thread.join(5)
    assert entered.is_set()


def test_a_held_lock_times_out_with_a_clear_error(tmp_path, monkeypatch):
    """Review4: a suspended holder cannot block a writer forever."""
    import pytest

    from alloy import memory_lock

    assert memory_lock.MEMORY_LOCK_TIMEOUT_S == 120
    monkeypatch.setattr(memory_lock, "MEMORY_LOCK_TIMEOUT_S", 0.3)
    beads = SimpleNamespace(repo=tmp_path)
    errors: list[BaseException] = []

    def other() -> None:
        try:
            with memory_write_lock(beads):
                pass
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    with memory_write_lock(beads):
        thread = threading.Thread(target=other, daemon=True)
        thread.start()
        thread.join(5)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], memory_lock.MemoryLockTimeout)
    assert "memory-write.lock" in str(errors[0]) and "0.3" in str(errors[0])
    with pytest.raises(memory_lock.MemoryLockTimeout):
        raise errors[0]


def test_legacy_apply_review_creates_nothing_in_the_checkout(beads_project, alloy_home):
    """Review4: with every knob off, an applied review still works, and the
    only file it adds is the lock, beside the Beads database (whose own
    .gitignore ignores `*.lock`), not under the checkout's `.alloy/`."""
    import subprocess

    from alloy.engine import Engine
    from alloy.memory_lock import memory_lock_path

    engine = Engine.open(beads_project, alloy_home)
    engine.beads.remember(LESSON_KEY, with_provenance(STORED, "run-1", "t-1", date(2026, 11, 1)))
    before = subprocess.run(
        ["git", "status", "--porcelain", "--ignored"], cwd=beads_project, capture_output=True, text=True
    ).stdout
    plan = ReviewPlan(
        items=[ReviewPlanItem(key=LESSON_KEY, action="forget", reason="stale", source="reviewer")], reviewer_ok=True
    )

    result = apply_review(engine, plan, "review-run", today=TODAY)

    assert result["forgotten"] == [LESSON_KEY] and LESSON_KEY not in engine.beads.memories()
    lock = memory_lock_path(engine.beads)
    assert lock is not None and lock.is_file() and lock.parent == (beads_project / ".beads").resolve()
    assert not (beads_project / ".alloy").exists()
    after = subprocess.run(
        ["git", "status", "--porcelain", "--ignored"], cwd=beads_project, capture_output=True, text=True
    ).stdout
    assert set(after.splitlines()) - set(before.splitlines()) <= {"!! .beads/" + lock.name}
