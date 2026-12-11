from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from heldcall import (
    Gate,
    MemoryStore,
    StdoutNotifier,
    file_fingerprint,
    run_openai_tool_calls,
)


class _FakeCompletions:
    def __init__(self, target_path: str) -> None:
        self._target_path = target_path
        self._turn = 0

    def create(self, **kwargs: Any) -> dict[str, Any]:
        self._turn += 1
        if self._turn == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "delete_file",
                                        "arguments": json.dumps({"path": self._target_path}),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "The file deletion was approved and completed.",
                    }
                }
            ]
        }


class _FakeChat:
    def __init__(self, target_path: str) -> None:
        self.completions = _FakeCompletions(target_path)


class FakeOpenAIClient:
    """Minimal offline OpenAI-shaped client returning scripted responses."""

    def __init__(self, target_path: str) -> None:
        self.chat = _FakeChat(target_path)


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "scratch.txt"
        target.write_text("temporary draft\n", encoding="utf-8")

        gate = Gate(store=MemoryStore(), notifier=StdoutNotifier())

        @gate.tool(
            hold=True,
            fingerprint=lambda args: file_fingerprint(args["path"]),
        )
        def delete_file(path: str) -> str:
            Path(path).unlink()
            return f"Deleted {path}"

        client = FakeOpenAIClient(str(target))
        messages: list[dict[str, Any]] = [
            {"role": "user", "content": f"Please remove {target}."},
        ]

        # Turn 1: model requests delete_file -> heldcall holds it.
        resp1 = client.chat.completions.create(model="mock-gpt", messages=messages)
        assistant_msg = resp1["choices"][0]["message"]
        messages.append(assistant_msg)
        tool_messages = run_openai_tool_calls(gate, assistant_msg["tool_calls"])
        messages.extend(tool_messages)

        # Simulated human reviews the pending call and approves it.
        pending = gate.pending()
        assert len(pending) == 1
        resolution = gate.approve(pending[0].code)
        assert resolution.ok

        # Inform the model of the approved execution result and continue turn 2.
        messages.append(
            {
                "role": "user",
                "content": f"Approved {resolution.code}: {resolution.result}",
            }
        )
        resp2 = client.chat.completions.create(model="mock-gpt", messages=messages)
        messages.append(resp2["choices"][0]["message"])

        print("--- OpenAI loop transcript ---")
        for msg in messages:
            print(f"{msg['role']}: {msg.get('content') or msg.get('tool_calls')}")


if __name__ == "__main__":
    main()
