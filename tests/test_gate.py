from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from heldcall.errors import UnknownCode, UnknownTool
from heldcall.fingerprint import file_fingerprint
from heldcall.gate import Gate
from heldcall.models import HeldCall, Status
from heldcall.notify import CallbackNotifier
from heldcall.store import JsonDirStore, MemoryStore, SqliteStore
from tests.conftest import FakeClock


def test_register_decorator_and_tool_specs() -> None:
    gate = Gate()

    @gate.tool(hold=True)
    def delete_file(path: str) -> str:
        """Remove a file from disk."""
        return path

    gate.register("ping", lambda: "pong", hold=False, description="Health check")

    specs = gate.tool_specs()
    assert specs == [
        {"name": "delete_file", "description": "Remove a file from disk."},
        {"name": "ping", "description": "Health check"},
    ]


def test_unknown_tool_and_unknown_code() -> None:
    gate = Gate()
    with pytest.raises(UnknownTool) as exc_tool:
        gate.call("missing_tool", {})
    assert isinstance(exc_tool.value, KeyError)
    assert "missing_tool" in str(exc_tool.value)

    with pytest.raises(UnknownCode) as exc_code:
        gate.approve("abcde")
    assert isinstance(exc_code.value, KeyError)
    assert "abcde" in str(exc_code.value)

    with pytest.raises(UnknownCode):
        gate.deny("abcde")

    with pytest.raises(UnknownCode):
        gate.mark_approved("abcde")

    with pytest.raises(UnknownCode):
        gate.undo("abcde")


def test_approve_happy_path_and_notifier_called_once() -> None:
    clock = FakeClock()
    notified: list[str] = []
    executed: list[str] = []

    gate = Gate(
        store=MemoryStore(),
        notifier=CallbackNotifier(lambda c: notified.append(c.code)),
        ttl=60.0,
        clock=clock,
    )

    @gate.tool(hold=True)
    def run_job(name: str) -> str:
        executed.append(name)
        return f"ran:{name}"

    out = gate.call("run_job", {"name": "nightly"}, meta={"tool_call_id": "tc_1"})
    assert out.held is True
    assert out.call is not None
    code = out.call.code
    assert notified == [code]
    assert executed == []
    assert [c.code for c in gate.pending()] == [code]

    # Case-insensitive + whitespace code normalization on approve
    res = gate.approve(f"  {code.upper()} ")
    assert res.ok is True
    assert res.status == Status.EXECUTED
    assert res.result == "ran:nightly"
    assert executed == ["nightly"]
    assert notified == [code]  # notifier not called on approve
    assert gate.pending() == []

    # Double approve does not execute twice
    res2 = gate.approve(code)
    assert res2.ok is False
    assert res2.status == Status.EXECUTED
    assert res2.reason == "already executed"
    assert executed == ["nightly"]


def test_notifier_exception_swallowed() -> None:
    def broken(_call: HeldCall) -> None:
        raise RuntimeError("webhook exploded")

    gate = Gate(notifier=CallbackNotifier(broken))
    gate.register("t", lambda: "ok", hold=True)
    out = gate.call("t")
    assert out.held is True
    assert out.call is not None
    assert gate.store.exists(out.call.code)


def test_deny_and_state_guards() -> None:
    clock = FakeClock()
    gate = Gate(ttl=60.0, clock=clock)
    gate.register("t", lambda: "ok", hold=True)

    out = gate.call("t")
    assert out.call is not None
    code = out.call.code

    res = gate.deny(code, reason="too risky")
    assert res.ok is True
    assert res.status == Status.DENIED
    assert res.reason == "too risky"

    # Denying or approving an already denied call fails cleanly
    again = gate.deny(code)
    assert again.ok is False
    assert again.status == Status.DENIED
    assert again.reason == "already denied"

    appr = gate.approve(code)
    assert appr.ok is False
    assert appr.status == Status.DENIED

    # Deny after expiry marks EXPIRED
    out2 = gate.call("t")
    assert out2.call is not None
    clock.advance(61.0)
    expired_deny = gate.deny(out2.call.code)
    assert expired_deny.ok is False
    assert expired_deny.status == Status.EXPIRED


