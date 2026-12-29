"""Refund reconciliation consistency (P3 closure).

After an uncertain refund there are six records that must agree: the Guardrail queue item, the
business operation, the mock gateway's effect record, the order's ``refunded`` flag, the
reconciliation evidence and the audit log. The mock gateway's effect record is the trusted
evidence. A person's reconciliation claim must agree with it; nothing is ever reversed or
re-run; a refused claim changes nothing and keeps the operation blocking new attempts.
"""

from __future__ import annotations

import pytest
from deskflow.integrations import GatewayTimeout, OperationLedger, OperationUnresolved
from deskflow.pipeline import run_batch
from deskflow_helpers import (
    R,
    T,
    audit_records,
    low_refund_case,
    make_desk,
    refund,
    set_order,
    ticket,
    triage,
)
from guardrail.escalation import DecisionError, QueueError, State

PAYLOAD_2008 = ("A-2008", "C-308", "64.50", "USD")
PAYLOAD_2004 = ("A-2004", "C-304", "42.00", "USD")


@pytest.fixture
def applied(tmp_path):
    """Gateway timeout AFTER the refund was applied: effect recorded, order flagged refunded."""
    tk = ticket("T-3501", "C-308", "refund_request")
    resp = {T: [triage("T-3501", "refund", "A-2008")], R: [refund("T-3501", "A-2008", "64.50")]}
    desk = make_desk(tmp_path, [tk], {"T-3501": resp})
    (out,) = run_batch(desk).outcomes
    assert desk.queue.get(out.item_id).state is State.OUTCOME_UNKNOWN
    return desk, out.item_id


@pytest.fixture
def not_applied(tmp_path, monkeypatch):
    """Gateway timeout BEFORE the refund was applied: operation started, no effect, no flag."""
    tk, resp = low_refund_case("T-3502")
    desk = make_desk(tmp_path, [tk], {"T-3502": resp})

    def timeout(_op_id, _summary):
        raise GatewayTimeout("simulated timeout before the gateway applied anything")

    monkeypatch.setattr(desk.ledger, "record_effect", timeout)
    (out,) = run_batch(desk).outcomes
    monkeypatch.undo()
    assert desk.queue.get(out.item_id).state is State.OUTCOME_UNKNOWN
    assert desk.ledger.operation("refund:A-2004")["state"] == "STARTED"
    return desk, out.item_id


def _snapshot(desk, op_id, order_id, item_id):
    return (desk.queue.get(item_id).state, desk.ledger.read(), desk.store.order(order_id),
            len(audit_records(desk)))


# ---------------------------------------------------------------- the trusted record wins
def test_applied_refund_reconciled_as_succeeded_keeps_every_record_consistent(applied):
    desk, item_id = applied
    assert desk.reconcile(item_id, "succeeded", "Ops", "gateway report: applied") is \
        State.EXECUTED
    op = desk.ledger.operation("refund:A-2008")
    assert op["state"] == "COMPLETED" and op["result"] == "MOCK refund 64.50 USD for A-2008"
    assert len(desk.ledger.effects("refund:A-2008")) == 1
    assert desk.store.order("A-2008").refunded is True
    (rec,) = [r for r in audit_records(desk) if r["event"] == "execution.reconciled"]
    assert rec["data"]["outcome"] == "succeeded"
    assert rec["data"]["evidence"] == "gateway report: applied"


def test_applied_refund_cannot_be_marked_failed_and_nothing_changes(applied):
    desk, item_id = applied
    before = _snapshot(desk, "refund:A-2008", "A-2008", item_id)
    with pytest.raises(DecisionError, match="gateway recorded the side effect"):
        desk.reconcile(item_id, "failed", "Ops", "I think it bounced")
    assert _snapshot(desk, "refund:A-2008", "A-2008", item_id) == before


