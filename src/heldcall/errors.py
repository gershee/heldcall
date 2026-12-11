from __future__ import annotations


class HeldcallError(Exception):
    """Base exception for heldcall errors."""


class UnknownCode(HeldcallError, KeyError):
    """Raised when an operation references a hold code that does not exist."""

    def __str__(self) -> str:
        return Exception.__str__(self)


class UnknownTool(HeldcallError, KeyError):
    """Raised when invoking or approving a tool that is not registered."""

    def __str__(self) -> str:
        return Exception.__str__(self)