def test_expiry_on_approve_mark_approved_and_sweep() -> None:
    clock = FakeClock()
    gate = Gate(ttl=30.0, clock=clock)
    gate.register("t", lambda: "ok", hold=True)

    c1 = gate.call("t").call
    c2 = gate.call("t").call
    c3 = gate.call("t").call
    c4 = gate.call("t").call
    assert c1 and c2 and c3 and c4

    assert gate.mark_approved(c4.code).ok is True

    clock.advance(30.0)

    r1 = gate.approve(c1.code)
    assert r1.ok is False
    assert r1.status == Status.EXPIRED

    r2 = gate.mark_approved(c2.code)
    assert r2.ok is False
    assert r2.status == Status.EXPIRED

    swept = gate.expire()
    assert set(swept) == {c3.code, c4.code}
    stored_c3 = gate.store.get(c3.code)
    stored_c4 = gate.store.get(c4.code)
    assert stored_c3 is not None and stored_c3.status == Status.EXPIRED
    assert stored_c4 is not None and stored_c4.status == Status.EXPIRED


def test_fingerprint_stale_force_and_exceptions(tmp_path: Path) -> None:
    target = tmp_path / "data.txt"
    target.write_text("v1", encoding="utf-8")

    gate = Gate()
    deleted: list[str] = []

    @gate.tool(hold=True, fingerprint=lambda args: file_fingerprint(args["path"]))
    def delete_file(path: str) -> str:
        deleted.append(path)
        return "deleted"

    # Unchanged -> executes
    out_ok = gate.call("delete_file", {"path": str(target)})
    assert out_ok.call is not None
    assert gate.approve(out_ok.call.code).ok is True
    assert len(deleted) == 1

    # Changed -> STALE
    out_stale = gate.call("delete_file", {"path": str(target)})
    assert out_stale.call is not None
    target.write_text("v2", encoding="utf-8")
    res_stale = gate.approve(out_stale.call.code)
    assert res_stale.ok is False
    assert res_stale.status == Status.STALE
    assert len(deleted) == 1

    # force=True overrides stale
    out_force = gate.call("delete_file", {"path": str(target)})
    assert out_force.call is not None
    target.write_text("v3", encoding="utf-8")
    res_force = gate.approve(out_force.call.code, force=True)
    assert res_force.ok is True
    assert res_force.status == Status.EXECUTED
    assert len(deleted) == 2

    # Fingerprint function raising at hold propagates; raising at approve -> STALE
    should_raise = {"hold": True, "approve": False}

    def flaky_fp(_args: dict[str, object]) -> str:
        if should_raise["hold"] or should_raise["approve"]:
            raise OSError("stat failed")
        return "ok"

    gate.register("flaky", lambda: "done", hold=True, fingerprint=flaky_fp)

    with pytest.raises(OSError, match="stat failed"):
        gate.call("flaky")

    should_raise["hold"] = False
    out_fp_err = gate.call("flaky")
    assert out_fp_err.call is not None
    should_raise["approve"] = True
    res_fp_err = gate.approve(out_fp_err.call.code)
    assert res_fp_err.ok is False
    assert res_fp_err.status == Status.STALE
    assert res_fp_err.reason is not None
    assert res_fp_err.reason.startswith("fingerprint check failed:")


def test_tool_raising_at_approve_vs_direct() -> None:
    gate = Gate()

    def boom() -> str:
        raise ValueError("bad input")

    gate.register("held_boom", boom, hold=True)
    gate.register("direct_boom", boom, hold=False)

    out = gate.call("held_boom")
    assert out.call is not None
    res = gate.approve(out.call.code)
    assert res.ok is False
    assert res.status == Status.FAILED
    assert res.reason == "ValueError: bad input"

    with pytest.raises(ValueError, match="bad input"):
        gate.call("direct_boom")


def test_concurrent_approve_executes_exactly_once() -> None:
    gate = Gate()
    counter = {"runs": 0}
    counter_lock = threading.Lock()

    def slow_tool() -> str:
        time.sleep(0.02)
        with counter_lock:
            counter["runs"] += 1
        return "done"

    gate.register("slow", slow_tool, hold=True)
    out = gate.call("slow")
    assert out.call is not None
    code = out.call.code

    barrier = threading.Barrier(8)

    def worker() -> bool:
        barrier.wait()
        return gate.approve(code).ok

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: worker(), range(8)))

    assert results.count(True) == 1
    assert results.count(False) == 7
    assert counter["runs"] == 1


