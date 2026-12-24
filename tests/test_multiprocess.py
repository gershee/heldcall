from __future__ import annotations

import multiprocessing as mp
import os
import time
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Barrier
from pathlib import Path

import pytest

from heldcall.gate import Gate
from heldcall.models import Status
from heldcall.store import JsonDirStore, SqliteStore


def _make_store(kind: str, root: str) -> JsonDirStore | SqliteStore:
    base = Path(root)
    if kind == "sqlite":
        return SqliteStore(base / "s.db")
    return JsonDirStore(base / "s")


def _count_lines(path: Path) -> int:
    if not path.exists():
        return 0
    return len(path.read_text(encoding="utf-8").splitlines())


def _approver_worker(
    kind: str,
    root: str,
    code: str,
    barrier: Barrier,
    results: Queue[tuple[bool, str, str | None]],
) -> None:
    gate = Gate(store=_make_store(kind, root))
    log_path = Path(root) / "runs.log"

    def pay() -> str:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write("ran\n")
            handle.flush()
        time.sleep(0.2)
        return "ok"

    gate.register("pay", pay, hold=True)
    barrier.wait()
    res = gate.approve(code)
    results.put((res.ok, res.status.value, res.reason))


def _undoer_worker(
    kind: str,
    root: str,
    code: str,
    barrier: Barrier,
    results: Queue[tuple[bool, str, str | None]],
) -> None:
    gate = Gate(store=_make_store(kind, root))
    undo_log = Path(root) / "undo.log"

    def undo_pay(_args: dict[str, object], _res: object) -> None:
        with open(undo_log, "a", encoding="utf-8") as handle:
            handle.write("undone\n")
            handle.flush()
        time.sleep(0.2)

    gate.register("pay", lambda: "ok", hold=True, undo=undo_pay)
    barrier.wait()
    res = gate.undo(code)
    results.put((res.ok, res.status.value, res.reason))


def _crash_worker(kind: str, root: str, code: str) -> None:
    gate = Gate(store=_make_store(kind, root))
    log_path = Path(root) / "runs.log"

    def pay() -> str:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write("ran\n")
            handle.flush()
        os._exit(9)

    gate.register("pay", pay, hold=True)
    gate.approve(code)


@pytest.mark.parametrize("store_kind", ["sqlite", "jsondir"])
def test_multiprocess_two_approvers(store_kind: str, tmp_path: Path) -> None:
    root = str(tmp_path)
    gate = Gate(store=_make_store(store_kind, root))
    gate.register("pay", lambda: "ok", hold=True)
    out = gate.call("pay")
    assert out.call is not None
    code = out.call.code

    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(2)
    results: Queue[tuple[bool, str, str | None]] = ctx.Queue()
    procs = [
        ctx.Process(target=_approver_worker, args=(store_kind, root, code, barrier, results))
        for _ in range(2)
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=10.0)
        assert proc.exitcode == 0

    outcomes = [results.get(timeout=2.0) for _ in range(2)]
    assert [item[0] for item in outcomes].count(True) == 1
    assert [item[0] for item in outcomes].count(False) == 1
    assert _count_lines(tmp_path / "runs.log") == 1


@pytest.mark.parametrize("store_kind", ["sqlite", "jsondir"])
def test_multiprocess_two_undoers(store_kind: str, tmp_path: Path) -> None:
    root = str(tmp_path)
    gate = Gate(store=_make_store(store_kind, root))
    gate.register("pay", lambda: "ok", hold=True, undo=lambda _a, _r: None)
    out = gate.call("pay")
    assert out.call is not None
    code = out.call.code
    assert gate.approve(code).ok is True

    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(2)
    results: Queue[tuple[bool, str, str | None]] = ctx.Queue()
    procs = [
        ctx.Process(target=_undoer_worker, args=(store_kind, root, code, barrier, results))
        for _ in range(2)
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=10.0)
        assert proc.exitcode == 0

    outcomes = [results.get(timeout=2.0) for _ in range(2)]
    assert [item[0] for item in outcomes].count(True) == 1
    assert [item[0] for item in outcomes].count(False) == 1
    assert _count_lines(tmp_path / "undo.log") == 1
    assert gate.undo(code).ok is False


@pytest.mark.parametrize("store_kind", ["sqlite", "jsondir"])
def test_multiprocess_crash_after_side_effect(store_kind: str, tmp_path: Path) -> None:
    root = str(tmp_path)
    gate = Gate(store=_make_store(store_kind, root))
    gate.register("pay", lambda: "ok", hold=True)
    out = gate.call("pay")
    assert out.call is not None
    code = out.call.code

    ctx = mp.get_context("spawn")
    proc = ctx.Process(target=_crash_worker, args=(store_kind, root, code))
    proc.start()
    proc.join(timeout=10.0)
    assert proc.exitcode == 9

    stored = gate.store.get(code)
    assert stored is not None
    assert stored.status == Status.EXECUTING

    for res in (gate.approve(code), gate.deny(code), gate.mark_approved(code)):
        assert res.ok is False
        assert res.status == Status.EXECUTING
        assert res.reason == "already executing"

    assert gate.run_approved() == []
    assert _count_lines(tmp_path / "runs.log") == 1
