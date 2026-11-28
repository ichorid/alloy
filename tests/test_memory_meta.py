"""Lesson metadata sidecar ``alloy:meta:lessons`` (memory-lifecycle P2.1, alloy-cgf.9)."""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest

from alloy.config import MemorySpec
from alloy.memory_meta import (
    LESSON_META_KEY,
    LESSON_META_MAX_BYTES,
    LESSON_META_VERSION,
    UNKNOWN_META,
    LessonMeta,
    body_version,
    lesson_metadata,
    make_lesson_meta,
    parse_lesson_sidecar,
    render_lesson_sidecar,
    update_lesson_meta,
    validate_globs,
    validate_kind,
    validate_roles,
)
from alloy.memory_schedule import apply_review
from alloy.models import (
    ProjectMemory,
    ReviewPlan,
    ReviewPlanItem,
    ReviewVerdict,
    ReviewVerdicts,
    generated_memory,
    memory_hygiene,
    memory_inventory,
    merge_review_plan,
    plan_review_apply,
    with_provenance,
)
from alloy.recipes.role_prompts import memory_review_prompt

TODAY = date(2026, 11, 28)
LESSON = "alloy:lesson:slugify"
BODY = "Verify slugify with targeted tests first."


class FakeBeads:
    """In-memory ``bd memories`` / ``bd remember`` / ``bd forget``."""

    def __init__(self, memories: dict[str, str] | None = None) -> None:
        self.store: dict[str, str] = dict(memories or {})
        self.writes: list[tuple[str, str, str | None]] = []
        self.reads = 0
        self.on_read = None

    def memories(self) -> dict[str, str]:
        self.reads += 1
        if self.on_read is not None:
            self.on_read(self)
        return dict(self.store)

    def remember(self, key: str, content: str) -> None:
        self.writes.append(("remember", key, content))
        self.store[key] = content

    def forget(self, key: str) -> None:
        self.writes.append(("forget", key, None))
        self.store.pop(key, None)


def _meta(kind="pitfall", paths=("src/alloy/*.py",), roles=("implement",), enforceable=True, body=BODY, at=TODAY):
    return make_lesson_meta(kind=kind, paths=list(paths), roles=list(roles), enforceable=enforceable, body=body, at=at)


# -- validation ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("pitfall", "pitfall"),
        (" Convention ", "convention"),
        ("process", "process"),
        ("bogus", "unknown"),
        (None, "unknown"),
        (3, "unknown"),
        ("", "unknown"),
    ],
)
def test_kind_is_an_enum_and_anything_else_reads_unknown(raw, expected):
    assert validate_kind(raw) == expected


def test_roles_keep_known_worker_roles_only_sorted_and_deduplicated():
    assert validate_roles(["implement", "Judge", "implement", "acceptance", "harvest", "nope", 5]) == (
        "implement",
        "judge",
    )
    assert validate_roles("implement") == ()
    assert validate_roles(None) == ()


def test_glob_validation_drops_unsafe_and_oversized_patterns():
    raw = [
        "src/alloy/**/*.py",
        "./tests/test_*.py",
        "/etc/passwd",
        "../outside/*.py",
        "src/../../x",
        "a" * 201,
        "src/\nnewline",
        "src/has space.py",
        "",
        7,
        "src/alloy/**/*.py",
    ]
    assert validate_globs(raw) == ("src/alloy/**/*.py", "tests/test_*.py")


def test_glob_list_is_capped():
    globs = [f"src/m{i}/*.py" for i in range(20)]
    assert len(validate_globs(globs)) == 8
    assert validate_globs("src/*.py") == ()


def test_enforceable_must_be_a_real_boolean():
    assert _meta(enforceable=True).enforceable is True
    assert _meta(enforceable="true").enforceable is False
    assert _meta(enforceable=1).enforceable is False


def test_make_lesson_meta_records_body_version_and_date():
    meta = _meta()
    assert meta.body_version == body_version(BODY)
    assert meta.at == TODAY.isoformat()
    assert body_version(BODY) != body_version(BODY + ".")


# -- sidecar format -----------------------------------------------------------


