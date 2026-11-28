"""alloy-4ef.21: Project memory documentation in README.md and AGENTS.md.

Behaviour is not implemented yet — these must fail until both operator-facing
docs document memory commands, the alloy: namespace, managed-block markers,
prefix_hash in logs, and AGENTS.md covers ``alloy resume --remember``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
README = REPO_ROOT / "README.md"
AGENTS_MD = REPO_ROOT / "AGENTS.md"
CLAUDE_MD = REPO_ROOT / "CLAUDE.md"
SKILL = REPO_ROOT / "docs/agent-skills/alloy-manager/SKILL.md"
CURSOR_SKILL = REPO_ROOT / ".cursor/skills/alloy-manager/SKILL.md"

_SHARED_MEMORY_DOC_STRINGS = (
    "alloy memory review",
    "alloy memory embed",
    "alloy:memory:begin",
    "alloy:check-hints",
    "prefix_hash",
)


def test_agents_has_one_beads_block_and_intact_memory_markers():
    text = AGENTS_MD.read_text(encoding="utf-8")
    assert text.count("<!-- BEGIN BEADS INTEGRATION") == 1
    assert text.count("<!-- END BEADS INTEGRATION -->") == 1
    assert "<!-- BEGIN BEADS CODEX SETUP" not in text
    assert text.count("<!-- alloy:memory:begin -->") == 1
    assert text.count("<!-- alloy:memory:end -->") == 1
    assert text.index("<!-- alloy:memory:begin -->") < text.index("<!-- alloy:memory:end -->")


def test_readme_explains_beads_setup_and_verification_commands():
    text = README.read_text(encoding="utf-8")
    assert "bd setup codex" in text
    assert "uv run pytest -n 0 -q <test-file>" in text
    assert "uv run pytest -n 8 -q" in text


def test_readme_documents_project_memory():
    text = README.read_text(encoding="utf-8")
    for needle in _SHARED_MEMORY_DOC_STRINGS:
        assert needle in text


def test_agents_md_documents_project_memory():
    text = AGENTS_MD.read_text(encoding="utf-8")
    for needle in _SHARED_MEMORY_DOC_STRINGS:
        assert needle in text
    assert "--remember" in text


@pytest.mark.parametrize(
    "document",
    [AGENTS_MD, CLAUDE_MD, SKILL, CURSOR_SKILL],
    ids=["agents", "claude", "canonical-skill", "cursor-skill"],
)
def test_manager_memory_docs_include_commands_and_owner_only_rule(document):
    text = document.read_text(encoding="utf-8")
    required_text = (
        "alloy manager brief",
        "alloy events --follow --attention --recall",
        "--why",
        "alloy manager candidates",
        "Remembered decisions never authorize owner-only decisions",
    )
    missing = [phrase for phrase in required_text if phrase not in text]
    assert not missing, f"{document.relative_to(REPO_ROOT)} is missing {missing}"


@pytest.mark.parametrize("skill", [SKILL, CURSOR_SKILL], ids=["canonical", "cursor"])
def test_manager_skill_explains_hook_setup_and_where_to_keep_memory(skill):
    text = skill.read_text(encoding="utf-8")
    required_text = ("alloy manager install-hooks", "not in Claude Code auto-memory")
    missing = [phrase for phrase in required_text if phrase not in text]
    assert not missing, f"{skill.relative_to(REPO_ROOT)} is missing {missing}"


def _manager_memory_section(document: Path) -> str:
    heading = "## Manager memory"
    text = document.read_text(encoding="utf-8")
    _, found, section_body = ("\n" + text).partition(f"\n{heading}\n")
    if not found:
        return ""
    return heading + "\n" + section_body.partition("\n## ")[0]


def _manager_memory_guidance() -> list[str]:
    section = _manager_memory_section(SKILL)
    blocks = re.split(r"\n(?:[ \t]*\n|(?=[*+-] ))", section)
    return [" ".join(block.replace("`", "").lower().split()) for block in blocks]


def test_manager_skill_requires_why_for_every_run_intervention():
    guidance = _manager_memory_guidance()
    for command in ("resume", "cancel", "reroute"):
        assert any(
            re.search(rf"\b{command}\b", block)
            and re.search(r"(?<![\w-])--why\b", block)
            and re.search(
                r"\b(?:every|each|always|must|mandatory|requires?|pass|include|use|provide)\b",
                block,
            )
            for block in guidance
        ), f"Manager memory must tell operators to pass --why on every {command}"


def test_manager_skill_explains_how_to_record_and_close_promises_and_owner_questions():
    guidance = _manager_memory_guidance()
    commands = " ".join(guidance)
    assert re.search(r"\balloy manager promise\b", commands), "Document how to record promises"
    assert re.search(r"(?<![\w-])ask-owner\b", commands), "Document how to record owner questions"

    promise = r"\bpromise(?:s)?\b"
    owner_question = r"\b(?:owner\s+questions?|ask-owner)\b"
    item = rf"(?:{promise}|{owner_question})"
    modifiers = r"(?:(?:an?|the|open|recorded)\s+)*"
    closing_target = re.compile(
        rf"\b(?:close(?:\s+out)?|resolve|complete|mark)\s+{modifiers}"
        rf"({item}(?:\s*(?:,|and\b|or\b|/)\s*{modifiers}{item})?"
        r"|them\b|both(?:\s+of\s+them)?(?=\s+(?:with|using|as|done|when|once)\b|[.!?;]|$)"
        r"|(?:these|those)\s+(?:entries|items)\b)"
    )
    closed_items = set()
    for block in guidance:
        previous_clause = ""
        for clause in re.split(r"[.!?;]\s+", block):
            target = closing_target.search(clause)
            if target and re.search(r"\bdone\b", clause):
                named_items = target[1]
                if not re.search(item, named_items):
                    # Resolve references such as "close them" against the recording guidance.
                    named_items = previous_clause + " " + clause[:target.start()]
                closed_items.update(
                    kind for kind in (promise, owner_question) if re.search(kind, named_items)
                )
            previous_clause = clause
    assert promise in closed_items, "Document how to close recorded promises with done"
    assert owner_question in closed_items, "Document how to close recorded owner questions with done"


def test_manager_skill_explains_how_to_promote_recurring_candidate_signatures():
    guidance = _manager_memory_guidance()
    assert "alloy manager candidates" in " ".join(guidance), "Document how to find candidates"
    assert any(
        re.search(r"\b(?:recur\w*|repeat\w*)\b", block)
        and re.search(r"\bsignatures?\b", block)
        and re.search(
            r"\b(?:promot\w*|save|record|write|add|capture|document|distill|store|turn)\b",
            block,
        )
        and ("bd remember" in block or re.search(r"\blessons\b", block))
        for block in guidance
    ), "Document how to promote recurring signatures via bd remember or Lessons"


def test_manager_memory_section_is_identical_in_both_skill_copies():
    canonical = _manager_memory_section(SKILL)
    cursor = _manager_memory_section(CURSOR_SKILL)
    assert canonical, f"{SKILL.relative_to(REPO_ROOT)} is missing ## Manager memory"
    assert cursor, f"{CURSOR_SKILL.relative_to(REPO_ROOT)} is missing ## Manager memory"
    assert canonical == cursor


PROJECT_MEMORY_PLAN = REPO_ROOT / "docs/plans/project-memory.md"


def _section(document: Path, heading: str) -> str:
    text = "\n" + document.read_text(encoding="utf-8")
    _, found, body = text.partition(f"\n{heading}\n")
    return body.partition("\n## ")[0] if found else ""


def test_project_memory_plan_documents_tiers_and_lesson_lifecycle():
    """alloy-cgf.16 (memory-lifecycle E3): four tiers and the lesson lifecycle."""
    section = _section(PROJECT_MEMORY_PLAN, "## Memory tiers")
    assert section, "docs/plans/project-memory.md is missing ## Memory tiers"
    for tier in ("working", "episodic", "semantic", "procedural"):
        assert f"**{tier}**" in section.lower(), f"tier {tier!r} is not documented"
    assert "candidate -> active -> promoted | retired" in section
    for state in ("candidate", "active", "promoted", "retired"):
        assert re.search(rf"^- `{state}`", section, re.M), f"lifecycle state {state!r} is not explained"
    assert "no new store" in section.lower()


@pytest.mark.parametrize(
    "document",
    [AGENTS_MD, CLAUDE_MD, SKILL, CURSOR_SKILL],
    ids=["agents", "claude", "canonical-skill", "cursor-skill"],
)
def test_memory_lifecycle_commands_are_documented(document):
    """alloy-cgf.16: hand landing, the candidates events table and the memory reports."""
    text = document.read_text(encoding="utf-8")
    required_text = (
        "alloy manager land",
        "Attention signatures",
        "alloy memory stats",
        "alloy memory promote-candidates",
    )
    missing = [phrase for phrase in required_text if phrase not in text]
    assert not missing, f"{document.relative_to(REPO_ROOT)} is missing {missing}"
