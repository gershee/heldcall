from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


def snapshot(args: Mapping[str, Any]) -> dict[str, Any]:
    """Copy ``args`` with its nested plain dicts and lists; other objects stay as they are."""

    def copy(value: Any) -> Any:
        if type(value) is dict:
            return {key: copy(item) for key, item in value.items()}
        if type(value) is list:
            return [copy(item) for item in value]
        return value

    try:
        return {key: copy(item) for key, item in args.items()}
    except RecursionError:
        return dict(args)


class Status(str, Enum):
    """Lifecycle status of a held or recorded tool call."""

    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    STALE = "stale"
    EXECUTING = "executing"
    EXECUTED = "executed"
    FAILED = "failed"
    UNDOING = "undoing"
    UNDONE = "undone"


@dataclass(frozen=True)
class HeldCall:
    """Record of a tool call managed by a Gate."""

    code: str
    tool: str
    args: dict[str, Any]
    fingerprint: str | None = None
    created_at: float = 0.0
    expires_at: float | None = None
    status: Status = Status.PENDING
    reason: str | None = None
    decided_at: float | None = None
    executed_at: float | None = None
    result: Any = None
    undoable: bool = False
    undone_at: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def is_expired(self, now: float) -> bool:
        """Return True if this call has an expiry timestamp and ``now`` is at or past it."""
        return self.expires_at is not None and now >= self.expires_at

    def to_dict(self) -> dict[str, Any]:
        """Serialize this record to a JSON-compatible dictionary."""
        return {
            "code": self.code,
            "tool": self.tool,
            "args": dict(self.args),
            "fingerprint": self.fingerprint,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "status": self.status.value,
            "reason": self.reason,
            "decided_at": self.decided_at,
            "executed_at": self.executed_at,
            "result": self.result,
            "undoable": self.undoable,
            "undone_at": self.undone_at,
            "meta": dict(self.meta),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HeldCall:
        """Reconstruct a ``HeldCall`` from a dictionary produced by ``to_dict``."""
        raw_args = data["args"]
        if not isinstance(raw_args, Mapping):
            raise TypeError("HeldCall.args must be a mapping")
        raw_meta = data.get("meta", {})
        if not isinstance(raw_meta, Mapping):
            raise TypeError("HeldCall.meta must be a mapping")

        def _float(val: Any) -> float:
            number = float(val)
            if math.isnan(number):
                raise ValueError("a time in this record is not a number")
            return number

        def _opt_float(key: str) -> float | None:
            val = data.get(key)
            return None if val is None else _float(val)

        def _opt_str(key: str) -> str | None:
            val = data.get(key)
            return None if val is None else str(val)

        return cls(
            code=str(data["code"]),
            tool=str(data["tool"]),
            args=dict(raw_args),
            fingerprint=_opt_str("fingerprint"),
            created_at=_float(data["created_at"]),
            expires_at=_opt_float("expires_at"),
            status=Status(data["status"]),
            reason=_opt_str("reason"),
            decided_at=_opt_float("decided_at"),
            executed_at=_opt_float("executed_at"),
            result=data.get("result"),
            undoable=bool(data.get("undoable", False)),
            undone_at=_opt_float("undone_at"),
            meta=dict(raw_meta),
        )


@dataclass(frozen=True)
class Outcome:
    """Result returned by ``Gate.call``."""

    held: bool
    result: Any = None
    call: HeldCall | None = None

    @property
    def message(self) -> str:
        """Human- and LLM-readable message describing the outcome."""
        if self.held:
            code = self.call.code if self.call is not None else "unknown"
            return f"Held for human approval; code={code}. Do not retry."
        if isinstance(self.result, str):
            return self.result
        try:
            return json.dumps(self.result, default=str)
        except Exception:
            pass
        try:
            return str(self.result)
        except Exception:
            return f"<{type(self.result).__name__}>"


@dataclass(frozen=True)
class Resolution:
    """Result returned by approve, deny, mark_approved, and undo operations."""

    status: Status
    code: str
    result: Any = None
    reason: str | None = None
    _ok: bool | None = field(default=None, repr=False)

    @property
    def ok(self) -> bool:
        """Return True if the requested state transition succeeded."""
        if self._ok is not None:
            return self._ok
        return self.status in {
            Status.APPROVED,
            Status.DENIED,
            Status.EXECUTED,
            Status.UNDONE,
        }
