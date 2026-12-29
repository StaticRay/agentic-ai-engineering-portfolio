"""Deterministic serialisation and hashing for approval binding.

``canonical_json`` produces the same bytes for the same data every time:
* keys are sorted;
* there is no whitespace;
* ``Decimal`` values are written as exact strings;
* dataclasses become dicts;
* sets become sorted lists.
Unsupported types raise ``TypeError``, so an unexpected value cannot hash ambiguously. The
caller treats that error as an internal failure.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Mapping
from decimal import Decimal
from enum import Enum
from typing import Any


def _default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError(f"cannot fingerprint value of type {type(value).__name__}")


def canonical_json(value: Any) -> str:
    return json.dumps(value, default=_default, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def sha256_of(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def plain(value: Any) -> Any:
    """Round-trip through canonical JSON, giving plain JSON-compatible data (for storage)."""
    return json.loads(canonical_json(value))