def test_sidecar_round_trips_and_is_canonical():
    entries = {LESSON: _meta(), "alloy:lesson:other": _meta(kind="check", paths=(), roles=("verifier",), body="x")}
    text = render_lesson_sidecar(entries)
    data = json.loads(text)
    assert data["version"] == LESSON_META_VERSION == 1
    assert set(data["lessons"]) == set(entries)
    sidecar = parse_lesson_sidecar(text)
    assert sidecar.writable
    assert sidecar.entries == entries
    assert render_lesson_sidecar(sidecar.entries) == text


def test_sidecar_round_trips_through_bd_memories_export():
    """The sidecar survives ``bd remember`` -> ``bd memories --json`` intact."""
    beads = FakeBeads()
    assert update_lesson_meta(beads, lambda entries: {**entries, LESSON: _meta()})
    exported = json.loads(json.dumps({"schema_version": 1, **beads.memories()}))
    sidecar = parse_lesson_sidecar(exported[LESSON_META_KEY])
    assert sidecar.entries == {LESSON: _meta()}


def test_unreadable_sidecar_reads_as_no_metadata_and_may_be_rewritten():
    for body in ("", "{not json", "[1, 2]", json.dumps({"version": 1, "lessons": [1]})):
        sidecar = parse_lesson_sidecar(body)
        assert sidecar.entries == {}
        assert sidecar.writable


def test_future_version_is_read_as_unknown_and_never_overwritten():
    future = json.dumps({"version": 2, "lessons": {LESSON: {"kind": "pitfall"}}})
    sidecar = parse_lesson_sidecar(future)
    assert sidecar.entries == {}
    assert not sidecar.writable
    beads = FakeBeads({LESSON_META_KEY: future})
    assert update_lesson_meta(beads, lambda entries: {**entries, LESSON: _meta()}) is False
    assert beads.writes == []


def test_invalid_entries_are_dropped_or_normalised_on_read():
    raw = json.dumps(
        {
            "version": 1,
            "lessons": {
                LESSON: {
                    "kind": "weird",
                    "paths": ["/abs", "ok/*.py"],
                    "roles": ["implement", "x"],
                    "enforceable": "yes",
                    "body_version": body_version(BODY),
                    "at": "2026-11-01",
                },
                "check-hints": {"kind": "check"},
                "alloy:lesson:bad": "not a mapping",
            },
        }
    )
    entries = parse_lesson_sidecar(raw).entries
    assert set(entries) == {LESSON}
    assert entries[LESSON] == LessonMeta(
        kind="unknown",
        paths=("ok/*.py",),
        roles=("implement",),
        enforceable=False,
        body_version=body_version(BODY),
        at="2026-11-01",
    )


def test_over_bound_prunes_oldest_unknown_kind_entries_first():
    filler = [f"src/pkg{i}/sub/**/*.py" for i in range(8)]
    entries: dict[str, LessonMeta] = {}
    for i in range(300):
        kind = "unknown" if i % 2 == 0 else "pitfall"
        at = date(2026, 1, 1).fromordinal(date(2026, 1, 1).toordinal() + i)
        entries[f"alloy:lesson:k{i:04d}"] = _meta(
            kind=kind, paths=filler, roles=("implement", "tests"), body=str(i), at=at
        )
    assert (
        len(json.dumps({"version": 1, "lessons": {k: v.to_json() for k, v in entries.items()}})) > LESSON_META_MAX_BYTES
    )
    text = render_lesson_sidecar(entries)
    assert len(text.encode("utf-8")) <= LESSON_META_MAX_BYTES
    kept = parse_lesson_sidecar(text).entries
    dropped = set(entries) - set(kept)
    assert dropped
    assert all(entries[key].kind == "unknown" for key in dropped)
    newest_dropped = max(entries[key].at for key in dropped)
    assert all(entries[key].at >= newest_dropped for key in kept if entries[key].kind == "unknown")


def test_over_bound_with_no_unknown_left_drops_oldest_known_entries():
    filler = [f"src/pkg{i}/sub/**/*.py" for i in range(8)]
    entries = {
        f"alloy:lesson:k{i:04d}": _meta(
            kind="pitfall", paths=filler, body=str(i), at=date.fromordinal(date(2026, 1, 1).toordinal() + i)
        )
        for i in range(400)
    }
    text = render_lesson_sidecar(entries)
    assert len(text.encode("utf-8")) <= LESSON_META_MAX_BYTES
    kept = parse_lesson_sidecar(text).entries
    assert "alloy:lesson:k0399" in kept
    assert "alloy:lesson:k0000" not in kept


