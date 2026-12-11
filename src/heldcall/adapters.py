from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from heldcall.gate import Gate
from heldcall.models import Outcome


def openai_tool_message(tool_call_id: str, outcome: Outcome) -> dict[str, Any]:
    """Build an OpenAI-shaped ``role="tool"`` message dict from an ``Outcome``."""
    return {
        "role": "tool",
        "tool_call_id": tool_call_id,
        "content": outcome.message,
    }


def anthropic_tool_result(tool_use_id: str, outcome: Outcome) -> dict[str, Any]:
    """Build an Anthropic-shaped ``type="tool_result"`` block dict from an ``Outcome``."""
    return {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": outcome.message,
    }


def run_openai_tool_calls(
    gate: Gate,
    tool_calls: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Run OpenAI-shaped tool_calls through ``gate`` and return ``role="tool"`` messages.

    Invalid JSON arguments and tool execution errors are returned as error strings
    in the tool message rather than raising.
    """
    messages: list[dict[str, Any]] = []
    for tool_call in tool_calls:
        tool_call_id = str(tool_call["id"])
        fn_block = tool_call["function"]
        name = str(fn_block["name"])
        raw_args = fn_block.get("arguments", "{}")

        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
            except json.JSONDecodeError as exc:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "content": f"Error: invalid JSON arguments: {exc}",
                    }
                )
                continue
        elif isinstance(raw_args, Mapping):
            parsed = dict(raw_args)
        else:
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": "Error: tool arguments must be a JSON object",
                }
            )
            continue

        if not isinstance(parsed, dict):
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": "Error: tool arguments must be a JSON object",
                }
            )
            continue

        try:
            outcome = gate.call(name, parsed, meta={"tool_call_id": tool_call_id})
        except Exception as exc:
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": f"Error: {type(exc).__name__}: {exc}",
                }
            )
            continue

        messages.append(openai_tool_message(tool_call_id, outcome))
    return messages


def run_anthropic_tool_uses(
    gate: Gate,
    content_blocks: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Run Anthropic-shaped ``tool_use`` content blocks through ``gate``.

    Non-``tool_use`` blocks are ignored. Exceptions from tool invocation produce
    ``tool_result`` blocks with ``is_error=True``.
    """
    results: list[dict[str, Any]] = []
    for block in content_blocks:
        if block.get("type") != "tool_use":
            continue
        tool_use_id = str(block["id"])
        name = str(block["name"])
        raw_input = block.get("input", {})

        if not isinstance(raw_input, Mapping):
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": "Error: tool input must be a JSON object",
                    "is_error": True,
                }
            )
            continue

        try:
            outcome = gate.call(name, dict(raw_input), meta={"tool_use_id": tool_use_id})
        except Exception as exc:
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": f"Error: {type(exc).__name__}: {exc}",
                    "is_error": True,
                }
            )
            continue

        results.append(anthropic_tool_result(tool_use_id, outcome))
    return results
