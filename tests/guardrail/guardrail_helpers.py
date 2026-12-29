"""Shared helpers for the Guardrail tests (not a test module)."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from guardrail.contracts import Rule
from guardrail.refund_demo import AGENT, ORDERS, REFUND_CONTRACT, Order, RefundContext
from portfolio_core.llm import FixtureSet, LLMRequest, MockLLMClient


def make_clock():
    """A deterministic clock that advances one second per call."""
    current = datetime(2026, 1, 1, tzinfo=UTC)

    def clock():
        nonlocal current
        current += timedelta(seconds=1)
        return current

    return clock


def client_with(*responses: str) -> MockLLMClient:
    return MockLLMClient(FixtureSet(fixture_version=1, scenario="unit",
                                    responses={AGENT: list(responses)}))


HIGH = RefundContext("T-1006", ORDERS["A-1006"])
HIGH_OUTPUT = json.dumps({
    "ticket_id": "T-1006", "order_id": "A-1006", "action": "approve_refund",
    "amount": "249.99", "currency": "USD", "reason": "Machine leaks; return received.",
    "tool_requests": [{"tool": "lookup_order", "arguments": {"order_id": "A-1006"}}],
})
REQUEST = LLMRequest(agent=AGENT, prompt="Recommend an action for ticket T-1006.")


@dataclass(frozen=True)
class FraudContext:
    """Refund context with a fraud flag: a context-dependent risk, as DeskFlow will need."""

    ticket_id: str
    order: Order
    fraud_flag: bool = False


def _fraud(v, ctx) -> str | None:
    return "order is flagged for fraud review" if getattr(ctx, "fraud_flag", False) else None


FRAUD_CONTRACT = replace(
    REFUND_CONTRACT, risk_checks=REFUND_CONTRACT.risk_checks + (Rule("fraud-flag", _fraud),)
)


def escalate(guard, context=HIGH, output=HIGH_OUTPUT) -> str:
    """Run the guardrail so it creates a genuine review_decision escalation; return its id."""
    result = guard.run(client_with(output), REQUEST, context, subject=context.ticket_id)
    assert result.escalation_id, result
    return result.escalation_id
