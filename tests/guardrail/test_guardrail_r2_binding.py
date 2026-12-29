"""P2-R1 / R2 (finding F2): an approval covers exactly what the reviewer saw.

Any change to the output, contract, policy, business context or risk reasons supersedes
the approval and creates ONE fresh review. Hard failures are BLOCKED, not re-reviewed.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from guardrail.engine import Guardrail
from guardrail.escalation import DecisionError, EscalationQueue, State
from guardrail.refund_demo import ORDERS, REFUND_CONTRACT, REFUND_POLICY
from guardrail.review import execute_approved
from guardrail_helpers import FRAUD_CONTRACT, HIGH, FraudContext, escalate, make_clock


class Gateway:
    def __init__(self):
        self.calls = []

    def issue(self, value, key):
        self.calls.append((value.order_id, key))
        return f"mock refund {value.amount}"


def approved(guard, queue, context=HIGH):
    item_id = escalate(guard, context)
    queue.decide(item_id, "approve", "Jane Reviewer", "checked")
    return item_id


def assert_superseded(queue, result, item_id, changed):
    assert result.state is State.SUPERSEDED and not result.executed
    assert changed in result.detail
    old, new = queue.get(item_id), queue.get(result.replacement_id)
    assert old.state is State.SUPERSEDED and old.superseded_by == new.id
    assert new.state is State.PENDING and new.supersedes == item_id
    assert new.raw_output == old.raw_output
    return new


# ---------------------------------------------------------------- 19. unchanged → executes
def test_unchanged_approval_executes_once(guard, queue):
    gw = Gateway()
    item_id = approved(guard, queue)
    result = execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert result.executed and result.state is State.EXECUTED and result.state_recorded
    assert gw.calls == [("A-1006", f"{item_id}:{queue.get(item_id).binding_sha256[:16]}")]


# ---------------------------------------------------------------- 7. new fraud flag (F2 repro)
def test_new_fraud_flag_after_approval_supersedes(audit, queue):
    guard = Guardrail(FRAUD_CONTRACT, REFUND_POLICY, audit, escalate=queue.create)
    gw = Gateway()
    clean = FraudContext("T-1006", ORDERS["A-1006"], fraud_flag=False)
    item_id = approved(guard, queue, clean)

    flagged = replace(clean, fraud_flag=True)
    result = execute_approved(queue, guard, item_id, flagged, gw.issue)
    new = assert_superseded(queue, result, item_id, "risk_reasons")
    assert gw.calls == []
    assert any("fraud" in r for r in new.reasons)
    assert any("fraud" in r for r in new.binding["risk_reasons"])


# ---------------------------------------------------------------- 8. changed reviewed output
def test_stored_output_changed_after_review_is_blocked(guard, queue, audit):
    item_id = approved(guard, queue)
    envelope = json.loads(queue.path.read_text(encoding="utf-8"))
    item = envelope["items"][0]
    item["raw_output"] = item["raw_output"].replace("249.99", "199.99")
    import hashlib

    from guardrail.escalation import _items_hash

    item["raw_sha256"] = hashlib.sha256(item["raw_output"].encode()).hexdigest()
    envelope["items_sha256"] = _items_hash(envelope["items"])
    queue.path.write_text(json.dumps(envelope), encoding="utf-8")

    gw = Gateway()
    result = execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert result.state is State.BLOCKED and "does not match the approved output" in result.detail
    assert gw.calls == [] and queue.replacement_for(item_id) is None


# ---------------------------------------------------------------- 9. changed business context
def test_changed_business_context_supersedes(guard, queue):
    item_id = approved(guard, queue)
    bigger = replace(HIGH, order=replace(HIGH.order, total=HIGH.order.total + 50))
    result = execute_approved(queue, guard, item_id, bigger, Gateway().issue)
    new = assert_superseded(queue, result, item_id, "context_sha256")
    assert new.binding["context"]["order"]["total"] == "299.99"


# ---------------------------------------------------------------- 10. changed policy / contract
def test_changed_policy_that_still_permits_supersedes(guard, queue, audit):
    item_id = approved(guard, queue)
    newer = Guardrail(REFUND_CONTRACT, replace(REFUND_POLICY, version="2"), audit,
                      escalate=queue.create)
    result = execute_approved(queue, newer, item_id, HIGH, Gateway().issue)
    assert_superseded(queue, result, item_id, "policy")


def test_changed_contract_version_supersedes(guard, queue, audit):
    item_id = approved(guard, queue)
    newer = Guardrail(replace(REFUND_CONTRACT, version="3"), REFUND_POLICY, audit,
                      escalate=queue.create)
    result = execute_approved(queue, newer, item_id, HIGH, Gateway().issue)
    assert_superseded(queue, result, item_id, "contract")


def test_policy_that_now_forbids_the_tool_blocks(guard, queue, audit):
    item_id = approved(guard, queue)
    strict = replace(REFUND_POLICY, grants={}, version="3")
    result = execute_approved(queue, Guardrail(REFUND_CONTRACT, strict, audit), item_id, HIGH,
                              Gateway().issue)
    assert result.state is State.BLOCKED and "permission" in result.detail
    assert queue.replacement_for(item_id) is None  # hard failure: no fresh review


# ---------------------------------------------------------------- 11-12. replacement review
def test_replacement_review_is_linked_audited_and_executable(guard, queue, audit):
    item_id = approved(guard, queue)
    bigger = replace(HIGH, order=replace(HIGH.order, total=HIGH.order.total + 50))
    replacement = execute_approved(queue, guard, item_id, bigger, Gateway().issue).replacement_id

    log = [json.loads(x) for x in audit.path.read_text(encoding="utf-8").splitlines()]
    superseded = [e for e in log if e["event"] == "escalation.superseded"]
    assert superseded[0]["data"] == {
        "id": item_id, "replacement": replacement,
        "reason": "approval is stale; changed: context_sha256"}

    queue.decide(replacement, "approve", "Jane Reviewer", "re-checked with new total")
    gw = Gateway()
    assert execute_approved(queue, guard, replacement, bigger, gw.issue).executed
    assert len(gw.calls) == 1


def test_repeated_attempts_never_create_duplicate_reviews(guard, queue, audit):
    item_id = approved(guard, queue)
    bigger = replace(HIGH, order=replace(HIGH.order, total=HIGH.order.total + 50))
    first = execute_approved(queue, guard, item_id, bigger, Gateway().issue).replacement_id
    for _ in range(3):
        with pytest.raises(DecisionError):
            execute_approved(queue, guard, item_id, bigger, Gateway().issue)
    # Even a direct second request for a replacement returns the existing one.
    again = queue.create(kind="review_decision", agent="refund_agent", subject="T-1006",
                         raw_output=queue.get(item_id).raw_output, reasons=["x"],
                         contract=REFUND_CONTRACT.name, binding=queue.get(first).binding,
                         supersedes=item_id)
    assert again == first
    assert len(EscalationQueue(queue.path, audit, clock=make_clock()).list()) == 2


# ---------------------------------------------------------------- 13. hard failure after approval
def test_hard_failure_after_approval_blocks_without_new_review(guard, queue):
    item_id = approved(guard, queue)
    refunded = replace(HIGH, order=replace(HIGH.order, refunded=True))
    gw = Gateway()
    result = execute_approved(queue, guard, item_id, refunded, gw.issue)
    assert result.state is State.BLOCKED and "already been refunded" in result.detail
    assert gw.calls == [] and queue.replacement_for(item_id) is None
    with pytest.raises(DecisionError):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)  # BLOCKED is terminal


def test_risk_stage_is_never_skipped_for_approved_items(guard, queue):
    """The original F2 defect waived the whole risk stage. Now it is re-evaluated and compared."""
    item_id = approved(guard, queue)
    outcome = guard.evaluate(queue.get(item_id).raw_output, "refund_agent", HIGH)
    assert outcome.risk_reasons  # still computed for approved items
    assert sorted(outcome.risk_reasons) == queue.get(item_id).binding["risk_reasons"]


def test_unapproved_and_rejected_items_cannot_execute(guard, queue):
    pending = escalate(guard)
    with pytest.raises(DecisionError):
        execute_approved(queue, guard, pending, HIGH, Gateway().issue)
    queue.decide(pending, "reject", "Jane Reviewer")
    with pytest.raises(DecisionError):
        execute_approved(queue, guard, pending, HIGH, Gateway().issue)


def test_changed_fields_never_ignores_unknown_keys():
    from guardrail.review import changed_fields

    base = {"agent": "a", "context": {"x": 1}, "context_sha256": "h"}
    assert changed_fields(base, dict(base)) == []
    assert changed_fields(base, {**base, "new_field": 1}) == ["new_field"]
    assert changed_fields(base, {**base, "context_sha256": "h2"}) == ["context_sha256"]
