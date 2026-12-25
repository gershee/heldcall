from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from heldcall.adapters import run_openai_tool_calls
from heldcall.gate import Gate
from heldcall.models import HeldCall, Status
from heldcall.store import JsonDirStore, MemoryStore, SqliteStore


class FlakyStore(MemoryStore):
    """Memory store whose writes fail like a full disk while ``full`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.full = False

    def put(self, call: HeldCall) -> None:
        if self.full:
            raise sqlite3.OperationalError("database or disk is full")
        super().put(call)

    def put_new(self, call: HeldCall) -> bool:
        if self.full:
            raise sqlite3.OperationalError("database or disk is full")
        return super().put_new(call)

    def transition(self, call: HeldCall, expected: Status) -> bool:
        if self.full:
            raise sqlite3.OperationalError("database or disk is full")
        return super().transition(call, expected)


def _held(gate: Gate, name: str) -> str:
    out = gate.call(name)
    assert out.call is not None
    return out.call.code


def _status(gate: Gate, code: str) -> Status:
    call = gate.store.get(code)
    assert call is not None
    return call.status


def test_disk_fills_during_tool_returns_result_and_never_reruns() -> None:
    store = FlakyStore()
    gate = Gate(store=store)
    runs: list[str] = []

    def pay() -> str:
        runs.append("pay")
        store.full = True
        return "receipt-1"

    gate.register("pay", pay)
    first, second = _held(gate, "pay"), _held(gate, "pay")
    gate.mark_approved(first)
    gate.mark_approved(second)

    ran, not_run = gate.run_approved()
    assert (ran.ok, ran.status, ran.result) == (True, Status.EXECUTED, "receipt-1")
    assert "still says executing" in (ran.reason or "")
    assert (not_run.ok, not_run.status) == (False, Status.APPROVED)
    assert "disk is full" in (not_run.reason or "")
    assert runs == ["pay"]

    store.full = False
    assert _status(gate, first) == Status.EXECUTING
    assert [res.code for res in gate.run_approved()] == [second]
    assert gate.approve(first).reason == "already executing"
    assert runs == ["pay", "pay"]


def test_disk_fills_during_failing_tool_keeps_the_tool_error() -> None:
    store = FlakyStore()
    gate = Gate(store=store)

    def pay() -> None:
        store.full = True
        raise RuntimeError("card declined")

    gate.register("pay", pay)
    code = _held(gate, "pay")
    res = gate.approve(code)
    assert (res.ok, res.status) == (False, Status.FAILED)
    assert "card declined" in (res.reason or "")
    assert "still says executing" in (res.reason or "")


def test_claim_that_cannot_be_written_does_not_run_the_tool() -> None:
    store = FlakyStore()
    gate = Gate(store=store)
    runs: list[int] = []
    gate.register("pay", lambda: runs.append(1))
    code = _held(gate, "pay")
    store.full = True
    with pytest.raises(sqlite3.OperationalError):
        gate.approve(code)
    assert runs == []
    assert _status(gate, code) == Status.PENDING


@pytest.mark.parametrize("fails", [False, True])
def test_disk_fills_during_undo(fails: bool) -> None:
    store = FlakyStore()
    gate = Gate(store=store)

    def undo(_args: dict[str, Any], _result: Any) -> None:
        store.full = True
        if fails:
            raise RuntimeError("refund refused")

    gate.register("pay", lambda: "ok", undo=undo)
    code = _held(gate, "pay")
    gate.approve(code)
    res = gate.undo(code)
    assert res.ok is not fails
    assert "still says undoing" in (res.reason or "")
    store.full = False
    assert gate.undo(code).ok is False


def test_non_held_result_survives_a_full_disk() -> None:
    store = FlakyStore()
    gate = Gate(store=store)

    def pay() -> str:
        store.full = True
        return "paid"

    gate.register("pay", pay, hold=False, undo=lambda _a, _r: None)
    calls = [{"id": "1", "function": {"name": "pay", "arguments": "{}"}}]
    assert run_openai_tool_calls(gate, calls)[0]["content"] == "paid"


def _deep() -> list[Any]:
    deep: list[Any] = []
    for _ in range(100_000):
        deep = [deep]
    return deep


class _BadStr(Exception):
    def __str__(self) -> str:
        raise ValueError("no text")


def _raise_bad_str() -> None:
    raise _BadStr()


@pytest.mark.parametrize("kind", ["sqlite", "json"])
def test_unstorable_outcomes_do_not_stop_the_queue(kind: str, tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "s.db") if kind == "sqlite" else JsonDirStore(tmp_path / "s")
    gate = Gate(store=store)
    gate.register("deep", _deep)
    gate.register("bad", _raise_bad_str)
    deep, bad = _held(gate, "deep"), _held(gate, "bad")
    gate.mark_approved(deep)
    gate.mark_approved(bad)

    by_code = {res.code: res for res in gate.run_approved()}
    assert by_code[deep].status == Status.EXECUTED
    assert by_code[bad].reason == "_BadStr"
    assert _status(gate, deep) == Status.EXECUTED
    assert _status(gate, bad) == Status.FAILED
    assert gate.run_approved() == []


def test_store_without_transition_is_rejected_at_start() -> None:
    class OldStore:
        def put(self, call: HeldCall) -> None: ...

    old: Any = OldStore()
    with pytest.raises(TypeError, match=r"OldStore has no transition.*0\.2\.0.*CHANGELOG"):
        Gate(store=old)


V010_RECORD = (
    '{"args": {"tag": "x"}, "code": "abcde", "created_at": 1000.0, "decided_at": %s, '
    '"executed_at": %s, "expires_at": null, "fingerprint": null, "meta": {}, "reason": null, '
    '"result": %s, "status": "%s", "tool": "pay", "undoable": true, "undone_at": null}'
)


@pytest.mark.parametrize("kind", ["sqlite", "json"])
@pytest.mark.parametrize("status", ["pending", "approved", "executed"])
def test_opens_store_written_by_0_1_0(kind: str, status: str, tmp_path: Path) -> None:
    done = status == "executed"
    raw = V010_RECORD % (
        "null" if status == "pending" else "1000.0",
        "1000.0" if done else "null",
        '"ok"' if done else "null",
        status,
    )
    store: SqliteStore | JsonDirStore
    if kind == "sqlite":
        conn = sqlite3.connect(tmp_path / "s.db")
        conn.execute(
            "CREATE TABLE held_calls (code TEXT PRIMARY KEY, status TEXT NOT NULL, "
            "created_at REAL NOT NULL, data TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO held_calls VALUES (?, ?, ?, ?)", ("abcde", status, 1000.0, raw))
        conn.commit()
        conn.close()
        store = SqliteStore(tmp_path / "s.db")
    else:
        (tmp_path / "abcde.json").write_text(raw, encoding="utf-8")
        store = JsonDirStore(tmp_path)

    runs: list[str] = []
    undone: list[Any] = []
    gate = Gate(store=store)

    def pay(tag: str) -> str:
        runs.append(tag)
        return "ok"

    gate.register("pay", pay, undo=lambda _a, r: undone.append(r))
    gate.run_approved()
    if status == "pending":
        assert runs == []
        assert gate.approve("abcde").ok
    assert gate.approve("abcde").reason == "already executed"
    assert runs == ([] if done else ["x"])
    assert gate.undo("abcde").ok
    assert len(undone) == 1