# -- readers: missing metadata is kind=unknown ----------------------------------


def _memory(raw: dict[str, str]) -> ProjectMemory:
    return ProjectMemory.from_raw(raw, MemorySpec())


def test_lessons_without_metadata_read_as_unknown():
    memory = _memory({LESSON: with_provenance(BODY, "r", "b", TODAY), "conv": "human rule"})
    assert lesson_metadata(memory) == {LESSON: UNKNOWN_META}
    assert UNKNOWN_META.kind == "unknown"


def test_partial_write_recovery_body_changed_after_metadata_reads_unknown():
    """Body rewritten but sidecar not (crash between the two writes): the stale
    entry no longer matches the body version and reads as unknown."""
    sidecar = render_lesson_sidecar({LESSON: _meta(body="older body")})
    memory = _memory({LESSON: with_provenance(BODY, "r", "b", TODAY), LESSON_META_KEY: sidecar})
    assert lesson_metadata(memory)[LESSON] == UNKNOWN_META


def test_matching_metadata_is_returned_and_orphans_are_ignored():
    sidecar = render_lesson_sidecar({LESSON: _meta(), "alloy:lesson:gone": _meta(body="gone")})
    memory = _memory({LESSON: with_provenance(BODY, "r", "b", TODAY), LESSON_META_KEY: sidecar})
    assert lesson_metadata(memory) == {LESSON: _meta()}


# -- the single writer: read-compare-write with retry ---------------------------


def test_update_writes_once_and_verifies():
    beads = FakeBeads()
    assert update_lesson_meta(beads, lambda entries: {**entries, LESSON: _meta()}) is True
    assert [write[:2] for write in beads.writes] == [("remember", LESSON_META_KEY)]
    assert parse_lesson_sidecar(beads.store[LESSON_META_KEY]).entries == {LESSON: _meta()}


def test_update_without_change_writes_nothing():
    beads = FakeBeads({LESSON_META_KEY: render_lesson_sidecar({LESSON: _meta()})})
    assert update_lesson_meta(beads, lambda entries: entries) is True
    assert beads.writes == []


def test_update_retries_when_the_sidecar_changes_under_it():
    other = "alloy:lesson:other"
    beads = FakeBeads()
    reads = {"n": 0}

    def concurrent_writer(fake: FakeBeads) -> None:
        reads["n"] += 1
        if reads["n"] == 2:  # between our read and our compare
            fake.store[LESSON_META_KEY] = render_lesson_sidecar({other: _meta(body="o")})

    beads.on_read = concurrent_writer
    assert update_lesson_meta(beads, lambda entries: {**entries, LESSON: _meta()}) is True
    entries = parse_lesson_sidecar(beads.store[LESSON_META_KEY]).entries
    assert set(entries) == {LESSON, other}


def test_update_gives_up_after_bounded_retries():
    beads = FakeBeads()
    counter = {"n": 0}

    def always_changing(fake: FakeBeads) -> None:
        counter["n"] += 1
        fake.store[LESSON_META_KEY] = render_lesson_sidecar({f"alloy:lesson:c{counter['n']}": _meta(body="c")})

    beads.on_read = always_changing
    assert update_lesson_meta(beads, lambda entries: {**entries, LESSON: _meta()}, attempts=3) is False
    assert beads.writes == []


def test_update_with_create_false_never_creates_the_sidecar():
    beads = FakeBeads()
    assert update_lesson_meta(beads, lambda entries: {**entries, LESSON: _meta()}, create=False) is True
    assert beads.writes == []


# -- excluded from render, inventory, embed and review --------------------------


def test_sidecar_is_never_rendered_listed_or_generated():
    base = {LESSON: with_provenance(BODY, "r", "b", TODAY), "conv": "use pathlib"}
    with_sidecar = {**base, LESSON_META_KEY: render_lesson_sidecar({LESSON: _meta()})}
    for spec in (MemorySpec(), MemorySpec(quarantine=True)):
        assert ProjectMemory.from_raw(with_sidecar, spec).render() == ProjectMemory.from_raw(base, spec).render()
    rows = memory_inventory(_memory(with_sidecar), TODAY)
    assert LESSON_META_KEY not in {row["key"] for row in rows}
    assert not generated_memory(LESSON_META_KEY)


