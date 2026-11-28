"""Harvest produces lesson metadata behind ``memory.lesson_metadata`` (alloy-cgf.9)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from test_memory_meta import FakeBeads

from alloy.config import ConfigError, MemorySpec
from alloy.memory_meta import (
    LESSON_KINDS,
    LESSON_META_KEY,
    UNKNOWN_META,
    body_version,
    lesson_metadata,
    parse_lesson_sidecar,
)
from alloy.models import HarvestAnswer, HarvestMetaAnswer, Outcome, ProjectMemory
from alloy.recipes import workflow_nodes
from alloy.recipes.role_prompts import HARVEST_STATIC, HARVEST_WRITE_GUARD_NOTE, harvest_prompt

LESSON_TEXT = "Run the targeted slugify test before the suite."


def test_lesson_metadata_switch_defaults_off_and_is_strict():
    assert MemorySpec().lesson_metadata is False
    assert MemorySpec.parse({}).lesson_metadata is False
    assert MemorySpec.parse({"lesson_metadata": True}).lesson_metadata is True
    with pytest.raises(ConfigError):
        MemorySpec.parse({"lesson_metadata": "yes"})


def test_legacy_harvest_prompt_and_schema_are_unchanged():
    legacy = harvest_prompt("evidence", existing_lessons={"alloy:lesson:a": "b"})
    assert harvest_prompt("evidence", existing_lessons={"alloy:lesson:a": "b"}, lesson_metadata=False) == legacy
    assert HARVEST_STATIC in legacy
    assert "enforceable" not in legacy
    assert list(HarvestAnswer.schema_for_agents()["properties"]) == ["scope", "key", "lesson", "confidence"]
    assert HarvestAnswer.schema_for_agents()["required"] == ["scope", "key", "lesson", "confidence"]


def test_metadata_prompt_and_schema_ask_for_the_fields():
    prompt = harvest_prompt("evidence", lesson_metadata=True)
    for word in ("kind", "paths", "roles", "enforceable"):
        assert word in prompt
    schema = HarvestMetaAnswer.schema_for_agents()
    assert list(schema["properties"])[0] == "scope"
    assert schema["properties"]["kind"]["enum"] == list(LESSON_KINDS)
    assert {"kind", "paths", "roles", "enforceable"} <= set(schema["required"])


def test_meta_answer_tolerates_malformed_fields():
    answer = HarvestMetaAnswer.model_validate(
        {"scope": "repo", "key": "k", "lesson": "x", "confidence": 0.9, "kind": 5, "paths": "src", "roles": None}
    )
    assert answer.scope == "repo"


def _ctx(beads: FakeBeads, *, lesson_metadata: bool):
    return SimpleNamespace(
        beads=beads,
        recipe=SimpleNamespace(memory=MemorySpec(lesson_metadata=lesson_metadata)),
        run_id="run-1",
        bead=SimpleNamespace(id="alloy-x"),
    )


class NoteBeads(FakeBeads):
    def note(self, bead_id: str, text: str) -> None:
        pass


def _state():
    return {"outcome": Outcome.DONE.value, "iteration": 2}


def _answer(**meta):
    return HarvestMetaAnswer(scope="repo", key="slugify", lesson=LESSON_TEXT, confidence=0.9, **meta)


def test_harvest_writes_validated_metadata_after_the_lesson():
    beads = NoteBeads()
    remember = workflow_nodes._make_node_remember_lesson(_ctx(beads, lesson_metadata=True))
    remember(
        _state(),
        _answer(
            kind="pitfall", paths=["src/alloy/*.py", "/etc/x", "../y"], roles=["implement", "bogus"], enforceable=True
        ),
    )
    assert [key for _, key, _ in beads.writes] == ["alloy:lesson:slugify", LESSON_META_KEY]
    meta = lesson_metadata(ProjectMemory.from_raw(beads.store, MemorySpec()))["alloy:lesson:slugify"]
    assert (meta.kind, meta.paths, meta.roles, meta.enforceable) == (
        "pitfall",
        ("src/alloy/*.py",),
        ("implement",),
        True,
    )
    assert meta.body_version == body_version(LESSON_TEXT)


def test_harvest_invalid_kind_is_stored_as_unknown():
    beads = NoteBeads()
    remember = workflow_nodes._make_node_remember_lesson(_ctx(beads, lesson_metadata=True))
    remember(_state(), _answer(kind="rumour", paths=None, roles=None, enforceable="yes"))
    entry = parse_lesson_sidecar(beads.store[LESSON_META_KEY]).entries["alloy:lesson:slugify"]
    assert (entry.kind, entry.paths, entry.roles, entry.enforceable) == ("unknown", (), (), False)


def test_harvest_with_switch_off_writes_only_the_lesson():
    beads = NoteBeads()
    remember = workflow_nodes._make_node_remember_lesson(_ctx(beads, lesson_metadata=False))
    remember(_state(), _answer(kind="pitfall"))
    assert [key for _, key, _ in beads.writes] == ["alloy:lesson:slugify"]


def test_failed_sidecar_write_keeps_the_lesson_and_reads_unknown():
    class FailingSidecar(NoteBeads):
        def remember(self, key, content):
            if key == LESSON_META_KEY:
                raise RuntimeError("bd down")
            super().remember(key, content)

    beads = FailingSidecar()
    remember = workflow_nodes._make_node_remember_lesson(_ctx(beads, lesson_metadata=True))
    remember(_state(), _answer(kind="pitfall"))
    assert "alloy:lesson:slugify" in beads.store
    memory = ProjectMemory.from_raw(beads.store, MemorySpec())
    assert lesson_metadata(memory) == {"alloy:lesson:slugify": UNKNOWN_META}


@pytest.mark.parametrize("enabled", [False, True])
def test_harvest_node_asks_for_metadata_only_when_switched_on(monkeypatch, enabled):
    seen = {}

    async def fake_classify(ctx, role, spec, prompt, *, model_cls, default, iteration=0):
        seen["model_cls"] = model_cls
        seen["prompt"] = prompt
        return default

    monkeypatch.setattr(workflow_nodes, "classify", fake_classify)
    monkeypatch.setattr(workflow_nodes, "_evidence_packet", lambda state, ctx, diff: "evidence")
    ctx = SimpleNamespace(
        recipe=SimpleNamespace(memory=MemorySpec(lesson_metadata=enabled), role=lambda name: None),
        diff=lambda: "",
    )
    node = workflow_nodes._make_node_harvest(ctx, lambda state, answer: None)
    asyncio.run(node({"iteration": 2}))
    assert seen["model_cls"] is (HarvestMetaAnswer if enabled else HarvestAnswer)
    assert ("enforceable" in seen["prompt"]) is enabled


# -- harvest write guard (alloy-cgf.8, plan P1.2, ``memory.harvest_write_guard``) --

LESSON_KEY = "alloy:lesson:slugify"
STORED = "Always run the slugify test before the suite."
PROPOSAL = "alloy:review:proposal:" + LESSON_KEY


def _guard_ctx(beads: FakeBeads, *, guard: bool = True, lesson_metadata: bool = False):
    return SimpleNamespace(
        beads=beads,
        recipe=SimpleNamespace(memory=MemorySpec(harvest_write_guard=guard, lesson_metadata=lesson_metadata)),
        run_id="run-2",
        bead=SimpleNamespace(id="alloy-y"),
    )


def _stored(body: str = STORED, run: str = "run-1") -> str:
    return f"{body} [alloy run={run} bead=alloy-x at=2026-11-01]"


def _seen_state(seen: dict[str, str] | None = None):
    return {
        "outcome": Outcome.DONE.value,
        "iteration": 2,
        "memory_lessons": {LESSON_KEY: STORED} if seen is None else seen,
    }


def _lesson(text: str, key: str = "slugify", cls=HarvestAnswer, **extra):
    return cls(scope="repo", key=key, lesson=text, confidence=0.9, **extra)


def _harvest(beads, state, answer, **ctx):
    workflow_nodes._make_node_remember_lesson(_guard_ctx(beads, **ctx))(state, answer)


def _proposal(beads) -> dict:
    return json.loads(beads.store[PROPOSAL])


def test_harvest_write_guard_switch_defaults_off_and_is_strict():
    assert MemorySpec().harvest_write_guard is False
    assert MemorySpec.parse({"harvest_write_guard": True}).harvest_write_guard is True
    with pytest.raises(ConfigError):
        MemorySpec.parse({"harvest_write_guard": 1})


def test_guard_off_overwrites_an_existing_lesson_as_before():
    beads = NoteBeads({LESSON_KEY: _stored()})
    _harvest(beads, _seen_state({}), _lesson("Never run the slugify test."), guard=False)
    assert beads.store[LESSON_KEY].startswith("Never run the slugify test. [alloy run=run-2")
    assert PROPOSAL not in beads.store


def test_negation_change_becomes_a_proposal():
    beads = NoteBeads({LESSON_KEY: _stored()})
    new = "Never run the slugify test before the suite."
    _harvest(beads, _seen_state(), _lesson(new))
    assert beads.store[LESSON_KEY] == _stored()
    proposal = _proposal(beads)
    assert proposal["action"] == "update"
    assert proposal["new_content"] == new
    assert proposal["source"] == "harvest"
    assert (proposal["run"], proposal["bead"]) == ("run-2", "alloy-y")
    assert proposal["reason"]


def test_extension_of_the_seen_body_is_written():
    beads = NoteBeads({LESSON_KEY: _stored()})
    new = STORED + " Use -k slugify to select it."
    _harvest(beads, _seen_state(), _lesson(new))
    assert beads.store[LESSON_KEY].startswith(new + " [alloy run=run-2 bead=alloy-y")
    assert PROPOSAL not in beads.store


def test_unrelated_overlap_with_another_key_is_a_new_lesson():
    beads = NoteBeads({LESSON_KEY: _stored()})
    new = "Always run the slugify cache test before the suite."
    _harvest(beads, _seen_state(), _lesson(new, key="slugify_cache"))
    assert beads.store["alloy:lesson:slugify_cache"].startswith(new + " [alloy run=run-2")
    assert beads.store[LESSON_KEY] == _stored()
    assert not any(key.startswith("alloy:review:proposal:") for key in beads.store)


def test_overlapping_rewording_of_the_same_key_is_not_waived():
    beads = NoteBeads({LESSON_KEY: _stored()})
    new = "Always run the slugify test before the full suite."
    _harvest(beads, _seen_state(), _lesson(new))
    assert beads.store[LESSON_KEY] == _stored()
    assert _proposal(beads)["new_content"] == new


@pytest.mark.parametrize(
    "seen",
    [{}, {LESSON_KEY: "(quarantined: url)"}],
    ids=["omitted", "quarantined"],
)
def test_omitted_target_body_becomes_a_proposal(seen):
    beads = NoteBeads({LESSON_KEY: _stored()})
    new = STORED + " Also lint."
    _harvest(beads, _seen_state(seen), _lesson(new))
    assert beads.store[LESSON_KEY] == _stored()
    assert _proposal(beads)["new_content"] == new


def test_concurrent_update_since_run_start_becomes_a_proposal():
    beads = NoteBeads({LESSON_KEY: _stored("Run the slugify test first. Then lint.", run="run-9")})
    new = STORED + " Also lint."
    _harvest(beads, _seen_state(), _lesson(new))
    assert beads.store[LESSON_KEY] == _stored("Run the slugify test first. Then lint.", run="run-9")
    assert _proposal(beads)["new_content"] == new


def test_lesson_created_since_run_start_becomes_a_proposal():
    beads = NoteBeads({LESSON_KEY: _stored()})
    _harvest(beads, _seen_state({}), _lesson("Something new."))
    assert beads.store[LESSON_KEY] == _stored()
    assert _proposal(beads)["new_content"] == "Something new."


def test_lesson_forgotten_since_run_start_becomes_a_proposal():
    beads = NoteBeads({})
    new = STORED + " Also lint."
    _harvest(beads, _seen_state(), _lesson(new))
    assert LESSON_KEY not in beads.store
    assert _proposal(beads)["new_content"] == new


def test_new_key_is_written_with_the_guard_on():
    beads = NoteBeads({})
    _harvest(beads, _seen_state({}), _lesson("Something new."))
    assert beads.store[LESSON_KEY].startswith("Something new. [alloy run=run-2")
    assert PROPOSAL not in beads.store


def test_lost_race_at_write_time_becomes_a_proposal():
    rival = _stored("A rival run's lesson.", run="run-7")

    class RacingBeads(NoteBeads):
        def remember(self, key, content):
            super().remember(key, content)
            if key == LESSON_KEY:
                self.store[key] = rival

    beads = RacingBeads({LESSON_KEY: _stored()})
    new = STORED + " Also lint."
    _harvest(beads, _seen_state(), _lesson(new))
    assert beads.store[LESSON_KEY] == rival
    assert _proposal(beads)["new_content"] == new


def test_proposed_lesson_records_no_metadata():
    beads = NoteBeads({LESSON_KEY: _stored()})
    answer = _lesson("Never run it.", cls=HarvestMetaAnswer, kind="pitfall", paths=[], roles=[], enforceable=False)
    _harvest(beads, _seen_state(), answer, lesson_metadata=True)
    assert LESSON_META_KEY not in beads.store
    assert PROPOSAL in beads.store


def test_guard_prompt_line_only_when_switched_on():
    legacy = harvest_prompt("evidence", existing_lessons={"alloy:lesson:a": "b"})
    assert harvest_prompt("evidence", existing_lessons={"alloy:lesson:a": "b"}, write_guard=False) == legacy
    guarded = harvest_prompt("evidence", existing_lessons={"alloy:lesson:a": "b"}, write_guard=True)
    assert HARVEST_WRITE_GUARD_NOTE in guarded
    assert HARVEST_WRITE_GUARD_NOTE not in legacy
    both = harvest_prompt("evidence", lesson_metadata=True, write_guard=True)
    assert HARVEST_WRITE_GUARD_NOTE in both and "enforceable" in both


@pytest.mark.parametrize("enabled", [False, True])
def test_harvest_node_passes_the_guard_to_the_prompt(monkeypatch, enabled):
    seen = {}

    async def fake_classify(ctx, role, spec, prompt, *, model_cls, default, iteration=0):
        seen["prompt"] = prompt
        return default

    monkeypatch.setattr(workflow_nodes, "classify", fake_classify)
    monkeypatch.setattr(workflow_nodes, "_evidence_packet", lambda state, ctx, diff: "evidence")
    ctx = SimpleNamespace(
        recipe=SimpleNamespace(memory=MemorySpec(harvest_write_guard=enabled), role=lambda name: None),
        diff=lambda: "",
    )
    node = workflow_nodes._make_node_harvest(ctx, lambda state, answer: None)
    asyncio.run(node({"iteration": 2}))
    assert (HARVEST_WRITE_GUARD_NOTE in seen["prompt"]) is enabled
