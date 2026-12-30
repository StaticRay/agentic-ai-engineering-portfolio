"""P5-R4 (NF-6, NF-7) in DeskFlow: used and superseded authorizations stay dead."""

from __future__ import annotations

import json

import pytest
from deskflow import cli
from deskflow.pipeline import QUEUE_FILE, run_batch
from deskflow_helpers import audit_records, counting, make_desk
from guardrail.escalation import AuthorizationEvidenceError, State, _items_hash


def set_state(desk, item_id, state):
    path = desk.queue.path
    envelope = json.loads(path.read_text(encoding="utf-8"))
    next(i for i in envelope["items"] if i["id"] == item_id)["state"] = state
    envelope["items_sha256"] = _items_hash(envelope["items"])
    path.write_text(json.dumps(envelope), encoding="utf-8")


@pytest.fixture
def desk(tmp_path):
    """The packaged demo, finished: T-2007's approval was superseded after a fraud flag."""
    desk = make_desk(tmp_path)
    assert cli.run_demo(desk, out=lambda _line: None) == 0
    return desk


def item(desk, ticket, state):
    return next(i for i in desk.queue.list() if i.subject == ticket and i.state is state)


def refused(desk, item_id, match):
    calls, effects = counting(desk), desk.ledger.effects()
    before = {p.name: p.read_bytes() for p in desk.workdir.iterdir()}
    with pytest.raises(AuthorizationEvidenceError, match=match):
        desk.execute_item(item_id)
    assert calls == [] and desk.ledger.effects() == effects
    assert {p.name: p.read_bytes() for p in desk.workdir.iterdir()} == before


@pytest.mark.parametrize("decision", [None, "reject", "approve"])
def test_a_superseded_refund_stays_dead_after_the_fraud_flag_is_cleared(desk, decision):
    old = item(desk, "T-2007", State.SUPERSEDED)
    if decision is not None:
        desk.queue.decide(old.superseded_by, decision, "Fraud Lead")
    desk.store.set_fraud_flag(desk.store.case("T-2007").order_id, False)
    set_state(desk, old.id, "APPROVED")
    refused(desk, old.id, "already holds escalation.superseded")


def test_the_approved_replacement_still_executes_once(desk):
    new = item(desk, "T-2007", State.SUPERSEDED).superseded_by
    desk.queue.decide(new, "approve", "Fraud Lead")
    effects = len(desk.ledger.effects())
    assert desk.execute_item(new).state is State.EXECUTED
    assert len(desk.ledger.effects()) == effects + 1
    set_state(desk, new, "APPROVED")
    refused(desk, new, "already holds execution.started")


@pytest.mark.parametrize(("ticket", "state"), [
    ("T-2004", "AUTHORIZED"), ("T-2001", "AUTHORIZED"), ("T-2005", "APPROVED"),
    ("T-2008", "AUTHORIZED")], ids=["auto-refund", "auto-reply", "approved-refund", "reconciled"])
def test_executed_items_are_refused_before_the_ledger_is_asked(desk, ticket, state):
    done = item(desk, ticket, State.EXECUTED)
    set_state(desk, done.id, state)
    refused(desk, done.id, "already holds execution.started")


def test_a_batch_on_a_deleted_queue_stops_without_a_new_effect(tmp_path, desk):
    effects = desk.ledger.effects()
    (desk.workdir / QUEUE_FILE).unlink()
    again = make_desk(tmp_path)
    report = run_batch(again)
    assert report.exit_code == 3 and "AuthorizationEvidenceError" in report.stopped
    assert again.ledger.effects() == effects


def test_a_replay_of_the_finished_batch_adds_nothing(desk):
    effects, started = desk.ledger.effects(), len(audit_records(desk))
    report = run_batch(desk)
    assert report.exit_code == 0 and desk.ledger.effects() == effects
    assert not [r for r in audit_records(desk)[started:] if r["event"].startswith("execution.")]


def test_cli_superseded_refund_is_refused(desk, capsys):
    base = ["--workdir", str(desk.workdir)]
    old = item(desk, "T-2007", State.SUPERSEDED)
    assert cli.main([*base, "review", "decide", old.superseded_by, "--decision", "reject",
                     "--reviewer", "Fraud Lead"], out=lambda _line: None) == 0
    desk.store.set_fraud_flag(desk.store.case("T-2007").order_id, False)
    set_state(desk, old.id, "APPROVED")
    effects = desk.ledger.effects()
    assert cli.main([*base, "review", "execute", old.id], out=lambda _line: None) == 1
    assert "escalation.superseded" in capsys.readouterr().err
    assert desk.ledger.effects() == effects
