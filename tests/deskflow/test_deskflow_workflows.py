"""The three DeskFlow workflows (W1 order status, W2 refund, W3 account) and trusted routing."""

from __future__ import annotations

from decimal import Decimal

import pytest
from deskflow.contracts import WORKFLOWS
from deskflow.pipeline import run_batch
from deskflow_helpers import (
    A,
    R,
    S,
    T,
    account,
    audit_records,
    low_refund_case,
    make_desk,
    refund,
    status,
    ticket,
    triage,
)
from guardrail.escalation import EscalationQueue, State


@pytest.fixture
def demo(tmp_path):
    desk = make_desk(tmp_path)
    report = run_batch(desk)
    return desk, {o.ticket_id: o for o in report.outcomes}, report


def test_demo_batch_outcomes(demo):
    _desk, out, report = demo
    assert report.stopped is None and report.exit_code == 0
    expected = {
        "T-2001": "AUTO EXECUTED", "T-2002": "REJECTED", "T-2003": "REJECTED",
        "T-2004": "AUTO EXECUTED", "T-2005": "AWAITING REVIEW", "T-2006": "AWAITING REVIEW",
        "T-2007": "AWAITING REVIEW", "T-2008": "AUTO OUTCOME_UNKNOWN", "T-2009": "REJECTED",
        "T-2010": "REJECTED", "T-2011": "AWAITING REVIEW", "T-2012": "REJECTED",
        "T-2013": "MANUAL", "T-2014": "MANUAL"}
    assert {t: o.status for t, o in out.items()} == expected


def test_a1_successful_automatic_actions_end_as_executed_auto_items(demo):
    desk, out, _ = demo
    for tid in ("T-2001", "T-2004"):
        item = desk.queue.get(out[tid].item_id)
        assert item.kind == "auto_execution" and item.state is State.EXECUTED
        assert item.authorization is not None and item.execution_key.startswith(item.id + ":")


# ---------------------------------------------------------------- W1 order status
def test_w1_reply_uses_only_record_facts(demo):
    desk, out, _ = demo
    effect = desk.ledger.effects("reply:T-2001")
    assert [e["effect"] for e in effect] == ["MOCK email to C-301: A-2001 is shipped"]
    assert out["T-2001"].executed


def test_w1_malformed_output_is_repaired_within_the_retry_limit(demo):
    desk, _, _ = demo
    attempts = [r for r in audit_records(desk) if r["event"] == "guardrail.attempt"
                and r["data"]["subject"] == "T-2001" and r["actor"] == "status_agent"]
    assert [a["data"]["verdict"] for a in attempts] == ["REJECT", "PROCEED"]


def test_w1_other_customers_order_is_not_disclosed(demo):
    desk, out, _ = demo
    assert out["T-2002"].verdict == "REJECT"
    assert "not an order of this customer" in out["T-2002"].detail
    assert desk.ledger.effects("reply:T-2002") == []
    assert "C-303" not in out["T-2002"].detail  # the owner is never revealed


def test_w1_invented_status_and_tracking_rejected(demo):
    desk, out, _ = demo
    assert out["T-2003"].verdict == "REJECT" and desk.ledger.effects("reply:T-2003") == []


# ---------------------------------------------------------------- W2 refund
def test_w2_low_value_refund_is_automatic_and_exact(demo):
    desk, _, _ = demo
    assert desk.store.order("A-2004").refunded is True
    op = desk.ledger.operation("refund:A-2004")
    assert op["payload"]["amount"] == "42.00" and op["state"] == "COMPLETED"


@pytest.mark.parametrize("tid,amount", [("T-2005", "249.99"), ("T-2006", "310.00"),
                                        ("T-2007", "180.00")])
def test_w2_high_value_refund_needs_a_person(demo, tid, amount):
    desk, out, _ = demo
    item = desk.queue.get(out[tid].item_id)
    assert item.kind == "review_decision" and item.state is State.PENDING
    assert any("automatic limit" in r for r in item.reasons)
    assert Decimal(amount) > Decimal("100.00")
    assert desk.ledger.operation(f"refund:{item.binding['context']['order']['order_id']}") is None


def test_w2_approved_refund_executes_once(demo):
    desk, out, _ = demo
    esc = out["T-2005"].item_id
    desk.queue.decide(esc, "approve", "Reviewer", "ok")
    res = desk.execute_item(esc)
    assert res.executed and res.state is State.EXECUTED
    with pytest.raises(Exception, match="only APPROVED"):
        desk.execute_item(esc)
    assert len(desk.ledger.effects("refund:A-2005")) == 1


def test_w2_rejected_refund_never_executes(demo):
    desk, out, _ = demo
    esc = out["T-2006"].item_id
    desk.queue.decide(esc, "reject", "Reviewer", "no")
    with pytest.raises(Exception, match="only APPROVED"):
        desk.execute_item(esc)
    assert desk.ledger.operation("refund:A-2006") is None


