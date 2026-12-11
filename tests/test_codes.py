from __future__ import annotations

from collections.abc import Sequence

import pytest

from heldcall.codes import ALPHABET, new_code, normalize_code


class _FixedRng:
    def __init__(self, values: list[str]) -> None:
        self._values = values
        self._idx = 0

    def choice(self, seq: Sequence[str]) -> str:
        val = self._values[self._idx % len(self._values)]
        self._idx += 1
        assert val in seq
        return val


def test_alphabet_excludes_ambiguous_characters() -> None:
    for forbidden in "0o1liOIl":
        assert forbidden not in ALPHABET
    assert len(set(ALPHABET)) == len(ALPHABET)


def test_new_code_default_length_and_charset() -> None:
    code = new_code()
    assert len(code) == 5
    assert all(ch in ALPHABET for ch in code)


def test_new_code_invalid_length() -> None:
    with pytest.raises(ValueError, match="length"):
        new_code(length=0)


def test_new_code_retries_on_collision() -> None:
    rng = _FixedRng(list("aaaaabbbbb"))
    seen = {"aaaaa"}
    code = new_code(length=5, exists=seen.__contains__, rng=rng)
    assert code == "bbbbb"


def test_new_code_exhaustion_raises_runtime_error() -> None:
    rng = _FixedRng(["a"])
    with pytest.raises(RuntimeError, match="1000"):
        new_code(length=5, exists=lambda _: True, rng=rng)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("abcde", "abcde"),
        ("  ABCDE \n", "abcde"),
        ("a2z", "a2z"),
        ("a" * 16, "a" * 16),
        ("ab", None),
        ("a" * 17, None),
        ("abc0d", None),
        ("abcod", None),
        ("abc1d", None),
        ("abcld", None),
        ("abcid", None),
        ("abc-d", None),
        ("", None),
    ],
)
def test_normalize_code(raw: str, expected: str | None) -> None:
    assert normalize_code(raw) == expected
