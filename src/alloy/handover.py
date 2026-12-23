"""The note a writer leaves for the next agent on the same bead.

An agent that resumes or forks the writer's session already has its context;
one that starts cold (another harness, a fallback, a reroute, a harness that
cannot fork) gets the note instead, so it need not search the repository again.
"""

from __future__ import annotations

import re

HANDOVER_CONTENT = (
    "what the next agent on this task needs so it does not have to search again: the relevant files and "
    "symbols, test fixtures and helpers, the commands that work here, and traps you hit. Facts only, no "
    "narrative, at most 1200 characters. It may not see your session"
)

HANDOVER_MAX_CHARS = 1500
"""Hard bound on a note as stored and sent; the prompts ask for less."""

_CUT = "\n[cut]"


def clip_handover(note: str) -> str:
    note = note.strip()
    if len(note) <= HANDOVER_MAX_CHARS:
        return note
    head = note[: HANDOVER_MAX_CHARS - len(_CUT)]
    return head.rsplit("\n", 1)[0].rstrip() + _CUT


def extract_handover(text: str) -> str:
    """The last <handover> block of a free-text answer, or "" without one."""
    notes = re.findall(r"<handover>(.*?)</handover>", text, re.DOTALL)
    return notes[-1].strip() if notes else ""
