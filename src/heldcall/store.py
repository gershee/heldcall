from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import Protocol

from heldcall.models import HeldCall, Status, snapshot

logger = logging.getLogger(__name__)


def _decode(raw: bytes, code: str) -> HeldCall:
    """Parse one stored record, raising if it is damaged or belongs to another code."""
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise TypeError("Expected JSON object")
    call = HeldCall.from_dict(data)
    if call.code != code:
        raise ValueError(f"Record is for code {call.code!r}")
    return call


class Store(Protocol):
    """Persistence interface for ``HeldCall`` records.

    A store may also have ``put_new(call) -> bool``: save a new record only if its code
    is unused, in one atomic step, and return whether it did. Without it, two
    processes that pick the same code at the same moment overwrite each other.
    """

    def put(self, call: HeldCall) -> None: ...

    def get(self, code: str) -> HeldCall | None: ...

    def list(self, status: Status | None = None) -> list[HeldCall]: ...

    def exists(self, code: str) -> bool: ...

    def transition(self, call: HeldCall, expected: Status) -> bool:
        """Replace the stored record with ``call`` only if its status is still ``expected``.

        Return whether it was replaced. The check and the write must be one atomic
        step for every process using the store: this is what stops a second run.
        """
        ...


def _detached(call: HeldCall) -> HeldCall:
    return replace(call, args=snapshot(call.args))


