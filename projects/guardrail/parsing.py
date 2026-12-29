"""Strict extraction of one JSON object from untrusted model output.

Nothing here tries to "fix" malformed output. Anything other than exactly one
well-formed JSON object fails with ``ParseError``:

* Duplicate keys are rejected. Standard ``json.loads`` silently keeps the last one.
* ``NaN``, ``Infinity`` and ``-Infinity`` are rejected.
* Numbers with a fraction or exponent become ``Decimal``, never ``float``.
* Raw control characters inside strings are rejected (``strict=True``).
* Trailing text or a second payload is rejected.
* A Markdown ```` ```json ```` fence is accepted only when the caller enables it,
  and only when the fence wraps the entire response with no other text.
* Integers longer than Python's conversion limit (4,300 digits) and inputs nested
  too deeply for the decoder become ``ParseError`` rather than escaping as other
  exceptions.
* Nesting deeper than ``max_depth`` (default 16) is rejected after decoding.
* Text that is not valid Unicode is rejected and never repaired: an unpaired surrogate code
  point, whether present in the raw response or produced by a JSON escape such as
  ``"\\ud800"`` in a key or string value (P5-R1, QA-01).

Size is limited before parsing by the contract's ``max_chars``. See the Guardrail README
"Limits" section for the chosen values and their rationale.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any


class ParseError(ValueError):
    """The output is not exactly one strict JSON object."""


DEFAULT_MAX_DEPTH = 16

_FENCE = re.compile(r"\A```json[ \t]*\r?\n(?P<body>.*?)\r?\n```\Z", re.DOTALL)


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            # The key is not quoted: it is model-chosen text (P5-R2, FR-03).
            raise ParseError("duplicate key in a JSON object (key name not shown)")
        result[key] = value
    return result


def _reject_constant(name: str) -> Any:
    raise ParseError(f"non-finite number {name} is not allowed")


def unwrap_fence(text: str) -> str:
    match = _FENCE.fullmatch(text)
    if match is None:
        raise ParseError("code fence is malformed or has text outside it")
    body = match.group("body")
    if "```" in body:
        raise ParseError("multiple or nested code fences")
    return body


def _has_lone_surrogate(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _reject_invalid_unicode(value: Any) -> None:
    """Refuse decoded strings (keys and values) that are not valid Unicode. Iterative."""
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if _has_lone_surrogate(node):
                raise ParseError("JSON string is not valid Unicode (unpaired surrogate escape)")
        elif isinstance(node, dict):
            stack.extend(node.keys())
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def json_depth(value: Any) -> int:
    """Nesting depth of decoded JSON, computed iteratively (no recursion)."""
    deepest, stack = 0, [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, dict):
            deepest = max(deepest, depth)
            stack.extend((v, depth + 1) for v in node.values())
        elif isinstance(node, list):
            deepest = max(deepest, depth)
            stack.extend((v, depth + 1) for v in node)
    return deepest


def parse_json_object(
    raw: str, *, allow_fence: bool = False, max_depth: int = DEFAULT_MAX_DEPTH
) -> dict[str, Any]:
    if _has_lone_surrogate(raw):
        raise ParseError("response is not valid Unicode text (unpaired surrogate)")
    text = raw.strip()
    if not text:
        raise ParseError("empty response")
    if "```" in text:
        if not allow_fence:
            raise ParseError("code fences are not permitted by this contract")
        text = unwrap_fence(text).strip()
    try:
        value = json.loads(
            text,
            object_pairs_hook=_reject_duplicates,
            parse_float=Decimal,
            parse_constant=_reject_constant,
            strict=True,
        )
    except ParseError:
        raise
    except json.JSONDecodeError as exc:
        raise ParseError(f"invalid JSON: {exc.msg} (line {exc.lineno}, col {exc.colno})") from exc
    except ValueError as exc:  # e.g. integer longer than sys.get_int_max_str_digits()
        raise ParseError(f"invalid JSON value: {str(exc)[:80]}") from exc
    except RecursionError as exc:
        raise ParseError("JSON is nested too deeply to decode") from exc
    if not isinstance(value, dict):
        raise ParseError(f"top-level JSON must be an object, got {type(value).__name__}")
    depth = json_depth(value)
    if depth > max_depth:
        raise ParseError(f"JSON nesting depth {depth} exceeds the limit of {max_depth}")
    _reject_invalid_unicode(value)
    return value