def test_refused_failed_claim_never_unlocks_a_duplicate_refund(applied):
    desk, item_id = applied
    with pytest.raises(DecisionError):
        desk.reconcile(item_id, "failed", "Ops", "claim")
    with pytest.raises(OperationUnresolved):
        desk.services.refund("other-authorization:x", *PAYLOAD_2008)
    assert len(desk.ledger.effects()) == 1


def test_reconciliation_never_reverses_a_completed_refund(applied):
    desk, item_id = applied
    desk.reconcile(item_id, "succeeded", "Ops", "gateway report")
    assert desk.services.refund("later:k", *PAYLOAD_2008).startswith("already processed")
    assert desk.store.order("A-2008").refunded is True
    assert len(desk.ledger.effects()) == 1


def test_unapplied_refund_reconciled_as_failed_allows_one_later_refund(not_applied):
    desk, item_id = not_applied
    with pytest.raises(DecisionError, match="cannot have succeeded"):
        desk.reconcile(item_id, "succeeded", "Ops", "claim")
    assert desk.reconcile(item_id, "failed", "Ops", "gateway: no such refund") is \
        State.EXECUTION_FAILED
    assert desk.ledger.operation("refund:A-2004")["state"] == "FAILED"
    assert desk.ledger.effects() == [] and desk.store.order("A-2004").refunded is False
    assert desk.services.refund("new-authorization:k", *PAYLOAD_2004).startswith("MOCK refund")
    assert desk.services.refund("third:k", *PAYLOAD_2004).startswith("already processed")
    assert len(desk.ledger.effects()) == 1


def test_ledger_unit_failed_claim_against_a_recorded_effect_is_refused(tmp_path):
    ledger = OperationLedger(tmp_path / "operations.json")
    ledger.begin("refund:A-1", "k1", {"amount": "5.00"})
    ledger.record_effect("refund:A-1", "did it")
    with pytest.raises(ValueError, match="cannot be marked failed"):
        ledger.reconcile("refund:A-1", "failed", "claim")
    assert ledger.operation("refund:A-1")["state"] == "STARTED"


# ---------------------------------------------------------------- conflicting evidence
@pytest.mark.parametrize("outcome", ["succeeded", "failed"])
def test_effect_recorded_but_order_not_flagged_stays_unresolved(applied, outcome):
    desk, item_id = applied
    set_order(desk, "A-2008", refunded=False)
    before = _snapshot(desk, "refund:A-2008", "A-2008", item_id)
    with pytest.raises(DecisionError, match="disagree"):
        desk.reconcile(item_id, outcome, "Ops", "evidence")
    assert _snapshot(desk, "refund:A-2008", "A-2008", item_id) == before
    with pytest.raises(OperationUnresolved):
        desk.services.refund("other:k", *PAYLOAD_2008)


@pytest.mark.parametrize("outcome", ["succeeded", "failed"])
def test_order_flagged_but_no_effect_recorded_stays_unresolved(not_applied, outcome):
    desk, item_id = not_applied
    set_order(desk, "A-2004", refunded=True)
    before = _snapshot(desk, "refund:A-2004", "A-2004", item_id)
    with pytest.raises(DecisionError, match="disagree"):
        desk.reconcile(item_id, outcome, "Ops", "evidence")
    assert _snapshot(desk, "refund:A-2004", "A-2004", item_id) == before


def test_missing_order_record_is_refused_not_crashed(applied):
    desk, item_id = applied
    data = desk.store._read()
    del data["orders"]["A-2008"]
    desk.store._write(data)
    with pytest.raises(DecisionError, match="order record is missing"):
        desk.reconcile(item_id, "succeeded", "Ops", "evidence")
    assert desk.queue.get(item_id).state is State.OUTCOME_UNKNOWN
    assert desk.ledger.operation("refund:A-2008")["state"] == "STARTED"


@pytest.mark.parametrize("outcome,reviewer,evidence", [
    ("maybe", "Ops", "e"), ("succeeded", "", "e"), ("failed", "Ops", " ")])
