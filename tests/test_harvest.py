"""Harvest produces lesson metadata behind ``memory.lesson_metadata`` (alloy-cgf.9)."""

from __future__ import annotations

import asyncio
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
from alloy.recipes.role_prompts import HARVEST_STATIC, harvest_prompt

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
