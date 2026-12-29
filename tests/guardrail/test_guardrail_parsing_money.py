"""D1 (code fences) and D4 (exact money) behaviour."""

from __future__ import annotations

from decimal import Decimal

import pytest
from guardrail.money import MAX_AMOUNT, to_money
from guardrail.parsing import ParseError, parse_json_object

OBJ = '{"a": 1, "b": 2.50}'


# ---------------------------------------------------------------- D1: fences
def test_fences_are_rejected_by_default():
    with pytest.raises(ParseError, match="not permitted"):
        parse_json_object(f"```json\n{OBJ}\n```")


def test_single_fence_accepted_when_enabled():
    assert parse_json_object(f"```json\n{OBJ}\n```", allow_fence=True) == {
        "a": 1, "b": Decimal("2.50")
    }
    assert parse_json_object(f"  ```json  \r\n{OBJ}\r\n```  ", allow_fence=True)["a"] == 1


@pytest.mark.parametrize(
    "text",
    [
        f"Here you go:\n```json\n{OBJ}\n```",          # surrounding prose
        f"```json\n{OBJ}\n```\nHope that helps",       # trailing prose
        f"```json\n{OBJ}\n```\n```json\n{OBJ}\n```",   # two payloads
        f"```json\n{OBJ}",                             # unclosed
        f"```\n{OBJ}\n```",                            # no language tag
        f"```JSON5\n{OBJ}\n```",                       # other language
        f"```json\n{OBJ} {OBJ}\n```",                  # two objects inside one fence
        "```json\n{\"a\": 1,}\n```",                 # malformed JSON is never repaired
    ],
)
def test_ambiguous_or_malformed_fences_are_rejected(text):
    with pytest.raises(ParseError):
        parse_json_object(text, allow_fence=True)


def test_numbers_never_become_float():
    data = parse_json_object('{"x": 0.1, "y": 1e2, "z": 3}')
    assert data == {"x": Decimal("0.1"), "y": Decimal("1E+2"), "z": 3}
    assert not any(isinstance(v, float) for v in data.values())


@pytest.mark.parametrize("text", ['{"a": 1, "a": 2}', '{"o": {"k": 1, "k": 1}}'])
def test_duplicate_keys_rejected_at_any_depth(text):
    with pytest.raises(ParseError, match="duplicate key"):
        parse_json_object(text)


@pytest.mark.parametrize("const", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_constants_rejected(const):
    with pytest.raises(ParseError, match="non-finite"):
        parse_json_object(f'{{"a": {const}}}')


# ---------------------------------------------------------------- D4: money
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0.01", "0.01"),              # smallest positive amount
        ("24.99", "24.99"),
        ("24.990", "24.99"),           # exact normalisation, no rounding
        (Decimal("24.9"), "24.90"),
        (25, "25.00"),
        (Decimal("1E+2"), "100.00"),
        (str(MAX_AMOUNT), "10000.00"),  # upper boundary is inclusive
    ],
)
def test_valid_money(value, expected):
    result = to_money(value)
    assert isinstance(result, Decimal)
    assert str(result) == expected


@pytest.mark.parametrize(
    "value",
    [
        0.1,                     # binary float: rejected outright
        24.99,
        True,
        "0.00",
        "0",
        "-0.01",
        "10000.01",              # just over the cap
        "24.995",                # would need rounding
        Decimal("0.005"),
        Decimal("NaN"),
        Decimal("Infinity"),
        "NaN",
        "1e3",                   # exponent strings are not accepted as text
        "$5.00",
        " 5.00",
        "5,00",
        None,
        [5],
    ],
)
def test_invalid_money(value):
    with pytest.raises(ValueError):
        to_money(value)


def test_money_sum_is_exact():
    total = sum((to_money("0.10") for _ in range(3)), Decimal("0"))
    assert total == Decimal("0.30")  # 0.1 + 0.1 + 0.1 != 0.3 in binary floating point
