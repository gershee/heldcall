from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any


def fingerprint(value: Any) -> str:
    """Return a SHA-256 hex digest representing ``value``.

    ``bytes`` are hashed directly; all other values (including ``str``) are
    canonicalized as JSON (sorted keys, compact separators, ``default=str``)
    before hashing.
    """
    if isinstance(value, bytes):
        return hashlib.sha256(value).hexdigest()
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def file_fingerprint(path: str | os.PathLike[str]) -> str:
    """Return the SHA-256 hex digest of a file's contents, or ``"missing"`` if absent."""
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        return "missing"
    return hashlib.sha256(data).hexdigest()
