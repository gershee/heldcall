from __future__ import annotations

import inspect
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, TypeVar

from heldcall.codes import new_code, normalize_code
from heldcall.errors import UnknownCode, UnknownTool
from heldcall.fingerprint import fingerprint
from heldcall.models import HeldCall, Outcome, Resolution, Status, snapshot
from heldcall.notify import Notifier
from heldcall.store import MemoryStore, Store

logger = logging.getLogger(__name__)

_F = TypeVar("_F", bound=Callable[..., Any])

_LOST = "not saved, the record is missing, unreadable or was changed meanwhile"


def _describe(exc: BaseException) -> str:
    try:
        return f"{type(exc).__name__}: {exc}"
    except Exception:
        return type(exc).__name__


@dataclass(frozen=True)
class _ToolSpec:
    name: str
    fn: Callable[..., Any]
    hold: bool | Callable[[dict[str, Any]], bool]
    fingerprint: Callable[[dict[str, Any]], Any] | None
    undo: Callable[[dict[str, Any], Any], Any] | None
    description: str


class Gate:
    """Approval gate and undo ledger for agent tool calls."""

    def __init__(
        self,
        store: Store | None = None,
        notifier: Notifier | None = None,
        ttl: float | None = 1800.0,
        clock: Callable[[], float] = time.time,
        code_length: int = 5,
    ) -> None:
        if store is not None and not callable(getattr(store, "transition", None)):
            raise TypeError(
                f"{type(store).__name__} has no transition(call, expected) method. "
                "Custom stores need one since heldcall 0.2.0; see CHANGELOG.md."
            )
        self._store: Store = store if store is not None else MemoryStore()
        self._notifier = notifier
        self._ttl = None if ttl == float("inf") else ttl
        self._clock = clock
        self._code_length = code_length
        self._tools: dict[str, _ToolSpec] = {}
        self._lock = threading.RLock()

    @property
    def store(self) -> Store:
        """Underlying persistence store."""
        return self._store

    def register(
        self,
        name: str,
        fn: Callable[..., Any],
        *,
        hold: bool | Callable[[dict[str, Any]], bool] = True,
        fingerprint: Callable[[dict[str, Any]], Any] | None = None,
        undo: Callable[[dict[str, Any], Any], Any] | None = None,
        description: str = "",
    ) -> None:
        """Register a tool callable with optional hold policy, fingerprint, and undo handler."""
        desc = description
        if not desc and fn.__doc__:
            desc = inspect.cleandoc(fn.__doc__).splitlines()[0]
        self._tools[name] = _ToolSpec(
            name=name,
            fn=fn,
            hold=hold,
            fingerprint=fingerprint,
            undo=undo,
            description=desc,
        )

    def tool(
        self,
        *,
        name: str | None = None,
        hold: bool | Callable[[dict[str, Any]], bool] = True,
        fingerprint: Callable[[dict[str, Any]], Any] | None = None,
        undo: Callable[[dict[str, Any], Any], Any] | None = None,
        description: str = "",
    ) -> Callable[[_F], _F]:
        """Decorator that registers a function as a gated tool."""

        def decorator(fn: _F) -> _F:
            tool_name = name if name is not None else fn.__name__
            self.register(
                tool_name,
                fn,
                hold=hold,
                fingerprint=fingerprint,
                undo=undo,
                description=description,
            )
            return fn

        return decorator

    def tool_specs(self) -> list[dict[str, str]]:
        """Return ``[{"name", "description"}]`` metadata for all registered tools."""
        return [
            {"name": spec.name, "description": spec.description} for spec in self._tools.values()
        ]

    def _get_or_raise(self, code: str) -> HeldCall:
        normalized = normalize_code(code)
        call = self._store.get(normalized) if normalized is not None else None
        if call is None:
            call = self._store.get(code)
        if call is None:
            raise UnknownCode(f"Unknown code: {code}")
        return call

    def _save_new(self, record: HeldCall) -> HeldCall:
        """Store ``record`` under a new code, returning it with that code."""
        put_new: Callable[[HeldCall], bool] | None = getattr(self._store, "put_new", None)
        for _ in range(100):
            code = new_code(length=self._code_length, exists=self._store.exists)
            record = replace(record, code=code)
            if put_new is None:
                self._store.put(record)
                return record
            if put_new(record):
                return record
        raise RuntimeError("The store refused 100 new codes in a row")

    def _expire(self, call: HeldCall, decided_at: float) -> Resolution:
        expired_call = replace(
            call,
            status=Status.EXPIRED,
            reason="expired",
            decided_at=decided_at,
        )
        if not self._store.transition(expired_call, call.status):
            return self._conflict(call)
        return Resolution(
            status=Status.EXPIRED,
            code=call.code,
            reason="expired",
            _ok=False,
        )

    def _save_outcome(self, call: HeldCall, expected: Status) -> tuple[bool, str | None]:
        """Record what a handler did, returning ``(saved, error)`` instead of raising.

        The side effect has already happened, so the caller must hear about it
        even when the store cannot be written (a full disk, a locked database).
        """
        try:
            return self._store.transition(call, expected), None
        except Exception as exc:
            error = _describe(exc)
            logger.error("Could not record %s for code %s: %s", call.status.value, call.code, error)
            return False, error

    def _conflict(self, call: HeldCall) -> Resolution:
        current = self._store.get(call.code)
        status = current.status if current is not None else call.status
        return Resolution(
            status=status,
            code=call.code,
            reason=f"already {status.value}",
            _ok=False,
        )

    def call(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        meta: dict[str, Any] | None = None,
    ) -> Outcome:
        """Invoke a registered tool or hold it for human approval.

        Non-held calls execute immediately and propagate any exception raised by
        the tool so the caller's tool loop can handle it. If a non-held tool
        registers an undo handler, its execution is still recorded in the store
        as ``EXECUTED`` + ``undoable`` so the undo ledger tracks it.

        If a fingerprint function raises at hold time, the exception propagates.
        """
        spec = self._tools.get(name)
        if spec is None:
            raise UnknownTool(f"Unknown tool: {name}")

        raw_args = dict(args) if args is not None else {}
        call_args = snapshot(raw_args)
        call_meta = dict(meta) if meta is not None else {}
        should_hold = spec.hold(snapshot(call_args)) if callable(spec.hold) else bool(spec.hold)

        if not should_hold:
            result = spec.fn(**raw_args)
            if spec.undo is None:
                return Outcome(held=False, result=result, call=None)
            with self._lock:
                now = self._clock()
                record = HeldCall(
                    code="",
                    tool=name,
                    args=call_args,
                    fingerprint=None,
                    created_at=now,
                    expires_at=None,
                    status=Status.EXECUTED,
                    decided_at=now,
                    executed_at=now,
                    result=result,
                    undoable=True,
                    meta=call_meta,
                )
                try:
                    record = self._save_new(record)
                except Exception as exc:
                    reason = f"result not stored: {_describe(exc)}"
                    record = replace(record, result=None, undoable=False, reason=reason)
                    try:
                        record = self._save_new(record)
                    except Exception as exc2:
                        logger.warning(
                            "Failed to store executed call for tool %s: %s",
                            name,
                            exc2,
                        )
                        return Outcome(held=False, result=result, call=None)
            return Outcome(held=False, result=result, call=record)

        fp = (
            fingerprint(spec.fingerprint(snapshot(call_args)))
            if spec.fingerprint is not None
            else None
        )
        with self._lock:
            now = self._clock()
            expires_at = (now + self._ttl) if self._ttl is not None else None
            record = HeldCall(
                code="",
                tool=name,
                args=call_args,
                fingerprint=fp,
                created_at=now,
                expires_at=expires_at,
                status=Status.PENDING,
                undoable=spec.undo is not None,
                meta=call_meta,
            )
            record = self._save_new(record)

        if self._notifier is not None:
            try:
                self._notifier.notify(record)
            except Exception as exc:
                logger.warning("Notifier failed for code %s: %s", record.code, exc)

        return Outcome(held=True, result=None, call=record)

    def approve(self, code: str, *, force: bool = False) -> Resolution:
        """Validate expiry and fingerprint, then execute the held tool call."""
        with self._lock:
            call = self._get_or_raise(code)
            if call.status not in {Status.PENDING, Status.APPROVED}:
                return Resolution(
                    status=call.status,
                    code=call.code,
                    reason=f"already {call.status.value}",
                    _ok=False,
                )

            now = self._clock()
            decided_at = call.decided_at if call.decided_at is not None else now
            if call.is_expired(now):
                return self._expire(call, decided_at)

            spec = self._tools.get(call.tool)
            if spec is None:
                raise UnknownTool(f"Unknown tool: {call.tool}")

            if not force and (spec.fingerprint is not None or call.fingerprint is not None):
                try:
                    if spec.fingerprint is None:
                        raise LookupError(f"no fingerprint function registered for {call.tool}")
                    current_fp = fingerprint(spec.fingerprint(snapshot(call.args)))
                except Exception as exc:
                    reason = f"fingerprint check failed: {_describe(exc)}"
                    stale_call = replace(
                        call,
                        status=Status.STALE,
                        reason=reason,
                        decided_at=decided_at,
                    )
                    if not self._store.transition(stale_call, call.status):
                        return self._conflict(call)
                    return Resolution(
                        status=Status.STALE,
                        code=call.code,
                        reason=reason,
                        _ok=False,
                    )
                if current_fp != call.fingerprint:
                    reason = "fingerprint mismatch"
                    stale_call = replace(
                        call,
                        status=Status.STALE,
                        reason=reason,
                        decided_at=decided_at,
                    )
                    if not self._store.transition(stale_call, call.status):
                        return self._conflict(call)
                    return Resolution(
                        status=Status.STALE,
                        code=call.code,
                        reason=reason,
                        _ok=False,
                    )

                if call.is_expired(self._clock()):  # the check itself can be slow
                    return self._expire(call, decided_at)

            executing_call = replace(
                call,
                status=Status.EXECUTING,
                decided_at=decided_at,
            )
            run_args = snapshot(call.args)
            if not self._store.transition(executing_call, call.status):
                return self._conflict(call)

            try:
                result = spec.fn(**run_args)
            except Exception as exc:
                reason = _describe(exc)
                failed_call = replace(
                    executing_call,
                    status=Status.FAILED,
                    reason=reason,
                    executed_at=self._clock(),
                )
                saved, error = self._save_outcome(failed_call, Status.EXECUTING)
                if error is not None:
                    reason = f"{reason} (not saved, the store still says executing: {error})"
                elif not saved:
                    reason = f"{reason} ({_LOST})"
                return Resolution(
                    status=Status.FAILED,
                    code=call.code,
                    reason=reason,
                    _ok=False,
                )

            executed_call = replace(
                executing_call,
                status=Status.EXECUTED,
                result=result,
                executed_at=self._clock(),
                undoable=spec.undo is not None,
            )
            stored_reason: str | None = None
            saved, error = self._save_outcome(executed_call, Status.EXECUTING)
            if error is not None:
                stored_reason = f"result not stored: {error}"
                fallback_call = replace(
                    executed_call,
                    result=None,
                    undoable=False,
                    reason=stored_reason,
                )
                saved, error = self._save_outcome(fallback_call, Status.EXECUTING)
                if error is not None:
                    stored_reason = f"ran, but the store still says executing: {error}"
            if not saved and error is None:
                stored_reason = f"ran, but {_LOST}"
            return Resolution(
                status=Status.EXECUTED,
                code=call.code,
                result=result,
                reason=stored_reason,
                _ok=True,
            )

    def deny(self, code: str, reason: str = "") -> Resolution:
        """Deny a pending or approved-but-unexecuted call."""
        with self._lock:
            call = self._get_or_raise(code)
            if call.status not in {Status.PENDING, Status.APPROVED}:
                return Resolution(
                    status=call.status,
                    code=call.code,
                    reason=f"already {call.status.value}",
                    _ok=False,
                )

            now = self._clock()
            if call.is_expired(now):
                return self._expire(call, now)

            stored_reason = reason if reason else None
            denied_call = replace(
                call,
                status=Status.DENIED,
                reason=stored_reason,
                decided_at=now,
            )
            if not self._store.transition(denied_call, call.status):
                return self._conflict(call)
            return Resolution(
                status=Status.DENIED,
                code=call.code,
                reason=stored_reason,
                _ok=True,
            )

    def mark_approved(self, code: str) -> Resolution:
        """Mark a pending call as APPROVED without executing it (for cross-process CLI approval)."""
        with self._lock:
            call = self._get_or_raise(code)
            if call.status != Status.PENDING:
                return Resolution(
                    status=call.status,
                    code=call.code,
                    reason=f"already {call.status.value}",
                    _ok=False,
                )

            now = self._clock()
            if call.is_expired(now):
                return self._expire(call, now)

            approved_call = replace(
                call,
                status=Status.APPROVED,
                decided_at=now,
            )
            if not self._store.transition(approved_call, Status.PENDING):
                return self._conflict(call)
            return Resolution(
                status=Status.APPROVED,
                code=call.code,
                _ok=True,
            )

    def run_approved(self, *, force: bool = False) -> list[Resolution]:
        """Execute every APPROVED call in the store using the same checks as ``approve``.

        One call that cannot be processed does not stop the others: it comes back
        as a ``Resolution`` with ``ok=False`` and the error as its reason.
        """
        approved_calls = self._store.list(status=Status.APPROVED)
        results: list[Resolution] = []
        for call in approved_calls:
            try:
                results.append(self.approve(call.code, force=force))
            except UnknownTool as exc:
                results.append(
                    Resolution(
                        status=Status.APPROVED,
                        code=call.code,
                        reason=str(exc),
                        _ok=False,
                    )
                )
            except Exception as exc:
                results.append(
                    Resolution(
                        status=call.status,
                        code=call.code,
                        reason=_describe(exc),
                        _ok=False,
                    )
                )
        return results

    def expire(self) -> list[str]:
        """Mark all expired PENDING and APPROVED calls as EXPIRED and return their codes."""
        expired_codes: list[str] = []
        with self._lock:
            now = self._clock()
            candidates = self._store.list(status=Status.PENDING) + self._store.list(
                status=Status.APPROVED
            )
            for call in candidates:
                if call.is_expired(now):
                    decided_at = call.decided_at if call.decided_at is not None else now
                    expired_call = replace(
                        call,
                        status=Status.EXPIRED,
                        reason="expired",
                        decided_at=decided_at,
                    )
                    if self._store.transition(expired_call, call.status):
                        expired_codes.append(call.code)
        return expired_codes

    def pending(self) -> list[HeldCall]:
        """Return all currently PENDING calls ordered by creation time."""
        return self._store.list(status=Status.PENDING)

    def undo(self, code: str) -> Resolution:
        """Reverse a previously EXECUTED undoable call once."""
        with self._lock:
            call = self._get_or_raise(code)
            if call.status != Status.EXECUTED:
                return Resolution(
                    status=call.status,
                    code=call.code,
                    reason=f"cannot undo call in status {call.status.value}",
                    _ok=False,
                )
            if not call.undoable:
                return Resolution(
                    status=call.status,
                    code=call.code,
                    reason="call is not undoable",
                    _ok=False,
                )

            spec = self._tools.get(call.tool)
            if spec is None or spec.undo is None:
                return Resolution(
                    status=call.status,
                    code=call.code,
                    reason=f"no undo handler registered for {call.tool}",
                    _ok=False,
                )

            undoing_call = replace(call, status=Status.UNDOING)
            if not self._store.transition(undoing_call, Status.EXECUTED):
                return self._conflict(call)

            try:
                spec.undo(snapshot(call.args), call.result)
            except Exception as exc:
                reason = _describe(exc)
                saved, error = self._save_outcome(call, Status.UNDOING)
                if error is not None:
                    reason = f"{reason} (not saved, the store still says undoing: {error})"
                elif not saved:
                    reason = f"{reason} ({_LOST})"
                return Resolution(
                    status=Status.EXECUTED,
                    code=call.code,
                    reason=reason,
                    _ok=False,
                )

            undone_call = replace(
                call,
                status=Status.UNDONE,
                undone_at=self._clock(),
            )
            saved, error = self._save_outcome(undone_call, Status.UNDOING)
            undo_reason: str | None = None
            if error is not None:
                undo_reason = f"undone, but the store still says undoing: {error}"
            elif not saved:
                undo_reason = f"undone, but {_LOST}"
            return Resolution(
                status=Status.UNDONE,
                code=call.code,
                reason=undo_reason,
                _ok=True,
            )

    def ledger(self) -> list[HeldCall]:
        """Return EXECUTED and UNDONE undoable calls, newest first."""
        entries = [
            call
            for call in (
                self._store.list(status=Status.EXECUTED) + self._store.list(status=Status.UNDONE)
            )
            if call.undoable
        ]
        entries.sort(
            key=lambda c: (
                c.executed_at if c.executed_at is not None else c.created_at,
                c.created_at,
                c.code,
            ),
            reverse=True,
        )
        return entries

    def undo_last(self) -> Resolution | None:
        """Undo the most recent EXECUTED undoable call, or return None if none remain."""
        for call in self.ledger():
            if call.status == Status.EXECUTED:
                return self.undo(call.code)
        return None
