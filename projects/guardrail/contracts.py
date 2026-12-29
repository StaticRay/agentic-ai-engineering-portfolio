"""Validation contracts: what a valid AI output looks like for one task.

A contract has the following parts:

* ``model``: a Pydantic model that inherits from ``GuardedOutput``. This is the schema stage.
* ``rules``: hard business rules. Any violation means the output is invalid.
  This is the semantic stage.
* ``risk_checks``: checks on outputs that are valid but need a human decision.
  This is the risk stage.
* ``allow_fence``: whether a Markdown ```` ```json ```` fence is accepted. The default is ``False``.
* ``max_chars`` / ``max_depth``: size and nesting limits, applied before and after decoding.
* ``version``: changes whenever the contract's meaning changes. Together with a
  fingerprint of the schema and rule names, it identifies the contract an approval was given under.
* ``context_view``: selects the business context that matters for this task. That view
  is fingerprinted when a human reviews an output. If it differs at execution time, the
  approval no longer applies. The default handles dataclasses and mappings, and anything
  else fails closed.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from guardrail.fingerprint import plain, sha256_of
from guardrail.parsing import DEFAULT_MAX_DEPTH

ArgValue = str | int | Decimal | bool


class ToolRequest(BaseModel):
    """A tool call that the model *asks* for. Guardrail authorizes it but never executes it."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    tool: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    arguments: dict[str, ArgValue] = Field(default_factory=dict, max_length=10)


class GuardedOutput(BaseModel):
    """Base class for every contract model. Unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_requests: tuple[ToolRequest, ...] = Field(default=(), max_length=5)


T = TypeVar("T", bound=GuardedOutput)

# A rule returns None when it passes, or a human-readable reason when it fails.
RuleCheck = Callable[[Any, Any], str | None]


def default_context_view(context: Any) -> dict[str, Any]:
    if dataclasses.is_dataclass(context) and not isinstance(context, type):
        return plain(context)
    if isinstance(context, Mapping):
        return plain(dict(context))
    raise TypeError(
        f"no context_view for {type(context).__name__}; define one on the contract"
    )


@dataclass(frozen=True)
class Rule:
    name: str
    check: RuleCheck


@dataclass(frozen=True)
class OutputContract(Generic[T]):
    name: str
    model: type[T]
    rules: tuple[Rule, ...] = ()
    risk_checks: tuple[Rule, ...] = ()
    allow_fence: bool = False
    max_chars: int = 8_000
    text_fields: tuple[str, ...] = field(default=())
    """Free-text fields that are screened for suspicious instructions in the risk stage."""
    version: str = "1"
    max_depth: int = DEFAULT_MAX_DEPTH
    context_view: Callable[[Any], dict[str, Any]] = default_context_view

    def fingerprint(self) -> str:
        """Identity of the contract, bound into every approval.

        Rules and risk checks are identified by *name*. Changing a rule's code without
        renaming it is not detected, so bump ``version`` whenever contract behaviour changes.
        """
        return sha256_of({
            "name": self.name,
            "version": self.version,
            "schema": self.model.model_json_schema(),
            "rules": [r.name for r in self.rules],
            "risk_checks": [r.name for r in self.risk_checks],
            "allow_fence": self.allow_fence,
            "max_chars": self.max_chars,
            "max_depth": self.max_depth,
            "text_fields": list(self.text_fields),
        })
