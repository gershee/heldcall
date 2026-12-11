from __future__ import annotations

import json
import urllib.request

from heldcall import Gate, MemoryStore, WebhookNotifier


def main() -> None:
    def fake_opener(request: urllib.request.Request, timeout: float) -> None:
        raw = request.data
        payload = json.loads(raw.decode("utf-8")) if isinstance(raw, bytes) else {}
        print(f"POST {request.full_url} (timeout={timeout}s)")
        print(f"Headers: {dict(request.header_items())}")
        print(f"Payload: {json.dumps(payload, indent=2)}")

    notifier = WebhookNotifier(
        url="https://example.com/hooks/approvals",
        headers={"Authorization": "Bearer <your-token>"},
        opener=fake_opener,
    )
    gate = Gate(store=MemoryStore(), notifier=notifier)

    @gate.tool(hold=True)
    def restart_service(service: str) -> str:
        return f"Restarted {service}"

    out = gate.call("restart_service", {"service": "billing-api"})
    assert out.held
    assert notifier.last_error is None


if __name__ == "__main__":
    main()
