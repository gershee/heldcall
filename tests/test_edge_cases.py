"""Bugs found by trying to break 0.2.0: each test failed before its fix."""

from __future__ import annotations

import io
import json
import sqlite3
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import heldcall.gate
from heldcall.adapters import run_openai_tool_calls
from heldcall.gate import Gate
from heldcall.models import HeldCall, Status
from heldcall.notify import CallbackNotifier, StdoutNotifier, WebhookNotifier
from heldcall.store import JsonDirStore, MemoryStore, SqliteStore
from tests.conftest import FakeClock

AnyStore = MemoryStore | JsonDirStore | SqliteStore


@pytest.fixture(params=["memory", "json", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> AnyStore:
    if request.param == "memory":
        return MemoryStore()
    if request.param == "json":
        return JsonDirStore(tmp_path / "s")
    return SqliteStore(tmp_path / "s.db")


@pytest.fixture(params=["json", "sqlite"])
def disk_store(request: pytest.FixtureRequest, tmp_path: Path) -> JsonDirStore | SqliteStore:
    if request.param == "json":
        return JsonDirStore(tmp_path / "s")
    return SqliteStore(tmp_path / "s.db")


def _hold(gate: Gate, name: str, args: dict[str, Any] | None = None) -> str:
    out = gate.call(name, args)
    assert out.call is not None
    return out.call.code


def _rewrite(store: AnyStore, tmp_path: Path, code: str, edit: Callable[[bytes], bytes]) -> None:
    """Change the stored bytes of one record behind the store's back."""
    if isinstance(store, JsonDirStore):
        path = tmp_path / "s" / f"{code}.json"
        path.write_bytes(edit(path.read_bytes()))
        return
    conn = sqlite3.connect(tmp_path / "s.db")
    conn.text_factory = bytes
    (raw,) = conn.execute("SELECT data FROM held_calls WHERE code = ?", (code,)).fetchone()
    conn.execute("UPDATE held_calls SET data = CAST(? AS TEXT) WHERE code = ?", (edit(raw), code))
    conn.commit()
    conn.close()


def _remove(store: AnyStore, tmp_path: Path, code: str) -> None:
    if isinstance(store, MemoryStore):
        del store._items[code]
    elif isinstance(store, JsonDirStore):
        (tmp_path / "s" / f"{code}.json").unlink()
    else:
        conn = sqlite3.connect(tmp_path / "s.db")
        conn.execute("DELETE FROM held_calls WHERE code = ?", (code,))
        conn.commit()
        conn.close()


def test_same_code_picked_by_two_processes(
    store: AnyStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Approving one call must never run another that landed on the same code."""
    ran: list[str] = []
    first, second = Gate(store=store), Gate(store=store)
    for gate in (first, second):
        gate.register("pay", lambda to: ran.append(to))

    codes = iter(["aaaaa", "aaaaa", "bbbbb"])
    held: dict[str, str] = {}

    def racing_code(length: int, exists: Callable[[str], bool]) -> str:
        code = next(codes)
        assert not exists(code)
        if not held:
            held["second"] = ""
            held["second"] = _hold(second, "pay", {"to": "second"})
        return code

    monkeypatch.setattr(heldcall.gate, "new_code", racing_code)
    held["first"] = _hold(first, "pay", {"to": "first"})

    assert held["first"] != held["second"]
    first.approve(held["second"])
    assert ran == ["second"]
    first.approve(held["first"])
    assert ran == ["second", "first"]


def test_custom_store_without_put_new_still_works() -> None:
    class PutOnly:
        def __init__(self) -> None:
            inner = MemoryStore()
            self.put, self.get, self.list = inner.put, inner.get, inner.list
            self.exists, self.transition = inner.exists, inner.transition

    gate = Gate(store=PutOnly())
    gate.register("pay", lambda: "ok")
    assert gate.approve(_hold(gate, "pay")).ok


@pytest.mark.parametrize("fails", [False, True])
def test_record_gone_while_tool_runs(store: AnyStore, tmp_path: Path, fails: bool) -> None:
    """The tool ran, so the caller must not hear "already pending"."""
    gate = Gate(store=store)

    def pay() -> str:
        _remove(store, tmp_path, code)
        if fails:
            raise RuntimeError("card declined")
        return "receipt"

    gate.register("pay", pay)
    code = _hold(gate, "pay")
    res = gate.approve(code)
    assert "not saved" in (res.reason or "")
    if fails:
        assert (res.ok, res.status) == (False, Status.FAILED)
        assert "card declined" in (res.reason or "")
    else:
        assert (res.ok, res.status, res.result) == (True, Status.EXECUTED, "receipt")


@pytest.mark.parametrize("fails", [False, True])
def test_record_gone_while_undo_runs(store: AnyStore, tmp_path: Path, fails: bool) -> None:
    gate = Gate(store=store)

    def refund(_args: dict[str, Any], _result: Any) -> None:
        _remove(store, tmp_path, code)
        if fails:
            raise RuntimeError("refund refused")

    gate.register("pay", lambda: "ok", undo=refund)
    code = _hold(gate, "pay")
    gate.approve(code)
    res = gate.undo(code)
    assert res.ok is not fails
    assert "not saved" in (res.reason or "")


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(lambda raw: raw.replace(b"badrow", b"bad\xffrow"), id="not-utf8"),
        pytest.param(lambda _raw: b"[" * 200_000, id="too-deep"),
        pytest.param(
            lambda raw: raw.replace(b'"undone_at": null', b'"undone_at": 1' + b"0" * 400),
            id="huge-number",
        ),
        pytest.param(
            lambda raw: raw.replace(b'"undone_at": null', b'"undone_at": NaN'), id="nan-time"
        ),
    ],
)
def test_damaged_record_does_not_block_the_queue(
    disk_store: JsonDirStore | SqliteStore, tmp_path: Path, edit: Callable[[bytes], bytes]
) -> None:
    ran: list[str] = []
    gate = Gate(store=disk_store)
    gate.register("pay", lambda to: ran.append(to))
    good, bad = _hold(gate, "pay", {"to": "good"}), _hold(gate, "pay", {"to": "badrow"})
    gate.mark_approved(good)
    gate.mark_approved(bad)
    _rewrite(disk_store, tmp_path, bad, edit)

    assert disk_store.get(bad) is None
    assert [call.code for call in disk_store.list()] == [good]
    assert [res.code for res in gate.run_approved()] == [good]
    assert ran == ["good"]


def test_record_with_another_calls_code_is_skipped(
    disk_store: JsonDirStore | SqliteStore, tmp_path: Path
) -> None:
    ran: list[str] = []
    gate = Gate(store=disk_store)
    gate.register("pay", lambda to: ran.append(to))
    one, two = _hold(gate, "pay", {"to": "one"}), _hold(gate, "pay", {"to": "two"})
    _rewrite(disk_store, tmp_path, two, lambda raw: raw.replace(two.encode(), one.encode()))
    with pytest.raises(KeyError):
        gate.approve(two)
    assert gate.approve(one).ok
    assert ran == ["one"]


def test_what_was_approved_is_what_runs(store: AnyStore) -> None:
    """Nobody can change a held call's arguments by keeping a reference to them."""
    ran: list[list[str]] = []
    gate = Gate(store=store, notifier=CallbackNotifier(lambda c: c.args["to"].append("notifier")))
    gate.register("send", lambda to: ran.append(list(to)))
    args = {"to": ["bob"]}
    code = _hold(gate, "send", args)
    args["to"].append("caller")
    gate.pending()[0].args["to"].append("reviewer")
    gate.approve(code)
    assert ran == [["bob"]]


@pytest.mark.parametrize("hold", [True, False])
def test_undo_gets_the_arguments_the_tool_was_given(store: AnyStore, hold: bool) -> None:
    undone: list[Any] = []
    gate = Gate(store=store)

    def ship(items: list[int]) -> str:
        items.clear()
        return "ok"

    gate.register("ship", ship, hold=hold, undo=lambda args, _r: undone.append(args))
    out = gate.call("ship", {"items": [1, 2]})
    assert out.call is not None
    if hold:
        gate.approve(out.call.code)
    gate.undo(out.call.code)
    assert undone == [{"items": [1, 2]}]


def test_sqlite_claim_survives_a_power_cut(tmp_path: Path) -> None:
    """EXTRA (3) also flushes the journal's deletion. FULL (2), the default, does not."""
    with SqliteStore(tmp_path / "s.db")._connect() as conn:
        assert conn.execute("PRAGMA synchronous").fetchone() == (3,)


def test_expiry_during_the_fingerprint_check(store: AnyStore) -> None:
    """Checking a big file can take longer than the time that was left."""
    clock = FakeClock()
    check_takes = 0.0
    ran: list[int] = []
    gate = Gate(store=store, ttl=10, clock=clock)

    def slow_check(_args: dict[str, Any]) -> str:
        clock.advance(check_takes)
        return "same"

    gate.register("pay", lambda: ran.append(1), fingerprint=slow_check)
    in_time, too_late = _hold(gate, "pay"), _hold(gate, "pay")
    check_takes = 6.0
    assert gate.approve(in_time).status == Status.EXECUTED
    assert gate.approve(too_late).status == Status.EXPIRED
    assert ran == [1]


def test_fingerprint_missing_at_approval_is_stale(store: AnyStore) -> None:
    ran: list[int] = []
    agent, approver = Gate(store=store), Gate(store=store)
    agent.register("pay", lambda: ran.append(1), fingerprint=lambda _a: "v1")
    approver.register("pay", lambda: ran.append(1))
    res = approver.approve(_hold(agent, "pay"))
    assert res.status == Status.STALE
    assert "no fingerprint function" in (res.reason or "")
    assert ran == []
    assert approver.approve(_hold(agent, "pay"), force=True).ok


class _Unprintable:
    def __str__(self) -> str:
        raise ValueError("no text")

    __repr__ = __str__


def test_unprintable_fingerprint_error_is_stale(store: AnyStore) -> None:
    broken: list[int] = []

    def check(_args: dict[str, Any]) -> str:
        if broken:
            raise RuntimeError(_Unprintable())
        return "same"

    gate = Gate(store=store)
    gate.register("pay", lambda: "ok", fingerprint=check)
    code = _hold(gate, "pay")
    broken.append(1)
    assert gate.approve(code).status == Status.STALE


def test_infinite_ttl_never_expires_and_still_notifies() -> None:
    stream = io.StringIO()
    gate = Gate(ttl=float("inf"), notifier=StdoutNotifier(stream))
    gate.register("pay", lambda: "ok")
    code = _hold(gate, "pay")
    assert "expires: never" in stream.getvalue()
    assert gate.approve(code).ok


def test_dict_subclass_argument_keeps_its_type() -> None:
    gate = Gate()
    gate.register("top", lambda votes: votes.most_common(1))
    assert gate.approve(_hold(gate, "top", {"votes": Counter("aab")})).result == [("a", 2)]


def test_one_odd_call_does_not_lose_the_batch() -> None:
    """A tool ran, so its message has to come back even if a neighbour can't be shown."""
    gate = Gate()

    def fail() -> None:
        raise RuntimeError(_Unprintable())

    gate.register("pay", lambda: "paid", hold=False)
    gate.register("odd", lambda: {(1, 2): 3}, hold=False)
    gate.register("unprintable", lambda: {(1, 2): _Unprintable()}, hold=False)
    gate.register("fail", fail, hold=False)
    calls = [
        ("pay", "{}"),
        ("odd", "{}"),
        ("unprintable", "{}"),
        ("fail", "{}"),
        ("pay", '{"n": ' + "9" * 5000 + "}"),
        ("pay", '{"n": ' + "[" * 200_000 + "]" * 200_000 + "}"),
    ]
    messages = run_openai_tool_calls(
        gate,
        [
            {"id": str(i), "function": {"name": name, "arguments": args}}
            for i, (name, args) in enumerate(calls)
        ],
    )
    content = [message["content"] for message in messages]
    assert content[:4] == ["paid", "{(1, 2): 3}", "<dict>", "Error: RuntimeError"]
    assert all(text.startswith("Error: invalid JSON arguments") for text in content[4:])


def test_webhook_records_a_bad_url() -> None:
    notifier = WebhookNotifier("not a url")
    notifier.notify(HeldCall(code="abcde", tool="pay", args={}))
    assert isinstance(notifier.last_error, ValueError)


def test_stored_records_stay_readable(disk_store: JsonDirStore | SqliteStore) -> None:
    """The stricter reader still accepts everything the writer produces."""
    text = "caf\u00e9 \U0001f600 \u2028 \ud800"
    call = HeldCall(code="abcde", tool=text, args={"a": [text, None, 1.5]}, meta={"m": text})
    disk_store.put(call)
    assert disk_store.get("abcde") == call
    assert disk_store.list() == [call]
    assert json.loads(json.dumps(call.to_dict())) == call.to_dict()
