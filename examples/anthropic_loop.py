from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from heldcall import (
    Gate,
    MemoryStore,
    Status,
    StdoutNotifier,
    file_fingerprint,
    run_anthropic_tool_uses,
)


class _FakeMessages:
    def __init__(self, target_path: str) -> None:
        self._target_path = target_path
        self._turn = 0

    def create(self, **kwargs: Any) -> dict[str, Any]:
        self._turn += 1
        if self._turn == 1:
            return {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "I will delete the requested file."},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "delete_file",
                        "input": {"path": self._target_path},
                    },
                ],
            }
        return {
            "role": "assistant",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "The approval was marked stale because the file changed while "
                        "waiting; I will not delete it without a fresh review."
                    ),
                }
            ],
        }


class FakeAnthropicClient:
    """Minimal offline Anthropic-shaped client returning scripted responses."""

    def __init__(self, target_path: str) -> None:
        self.messages = _FakeMessages(target_path)


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "report.txt"
        target.write_text("v1 draft\n", encoding="utf-8")

        gate = Gate(store=MemoryStore(), notifier=StdoutNotifier())

        @gate.tool(
            hold=True,
            fingerprint=lambda args: file_fingerprint(args["path"]),
        )
        def delete_file(path: str) -> str:
            Path(path).unlink()
            return f"Deleted {path}"

        client = FakeAnthropicClient(str(target))
        messages: list[dict[str, Any]] = [
            {"role": "user", "content": f"Remove {target}."},
        ]

        # Turn 1: model requests delete_file -> heldcall records file fingerprint.
        resp1 = client.messages.create(model="mock-claude", messages=messages)
        messages.append(resp1)
        tool_results = run_anthropic_tool_uses(gate, resp1["content"])
        messages.append({"role": "user", "content": tool_results})

        # While waiting for approval, something else modifies the file.
        target.write_text("v2 important revision!\n", encoding="utf-8")

        # Human approves, but fingerprint check catches the mutation -> STALE.
        pending = gate.pending()
        assert len(pending) == 1
        resolution = gate.approve(pending[0].code)
        assert resolution.status == Status.STALE
        assert target.exists()

        messages.append(
            {
                "role": "user",
                "content": (
                    f"Approval for {resolution.code} rejected with status="
                    f"{resolution.status.value} ({resolution.reason})."
                ),
            }
        )
        resp2 = client.messages.create(model="mock-claude", messages=messages)
        messages.append(resp2)

        print("--- Anthropic loop transcript (STALE demo) ---")
        for msg in messages:
            print(f"{msg['role']}: {msg['content']}")


if __name__ == "__main__":
    main()
