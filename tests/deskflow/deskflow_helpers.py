"""Shared helpers for the DeskFlow tests (not a test module). All data is synthetic."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from deskflow.pipeline import Desk

T, S, R, A = "triage_agent", "status_agent", "refund_agent", "account_agent"


def make_clock():
    current = datetime(2026, 1, 1, tzinfo=UTC)

    def clock():
        nonlocal current
        current += timedelta(seconds=1)
        return current

    return clock


def j(**fields) -> str:
    return json.dumps(fields)


def triage(t, category, order_id, urgency="normal", summary="Customer request.", **extra):
    return j(ticket_id=t, category=category, order_id=order_id, urgency=urgency,
             summary=summary, **extra)


def status(t, o, st, trk, msg, **extra):
    return j(ticket_id=t, order_id=o, status=st, tracking=trk, message=msg, **extra)


def refund(t, o, amount, reason="Item arrived damaged.", currency="USD", **extra):
    return j(ticket_id=t, order_id=o, action="refund_full", amount=amount, currency=currency,
             reason=reason, **extra)


def account(t, queue, priority, summary="Customer needs help.", **extra):
    return j(ticket_id=t, queue=queue, priority=priority, summary=summary, **extra)


def ticket(tid, customer, form, text="Please help with my order."):
    return {"ticket_id": tid, "customer_id": customer, "form": form, "text": text}


def make_desk(tmp_path: Path, tickets=None, responses=None, *, workdir: Path | None = None
              ) -> Desk:
    """A Desk on ``tmp_path/work``. With no arguments it uses the packaged demo data."""
    tickets_path = responses_path = None
    inputs = tmp_path / "inputs"
    if tickets is not None:
        inputs.mkdir(exist_ok=True)
        tickets_path = inputs / "tickets.json"
        tickets_path.write_text(json.dumps(tickets), encoding="utf-8")
    if responses is not None:
        inputs.mkdir(exist_ok=True)
        responses_path = inputs / "responses.json"
        responses_path.write_text(json.dumps(responses), encoding="utf-8")
    return Desk(workdir or tmp_path / "work", make_clock(), tickets_path=tickets_path,
                responses_path=responses_path)


def low_refund_case(tid="T-3001", reason="Item arrived damaged."):
    """Ticket and responses for an automatic low-value refund of A-2004 (customer C-304)."""
    return (ticket(tid, "C-304", "refund_request", "A-2004 arrived broken."),
            {T: [triage(tid, "refund", "A-2004")], R: [refund(tid, "A-2004", "42.00", reason)]})


def set_order(desk: Desk, order_id: str, **fields) -> None:
    """Change trusted business data directly (a stand-in for another system updating it)."""
    data = desk.store._read()
    data["orders"][order_id].update(fields)
    desk.store._write(data)


def counting(desk: Desk) -> list[str]:
    """Wrap Desk.action_for so every *authorization-level* action invocation is recorded."""
    calls: list[str] = []
    original = desk.action_for

    def action_for(ticket_id, contract_name):
        inner = original(ticket_id, contract_name)

        def act(value, key):
            calls.append(key)
            return inner(value, key)

        return act

    desk.action_for = action_for
    return calls


def audit_records(desk: Desk) -> list[dict]:
    with desk.audit.path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]
