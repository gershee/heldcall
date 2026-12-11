from __future__ import annotations

from pathlib import Path

from heldcall.fingerprint import file_fingerprint, fingerprint


def test_fingerprint_canonical_json_key_order() -> None:
    a = fingerprint({"b": 2, "a": 1, "nested": {"y": True, "x": [1, 2]}})
    b = fingerprint({"nested": {"x": [1, 2], "y": True}, "a": 1, "b": 2})
    assert a == b
    assert len(a) == 64


def test_fingerprint_bytes_vs_str() -> None:
    fp_bytes = fingerprint(b"hello")
    fp_str = fingerprint("hello")
    assert fp_bytes != fp_str
    assert fp_bytes == fingerprint(b"hello")
    assert fp_str == fingerprint("hello")


def test_fingerprint_uses_default_str_for_custom_objects() -> None:
    fp1 = fingerprint({"p": Path("/tmp/example")})
    fp2 = fingerprint({"p": "/tmp/example"})
    assert fp1 == fp2


def test_file_fingerprint(tmp_path: Path) -> None:
    target = tmp_path / "doc.txt"
    assert file_fingerprint(target) == "missing"

    target.write_bytes(b"v1")
    fp1 = file_fingerprint(target)
    assert fp1 != "missing"
    assert fp1 == fingerprint(b"v1")

    target.write_bytes(b"v2")
    fp2 = file_fingerprint(target)
    assert fp2 != fp1
