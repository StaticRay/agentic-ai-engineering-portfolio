"""Escalation queue: IDs, persistence, corruption, human-decision rules and the state machine."""

from __future__ import annotations

import json

import pytest
from guardrail.escalation import (
    TRANSITIONS,
    DecisionError,
    EscalationQueue,
    QueueCorruptedError,
    QueueError,
    State,
)
from guardrail.fingerprint import sha256_of
from guardrail.refund_demo import AGENT, REFUND_CONTRACT
from guardrail_helpers import escalate, make_clock
from portfolio_core.audit import verify_log


def manual_item(queue):
    return queue.create(kind="manual_handling", agent=AGENT, subject="T-1005", raw_output=None,
                        reasons=["suspicious input"], contract=REFUND_CONTRACT.name)


def test_ids_are_unique_and_survive_reload(guard, queue, audit):
    ids = [escalate(guard), manual_item(queue), escalate(guard)]
    assert ids == ["ESC-0001", "ESC-0002", "ESC-0003"]
    reopened = EscalationQueue(queue.path, audit, clock=make_clock())
    assert [i.id for i in reopened.list()] == ids
    assert manual_item(reopened) == "ESC-0004"
    assert not queue.path.with_name(queue.path.name + ".tmp").exists()


def test_review_item_stores_output_and_binding(guard, queue):
    item = queue.get(escalate(guard))
    assert item.kind == "review_decision" and item.state is State.PENDING
    assert item.binding_sha256 == sha256_of(item.binding)
    assert set(item.binding) >= {"agent", "request_sha256", "output_sha256", "contract",
                                 "policy", "context", "context_sha256", "risk_reasons"}
    assert item.binding["context"]["order"]["total"] == "249.99"  # exact decimal string


def test_review_item_requires_output_and_binding(queue):
    with pytest.raises(QueueError):
        queue.create(kind="review_decision", agent=AGENT, subject="T-1", raw_output="{}",
                     reasons=[], contract=REFUND_CONTRACT.name)  # no binding


# ---------------------------------------------------------------- human decision rules
def test_decision_records_the_binding_it_approved(guard, queue):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer", "return received")
    item = queue.get(item_id)
    assert item.decision.binding_sha256 == item.binding_sha256
    assert item.history[-1].actor == "human:Jane Reviewer"


def test_duplicate_decisions_are_refused(guard, queue):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    for decision in ("approve", "reject"):
        with pytest.raises(DecisionError, match="already has a decision"):
            queue.decide(item_id, decision, "Someone Else")
    assert queue.get(item_id).decision.reviewer == "Jane Reviewer"


def test_manual_handling_items_cannot_be_approved(queue):
    item_id = manual_item(queue)
    with pytest.raises(DecisionError, match="not allowed"):
        queue.decide(item_id, "approve", "Jane Reviewer")
    assert queue.decide(item_id, "resolve", "Jane Reviewer", "refunded by phone") is State.RESOLVED


def test_review_items_cannot_be_resolved(guard, queue):
    with pytest.raises(DecisionError):
        queue.decide(escalate(guard), "resolve", "Jane Reviewer")


def test_blank_reviewer_is_refused(guard, queue):
    # P5-R1 (QA-05): a clean DecisionError, no longer a Pydantic ValidationError.
    with pytest.raises(DecisionError, match="reviewer must be"):
        queue.decide(escalate(guard), "approve", "   ")


def test_undeclared_transitions_are_refused(guard, queue):
    item_id = escalate(guard)
    for target in (State.EXECUTING, State.EXECUTED, State.SUPERSEDED, State.BLOCKED):
        with pytest.raises(DecisionError, match="cannot move"):
            queue._transition(item_id, target, "test")
    assert queue.get(item_id).state is State.PENDING


def test_transition_table_has_no_way_back_to_approved():
    for table in TRANSITIONS.values():
        for source, targets in table.items():
            if source is not State.PENDING:
                assert State.APPROVED not in targets and State.PENDING not in targets


# ---------------------------------------------------------------- corruption
def _rewrite(path, mutate):
    envelope = json.loads(path.read_text(encoding="utf-8"))
    mutate(envelope)
    path.write_text(json.dumps(envelope), encoding="utf-8")


def _rehash(envelope):
    from guardrail.escalation import _items_hash

    envelope["items_sha256"] = _items_hash(envelope["items"])


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda p: p.write_text("{not json", encoding="utf-8"),
        lambda p: p.write_text("", encoding="utf-8"),
        lambda p: _rewrite(p, lambda e: e["items"][0].update(state="APPROVED")),
        lambda p: _rewrite(p, lambda e: e.update(format=1)),
        lambda p: _rewrite(p, lambda e: e.pop("items_sha256")),
        lambda p: _rewrite(p, lambda e: (e["items"][0]["binding"].update(risk_reasons=[]),
                                         _rehash(e))),
    ],
    ids=["not-json", "empty", "forged-state", "old-format", "missing-hash",
         "binding-edited-envelope-rehashed"],
)
def test_corrupted_queue_fails_closed(guard, queue, audit, corrupt):
    item_id = escalate(guard)
    corrupt(queue.path)
    with pytest.raises(QueueCorruptedError):
        EscalationQueue(queue.path, audit)
    with pytest.raises(QueueCorruptedError):
        queue.decide(item_id, "approve", "Jane Reviewer")  # an open queue re-reads first


def test_decision_moved_to_another_binding_is_detected(guard, queue, audit):
    """A decision copied onto a different item is detected, even with every hash recomputed."""
    first = escalate(guard)
    escalate(guard)
    queue.decide(first, "approve", "Jane Reviewer")

    def move_binding(envelope):
        a, b = envelope["items"]
        a["binding"], a["binding_sha256"] = b["binding"], b["binding_sha256"]
        a["binding"] = dict(a["binding"], risk_reasons=["edited"])
        a["binding_sha256"] = sha256_of(a["binding"])
        _rehash(envelope)

    _rewrite(queue.path, move_binding)
    with pytest.raises(QueueCorruptedError, match="not bound"):
        EscalationQueue(queue.path, audit)


def test_queue_actions_are_audited(guard, queue, audit):
    item_id = escalate(guard)
    queue.decide(item_id, "reject", "Jane Reviewer", "outside policy")
    events = [json.loads(x) for x in audit.path.read_text(encoding="utf-8").splitlines()]
    names = [e["event"] for e in events]
    # P5-R2 (FR-01): the decision is announced by an intent record before the state changes.
    assert names[-4:] == ["escalation.created", "guardrail.verdict",
                          "escalation.decision_requested", "escalation.decided"]
    assert events[-1]["data"]["evidence_sha256"] == events[-2]["data"]["evidence_sha256"]
    assert events[-1]["actor"] == "human:Jane Reviewer"
    assert events[-1]["data"]["binding_sha256"] == queue.get(item_id).binding_sha256
    assert verify_log(audit.path).ok
