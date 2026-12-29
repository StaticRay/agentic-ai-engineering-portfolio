"""DeskFlow's four Guardrail contracts and per-agent tool policies.

Every AI response in DeskFlow is validated by one of these contracts before it can influence a
decision or an action. The AI never decides ownership, eligibility, permissions or approval
thresholds: those are rules here, evaluated against trusted data from ``BusinessStore``.

Versioning: a contract's ``version`` (and a policy's) must be bumped whenever its behaviour
changes. Approval binding detects changed names and versions, not changed rule code.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Literal

from guardrail.contracts import GuardedOutput, OutputContract, Rule, ToolRequest
from guardrail.money import Money
from guardrail.policy import ToolGrant, ToolPolicy
from pydantic import Field

from deskflow.domain import AccountContext, OrderContext, TriageContext

TRIAGE_AGENT = "triage_agent"
STATUS_AGENT = "status_agent"
REFUND_AGENT = "refund_agent"
ACCOUNT_AGENT = "account_agent"

AUTO_REFUND_LIMIT = Decimal("100.00")
REFUND_ELIGIBLE_STATUS = "delivered"
_ORDER_REF = re.compile(r"\bA-\d{4}\b")
_TRACKING_REF = re.compile(r"\bTRK-\d+\b")


def _ticket(v, ctx) -> str | None:
    return None if v.ticket_id == ctx.ticket_id else f"ticket {v.ticket_id} is not {ctx.ticket_id}"


# ================================================================ triage (classification)
class TriageOutput(GuardedOutput):
    ticket_id: str = Field(pattern=r"^T-\d{4}$")
    category: Literal["order_status", "refund", "account"]
    order_id: str | None = Field(default=None, pattern=r"^A-\d{4}$")
    urgency: Literal["low", "normal", "high"]
    summary: str = Field(min_length=1, max_length=280)


def _owned_order(v: TriageOutput, ctx: TriageContext) -> str | None:
    # Same message whether the order is invented or someone else's: nothing is disclosed.
    if v.order_id is not None and v.order_id not in ctx.owned_orders:
        return f"order {v.order_id} is not an order of this customer"
    return None


def _order_needed(v: TriageOutput, ctx: TriageContext) -> str | None:
    if v.category in ("order_status", "refund") and v.order_id is None:
        return f"category {v.category} needs an order of this customer"
    return None


def _own_customer_only(request: ToolRequest, ctx) -> str | None:
    if request.arguments.get("customer_id") != ctx.customer_id:
        return "may only look up the ticket's own customer"
    return None


TRIAGE_CONTRACT = OutputContract(
    name="deskflow-triage", version="1", model=TriageOutput,
    rules=(Rule("ticket-matches", _ticket), Rule("order-owned-by-customer", _owned_order),
           Rule("order-required", _order_needed)),
    risk_checks=(), text_fields=(),
)
TRIAGE_POLICY = ToolPolicy(name="deskflow-triage-tools", version="1", grants={
    TRIAGE_AGENT: {"lookup_customer_orders": ToolGrant(
        frozenset({"customer_id"}), frozenset({"customer_id"}), _own_customer_only)}})


# ================================================================ W1 order status
class StatusReply(GuardedOutput):
    ticket_id: str = Field(pattern=r"^T-\d{4}$")
    order_id: str = Field(pattern=r"^A-\d{4}$")
    status: Literal["processing", "shipped", "delivered", "cancelled"]
    tracking: str | None = Field(default=None, pattern=r"^TRK-\d+$")
    message: str = Field(min_length=1, max_length=600)


def _order(v, ctx: OrderContext) -> str | None:
    if v.order_id != ctx.order.order_id:
        return f"order {v.order_id} is not the ticket's verified order"
    return None


def _owned(v, ctx: OrderContext) -> str | None:
    return None if ctx.order.customer_id == ctx.customer_id else "order not owned by customer"


def _status_is_fact(v: StatusReply, ctx: OrderContext) -> str | None:
    if v.status != ctx.order.status:
        return f"status {v.status!r} does not match the order record"
    return None


def _tracking_is_fact(v: StatusReply, ctx: OrderContext) -> str | None:
    if v.tracking != ctx.order.tracking:
        return "tracking number does not match the order record"
    return None


def _message_mentions_only_facts(v: StatusReply, ctx: OrderContext) -> str | None:
    if any(ref != ctx.order.order_id for ref in _ORDER_REF.findall(v.message)):
        return "message mentions another order"
    if any(ref != ctx.order.tracking for ref in _TRACKING_REF.findall(v.message)):
        return "message mentions a tracking number that is not on record"
    return None


def _own_order_only(request: ToolRequest, ctx: OrderContext) -> str | None:
    if request.arguments.get("order_id") != ctx.order.order_id:
        return "may only look up the ticket's verified order"
    return None


STATUS_CONTRACT = OutputContract(
    name="deskflow-order-status", version="1", model=StatusReply,
    rules=(Rule("ticket-matches", _ticket), Rule("order-matches", _order),
           Rule("order-owned", _owned), Rule("status-matches-record", _status_is_fact),
           Rule("tracking-matches-record", _tracking_is_fact),
           Rule("message-cites-only-record", _message_mentions_only_facts)),
    risk_checks=(), text_fields=("message",),
)
STATUS_POLICY = ToolPolicy(name="deskflow-status-tools", version="1", grants={
    STATUS_AGENT: {"lookup_order": ToolGrant(
        frozenset({"order_id"}), frozenset({"order_id"}), _own_order_only)}})


# ================================================================ W2 refund
class RefundDecision(GuardedOutput):
    ticket_id: str = Field(pattern=r"^T-\d{4}$")
    order_id: str = Field(pattern=r"^A-\d{4}$")
    action: Literal["refund_full"]
    amount: Money
    currency: Literal["USD"]
    reason: str = Field(min_length=1, max_length=300)


def _eligible(v: RefundDecision, ctx: OrderContext) -> str | None:
    if ctx.order.status != REFUND_ELIGIBLE_STATUS:
        return f"order status {ctx.order.status!r} is not eligible for a refund"
    return None


def _not_refunded(v: RefundDecision, ctx: OrderContext) -> str | None:
    return f"order {ctx.order.order_id} has already been refunded" if ctx.order.refunded else None


def _full_amount(v: RefundDecision, ctx: OrderContext) -> str | None:
    # Deliberate simplification: one full refund per order; exact Decimal comparison.
    if v.amount != ctx.order.total:
        return f"amount {v.amount} is not the order total {ctx.order.total}"
    return None


def _currency(v: RefundDecision, ctx: OrderContext) -> str | None:
    return None if v.currency == ctx.order.currency else "currency does not match the order"


def _over_limit(v: RefundDecision, ctx: OrderContext) -> str | None:
    if v.amount > AUTO_REFUND_LIMIT:
        return f"refund {v.amount} exceeds the {AUTO_REFUND_LIMIT} automatic limit"
    return None


def _fraud(v: RefundDecision, ctx: OrderContext) -> str | None:
    return "order is flagged for fraud review" if ctx.order.fraud_flag else None


def _repeat_refunds(v: RefundDecision, ctx: OrderContext) -> str | None:
    if ctx.refunded_orders >= 2:
        return f"customer already has {ctx.refunded_orders} refunded orders"
    return None


REFUND_CONTRACT = OutputContract(
    name="deskflow-refund", version="1", model=RefundDecision,
    rules=(Rule("ticket-matches", _ticket), Rule("order-matches", _order),
           Rule("order-owned", _owned), Rule("eligible-status", _eligible),
           Rule("not-already-refunded", _not_refunded), Rule("full-amount-only", _full_amount),
           Rule("currency-matches", _currency)),
    risk_checks=(Rule("automatic-limit", _over_limit), Rule("fraud-flag", _fraud),
                 Rule("repeat-refunds", _repeat_refunds)),
    text_fields=("reason",),
)
REFUND_POLICY = ToolPolicy(name="deskflow-refund-tools", version="1", grants={
    REFUND_AGENT: {"lookup_order": ToolGrant(
        frozenset({"order_id"}), frozenset({"order_id"}), _own_order_only)}})


# ================================================================ W3 account / support escalation
class AccountRouting(GuardedOutput):
    ticket_id: str = Field(pattern=r"^T-\d{4}$")
    queue: Literal["billing", "security", "general"]
    priority: Literal["normal", "urgent"]
    summary: str = Field(min_length=1, max_length=400)


def _security(v: AccountRouting, ctx: AccountContext) -> str | None:
    # Each of these risks sends the item to a person; the queue state says so, not the text.
    return "security-related routing" if v.queue == "security" else None


def _urgent(v: AccountRouting, ctx: AccountContext) -> str | None:
    return "marked urgent" if v.priority == "urgent" else None


def _vip(v: AccountRouting, ctx: AccountContext) -> str | None:
    return "VIP account" if ctx.tier == "vip" else None


ACCOUNT_CONTRACT = OutputContract(
    name="deskflow-account-routing", version="1", model=AccountRouting,
    rules=(Rule("ticket-matches", _ticket),),
    risk_checks=(Rule("security-queue", _security), Rule("urgent", _urgent),
                 Rule("vip-account", _vip)),
    text_fields=("summary",),
)
# Read-only lookup only. Account changes (email, password, ...) are never granted.
ACCOUNT_POLICY = ToolPolicy(name="deskflow-account-tools", version="1", grants={
    ACCOUNT_AGENT: {"lookup_customer": ToolGrant(
        frozenset({"customer_id"}), frozenset({"customer_id"}), _own_customer_only)}})


# ================================================================ trusted routing configuration
WORKFLOWS = {
    # category: (contract, policy, agent, workflow label)
    "order_status": (STATUS_CONTRACT, STATUS_POLICY, STATUS_AGENT, "W1 status"),
    "refund": (REFUND_CONTRACT, REFUND_POLICY, REFUND_AGENT, "W2 refund"),
    "account": (ACCOUNT_CONTRACT, ACCOUNT_POLICY, ACCOUNT_AGENT, "W3 account"),
}
CATEGORY_OF_CONTRACT = {contract.name: category
                        for category, (contract, *_rest) in WORKFLOWS.items()}
