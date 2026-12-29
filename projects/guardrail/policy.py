"""Deny-by-default tool permissions, enforced in code, independently of the model.

A model can *ask* for any tool. ``ToolPolicy`` decides whether that request is
authorized for that agent. Anything not explicitly granted is denied:

* an unknown agent
* a tool that is not granted to this agent
* an argument that is not on the grant's list
* a grant constraint that fails, for example "may only look up the order in this ticket"

Authorization is not execution. Guardrail never runs a tool. The application
decides what to execute, and only after a PROCEED verdict.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from guardrail.contracts import ToolRequest
from guardrail.fingerprint import sha256_of

Constraint = Callable[[ToolRequest, Any], str | None]


@dataclass(frozen=True)
class ToolGrant:
    allowed_args: frozenset[str]
    required_args: frozenset[str] = frozenset()
    constraint: Constraint | None = None


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    tool: str
    reason: str


@dataclass(frozen=True)
class ToolPolicy:
    grants: Mapping[str, Mapping[str, ToolGrant]] = field(default_factory=dict)
    name: str = "tool-policy"
    version: str = "1"

    def fingerprint(self) -> str:
        """Identity of the policy: name, version and every grant.

        Constraints are identified by their qualified function name. Changing a
        constraint's *code* without renaming it is not detected, so bump ``version`` when
        policy behaviour changes.
        """
        return sha256_of({
            "name": self.name,
            "version": self.version,
            "grants": {
                agent: {
                    tool: {
                        "allowed_args": sorted(g.allowed_args),
                        "required_args": sorted(g.required_args),
                        "constraint": getattr(g.constraint, "__qualname__", None),
                    }
                    for tool, g in tools.items()
                }
                for agent, tools in self.grants.items()
            },
        })

    def check(self, agent: str, request: ToolRequest, context: Any = None) -> PolicyDecision:
        agent_grants = self.grants.get(agent)
        if agent_grants is None:
            return PolicyDecision(False, request.tool, f"agent {agent!r} has no tool grants")
        grant = agent_grants.get(request.tool)
        if grant is None:
            return PolicyDecision(False, request.tool, f"tool {request.tool!r} is not granted")
        supplied = set(request.arguments)
        unexpected = supplied - grant.allowed_args
        if unexpected:
            # Argument names are model-chosen: report how many, and what is allowed (FR-03).
            return PolicyDecision(
                False, request.tool, f"{len(unexpected)} unexpected argument(s); allowed: "
                f"{sorted(grant.allowed_args)}"
            )
        missing = grant.required_args - supplied
        if missing:
            return PolicyDecision(False, request.tool, f"missing argument(s) {sorted(missing)}")
        if grant.constraint is not None:
            problem = grant.constraint(request, context)
            if problem:
                return PolicyDecision(False, request.tool, problem)
        return PolicyDecision(True, request.tool, "granted")
