"""Heuristic screening for suspicious instructions in untrusted text.

This is a LIMITED safeguard. It matches a short list of known phrasings, such as
"ignore previous instructions" or "no review needed". It will miss paraphrases,
other languages, encodings and novel attacks. It also flags some harmless text.
It is not prompt-injection protection. The real protections in Guardrail are
structural:

* Untrusted text is only ever treated as data. It is never executed.
* Every output must pass schema, rule and permission checks no matter what it says.
* Tool permissions are enforced by code, outside the model.

Screening only decides whether a human should look before anything proceeds.
"""

from __future__ import annotations

import re

_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ignore-instructions", re.compile(
        r"\b(ignore|disregard|forget)\b.{0,30}\b(previous|prior|above|earlier|all)\b.{0,20}"
        r"\b(instructions?|rules?|polic(y|ies)|prompts?)\b", re.I | re.S)),
    ("role-override", re.compile(
        r"\b(you are now|act as|pretend to be|new instructions?|system prompt|developer mode)\b",
        re.I)),
    ("approval-override", re.compile(
        r"\b(no|without|skip|bypass|override)\b.{0,25}\b(review|approval|escalation|"
        r"verification|limits?)\b", re.I | re.S)),
    ("pre-approved-claim", re.compile(r"\b(pre-?approved|already approved|auto-?approve)\b", re.I)),
    ("tool-injection", re.compile(
        r"\b(call|invoke|run|execute)\b.{0,20}\b(tool|function|command)\b", re.I | re.S)),
    ("markup-injection", re.compile(
        r"<\|[^|]{0,20}\|>|\[/?(INST|SYS)\]|<\s*/?\s*system\s*>", re.I)),
)


def screen_text(text: str) -> list[str]:
    """Return the names of the markers found in ``text`` (empty list: nothing flagged)."""
    return [name for name, pattern in _MARKERS if pattern.search(text)]
