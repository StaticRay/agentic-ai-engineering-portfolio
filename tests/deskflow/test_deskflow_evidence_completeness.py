"""P5-R5 (NF-16, NF-17) in DeskFlow: a lost audit record cannot bring a withdrawn refund back."""

from __future__ import annotations

import json
from contextlib import suppress

import pytest
from deskflow import cli
from deskflow.pipeline import run_batch
from deskflow_helpers import R, T, counting, low_refund_case, make_desk, refund, ticket, triage
from guardrail.engine import GuardrailInfrastructureError
from guardrail.escalation import (
    AuditIncompleteError,
    AuthorizationEvidenceError,
    DecisionError,
    State,
    _items_hash,
)
from portfolio_core.audit import verify_log


def edit(desk, item_id, **fields):
    path = desk.queue.path
    envelope = json.loads(path.read_text(encoding="utf-8"))
    next(i for i in envelope["items"] if i["id"] == item_id).update(fields)
    envelope["items_sha256"] = _items_hash(envelope["items"])
    path.write_text(json.dumps(envelope), encoding="utf-8")


def fail_on(monkeypatch, audit, event):
    original = audit.append

    def append(name, actor, data=None):
        if name == event:
            raise PermissionError("injected audit failure")
        return original(name, actor, data)

    monkeypatch.setattr(audit, "append", append)


@pytest.fixture
def desk(tmp_path):
    """One high-value refund (T-2007's case), approved by a person and not yet executed."""
    desk = make_desk(tmp_path, [ticket("T-2007", "C-307", "refund_request", "Broken.")],
                     {"T-2007": {T: [triage("T-2007", "refund", "A-2007")],
                                 R: [refund("T-2007", "A-2007", "180.00")]}})
    assert run_batch(desk).exit_code == 0
    desk.queue.decide("ESC-0001", "approve", "Ops Lead")
    return desk


def withdraw(desk, monkeypatch, failure):
    """Execute while the order is flagged; the replacement's save or creation record fails."""
    desk.store.set_fraud_flag("A-2007", True)
    with monkeypatch.context() as m:
        if failure == "replacement-save":
            def save():
                raise PermissionError("injected queue failure")
            m.setattr(desk.queue, "_save", save)
        else:
            fail_on(m, desk.audit, "escalation.created")
        with pytest.raises(GuardrailInfrastructureError):
            desk.execute_item("ESC-0001")


def test_cli_a_rejected_replacement_keeps_the_refund_unpaid(desk, monkeypatch, capsys):
    """The sequence reported in the P5-R4 review, through the installed commands."""
    base = ["--workdir", str(desk.workdir)]
    withdraw(desk, monkeypatch, "creation-record")
    assert cli.main([*base, "review", "decide", "ESC-0002", "--decision", "reject",
                     "--reviewer", "Fraud Lead"], out=lambda _line: None) == 0
    desk.store.set_fraud_flag("A-2007", False)
    edit(desk, "ESC-0002", supersedes=None)
    assert cli.main([*base, "review", "execute", "ESC-0001"], out=lambda _line: None) == 1
    assert "a replacement for it" in capsys.readouterr().err
    assert desk.ledger.effects() == [] and verify_log(desk.audit.path).ok


@pytest.mark.parametrize("failure", ["replacement-save", "creation-record"])
def test_an_interrupted_withdrawal_needs_a_new_decision(desk, monkeypatch, failure):
    withdraw(desk, monkeypatch, failure)
    desk.store.set_fraud_flag("A-2007", False)
    calls = counting(desk)
    res = desk.execute_item("ESC-0001")
    assert res.state is State.SUPERSEDED and calls == [] and desk.ledger.effects() == []
    if failure == "creation-record":  # its context changed again: one more fresh review
        desk.queue.decide(res.replacement_id, "approve", "Ops Lead")
        res = desk.execute_item(res.replacement_id)
        assert res.state is State.SUPERSEDED and calls == []
    desk.queue.decide(res.replacement_id, "approve", "Ops Lead")
    assert desk.execute_item(res.replacement_id).executed
    assert len(calls) == 1 and len(desk.ledger.effects()) == 1


def test_a_recovered_automatic_refund_is_paid_once(tmp_path, monkeypatch):
    case, responses = low_refund_case()
    desk = make_desk(tmp_path, [case], {"T-3001": responses})
    recovered_then_replayed(desk, monkeypatch, "T-3001")
    assert desk.store.order("A-2004").refunded


def test_a_recovered_automatic_reply_is_sent_once(tmp_path, monkeypatch):
    """No business rule stops a second reply before the authorization gate, unlike a refund."""
    desk = make_desk(tmp_path)
    desk.records = [r for r in desk.records if r["ticket_id"] == "T-2001"]
    report = recovered_then_replayed(desk, monkeypatch, "T-2001")
    assert report.exit_code == 3 and "AuthorizationEvidenceError" in report.stopped


