"""Business-level idempotency, A6 / A11 / A16 / A17, stale authorizations and reconciliation.

Two layers are measured separately:

* **authorization level**: how often Guardrail invoked an action (``counting``);
* **business level**: how many simulated side effects happened (``ledger.effects``).
"""

from __future__ import annotations

import json

import pytest
from deskflow.integrations import (
    IdempotencyConflict,
    LedgerUnavailable,
    OperationLedger,
    OperationUnresolved,
)
from deskflow.pipeline import Desk, run_batch
from deskflow.storage import SharedStorageError
from deskflow_helpers import (
    R,
    T,
    counting,
    low_refund_case,
    make_desk,
    refund,
    set_order,
    ticket,
    triage,
)
from guardrail.escalation import DecisionError, State


def _two_refund_tickets(reason_b="Box was crushed in transit."):
    a, ra = low_refund_case("T-3301")
    b, rb = low_refund_case("T-3302", reason=reason_b)
    return [a, b], {"T-3301": ra, "T-3302": rb}


# ---------------------------------------------------------------- ledger unit behaviour
@pytest.fixture
def ledger(tmp_path):
    return OperationLedger(tmp_path / "operations.json")


def test_ledger_completed_operation_returns_original_result(ledger):
    assert ledger.begin("refund:A-1", "k1", {"amount": "5.00"}) is None
    ledger.record_effect("refund:A-1", "did it")
    ledger.complete("refund:A-1", "did it")
    assert ledger.begin("refund:A-1", "k2", {"amount": "5.00"}) == "did it"
    assert ledger.operation_for_key("k2") == "refund:A-1"
    assert len(ledger.effects()) == 1


def test_a17_same_key_different_payload_rejected(ledger):
    ledger.begin("refund:A-1", "k1", {"amount": "5.00"})
    with pytest.raises(IdempotencyConflict):
        ledger.begin("refund:A-1", "k1", {"amount": "6.00"})
    with pytest.raises(IdempotencyConflict):
        ledger.begin("refund:A-2", "k1", {"amount": "5.00"})
    assert ledger.effects() == []


def test_a17_same_operation_different_payload_rejected(ledger):
    ledger.begin("refund:A-1", "k1", {"amount": "5.00"})
    ledger.record_effect("refund:A-1", "x")
    ledger.complete("refund:A-1", "x")
    with pytest.raises(IdempotencyConflict):
        ledger.begin("refund:A-1", "k9", {"amount": "9.00"})
    assert len(ledger.effects()) == 1


def test_unresolved_operation_blocks_every_new_attempt(ledger):
    ledger.begin("refund:A-1", "k1", {"amount": "5.00"})
    with pytest.raises(OperationUnresolved):
        ledger.begin("refund:A-1", "k2", {"amount": "5.00"})


def test_failed_operation_may_be_attempted_again(ledger):
    ledger.begin("refund:A-1", "k1", {"amount": "5.00"})
    ledger.reconcile("refund:A-1", "failed", "gateway report: not applied")
    assert ledger.begin("refund:A-1", "k2", {"amount": "5.00"}) is None


def test_reconcile_succeeded_requires_a_recorded_effect(ledger):
    ledger.begin("refund:A-1", "k1", {"amount": "5.00"})
    with pytest.raises(ValueError, match="no recorded side effect"):
        ledger.reconcile("refund:A-1", "succeeded", "claimed")


def test_ledger_persists_across_reloads(tmp_path, ledger):
    ledger.begin("refund:A-1", "k1", {"amount": "5.00"})
    again = OperationLedger(tmp_path / "operations.json")
    with pytest.raises(OperationUnresolved):
        again.begin("refund:A-1", "k2", {"amount": "5.00"})


def test_ledger_unreadable_fails_closed(tmp_path, ledger):
    path = tmp_path / "operations.json"
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope["data"]["operations"]["refund:A-1"] = {"state": "COMPLETED"}  # checksum now wrong
    path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(LedgerUnavailable):
        ledger.begin("refund:A-1", "k1", {"amount": "5.00"})
    with pytest.raises(SharedStorageError):
        OperationLedger(path)


def test_ledger_unwritable_fails_closed_before_any_effect(ledger, monkeypatch):
    def broken(_data):
        raise SharedStorageError("operation ledger: write failed (OSError)")

    monkeypatch.setattr(ledger, "_write", broken)
    with pytest.raises(LedgerUnavailable):
        ledger.begin("refund:A-1", "k1", {"amount": "5.00"})


def test_ordinary_reload_never_resets_the_ledger(tmp_path, ledger):
    ledger.begin("refund:A-1", "k1", {"amount": "5.00"})
    OperationLedger(tmp_path / "operations.json")
    assert ledger.operation("refund:A-1")["state"] == "STARTED"