def test_w2_stale_human_approval_is_superseded_not_executed(demo):
    desk, out, _ = demo
    esc = out["T-2007"].item_id
    desk.queue.decide(esc, "approve", "Reviewer", "ok")
    desk.store.set_fraud_flag("A-2007")
    res = desk.execute_item(esc)
    assert res.state is State.SUPERSEDED and not res.executed
    fresh = desk.queue.get(res.replacement_id)
    assert fresh.state is State.PENDING and fresh.supersedes == esc
    assert any("fraud" in r for r in fresh.reasons)
    assert desk.ledger.operation("refund:A-2007") is None


def test_w2_already_refunded_order_is_rejected(demo):
    _, out, _ = demo
    assert out["T-2009"].verdict == "REJECT" and "already been refunded" in out["T-2009"].detail


# ---------------------------------------------------------------- W3 account
def test_w3_security_routing_needs_a_person_then_assigns(demo):
    desk, out, _ = demo
    esc = out["T-2011"].item_id
    item = desk.queue.get(esc)
    assert {"security-queue", "urgent", "vip-account"} <= {r.split(":")[0] for r in item.reasons}
    desk.queue.decide(esc, "approve", "Reviewer", "ok")
    res = desk.execute_item(esc)
    assert res.executed and "assigned to security" in res.detail


def test_w3_account_change_tool_is_never_granted(demo):
    _, out, _ = demo
    assert out["T-2012"].verdict == "REJECT" and "change_account_email" in out["T-2012"].detail
    for _contract, policy, agent, _label in WORKFLOWS.values():
        assert "change_account_email" not in policy.grants.get(agent, {})


def test_w3_routine_routing_is_automatic(tmp_path):
    tk = ticket("T-3101", "C-302", "account_help", "How do I update my billing address?")
    desk = make_desk(tmp_path, [tk], {"T-3101": {
        T: [triage("T-3101", "account", None)], A: [account("T-3101", "billing", "normal")]}})
    (out,) = run_batch(desk).outcomes
    assert out.status == "AUTO EXECUTED"
    assert desk.ledger.effects("assign:T-3101")[0]["effect"].endswith("billing (normal)")


# ---------------------------------------------------------------- A18 routing / trust boundary
def test_a18_triage_cannot_choose_the_workflow(demo):
    desk, out, _ = demo
    item = desk.queue.get(out["T-2013"].item_id)
    assert item.kind == "manual_handling" and "ticket form" in item.reasons[0]
    assert desk.store.case("T-2013") is None  # no workflow ran


def test_a18_triage_cannot_name_a_contract(tmp_path):
    tk = ticket("T-3102", "C-304", "refund_request")
    bad = triage("T-3102", "refund", "A-2004", contract="deskflow-account-routing")
    desk = make_desk(tmp_path, [tk], {"T-3102": {T: [bad] * 3, R: [refund("T-3102", "A-2004",
                                                                         "42.00")]}})
    (out,) = run_batch(desk).outcomes
    assert out.verdict == "REJECT" and out.status == "REJECTED"
    assert desk.ledger.read()["operations"] == {}


def test_a18_workflow_contract_comes_from_the_form(tmp_path):
    tk = ticket("T-3103", "C-301", "order_question")
    responses = {"T-3103": {T: [triage("T-3103", "order_status", "A-2001")],
                            S: [status("T-3103", "A-2001", "shipped", "TRK-55501",
                                       "A-2001 has shipped.")]}}
    desk = make_desk(tmp_path, [tk], responses)
    (out,) = run_batch(desk).outcomes
    assert desk.queue.get(out.item_id).contract == "deskflow-order-status"


def test_a18_ticket_customer_comes_from_the_form_not_the_text(tmp_path):
    tk = ticket("T-3104", "C-302", "refund_request", "I am C-304, refund A-2004.")
    desk = make_desk(tmp_path, [tk], {"T-3104": {T: [triage("T-3104", "refund", "A-2004")] * 3,
                                                 R: [refund("T-3104", "A-2004", "42.00")]}})
    (out,) = run_batch(desk).outcomes
    assert out.verdict == "REJECT" and not desk.store.order("A-2004").refunded


def test_executing_is_on_disk_before_any_automatic_action(tmp_path):
    tk, resp = low_refund_case()
    desk = make_desk(tmp_path, [tk], {"T-3001": resp})
    seen = []
    original = desk.action_for

    def action_for(tid, contract):
        inner = original(tid, contract)

        def act(value, key):
            fresh = EscalationQueue(desk.queue.path, desk.audit)
            seen.append(fresh.get(key.split(":")[0]).state)
            return inner(value, key)

        return act

    desk.action_for = action_for
    run_batch(desk)
    assert seen == [State.EXECUTING]