def test_invalid_inputs_change_no_record(applied, outcome, reviewer, evidence):
    desk, item_id = applied
    before = _snapshot(desk, "refund:A-2008", "A-2008", item_id)
    with pytest.raises(DecisionError):
        desk.reconcile(item_id, outcome, reviewer, evidence)
    assert _snapshot(desk, "refund:A-2008", "A-2008", item_id) == before


@pytest.mark.parametrize("reviewer,evidence", [
    ("", "e"), ("Ops", " "), ("Ops", "e" * 1001), ("r" * 65, "e")])
def test_deskflow_refuses_invalid_input_before_the_queue_is_consulted(applied, monkeypatch,
                                                                      reviewer, evidence):
    # P5-R2: the queue validates the same input itself, before its intent record and before the
    # ledger is settled. This test keeps DeskFlow's own check covered as a separate layer.
    desk, item_id = applied
    calls = []
    monkeypatch.setattr(desk.queue, "reconcile", lambda *a, **k: calls.append(a))
    with pytest.raises(DecisionError):
        desk.reconcile(item_id, "succeeded", reviewer, evidence)
    assert calls == []


# ---------------------------------------------------------------- interrupted reconciliation
def _interrupt_queue_once(desk, monkeypatch):
    # P5-R2: the ledger is settled inside queue.reconcile, after its intent audit record and
    # before the queue saves its own state. The crash is simulated at that point.
    def broken(*_args, **_kwargs):
        raise QueueError("simulated crash after the ledger was settled")

    monkeypatch.setattr(desk.queue, "_transition", broken)


def test_interrupted_succeeded_reconcile_is_safe_and_can_be_finished(applied, monkeypatch):
    desk, item_id = applied
    _interrupt_queue_once(desk, monkeypatch)
    with pytest.raises(QueueError):
        desk.reconcile(item_id, "succeeded", "Ops", "gateway report")
    monkeypatch.undo()
    # Ledger settled, queue not yet: a new authorization still cannot duplicate the refund.
    assert desk.ledger.operation("refund:A-2008")["state"] == "COMPLETED"
    assert desk.queue.get(item_id).state is State.OUTCOME_UNKNOWN
    assert desk.services.refund("other:k", *PAYLOAD_2008).startswith("already processed")
    with pytest.raises(DecisionError, match="completed; it did not fail"):
        desk.reconcile(item_id, "failed", "Ops", "changed my mind")
    assert desk.reconcile(item_id, "succeeded", "Ops", "gateway report") is State.EXECUTED
    assert len(desk.ledger.effects()) == 1


def test_interrupted_failed_reconcile_is_safe_and_can_be_finished(not_applied, monkeypatch):
    desk, item_id = not_applied
    _interrupt_queue_once(desk, monkeypatch)
    with pytest.raises(QueueError):
        desk.reconcile(item_id, "failed", "Ops", "gateway: no such refund")
    monkeypatch.undo()
    assert desk.ledger.operation("refund:A-2004")["state"] == "FAILED"
    with pytest.raises(DecisionError, match="failed; it did not succeed"):
        desk.reconcile(item_id, "succeeded", "Ops", "changed my mind")
    assert desk.reconcile(item_id, "failed", "Ops", "gateway: no such refund") is \
        State.EXECUTION_FAILED
    assert desk.ledger.effects() == []


def test_reconciled_item_can_never_be_executed_again(applied):
    desk, item_id = applied
    desk.reconcile(item_id, "succeeded", "Ops", "gateway report")
    with pytest.raises(DecisionError):
        desk.execute_item(item_id)
    with pytest.raises(DecisionError, match="nothing to reconcile"):
        desk.reconcile(item_id, "succeeded", "Ops", "again")
    assert len(desk.ledger.effects()) == 1


def test_refused_reconciliation_writes_no_audit_record(applied):
    desk, item_id = applied
    count = len(audit_records(desk))
    with pytest.raises(DecisionError):
        desk.reconcile(item_id, "failed", "Ops", "claim")
    assert len(audit_records(desk)) == count
