from __future__ import annotations

import pytest

from heldcall.models import HeldCall, Outcome, Resolution, Status


def test_held_call_round_trip() -> None:
    original = HeldCall(
        code="abcde",
        tool="delete_file",
        args={"path": "/tmp/a.txt"},
        fingerprint="deadbeef",
        created_at=100.0,
        expires_at=200.0,
        status=Status.EXECUTED,
        reason=None,
        decided_at=120.0,
        executed_at=121.0,
        result={"deleted": True},
        undoable=True,
        undone_at=None,
        meta={"tool_call_id": "call_1"},
    )
    as_dict = original.to_dict()
    assert as_dict["status"] == "executed"
    reconstructed = HeldCall.from_dict(as_dict)
    assert reconstructed == original


def test_held_call_from_dict_validates_mappings() -> None:
    base = HeldCall(code="abcde", tool="t", args={}).to_dict()
    bad_args = dict(base, args="not-a-dict")
    with pytest.raises(TypeError, match="args"):
        HeldCall.from_dict(bad_args)

    bad_meta = dict(base, meta="not-a-dict")
    with pytest.raises(TypeError, match="meta"):
        HeldCall.from_dict(bad_meta)


def test_is_expired() -> None:
    no_exp = HeldCall(code="abcde", tool="t", args={}, expires_at=None)
    assert not no_exp.is_expired(999999.0)

    exp = HeldCall(code="abcde", tool="t", args={}, expires_at=100.0)
    assert not exp.is_expired(99.9)
    assert exp.is_expired(100.0)
    assert exp.is_expired(101.0)


def test_outcome_message() -> None:
    call = HeldCall(code="k7m2p", tool="t", args={})
    assert Outcome(held=True, call=call).message == (
        "Held for human approval; code=k7m2p. Do not retry."
    )
    assert "code=unknown" in Outcome(held=True, call=None).message
    assert Outcome(held=False, result="done").message == "done"
    assert Outcome(held=False, result={"ok": True}).message == '{"ok": true}'


def test_resolution_ok_property() -> None:
    assert Resolution(status=Status.EXECUTED, code="abcde").ok is True
    assert Resolution(status=Status.APPROVED, code="abcde").ok is True
    assert Resolution(status=Status.DENIED, code="abcde").ok is True
    assert Resolution(status=Status.UNDONE, code="abcde").ok is True
    assert Resolution(status=Status.STALE, code="abcde").ok is False
    assert Resolution(status=Status.EXPIRED, code="abcde").ok is False
    assert Resolution(status=Status.FAILED, code="abcde").ok is False
    assert Resolution(status=Status.EXECUTING, code="abcde").ok is False
    assert Resolution(status=Status.UNDOING, code="abcde").ok is False
    assert Resolution(status=Status.EXECUTED, code="abcde", _ok=False).ok is False