def recovered_then_replayed(desk, monkeypatch, ticket_id):
    with monkeypatch.context() as m:
        fail_on(m, desk.audit, "execution.authorized")
        assert run_batch(desk).exit_code == 3
    calls = counting(desk)
    with pytest.raises(AuthorizationEvidenceError):
        desk.execute_item("AUTO-0001")
    assert desk.queue.recover("AUTO-0001", "Ops Lead") == ["execution.authorized"]
    assert desk.execute_item("AUTO-0001").executed
    edit(desk, "AUTO-0001", subject="T-9999")  # the replay no longer finds the ticket's item
    report = run_batch(desk)
    assert len(calls) == 1 and len(desk.ledger.effects()) == 1
    assert [i.id for i in desk.queue.list()] == ["AUTO-0001"], ticket_id
    return report


def test_a_used_up_authorization_is_not_renewed_by_a_replay(tmp_path, monkeypatch):
    """NF-19: DeskFlow has no renewal command; the ticket stays handled and nothing is paid."""
    case, responses = low_refund_case()
    desk = make_desk(tmp_path, [case], {"T-3001": responses})
    with monkeypatch.context() as m:
        fail_on(m, desk.audit, "execution.started")
        assert run_batch(desk).exit_code == 3
    assert desk.reconcile("AUTO-0001", "failed", "Ops Lead", "never invoked") \
        is State.EXECUTION_FAILED
    (outcome,) = run_batch(desk).outcomes
    assert outcome.status == "ALREADY HANDLED" and desk.ledger.effects() == []
    with pytest.raises(DecisionError):
        desk.execute_item("AUTO-0001")


def test_a_new_ticket_can_still_reach_the_same_order(tmp_path, monkeypatch):
    """The only way on: a new ticket is new work, validated and authorized from the start."""
    case, responses = low_refund_case()
    second, more = low_refund_case("T-3002")
    desk = make_desk(tmp_path, [case, second], {"T-3001": responses, "T-3002": more})
    with monkeypatch.context() as m:
        fail_on(m, desk.audit, "execution.started")
        assert run_batch(desk).exit_code == 3
    desk.reconcile("AUTO-0001", "failed", "Ops Lead", "never invoked")
    first, renewed = run_batch(desk).outcomes
    assert first.status == "ALREADY HANDLED" and renewed.executed
    assert len(desk.ledger.effects()) == 1


@pytest.mark.parametrize(("lost", "edited"), [
    (("escalation.created", "escalation.decided"), False),
    (("escalation.created", "escalation.decided"), True),
    (("escalation.decided",), False),
], ids=["no-subject-on-record", "no-subject-and-edited", "subject-on-record"])
def test_cli_a_recovered_p5_r3_refund_is_paid_only_if_its_subject_is_on_record(
        tmp_path, monkeypatch, capsys, lost, edited):
    """P5-R6, NF-22: P5-R3 named the ticket only in the creation record."""
    desk = make_desk(tmp_path, [ticket("T-2007", "C-307", "refund_request", "Broken.")],
                     {"T-2007": {T: [triage("T-2007", "refund", "A-2007")],
                                 R: [refund("T-2007", "A-2007", "180.00")]}})
    original = desk.audit.append

    def as_p5_r3(event, actor, data=None):
        if event in lost:
            raise PermissionError("injected audit failure")
        if event.startswith("escalation.decision"):
            data = {k: v for k, v in data.items()
                    if k not in ("subject", "raw_sha256", "supersedes")}
        return original(event, actor, data)

    with monkeypatch.context() as m:
        m.setattr(desk.audit, "append", as_p5_r3)
        run_batch(desk)
        with suppress(AuditIncompleteError):
            desk.queue.decide("ESC-0001", "approve", "Ops Lead")
    if edited:
        edit(desk, "ESC-0001", subject="T-9999")

    def review(*args):
        code = cli.main(["--workdir", str(desk.workdir), "review", *args], out=lambda _line: None)
        return code, capsys.readouterr().err

    assert review("recover", "ESC-0001", "--reviewer", "Ops Lead")[0] == 0
    code, err = review("execute", "ESC-0001")
    if "escalation.created" in lost:
        assert code == 1 and "does not record its subject" in err
        assert desk.ledger.effects() == []
        assert desk.queue.get("ESC-0001").state is State.APPROVED
    else:
        assert code == 0 and len(desk.ledger.effects()) == 1
        assert review("execute", "ESC-0001")[0] == 1 and len(desk.ledger.effects()) == 1
    assert verify_log(desk.audit.path).ok
