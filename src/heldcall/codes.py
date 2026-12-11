from __future__ import annotations

import secrets
from collections.abc import Callable, Sequence
from typing import Protocol

ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
_ALPHABET_SET = frozenset(ALPHABET)
_MAX_ATTEMPTS = 1000


class ChoiceSource(Protocol):
    """Protocol for an object providing a `choice` method over a sequence."""

    def choice(self, seq: Sequence[str]) -> str: ...


def new_code(
    length: int = 5,
    exists: Callable[[str], bool] | None = None,
    rng: ChoiceSource = secrets,
) -> str:
    """Generate a short human-friendly approval code.

    Retries on collision if ``exists`` is provided; raises ``RuntimeError`` after
    1000 failed attempts.
    """
    if length < 1:
        raise ValueError("code length must be >= 1")
    for _ in range(_MAX_ATTEMPTS):
        candidate = "".join(rng.choice(ALPHABET) for _ in range(length))
        if exists is None or not exists(candidate):
            return candidate
    raise RuntimeError(f"Failed to generate a unique code after {_MAX_ATTEMPTS} attempts")


def normalize_code(s: str) -> str | None:
    """Strip, lowercase, and validate a code's charset and length (3-16 chars)."""
    cleaned = s.strip().lower()
    if not (3 <= len(cleaned) <= 16):
        return None
    if not all(ch in _ALPHABET_SET for ch in cleaned):
        return None
    return cleaned