class MemoryStore:
    """Thread-safe in-memory store."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, HeldCall] = {}

    def put(self, call: HeldCall) -> None:
        with self._lock:
            self._items[call.code] = _detached(call)

    def put_new(self, call: HeldCall) -> bool:
        with self._lock:
            if call.code in self._items:
                return False
            self._items[call.code] = _detached(call)
            return True

    def get(self, code: str) -> HeldCall | None:
        with self._lock:
            call = self._items.get(code)
        return None if call is None else _detached(call)

    def list(self, status: Status | None = None) -> list[HeldCall]:
        with self._lock:
            items = list(self._items.values())
        if status is not None:
            items = [item for item in items if item.status == status]
        items.sort(key=lambda item: (item.created_at, item.code))
        return [_detached(item) for item in items]

    def exists(self, code: str) -> bool:
        with self._lock:
            return code in self._items

    def transition(self, call: HeldCall, expected: Status) -> bool:
        with self._lock:
            current = self._items.get(call.code)
            if current is None or current.status != expected:
                return False
            self._items[call.code] = _detached(call)
            return True


class JsonDirStore:
    """File-per-code JSON directory store with atomic writes."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self._dir = Path(path)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _path_for(self, code: str) -> Path | None:
        if not code or "/" in code or "\\" in code or code in {".", ".."}:
            return None
        return self._dir / f"{code}.json"

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        self._dir.mkdir(parents=True, exist_ok=True)
        lock_path = self._dir / ".lock"
        with open(lock_path, "a+b") as handle:
            if sys.platform == "win32":  # pragma: no cover
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _write_atomic(self, target: Path, code: str, payload: str) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{code}.",
            suffix=".tmp",
            dir=self._dir,
            text=True,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp_name)
            raise
        self._sync_dir()

    def _sync_dir(self) -> None:
        """Flush the rename too, so a claim is not lost if the machine goes down."""
        if sys.platform == "win32":  # pragma: no cover
            return
        with suppress(OSError):
            fd = os.open(self._dir, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def _read_file(self, path: Path) -> HeldCall | None:
        try:
            return _decode(path.read_bytes(), path.stem)
        except FileNotFoundError:
            return None
        except Exception as exc:
            logger.warning("Skipping unreadable or corrupt file %s: %s", path, exc)
            return None

    def put(self, call: HeldCall) -> None:
        target = self._path_for(call.code)
        if target is None:
            raise ValueError(f"Invalid code for file store: {call.code!r}")
        payload = json.dumps(call.to_dict(), indent=2, sort_keys=True)
        with self._lock, self._file_lock():
            self._write_atomic(target, call.code, payload)

    def put_new(self, call: HeldCall) -> bool:
        target = self._path_for(call.code)
        if target is None:
            raise ValueError(f"Invalid code for file store: {call.code!r}")
        payload = json.dumps(call.to_dict(), indent=2, sort_keys=True)
        with self._lock, self._file_lock():
            if target.exists():
                return False
            self._write_atomic(target, call.code, payload)
            return True

    def transition(self, call: HeldCall, expected: Status) -> bool:
        target = self._path_for(call.code)
        if target is None:
            return False
        payload = json.dumps(call.to_dict(), indent=2, sort_keys=True)
        with self._lock, self._file_lock():
            current = self._read_file(target)
            if current is None or current.status != expected:
                return False
            self._write_atomic(target, call.code, payload)
            return True

    def get(self, code: str) -> HeldCall | None:
        target = self._path_for(code)
        if target is None:
            return None
        return self._read_file(target)

    def list(self, status: Status | None = None) -> list[HeldCall]:
        results: list[HeldCall] = []
        if not self._dir.exists():
            return results
        for entry in sorted(self._dir.glob("*.json")):
            if entry.name.startswith("."):
                continue
            call = self._read_file(entry)
            if call is None:
                continue
            if status is None or call.status == status:
                results.append(call)
        results.sort(key=lambda item: (item.created_at, item.code))
        return results

    def exists(self, code: str) -> bool:
        target = self._path_for(code)
        return target is not None and target.is_file()


class SqliteStore:
    """Thread-safe SQLite store supporting file paths and ``":memory:"``."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self._lock = threading.Lock()
        self._is_memory = str(path) == ":memory:"
        self._path: str
        self._mem_conn: sqlite3.Connection | None = None

        if self._is_memory:
            self._path = ":memory:"
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._mem_conn.text_factory = bytes
        else:
            file_path = Path(path)
            file_path.parent.mkdir(parents=True, exist_ok=True)
            self._path = str(file_path)

        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS held_calls (
                    code TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    data TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_held_calls_status_created
                ON held_calls (status, created_at)
                """
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._mem_conn is not None:
            with self._mem_conn:
                yield self._mem_conn
            return

        conn = sqlite3.connect(self._path, timeout=30.0)
        conn.text_factory = bytes  # decoded per row, so one damaged row can't fail a whole query
        try:
            # The default can lose the last commit in a power cut, which would undo a claim.
            conn.execute("PRAGMA synchronous = EXTRA")
            with conn:
                yield conn
        finally:
            conn.close()

    def close(self) -> None:
        """Close the underlying connection (for ``":memory:"`` stores)."""
        with self._lock:
            if self._mem_conn is not None:
                self._mem_conn.close()
                self._mem_conn = None

    def put(self, call: HeldCall) -> None:
        payload = json.dumps(call.to_dict(), sort_keys=True)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO held_calls (code, status, created_at, data)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    status = excluded.status,
                    created_at = excluded.created_at,
                    data = excluded.data
                """,
                (call.code, call.status.value, call.created_at, payload),
            )

    def put_new(self, call: HeldCall) -> bool:
        payload = json.dumps(call.to_dict(), sort_keys=True)
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO held_calls (code, status, created_at, data)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(code) DO NOTHING
                """,
                (call.code, call.status.value, call.created_at, payload),
            )
        return cursor.rowcount == 1

    def _decode(self, raw: object, code: str) -> HeldCall | None:
        try:
            return _decode(raw if isinstance(raw, bytes) else str(raw).encode(), code)
        except Exception as exc:
            logger.warning("Skipping corrupt row %s in %s: %s", code, self._path, exc)
            return None

    def transition(self, call: HeldCall, expected: Status) -> bool:
        payload = json.dumps(call.to_dict(), sort_keys=True)
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE held_calls
                SET status = ?, created_at = ?, data = ?
                WHERE code = ? AND status = ?
                """,
                (call.status.value, call.created_at, payload, call.code, expected.value),
            )
        return cursor.rowcount == 1

    def get(self, code: str) -> HeldCall | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT data FROM held_calls WHERE code = ?",
                (code,),
            ).fetchone()
        if row is None:
            return None
        return self._decode(row[0], code)

    def list(self, status: Status | None = None) -> list[HeldCall]:
        with self._lock, self._connect() as conn:
            if status is None:
                rows = conn.execute(
                    "SELECT code, data FROM held_calls ORDER BY created_at ASC, code ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT code, data FROM held_calls
                    WHERE status = ?
                    ORDER BY created_at ASC, code ASC
                    """,
                    (status.value,),
                ).fetchall()
        results: list[HeldCall] = []
        for row_code, raw_data in rows:
            code = row_code if isinstance(row_code, bytes) else str(row_code).encode()
            call = self._decode(raw_data, code.decode("utf-8", "backslashreplace"))
            if call is not None:
                results.append(call)
        return results

    def exists(self, code: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM held_calls WHERE code = ?",
                (code,),
            ).fetchone()
        return row is not None
