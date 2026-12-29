"""Batch semantics (P3-D4, A8): ticket-local failures continue; shared or unknown failures stop.

When the batch stops, the failing ticket is reported STOPPED, every later ticket NOT PROCESSED,
nothing after the failure is executed, and the exit status is non-zero (3).
"""

from __future__ import annotations

import pytest
from deskflow.integrations import OperationLedger
from deskflow.pipeline import run_batch
from deskflow.storage import SharedStorageError
from deskflow_helpers import A, T, account, low_refund_case, make_desk, ticket, triage
from guardrail.engine import FailureKind
from guardrail.escalation import EscalationQueue


def _batch():
    """Three automatic tickets: a refund (T-3401), then two account routings."""
    first, resp = low_refund_case("T-3401")
    tickets = [first] + [ticket(t, "C-302", "account_help") for t in ("T-3402", "T-3403")]
    responses = {"T-3401": resp}
    for t in ("T-3402", "T-3403"):
        responses[t] = {T: [triage(t, "account", None)], A: [account(t, "billing", "normal")]}
    return tickets, responses


def _assert_stopped_at(report, index):
    statuses = [o.status for o in report.outcomes]
    assert statuses[index] == "STOPPED"
    assert all(s == "NOT PROCESSED" for s in statuses[index + 1:])
    assert report.exit_code == 3 and report.stopped


def _no_effects_after(desk, tickets):
    for t in tickets:
        assert desk.ledger.effects(f"assign:{t}") == []


def test_ticket_local_failures_do_not_stop_the_batch(tmp_path):
    tickets, responses = _batch()
    tickets.insert(1, {"ticket_id": "bad"})  # invalid record
    tickets.insert(2, ticket("T-3404", "C-999", "account_help"))  # unknown customer
    responses["T-3404"] = {T: [triage("T-3404", "account", None)]}
    tickets.insert(3, ticket("T-3405", "C-302", "account_help"))  # provider: agent not scripted
    responses["T-3405"] = {T: [triage("T-3405", "account", None)]}
    report = run_batch(make_desk(tmp_path, tickets, responses))
    assert report.stopped is None and report.exit_code == 0
    assert [o.status for o in report.outcomes] == [
        "AUTO EXECUTED", "REJECTED", "REJECTED", "REJECTED", "AUTO EXECUTED", "AUTO EXECUTED"]
    assert "PROVIDER" in report.outcomes[3].detail


def test_audit_failure_stops_the_batch(tmp_path, monkeypatch):
    tickets, responses = _batch()
    desk = make_desk(tmp_path, tickets, responses)
    original = desk.audit.append

    def flaky(event, actor, data=None):
        if (data or {}).get("subject") == "T-3402":  # the second ticket's first audit write
            raise OSError("disk full")
        return original(event, actor, data)

    monkeypatch.setattr(desk.audit, "append", flaky)
    report = run_batch(desk)
    assert report.outcomes[0].status == "AUTO EXECUTED"
    _assert_stopped_at(report, 1)
    assert "AUDIT" in report.stopped
    _no_effects_after(desk, ["T-3402", "T-3403"])


def test_queue_failure_stops_the_batch(tmp_path, monkeypatch):
    tickets, responses = _batch()
    desk = make_desk(tmp_path, tickets, responses)
    original = EscalationQueue._save

    def flaky(self):
        if any(i.subject == "T-3402" for i in self._items.values()):
            raise OSError("queue file locked")
        return original(self)

    monkeypatch.setattr(EscalationQueue, "_save", flaky)
    report = run_batch(desk)
    _assert_stopped_at(report, 1)
    assert "QUEUE" in report.stopped
    _no_effects_after(desk, ["T-3402", "T-3403"])


def test_business_store_corruption_stops_the_batch(tmp_path):
    tickets, responses = _batch()
    desk = make_desk(tmp_path, tickets, responses)
    original = desk.process

    def process(record):
        if record.get("ticket_id") == "T-3402":
            desk.store.path.write_text("{ damaged", encoding="utf-8")
        return original(record)

    desk.process = process
    report = run_batch(desk)
    _assert_stopped_at(report, 1)
    assert "business data" in report.stopped


def test_ledger_unwritable_stops_the_batch_without_side_effect(tmp_path, monkeypatch):
    tickets, responses = _batch()
    desk = make_desk(tmp_path, tickets, responses)

    def broken(self, _data):
        raise SharedStorageError("operation ledger: write failed (OSError)")

    monkeypatch.setattr(OperationLedger, "_write", broken)
    report = run_batch(desk)
    _assert_stopped_at(report, 0)
    assert "LedgerUnavailable" in report.stopped
    monkeypatch.undo()
    assert desk.ledger.effects() == []
    item = next(i for i in desk.queue.list() if i.kind == "auto_execution")
    assert item.state == "EXECUTION_FAILED"  # nothing happened, and it says so
    assert not desk.store.order("A-2004").refunded


def test_ledger_failure_after_the_effect_is_unknown_and_stops(tmp_path, monkeypatch):
    tickets, responses = _batch()
    desk = make_desk(tmp_path, tickets, responses)
    original = OperationLedger.complete

    def broken(self, op_id, result):
        raise SharedStorageError("operation ledger: write failed (OSError)")

    monkeypatch.setattr(OperationLedger, "complete", broken)
    report = run_batch(desk)
    _assert_stopped_at(report, 0)
    monkeypatch.setattr(OperationLedger, "complete", original)
    item = next(i for i in desk.queue.list() if i.kind == "auto_execution")
    assert item.state == "OUTCOME_UNKNOWN"  # the refund happened; never claimed otherwise
    assert len(desk.ledger.effects()) == 1


def test_a8_unknown_failure_stops_the_batch(tmp_path, monkeypatch):
    tickets, responses = _batch()
    desk = make_desk(tmp_path, tickets, responses)

    def explode(_ticket):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(desk.store, "triage_context", explode)
    report = run_batch(desk)
    _assert_stopped_at(report, 0)
    assert "UNKNOWN" in report.stopped and "unexpected" not in report.stopped


def test_a8_resolver_failure_is_unknown_and_stops(tmp_path):
    tickets, responses = _batch()
    desk = make_desk(tmp_path, tickets, responses)

    def broken(_key):
        raise RuntimeError("secret detail")

    desk.resolve = broken
    report = run_batch(desk)
    _assert_stopped_at(report, 0)
    assert str(FailureKind.UNKNOWN) in report.stopped and "secret detail" not in report.stopped
    assert desk.ledger.effects() == []


def test_missing_provider_configuration_stops(tmp_path):
    tickets, responses = _batch()
    del responses["T-3402"]
    report = run_batch(make_desk(tmp_path, tickets, responses))
    _assert_stopped_at(report, 1)
    assert "PROVIDER config" in report.stopped


@pytest.mark.parametrize("exhausted", [True, False])
def test_request_local_provider_errors_continue(tmp_path, exhausted):
    tickets, responses = _batch()
    responses["T-3402"] = {T: [triage("T-3402", "account", None)]}  # agent not scripted
    if exhausted:
        responses["T-3402"][A] = ["not json"]  # one scripted reply; the retry runs out
    report = run_batch(make_desk(tmp_path, tickets, responses))
    assert report.stopped is None
    assert [o.status for o in report.outcomes] == ["AUTO EXECUTED", "REJECTED", "AUTO EXECUTED"]

