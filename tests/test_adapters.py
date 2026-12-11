from __future__ import annotations

import json
from typing import Any

from heldcall.adapters import (
    anthropic_tool_result,
    openai_tool_message,
    run_anthropic_tool_uses,
    run_openai_tool_calls,
)
from heldcall.gate import Gate
from heldcall.models import HeldCall, Outcome


def test_single_message_helpers() -> None:
    held = Outcome(held=True, call=HeldCall(code="abcde", tool="t", args={}))
    msg = openai_tool_message("call_1", held)
    assert msg["role"] == "tool"
    assert msg["tool_call_id"] == "call_1"
    assert "abcde" in msg["content"]
    assert "Do not retry" in msg["content"]

    block = anthropic_tool_result("toolu_1", held)
    assert block["type"] == "tool_result"
    assert block["tool_use_id"] == "toolu_1"
    assert "abcde" in block["content"]
    assert "Do not retry" in block["content"]


def test_run_openai_tool_calls() -> None:
    gate = Gate()
    gate.register("echo", lambda text: f"echo:{text}", hold=False)
    gate.register("danger", lambda path: path, hold=True)
    gate.register("explode", lambda: 1 / 0, hold=False)

    tool_calls = [
        {
            "id": "tc_echo",
            "type": "function",
            "function": {"name": "echo", "arguments": json.dumps({"text": "hi"})},
        },
        {
            "id": "tc_dict",
            "type": "function",
            "function": {"name": "echo", "arguments": {"text": "mapping"}},
        },
        {
            "id": "tc_danger",
            "type": "function",
            "function": {"name": "danger", "arguments": json.dumps({"path": "x"})},
        },
        {
            "id": "tc_bad_json",
            "type": "function",
            "function": {"name": "echo", "arguments": "{not json"},
        },
        {
            "id": "tc_list_json",
            "type": "function",
            "function": {"name": "echo", "arguments": "[1, 2, 3]"},
        },
        {
            "id": "tc_bad_type",
            "type": "function",
            "function": {"name": "echo", "arguments": 123},
        },
        {
            "id": "tc_explode",
            "type": "function",
            "function": {"name": "explode", "arguments": "{}"},
        },
    ]

    messages = run_openai_tool_calls(gate, tool_calls)
    by_id = {m["tool_call_id"]: m for m in messages}

    assert by_id["tc_echo"]["content"] == "echo:hi"
    assert by_id["tc_dict"]["content"] == "echo:mapping"
    assert "Held for human approval" in by_id["tc_danger"]["content"]
    assert "invalid JSON arguments" in by_id["tc_bad_json"]["content"]
    assert "JSON object" in by_id["tc_list_json"]["content"]
    assert "JSON object" in by_id["tc_bad_type"]["content"]
    assert "ZeroDivisionError" in by_id["tc_explode"]["content"]


def test_run_anthropic_tool_uses() -> None:
    gate = Gate()
    gate.register("echo", lambda text: f"echo:{text}", hold=False)
    gate.register("danger", lambda path: path, hold=True)
    gate.register("explode", lambda: 1 / 0, hold=False)

    blocks: list[dict[str, Any]] = [
        {"type": "text", "text": "thinking..."},
        {"type": "tool_use", "id": "tu_echo", "name": "echo", "input": {"text": "hi"}},
        {"type": "tool_use", "id": "tu_danger", "name": "danger", "input": {"path": "x"}},
        {"type": "tool_use", "id": "tu_bad_input", "name": "echo", "input": ["bad"]},
        {"type": "tool_use", "id": "tu_explode", "name": "explode", "input": {}},
    ]

    results = run_anthropic_tool_uses(gate, blocks)
    assert len(results) == 4
    by_id = {r["tool_use_id"]: r for r in results}

    assert by_id["tu_echo"] == {
        "type": "tool_result",
        "tool_use_id": "tu_echo",
        "content": "echo:hi",
    }
    assert "Held for human approval" in by_id["tu_danger"]["content"]
    assert "is_error" not in by_id["tu_danger"]
    assert by_id["tu_bad_input"]["is_error"] is True
    assert by_id["tu_explode"]["is_error"] is True
    assert "ZeroDivisionError" in by_id["tu_explode"]["content"]