def test_predicate_hold_and_undo_ledger() -> None:
    clock = FakeClock()
    gate = Gate(clock=clock)
    log: list[str] = []

    @gate.tool(
        hold=lambda args: int(args["amount"]) > 100,
        undo=lambda args, res: log.append(f"undo:{res}"),
    )
    def pay(amount: int) -> str:
        tx = f"tx-{amount}"
        log.append(f"pay:{tx}")
        return tx

    gate.register("readonly", lambda: "ok", hold=False)
    gate.register("irreversible", lambda: "sent", hold=True)

    # Non-held non-undoable does not appear in ledger
    ro = gate.call("readonly")
    assert ro.held is False
    assert ro.call is None
    assert gate.ledger() == []

    # Non-held undoable call executes immediately and appears in ledger
    small = gate.call("pay", {"amount": 50})
    assert small.held is False
    assert small.result == "tx-50"
    assert small.call is not None
    assert small.call.status == Status.EXECUTED
    assert small.call.undoable is True

    clock.advance(5.0)

    # Held undoable call
    big = gate.call("pay", {"amount": 250})
    assert big.held is True
    assert big.call is not None
    assert gate.approve(big.call.code).ok is True

    # Non-undoable held call cannot be undone and does not enter ledger
    irrev = gate.call("irreversible")
    assert irrev.call is not None
    assert gate.approve(irrev.call.code).ok is True
    cannot_undo = gate.undo(irrev.call.code)
    assert cannot_undo.ok is False
    assert cannot_undo.reason == "call is not undoable"

    # Ledger has newest first: big then small
    ledger = gate.ledger()
    assert [c.code for c in ledger] == [big.call.code, small.call.code]

    # undo_last undoes big, then small, then returns None
    u1 = gate.undo_last()
    assert u1 is not None and u1.ok is True and u1.code == big.call.code
    assert u1.status == Status.UNDONE

    # Undoing big a second time fails cleanly
    u1_again = gate.undo(big.call.code)
    assert u1_again.ok is False
    assert u1_again.status == Status.UNDONE

    u2 = gate.undo_last()
    assert u2 is not None and u2.ok is True and u2.code == small.call.code

    assert gate.undo_last() is None
    assert log == ["pay:tx-50", "pay:tx-250", "undo:tx-250", "undo:tx-50"]


def test_undo_raising_keeps_executed_status_and_missing_handler() -> None:
    gate = Gate()
    fail_flag = {"fail": True}

    def undo_fn(_args: dict[str, object], _res: object) -> None:
        if fail_flag["fail"]:
            raise RuntimeError("rollback failed")

    gate.register("mutate", lambda: "v1", hold=True, undo=undo_fn)
    out = gate.call("mutate")
    assert out.call is not None
    assert gate.approve(out.call.code).ok is True

    res = gate.undo(out.call.code)
    assert res.ok is False
    assert res.status == Status.EXECUTED
    assert res.reason == "RuntimeError: rollback failed"

    stored = gate.store.get(out.call.code)
    assert stored is not None and stored.status == Status.EXECUTED

    # A second gate without undo handler registered reports no undo handler
    other_gate = Gate(store=gate.store)
    no_handler = other_gate.undo(out.call.code)
    assert no_handler.ok is False
    assert no_handler.reason is not None
    assert "no undo handler" in no_handler.reason


@pytest.mark.parametrize("store_kind", ["jsondir", "sqlite"])
def test_cross_process_mark_approved_and_run_approved(
    store_kind: str,
    tmp_path: Path,
) -> None:
    clock = FakeClock()

    def make_store() -> JsonDirStore | SqliteStore:
        if store_kind == "jsondir":
            return JsonDirStore(tmp_path / "shared_dir")
        return SqliteStore(tmp_path / "shared.db")

    executed: list[str] = []
    agent_gate = Gate(store=make_store(), clock=clock)

    @agent_gate.tool(hold=True)
    def deploy(env: str) -> str:
        executed.append(env)
        return f"deployed:{env}"

    out = agent_gate.call("deploy", {"env": "staging"})
    assert out.held and out.call is not None
    code = out.call.code

    # Separate process / CLI gate with no registered tools marks APPROVED
    cli_gate = Gate(store=make_store(), notifier=None, clock=clock)
    mark = cli_gate.mark_approved(code)
    assert mark.ok is True
    assert mark.status == Status.APPROVED

    # Marking approved a second time fails cleanly
    mark2 = cli_gate.mark_approved(code)
    assert mark2.ok is False
    assert mark2.status == Status.APPROVED

    # Calling approve on CLI gate (no tools registered) raises UnknownTool
    with pytest.raises(UnknownTool):
        cli_gate.approve(code)

    # Agent process picks up APPROVED calls and executes them
    results = agent_gate.run_approved()
    assert len(results) == 1
    assert results[0].ok is True
    assert results[0].status == Status.EXECUTED
    assert results[0].result == "deployed:staging"
    assert executed == ["staging"]
    assert agent_gate.run_approved() == []
