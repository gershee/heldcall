from __future__ import annotations

from dataclasses import dataclass


@dataclass
class FakeClock:
    """Deterministic controllable clock for testing expiry and timestamps."""

    now: float = 1_700_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now
