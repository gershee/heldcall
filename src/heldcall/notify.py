from __future__ import annotations

import json
import logging
import sys
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any, Protocol, TextIO

from heldcall.models import HeldCall

logger = logging.getLogger(__name__)

_ARGS_PREVIEW_LIMIT = 300


class Notifier(Protocol):
    """Notification interface invoked when a tool call is held."""

    def notify(self, call: HeldCall) -> None: ...


def _truncate_args(args: Mapping[str, Any], limit: int = _ARGS_PREVIEW_LIMIT) -> str:
    rendered = json.dumps(args, sort_keys=True, default=str)
    if len(rendered) <= limit:
        return rendered
    return rendered[: limit - 3] + "..."


def _format_expiry(expires_at: float | None) -> str:
    if expires_at is None:
        return "never"
    dt = datetime.fromtimestamp(expires_at, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class StdoutNotifier:
    """Prints a compact approval prompt to stdout (or a custom stream)."""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = stream

    def notify(self, call: HeldCall) -> None:
        out = self._stream if self._stream is not None else sys.stdout
        args_preview = _truncate_args(call.args)
        expires = _format_expiry(call.expires_at)
        block = (
            f"[heldcall] Action held for approval\n"
            f"  tool:    {call.tool}\n"
            f"  args:    {args_preview}\n"
            f"  code:    {call.code}\n"
            f"  expires: {expires}\n"
            f"  respond: heldcall --store PATH approve {call.code}\n"
            f"       or: heldcall --store PATH deny {call.code}\n"
        )
        out.write(block)
        out.flush()


Opener = Callable[[urllib.request.Request, float], Any]


class WebhookNotifier:
    """POSTs a JSON payload to a webhook URL using stdlib ``urllib.request``.

    Delivery errors are caught, logged, and recorded on ``last_error`` so a
    failed notification never crashes the agent.
    """

    def __init__(
        self,
        url: str,
        headers: Mapping[str, str] | None = None,
        timeout: float = 10.0,
        opener: Opener | None = None,
    ) -> None:
        self._url = url
        self._headers = dict(headers) if headers is not None else {}
        self._timeout = timeout
        self._opener = opener
        self.last_error: Exception | None = None

    def notify(self, call: HeldCall) -> None:
        payload = {
            "event": "held",
            "code": call.code,
            "tool": call.tool,
            "args": call.args,
            "expires_at": call.expires_at,
            "text": (
                f"Tool '{call.tool}' held for human approval (code={call.code}). "
                f"Approve: heldcall --store PATH approve {call.code} | "
                f"Deny: heldcall --store PATH deny {call.code}"
            ),
        }
        req_headers = dict(self._headers)
        if not any(k.lower() == "content-type" for k in req_headers):
            req_headers["Content-Type"] = "application/json"

        try:
            request = urllib.request.Request(
                self._url,
                data=json.dumps(payload, default=str).encode("utf-8"),
                headers=req_headers,
                method="POST",
            )
            if self._opener is not None:
                response = self._opener(request, self._timeout)
            else:
                response = urllib.request.urlopen(request, timeout=self._timeout)
            if hasattr(response, "close"):
                response.close()
            self.last_error = None
        except Exception as exc:
            self.last_error = exc
            logger.warning("Webhook notification failed for code %s: %s", call.code, exc)


class CallbackNotifier:
    """Invokes a user-supplied callable with the held call record."""

    def __init__(self, fn: Callable[[HeldCall], None]) -> None:
        self._fn = fn

    def notify(self, call: HeldCall) -> None:
        self._fn(call)


class MultiNotifier:
    """Fans out notifications to multiple notifiers, isolating individual failures."""

    def __init__(self, *notifiers: Notifier) -> None:
        self._notifiers = notifiers

    def notify(self, call: HeldCall) -> None:
        for notifier in self._notifiers:
            try:
                notifier.notify(call)
            except Exception as exc:
                logger.warning("Notifier %r failed for code %s: %s", notifier, call.code, exc)