# ---------------------------------------------------------------- A6 / A16 through DeskFlow
def test_a6_a16_new_ai_output_new_authorization_same_refund_once(tmp_path):
    tickets, responses = _two_refund_tickets()
    desk = make_desk(tmp_path, tickets[:1], {"T-3301": responses["T-3301"]})
    calls = counting(desk)
    run_batch(desk)
    # Simulated desync: the store lost the refunded flag, so Guardrail sees an eligible order.
    set_order(desk, "A-2004", refunded=False)
    desk2 = make_desk(tmp_path, tickets, responses)
    calls2 = counting(desk2)
    out = {o.ticket_id: o for o in run_batch(desk2).outcomes}
    assert out["T-3302"].status == "AUTO EXECUTED"
    assert "already processed, no new refund" in out["T-3302"].detail
    auto = [i for i in desk2.queue.list() if i.kind == "auto_execution"]
    assert len({i.id for i in auto}) == 2 and len({i.binding_sha256 for i in auto}) == 2
    assert len(calls) + len(calls2) == 2            # authorization level: two invocations
    assert len(desk2.ledger.effects("refund:A-2004")) == 1  # business level: one refund


def test_a16_restart_and_batch_rerun_never_repeat_a_refund(tmp_path):
    tk, resp = low_refund_case()
    desk = make_desk(tmp_path, [tk], {"T-3001": resp})
    run_batch(desk)
    for _ in range(2):
        again = make_desk(tmp_path, [tk], {"T-3001": resp})  # a fresh process on the same files
        calls = counting(again)
        (out,) = run_batch(again).outcomes
        assert out.status == "ALREADY HANDLED" and calls == []
    assert len(again.ledger.effects()) == 1


def test_a16_unresolved_refund_cannot_be_bypassed(tmp_path):
    a = ticket("T-3303", "C-308", "refund_request")
    b = ticket("T-3304", "C-308", "refund_request", "Second request for A-2008.")
    responses = {tid: {T: [triage(tid, "refund", "A-2008")],
                       R: [refund(tid, "A-2008", "64.50", reason)]}
                 for tid, reason in (("T-3303", "Missing parts."), ("T-3304", "Still waiting."))}
    desk = make_desk(tmp_path, [a], {"T-3303": responses["T-3303"]})
    (first,) = run_batch(desk).outcomes
    assert first.status == "AUTO OUTCOME_UNKNOWN"
    set_order(desk, "A-2008", refunded=False, simulate=None)
    desk2 = make_desk(tmp_path, [a, b], responses)
    out = {o.ticket_id: o for o in run_batch(desk2).outcomes}
    assert out["T-3304"].status == "AUTO EXECUTION_FAILED"
    assert "unresolved earlier attempt" in out["T-3304"].detail
    assert len(desk2.ledger.effects("refund:A-2008")) == 1


def test_a17_conflicting_payload_through_the_services_has_no_effect(tmp_path):
    tk, resp = low_refund_case()
    desk = make_desk(tmp_path, [tk], {"T-3001": resp})
    (out,) = run_batch(desk).outcomes
    key = desk.queue.get(out.item_id).execution_key
    with pytest.raises(IdempotencyConflict):
        desk.services.refund(key, "A-2004", "C-304", "1.00", "USD")
    assert len(desk.ledger.effects()) == 1


# ---------------------------------------------------------------- stale automatic authorization
def _flip_after_first_call(desk: Desk, change):
    original, calls = desk.resolve, []

    def resolve(key):
        calls.append(key)
        if len(calls) == 2:
            change()
        return original(key)

    desk.resolve = resolve


def test_stale_auto_authorization_turning_risky_opens_a_review(tmp_path):
    tk, resp = low_refund_case()
    desk = make_desk(tmp_path, [tk], {"T-3001": resp})
    calls = counting(desk)
    _flip_after_first_call(desk, lambda: desk.store.set_fraud_flag("A-2004"))
    (out,) = run_batch(desk).outcomes
    auto = desk.queue.get(out.item_id)
    assert auto.state is State.SUPERSEDED and calls == []
    review = desk.queue.get(auto.superseded_by)
    assert review.kind == "review_decision" and review.state is State.PENDING
    assert desk.ledger.effects() == []


