"""Trusted business data for the fictional retailer: customers, orders, tickets and cases.

Everything here is synthetic. ``BusinessStore`` is the *source of truth*: Guardrail's context
resolver reads it at execution time, so approvals and automatic authorizations are always
checked against current facts, not against what the AI said.

Trust boundaries:

* ``Ticket.text`` is untrusted customer input.
* ``Ticket.customer_id`` and ``Ticket.form`` come from the (simulated) authenticated web form.
  They are trusted to identify the customer and the form the customer chose, not to be correct
  about anything else.
* Customer and order records are trusted business data.
* A ``Case`` records the order that triage selected *after* trusted code verified that the order
  belongs to the ticket's customer.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from importlib import resources
from pathlib import Path
from typing import Any, Literal

from guardrail.review import ContextKey, ContextLookupError
from pydantic import BaseModel, ConfigDict, Field

from deskflow.storage import SharedStorageError, load_checked, save_checked

Form = Literal["order_question", "refund_request", "account_help"]
Category = Literal["order_status", "refund", "account"]
FORM_CATEGORY: dict[str, str] = {
    "order_question": "order_status", "refund_request": "refund", "account_help": "account"}

STORE_FORMAT = 1


class Ticket(BaseModel):
    """One support ticket. ``text`` is untrusted; the rest comes from the web form."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticket_id: str = Field(pattern=r"^T-\d{4}$")
    customer_id: str = Field(pattern=r"^C-\d{3}$")
    form: Form
    text: str = Field(min_length=1, max_length=2000)


@dataclass(frozen=True)
class Customer:
    customer_id: str
    name: str
    tier: Literal["standard", "vip"]


@dataclass(frozen=True)
class Order:
    order_id: str
    customer_id: str
    total: Decimal
    currency: str
    status: str
    tracking: str | None
    refunded: bool
    fraud_flag: bool


@dataclass(frozen=True)
class Case:
    ticket_id: str
    category: str
    order_id: str | None


# ---------------------------------------------------------------- contexts given to Guardrail
@dataclass(frozen=True)
class TriageContext:
    ticket_id: str
    customer_id: str
    form: str
    owned_orders: tuple[str, ...]


@dataclass(frozen=True)
class OrderContext:
    """Context for the order-status and refund agents."""

    ticket_id: str
    customer_id: str
    order: Order
    refunded_orders: int  # how many of this customer's orders are already refunded


@dataclass(frozen=True)
class AccountContext:
    ticket_id: str
    customer_id: str
    tier: str


class BusinessStore:
    """Persistent mock CRM / order database (``store.json`` in the work directory).

    Seeded from the packaged synthetic data on first use. Ordinary re-runs never re-seed it.
    """

    LABEL = "business store"

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        if not self.path.exists():
            seed = json.loads(
                (resources.files("deskflow") / "data" / "store.json").read_text(encoding="utf-8"))
            seed["cases"] = {}
            save_checked(self.path, self.LABEL, STORE_FORMAT, seed)
        self._read()  # fail closed now if the file is damaged

    def _read(self) -> dict[str, Any]:
        return load_checked(self.path, self.LABEL, STORE_FORMAT)

    def _write(self, data: dict[str, Any]) -> None:
        save_checked(self.path, self.LABEL, STORE_FORMAT, data)

    # ---------------------------------------------------------------- reads
    def customer(self, customer_id: str) -> Customer:
        raw = self._read()["customers"].get(customer_id)
        if raw is None:
            raise ContextLookupError("customer not found")
        return Customer(customer_id, raw["name"], raw["tier"])

    def order(self, order_id: str) -> Order:
        raw = self._read()["orders"].get(order_id)
        if raw is None:
            raise ContextLookupError("order not found")
        return _order(order_id, raw)

    def owned_orders(self, customer_id: str) -> tuple[str, ...]:
        orders = self._read()["orders"]
        return tuple(sorted(o for o, raw in orders.items() if raw["customer_id"] == customer_id))

    def refunded_count(self, customer_id: str) -> int:
        return sum(1 for raw in self._read()["orders"].values()
                   if raw["customer_id"] == customer_id and raw["refunded"])

    def simulation(self, order_id: str) -> str | None:
        """Demo fault injection for the mock gateway (trusted fixture data, not business data)."""
        return self._read()["orders"].get(order_id, {}).get("simulate")

    def case(self, ticket_id: str) -> Case | None:
        raw = self._read()["cases"].get(ticket_id)
        return None if raw is None else Case(ticket_id, raw["category"], raw["order_id"])

    # ---------------------------------------------------------------- writes
    def open_case(self, ticket_id: str, category: str, order_id: str | None) -> None:
        data = self._read()
        existing = data["cases"].get(ticket_id)
        record = {"category": category, "order_id": order_id}
        if existing is not None and existing != record:
            raise ContextLookupError("ticket already has a different case")
        data["cases"][ticket_id] = record
        self._write(data)

    def mark_refunded(self, order_id: str) -> None:
        data = self._read()
        data["orders"][order_id]["refunded"] = True
        self._write(data)

    def set_fraud_flag(self, order_id: str, flagged: bool = True) -> None:
        data = self._read()
        data["orders"][order_id]["fraud_flag"] = flagged
        self._write(data)

    def set_status(self, order_id: str, status: str) -> None:
        data = self._read()
        data["orders"][order_id]["status"] = status
        self._write(data)

    # ---------------------------------------------------------------- Guardrail context (G3)
    def triage_context(self, ticket: Ticket) -> TriageContext:
        self.customer(ticket.customer_id)
        return TriageContext(ticket.ticket_id, ticket.customer_id, ticket.form,
                             self.owned_orders(ticket.customer_id))

    def context_for(self, ticket: Ticket, category: str) -> OrderContext | AccountContext:
        if category == "account":
            customer = self.customer(ticket.customer_id)
            return AccountContext(ticket.ticket_id, ticket.customer_id, customer.tier)
        case = self.case(ticket.ticket_id)
        if case is None or case.order_id is None:
            raise ContextLookupError("no verified order for this ticket")
        order = self.order(case.order_id)
        if order.customer_id != ticket.customer_id:
            raise ContextLookupError("order is not owned by the ticket's customer")
        return OrderContext(ticket.ticket_id, ticket.customer_id, order,
                            self.refunded_count(ticket.customer_id))


def _order(order_id: str, raw: dict[str, Any]) -> Order:
    return Order(order_id, raw["customer_id"], Decimal(raw["total"]), raw["currency"],
                 raw["status"], raw.get("tracking"), bool(raw["refunded"]),
                 bool(raw["fraud_flag"]))


def load_tickets(path: Path | None = None) -> list[dict[str, Any]]:
    """Raw ticket records. Each is validated per ticket, so one bad record stays local."""
    text = (path.read_text(encoding="utf-8") if path is not None else
            (resources.files("deskflow") / "data" / "tickets.json").read_text(encoding="utf-8"))
    records = json.loads(text)
    if not isinstance(records, list):
        raise SharedStorageError("tickets file must hold a list")
    return records


def resolver_for(store: BusinessStore, tickets: dict[str, Ticket]):
    """G3 context resolver: current context for an item, read from the store *now*."""
    from deskflow.contracts import CATEGORY_OF_CONTRACT  # local import: avoids a cycle

    def resolve(key: ContextKey):
        ticket = tickets.get(key.subject)
        if ticket is None:
            raise ContextLookupError("unknown ticket")
        category = CATEGORY_OF_CONTRACT.get(key.contract)
        if category is None:
            raise ContextLookupError("no context for this contract")
        return store.context_for(ticket, category)

    return resolve
