"""Exact monetary values.

Rules (documented in projects/guardrail/README.md):

* Amounts are ``decimal.Decimal`` from the first byte. The JSON parser turns
  numbers straight into Decimal (``parse_float=Decimal``), so no value ever
  passes through binary floating point.
* Accepted input forms: a JSON number, a JSON integer, or a decimal string such as ``"24.99"``.
  Python ``float`` and ``bool`` objects are rejected outright.
* Values must be finite, strictly positive and no larger than the configured cap.
* **No rounding is performed.** A value with more than two fractional digits is
  rejected, unless the extra digits are zeros (``24.990``). Such a value is normalised to
  exactly two places (``24.99``) because that conversion is exact.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from pydantic import BeforeValidator

CENT = Decimal("0.01")
MAX_AMOUNT = Decimal("10000.00")
_DECIMAL_STRING = re.compile(r"^\d{1,7}(?:\.\d{1,4})?$")


def to_money(value: Any, *, max_amount: Decimal = MAX_AMOUNT) -> Decimal:
    """Convert ``value`` to an exact two-place Decimal or raise ``ValueError``."""
    if isinstance(value, (bool, float)):
        raise ValueError("binary floating-point values are not accepted for money")
    if isinstance(value, int):
        amount = Decimal(value)
    elif isinstance(value, Decimal):
        amount = value
    elif isinstance(value, str):
        if not _DECIMAL_STRING.fullmatch(value):
            raise ValueError("money string must look like 24.99")
        try:
            amount = Decimal(value)
        except InvalidOperation as exc:  # pragma: no cover - regex already guards this
            raise ValueError("invalid decimal string") from exc
    else:
        raise ValueError(f"unsupported money type {type(value).__name__}")

    if not amount.is_finite():
        raise ValueError("money must be finite")
    if amount <= 0:
        raise ValueError("money must be greater than zero")
    if amount > max_amount:
        raise ValueError(f"money exceeds the maximum of {max_amount}")
    quantized = amount.quantize(CENT)
    if quantized != amount:
        raise ValueError("money has more than two decimal places; rounding is not performed")
    return quantized


Money = Annotated[Decimal, BeforeValidator(to_money)]