def test_stale_auto_authorization_still_safe_gets_one_replacement(tmp_path):
    tk, resp = low_refund_case()
    desk = make_desk(tmp_path, [tk], {"T-3001": resp})

    def add_refunded_order():
        data = desk.store._read()
        data["orders"]["A-2099"] = {"customer_id": "C-304", "total": "5.00", "currency": "USD",
                                    "status": "delivered", "tracking": None, "refunded": True,
                                    "fraud_flag": False}
        desk.store._write(data)

    _flip_after_first_call(desk, add_refunded_order)
    (out,) = run_batch(desk).outcomes
    auto = desk.queue.get(out.item_id)
    assert auto.state is State.SUPERSEDED
    replacement = desk.queue.get(auto.superseded_by)
    assert replacement.kind == "auto_execution" and replacement.state is State.AUTHORIZED
    with pytest.raises(DecisionError):
        desk.execute_item(auto.id)  # the stale item can never run
    res = desk.execute_item(replacement.id)
    assert res.executed and len(desk.ledger.effects()) == 1
    assert [i.id for i in desk.queue.list() if i.supersedes == auto.id] == [replacement.id]


# ---------------------------------------------------------------- interruption + reconciliation
@pytest.fixture
def interrupted(tmp_path):
    tk = ticket("T-3305", "C-308", "refund_request")
    resp = {T: [triage("T-3305", "refund", "A-2008")], R: [refund("T-3305", "A-2008", "64.50")]}
    desk = make_desk(tmp_path, [tk], {"T-3305": resp})
    (out,) = run_batch(desk).outcomes
    return desk, out.item_id, tk, resp


def test_a11_interrupted_action_is_recorded_as_unknown_never_retried(tmp_path, interrupted):
    desk, item_id, tk, resp = interrupted
    assert desk.queue.get(item_id).state is State.OUTCOME_UNKNOWN
    assert desk.ledger.operation("refund:A-2008")["state"] == "STARTED"
    again = make_desk(tmp_path, [tk], {"T-3305": resp})
    calls = counting(again)
    run_batch(again)
    with pytest.raises(DecisionError):
        again.execute_item(item_id)
    assert calls == [] and len(again.ledger.effects()) == 1


def test_reconcile_succeeded_settles_both_layers(interrupted):
    desk, item_id, _, _ = interrupted
    assert desk.reconcile(item_id, "succeeded", "Ops", "gateway report") is State.EXECUTED
    op = desk.ledger.operation("refund:A-2008")
    assert op["state"] == "COMPLETED" and op["note"].startswith("reconciled")
    assert len(desk.ledger.effects()) == 1


def test_reconcile_failed_is_refused_when_the_gateway_recorded_the_refund(interrupted):
    # P3 closure: this used to be accepted, which marked an applied refund FAILED and let a new
    # authorization refund the order again. The gateway record is authoritative.
    desk, item_id, _, _ = interrupted
    with pytest.raises(DecisionError, match="gateway recorded the side effect"):
        desk.reconcile(item_id, "failed", "Ops", "gateway: rolled back")
    assert desk.queue.get(item_id).state is State.OUTCOME_UNKNOWN
    assert desk.ledger.operation("refund:A-2008")["state"] == "STARTED"
    assert len(desk.ledger.effects("refund:A-2008")) == 1
    assert desk.store.order("A-2008").refunded is True


def test_reconcile_refuses_contradictions(tmp_path):
    tk, resp = low_refund_case()
    desk = make_desk(tmp_path, [tk], {"T-3001": resp})
    (out,) = run_batch(desk).outcomes
    with pytest.raises(DecisionError, match="nothing to reconcile"):
        desk.reconcile(out.item_id, "failed", "Ops", "claim")


def test_a11_every_attempted_action_has_an_outcome(tmp_path):
    desk = make_desk(tmp_path)
    run_batch(desk)
    final = {State.EXECUTED, State.EXECUTION_FAILED, State.OUTCOME_UNKNOWN}
    for item in desk.queue.list():
        if item.execution_key is not None:
            assert item.state in final, item.id
            op = desk.ledger.operation_for_key(item.execution_key)
            if item.state is State.OUTCOME_UNKNOWN:
                assert desk.ledger.operation(op)["state"] == "STARTED"
            elif item.state is State.EXECUTED:
                assert desk.ledger.operation(op)["state"] == "COMPLETED"


@pytest.mark.parametrize("reviewer,evidence", [("", "gateway report"), ("Ops", "  ")])
def test_reconcile_without_reviewer_or_evidence_changes_neither_layer(interrupted, reviewer,
                                                                      evidence):
    desk, item_id, _, _ = interrupted
    with pytest.raises(DecisionError, match="reviewer and evidence"):
        desk.reconcile(item_id, "succeeded", reviewer, evidence)
    assert desk.queue.get(item_id).state is State.OUTCOME_UNKNOWN
    assert desk.ledger.operation("refund:A-2008")["state"] == "STARTED"
