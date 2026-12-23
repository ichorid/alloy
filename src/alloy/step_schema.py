"""One StructuredOutput tool for every step a writer's session goes through.

The tests writer's Claude session is forked into the implementer and the
verifier. Claude Code puts the output schema into a tool definition at the very
start of the request, so a fork under another schema (or none) misses the whole
prompt cache. These steps therefore share `SHARED_SCHEMA`, one key per step.

A step passes `SessionStep(name, own_schema)` as its schema. Harnesses that do
not share a tool see the step's own schema; `ClaudeRunner` sends the shared one
and checks the answer against the step's own schema, since the shared tool
cannot require a particular key.
"""

from __future__ import annotations

from typing import Any

from alloy.models import TestsOutput, VerifierAction

IMPLEMENT_ANSWER = {
    "type": "object",
    "properties": {"report": {"type": "string"}},
    "required": ["report"],
    "additionalProperties": False,
}

SHARED_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tests": TestsOutput.schema_for_agents(),
        "implement": IMPLEMENT_ANSWER,
        "verifier": VerifierAction.schema_for_agents(),
    },
    "additionalProperties": False,
    "minProperties": 1,
    "maxProperties": 1,
}


class SessionStep(dict):
    """A step's own output schema (empty for `implement`, which answers in
    free text on harnesses without the shared tool), tagged with the step."""

    def __init__(self, step: str, schema: dict[str, Any] | None = None) -> None:
        super().__init__(schema or {})
        self.step = step


def step_instruction(step: str) -> str:
    text = (
        f"\n\n## How to answer this step\nCall StructuredOutput with exactly one key, `{step}`; "
        "the other keys belong to other steps of this session."
    )
    if step == "implement":
        text += (
            " Put your whole final report in `implement.report`, including the <summary> paragraph, the "
            "<handover> block and any <bug> blocks: text outside that field is discarded."
        )
    return text


_TYPES: dict[str, type | tuple[type, ...]] = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "number": (int, float),
}


def violations(value: Any, schema: dict[str, Any], path: str = "answer") -> list[str]:
    """How `value` breaks `schema`, for the keywords the step schemas use:
    type, enum, properties, required, additionalProperties and items."""
    expected = schema.get("type")
    if expected and (not isinstance(value, _TYPES[expected]) or (expected == "number" and isinstance(value, bool))):
        return [f"{path} must be of type {expected}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{path} must be one of {', '.join(schema['enum'])}"]
    found: list[str] = []
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        found += [f"{path}.{name} is missing" for name in schema.get("required", []) if name not in value]
        for name, item in value.items():
            if name in properties:
                found += violations(item, properties[name], f"{path}.{name}")
            elif schema.get("additionalProperties") is False:
                found.append(f"{path}.{name} is not allowed")
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            found += violations(item, schema["items"], f"{path}[{index}]")
    return found
