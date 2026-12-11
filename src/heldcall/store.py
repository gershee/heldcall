from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Protocol

from heldcall.models import HeldCall, Status

logger = logging.getLogger(__name__)


class Store(Protocol):
    """Persistence interface for ``HeldCall`` records."""

    def put(self, call: HeldCall) -> None: ...

    def get(self, code: str) -> HeldCall | None: ...

    def list(self, status: Status | None = None) -> list[HeldCall]: ...

    def exists(self, code: str) -> bool: ...


class MemoryStore:
    """Thread-safe in-memory store."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, HeldCall] = {}

    def put(self, call: HeldCall) -> None:
        with self._lock:
            self._items[call.code] = call

    def get(self, code: str) -> HeldCall | None:
        with self._lock:
            return self._items.get(code)

    def list(self, status: Status | None = None) -> list[HeldCall]:
        with self._lock:
            items = list(self._items.values())
        if status is not None:
            items = [item for item in items if item.status == status]
        items.sort(key=lambda item: (item.created_at, item.code))
        return items

    def exists(self, code: str) -> bool:
        with self._lock:
            return code in self._items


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

    def put(self, call: HeldCall) -> None:
        target = self._path_for(call.code)
        if target is None:
            raise ValueError(f"Invalid code for file store: {call.code!r}")
        payload = json.dumps(call.to_dict(), indent=2, sort_keys=True)
        with self._lock:
            self._dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{call.code}.",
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

    def get(self, code: str) -> HeldCall | None:
        target = self._path_for(code)
        if target is None:
            return None
        try:
            raw = target.read_text(encoding="utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise TypeError("Expected JSON object")
            return HeldCall.from_dict(data)
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            logger.warning("Skipping unreadable or corrupt file %s: %s", target, exc)
            return None

    def list(self, status: Status | None = None) -> list[HeldCall]:
        results: list[HeldCall] = []
        if not self._dir.exists():
            return results
        for entry in sorted(self._dir.glob("*.json")):
            if entry.name.startswith("."):
                continue
            try:
                raw = entry.read_text(encoding="utf-8")
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise TypeError("Expected JSON object")
                call = HeldCall.from_dict(data)
            except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                logger.warning("Skipping unreadable or corrupt file %s: %s", entry, exc)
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
        try:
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

    def get(self, code: str) -> HeldCall | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT data FROM held_calls WHERE code = ?",
                (code,),
            ).fetchone()
        if row is None:
            return None
        data = json.loads(str(row[0]))
        return HeldCall.from_dict(data)

    def list(self, status: Status | None = None) -> list[HeldCall]:
        with self._lock, self._connect() as conn:
            if status is None:
                rows = conn.execute(
                    "SELECT data FROM held_calls ORDER BY created_at ASC, code ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT data FROM held_calls
                    WHERE status = ?
                    ORDER BY created_at ASC, code ASC
                    """,
                    (status.value,),
                ).fetchall()
        return [HeldCall.from_dict(json.loads(str(row[0]))) for row in rows]

    def exists(self, code: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM held_calls WHERE code = ?",
                (code,),
            ).fetchone()
        return row is not None