def test_review_prompt_does_not_show_the_sidecar():
    base = {LESSON: with_provenance(BODY, "r", "b", TODAY)}
    with_sidecar = {**base, LESSON_META_KEY: render_lesson_sidecar({LESSON: _meta()})}
    planned = ReviewPlan()
    kwargs = {"embedded_block": "", "tree_summary": ""}
    assert memory_review_prompt(_memory(with_sidecar), planned, **kwargs) == memory_review_prompt(
        _memory(base), planned, **kwargs
    )


def test_reviewer_verdicts_and_hygiene_cannot_touch_the_sidecar():
    sidecar = render_lesson_sidecar({LESSON: _meta()})
    memory = _memory({LESSON: with_provenance(BODY, "r", "b", TODAY), LESSON_META_KEY: sidecar})
    assert LESSON_META_KEY not in {item.key for item in memory_hygiene(memory, 0, TODAY)}
    verdicts = ReviewVerdicts(
        verdicts=[
            ReviewVerdict(action="forget", key=LESSON_META_KEY, reason="noise"),
            ReviewVerdict(action="keep", key=LESSON, reason="fine"),
        ]
    )
    plan = merge_review_plan([], verdicts, set(memory.entries))
    forged = ReviewPlan(
        items=[
            *plan.items,
            ReviewPlanItem(key=LESSON_META_KEY, action="update", reason="x", source="reviewer", new_content="{}"),
        ],
        reviewer_ok=True,
    )
    apply = plan_review_apply(forged, run_id="r", bead_id="b", today=TODAY)
    assert LESSON_META_KEY not in apply.forgets
    assert LESSON_META_KEY not in {key for key, _ in apply.remembers}


def _engine(beads: FakeBeads):
    return SimpleNamespace(beads=beads)


def test_review_update_keeps_the_lesson_metadata():
    new_body = "Verify slugify with the targeted test file first, then the suite."
    raw = {LESSON: with_provenance(BODY, "r", "b", TODAY), LESSON_META_KEY: render_lesson_sidecar({LESSON: _meta()})}
    beads = FakeBeads(raw)
    memory = _memory(raw)
    plan = ReviewPlan(
        items=[ReviewPlanItem(key=LESSON, action="update", reason="sharper", source="reviewer", new_content=new_body)],
        reviewer_ok=True,
    )
    apply_review(_engine(beads), plan, "review-run", today=TODAY, memory=memory)
    after = _memory(beads.store)
    assert after.body_of(LESSON) == new_body
    meta = lesson_metadata(after)[LESSON]
    assert (meta.kind, meta.paths, meta.roles, meta.enforceable) == (
        "pitfall",
        ("src/alloy/*.py",),
        ("implement",),
        True,
    )
    assert meta.body_version == body_version(new_body)


def test_review_forget_drops_the_lesson_metadata():
    raw = {
        LESSON: with_provenance(BODY, "r", "b", TODAY),
        "alloy:lesson:keep": with_provenance("keep me", "r", "b", TODAY),
        LESSON_META_KEY: render_lesson_sidecar({LESSON: _meta(), "alloy:lesson:keep": _meta(body="keep me")}),
    }
    beads = FakeBeads(raw)
    plan = ReviewPlan(
        items=[ReviewPlanItem(key=LESSON, action="forget", reason="stale", source="reviewer")], reviewer_ok=True
    )
    apply_review(_engine(beads), plan, "review-run", today=TODAY, memory=_memory(raw))
    assert set(parse_lesson_sidecar(beads.store[LESSON_META_KEY]).entries) == {"alloy:lesson:keep"}


def test_review_without_sidecar_writes_exactly_as_before():
    raw = {LESSON: with_provenance(BODY, "r", "b", TODAY)}
    plan = ReviewPlan(
        items=[ReviewPlanItem(key=LESSON, action="update", reason="x", source="reviewer", new_content="new")],
        reviewer_ok=True,
    )
    legacy, current = FakeBeads(raw), FakeBeads(raw)
    apply_review(_engine(legacy), plan, "review-run", today=TODAY)
    apply_review(_engine(current), plan, "review-run", today=TODAY, memory=_memory(raw))
    assert current.writes == legacy.writes
    assert current.reads == legacy.reads == 0
