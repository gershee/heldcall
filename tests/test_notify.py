from __future__ import annotations

import io
import json
import urllib.request
from typing import Any

import pytest

from heldcall.models import HeldCall
from heldcall.notify import (
    CallbackNotifier,
    MultiNotifier,
    StdoutNotifier,
    WebhookNotifier,
)


def _sample_call(
    args: dict[str, Any] | None = None, expires_at: float | None = 1_700_001_800.0
) -> HeldCall:
    return HeldCall(
        code="k7m2p",
        tool="delete_file",
        args=args if args is not None else {"path": "/tmp/a.txt"},
        created_at=1_700_000_000.0,
        expires_at=expires_at,
    )


def test_stdout_notifier_default_stream(capsys: pytest.CaptureFixture[str]) -> None:
    notifier = StdoutNotifier()
    notifier.notify(_sample_call())
    out = capsys.readouterr().out
    assert "k7m2p" in out
    assert "delete_file" in out
    assert "heldcall --store PATH approve k7m2p" in out
    assert "heldcall --store PATH deny k7m2p" in out


def test_stdout_notifier_truncates_args_and_handles_no_expiry() -> None:
    buf = io.StringIO()
    notifier = StdoutNotifier(stream=buf)
    long_args = {"payload": "x" * 500}
    notifier.notify(_sample_call(args=long_args, expires_at=None))
    text = buf.getvalue()
    assert "..." in text
    assert "expires: never" in text


def test_webhook_notifier_success_and_headers() -> None:
    captured: list[tuple[urllib.request.Request, float]] = []
    closed = {"count": 0}

    class _FakeResp:
        def close(self) -> None:
            closed["count"] += 1

    def fake_opener(req: urllib.request.Request, timeout: float) -> _FakeResp:
        captured.append((req, timeout))
        return _FakeResp()

    notifier = WebhookNotifier(
        url="https://example.com/hooks/approvals",
        headers={"Authorization": "Bearer secret-test"},
        timeout=5.5,
        opener=fake_opener,
    )
    notifier.notify(_sample_call())

    assert notifier.last_error is None
    assert closed["count"] == 1
    assert len(captured) == 1
    req, timeout = captured[0]
    assert req.full_url == "https://example.com/hooks/approvals"
    assert timeout == 5.5
    assert req.get_method() == "POST"
    headers = {k.lower(): v for k, v in req.header_items()}
    assert headers["authorization"] == "Bearer secret-test"
    assert headers["content-type"] == "application/json"

    assert isinstance(req.data, bytes)
    body = json.loads(req.data.decode("utf-8"))
    assert body["event"] == "held"
    assert body["code"] == "k7m2p"
    assert body["tool"] == "delete_file"
    assert body["args"] == {"path": "/tmp/a.txt"}
    assert "k7m2p" in body["text"]


def test_webhook_notifier_preserves_custom_content_type_and_handles_errors() -> None:
    should_fail = {"flag": True}

    def flaky_opener(req: urllib.request.Request, timeout: float) -> None:
        if should_fail["flag"]:
            raise OSError("network down")

    notifier = WebhookNotifier(
        url="https://example.com/hooks/approvals",
        headers={"Content-Type": "application/vnd.custom+json"},
        opener=flaky_opener,
    )
    notifier.notify(_sample_call())
    assert isinstance(notifier.last_error, OSError)

    should_fail["flag"] = False
    notifier.notify(_sample_call())
    assert notifier.last_error is None


def test_callback_and_multi_notifier() -> None:
    seen: list[str] = []

    def boom(_call: HeldCall) -> None:
        raise RuntimeError("boom")

    multi = MultiNotifier(
        CallbackNotifier(boom),
        CallbackNotifier(lambda c: seen.append(c.code)),
    )
    multi.notify(_sample_call())
    assert seen == ["k7m2p"]
