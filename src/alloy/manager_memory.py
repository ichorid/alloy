"""Stable signatures for Alloy attention events."""

from __future__ import annotations

import re

from alloy.events import EVENT_NEEDS_HUMAN
from alloy.metrics_command import _ID, _NUMBER, needs_human_cause

_QUOTED = re.compile(r"""(?<!\w)'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`[^`]*`""")
_PATH = re.compile(r"""(?<![\w/.-])/[^\s;,()'`"]+""")
_RUN_ID = re.compile(r"\b[0-9a-f]{32}\b")
_EXIT = re.compile(r"\bexit(?:ed)?\s+(-?\d+)\b")
_MAX_SIGNATURE_LENGTH = 80


def _reason_class(reason: str) -> str:
    reason = _QUOTED.sub("#", reason.lower())
    reason = _PATH.sub("#", reason)
    reason = _RUN_ID.sub("#", reason)
    reason = _ID.sub("#", reason)

    match = _EXIT.search(reason)
    code = match.group(1) if match else None
    if code == "127" or "command not found" in reason:
        return "cmd-not-found"
    if code == "-1" or "timed out" in reason:
        return "timeout"
    if code is not None:
        return f"exit-{code}"
    return "-".join(_NUMBER.sub("#", reason).split()[:6])


def signature(event: dict) -> str:
    """Group attention events by failure while omitting run-specific details."""
    kind = "-".join((event.get("event") or "").split()) or "unknown"
    if kind == EVENT_NEEDS_HUMAN:
        parts = (kind, "-".join(needs_human_cause(event).split()))
    else:
        detail = "-".join((event.get("stage") or event.get("cause") or "").split())
        reason = _reason_class(event.get("reason") or "")
        if detail and reason:
            # Keep room for the reason even with an unusually long stage or cause.
            detail = detail[: max(1, _MAX_SIGNATURE_LENGTH - len(kind) - len(reason) - 2)]
        parts = (kind, detail, reason)
    return ":".join(filter(None, parts))[:_MAX_SIGNATURE_LENGTH]
