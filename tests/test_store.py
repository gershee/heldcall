from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from heldcall.models import HeldCall, Status
from heldcall.store import JsonDirStore, MemoryStore, SqliteStore, Store


@pytest.fixture(params=["memory", "jsondir", "sqlite_file", "sqlite_memory"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Store]:
    kind: str = request.param
    if kind == "memory":
        yield MemoryStore()
    elif kind == "jsondir":
        yield JsonDirStore(tmp_path / "store_dir")
    elif kind == "sqlite_file":
        yield SqliteStore(tmp_path / "store.db")
    elif kind == "sqlite_memory":
        s = SqliteStore(":memory:")
        yield s
        s.close()
    else:
        raise AssertionError(kind)


def test_store_crud_and_ordering(store: Store) -> None:
    c2 = HeldCall(code="bbbbb", tool="t2", args={"n": 2}, created_at=20.0, status=Status.PENDING)
    c1 = HeldCall(code="aaaaa", tool="t1", args={"n": 1}, created_at=10.0, status=Status.PENDING)
    c3 = HeldCall(code="ccccc", tool="t3", args={"n": 3}, created_at=15.0, status=Status.DENIED)

    assert store.get("aaaaa") is None
    assert store.exists("aaaaa") is False

    store.put(c2)
    store.put(c1)
    store.put(c3)

    assert store.exists("aaaaa") is True
    assert store.get("aaaaa") == c1
    assert [c.code for c in store.list()] == ["aaaaa", "ccccc", "bbbbb"]
    assert [c.code for c in store.list(status=Status.PENDING)] == ["aaaaa", "bbbbb"]
    assert [c.code for c in store.list(status=Status.DENIED)] == ["ccccc"]

    updated = HeldCall(
        code="aaaaa", tool="t1", args={"n": 1}, created_at=10.0, status=Status.EXECUTED
    )
    store.put(updated)
    assert store.get("aaaaa") == updated
    assert [c.code for c in store.list(status=Status.PENDING)] == ["bbbbb"]


def test_jsondir_skips_corrupt_and_hidden_files(tmp_path: Path) -> None:
    store_dir = tmp_path / "json_store"
    store = JsonDirStore(store_dir)
    valid = HeldCall(code="abcde", tool="t", args={}, created_at=1.0)
    store.put(valid)

    (store_dir / "corrupt.json").write_text("{not valid json", encoding="utf-8")
    (store_dir / "notdict.json").write_text("[1, 2, 3]", encoding="utf-8")
    (store_dir / ".hidden.json").write_text('{"code": "hhhhh"}', encoding="utf-8")

    assert store.get("corrupt") is None
    assert store.get("notdict") is None
    assert store.list() == [valid]


def test_store_transition(store: Store) -> None:
    pending = HeldCall(
        code="aaaaa", tool="t1", args={"n": 1}, created_at=10.0, status=Status.PENDING
    )
    executing = HeldCall(
        code="aaaaa", tool="t1", args={"n": 1}, created_at=10.0, status=Status.EXECUTING
    )
    executed = HeldCall(
        code="aaaaa", tool="t1", args={"n": 1}, created_at=10.0, status=Status.EXECUTED
    )

    assert store.transition(executing, Status.PENDING) is False

    store.put(pending)
    assert store.transition(executing, Status.APPROVED) is False
    assert store.get("aaaaa") == pending

    assert store.transition(executing, Status.PENDING) is True
    assert store.get("aaaaa") == executing

    assert store.transition(executed, Status.PENDING) is False
    assert store.get("aaaaa") == executing

    assert store.transition(executed, Status.EXECUTING) is True
    assert store.get("aaaaa") == executed


def test_sqlite_skips_corrupt_rows(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    db_path = tmp_path / "store.db"
    store = SqliteStore(db_path)
    valid = HeldCall(code="aaaaa", tool="t", args={}, created_at=1.0, status=Status.APPROVED)
    corrupt = HeldCall(code="bbbbb", tool="t", args={}, created_at=2.0, status=Status.APPROVED)
    notdict = HeldCall(code="ccccc", tool="t", args={}, created_at=3.0, status=Status.APPROVED)
    store.put(valid)
    store.put(corrupt)
    store.put(notdict)

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE held_calls SET data = '{bad' WHERE code = ?", (corrupt.code,))
        conn.execute("UPDATE held_calls SET data = '[1, 2, 3]' WHERE code = ?", (notdict.code,))
        conn.commit()
    finally:
        conn.close()

    with caplog.at_level(logging.WARNING, logger="heldcall.store"):
        assert store.get(corrupt.code) is None
        assert store.get(notdict.code) is None
        assert store.list() == [valid]
        assert store.list(status=Status.APPROVED) == [valid]

    assert any("bbbbb" in rec.message for rec in caplog.records)
    assert any("ccccc" in rec.message for rec in caplog.records)


def test_jsondir_invalid_codes_and_missing_dir(tmp_path: Path) -> None:
    store_dir = tmp_path / "json_store"
    store = JsonDirStore(store_dir)
    assert store.get("../escape") is None
    assert store.exists("../escape") is False
    bad = HeldCall(code="../bad", tool="t", args={})
    assert store.transition(bad, Status.PENDING) is False
    with pytest.raises(ValueError, match="Invalid code"):
        store.put(bad)

    store_dir.rmdir()
    assert store.list() == []
