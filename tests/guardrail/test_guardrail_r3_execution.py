"""P2-R1 / R3 (finding F3): the execution lifecycle under failures and interruptions.

EXECUTING is persisted before the action runs. Uncertain outcomes are never retried
automatically and must be reconciled by a person. Exactly-once is NOT claimed.
"""

from __future__ import annotations

import pytest
from guardrail.engine import GuardrailInfrastructureError
from guardrail.escalation import DecisionError, EscalationQueue, State
from guardrail.review import execute_approved
from guardrail_helpers import HIGH, escalate, make_clock
from portfolio_core.audit import AuditError


class Gateway:
    def __init__(self, fail_with: BaseException | None = None, after=None):
        self.calls = []
        self.fail_with = fail_with
        self.after = after

    def issue(self, value, key):
        self.calls.append(key)
        if self.after:
            self.after()
        if self.fail_with is not None:
            raise self.fail_with
        return f"mock refund {value.amount}"


def approved(guard, queue):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    return item_id


def on_disk(queue, audit, item_id):
    return EscalationQueue(queue.path, audit, clock=make_clock()).get(item_id)


def _fail_saves(queue, monkeypatch):
    def broken():
        raise OSError("disk unavailable")

    monkeypatch.setattr(queue, "_save", broken)


# ---------------------------------------------------------------- 14. EXECUTING not persisted
def test_action_not_invoked_when_executing_cannot_be_persisted(guard, queue, audit, monkeypatch):
    item_id = approved(guard, queue)
    _fail_saves(queue, monkeypatch)
    gw = Gateway()
    with pytest.raises(GuardrailInfrastructureError, match="action NOT invoked"):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert gw.calls == []
    monkeypatch.undo()
    assert on_disk(queue, audit, item_id).state is State.APPROVED
    assert queue.get(item_id).state is State.APPROVED  # memory did not run ahead of disk


# ---------------------------------------------------------------- 15. interruption
def test_interrupted_execution_stays_executing_and_needs_reconciliation(guard, queue, audit):
    item_id = approved(guard, queue)
    gw = Gateway(fail_with=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):  # BaseException is not swallowed
        execute_approved(queue, guard, item_id, HIGH, gw.issue)

    restarted = EscalationQueue(queue.path, audit, clock=make_clock())
    assert restarted.get(item_id).state is State.EXECUTING
    with pytest.raises(DecisionError):
        execute_approved(restarted, guard, item_id, HIGH, gw.issue)
    assert len(gw.calls) == 1  # never re-run automatically

    assert restarted.reconcile(item_id, "succeeded", "Ops Lead", "gateway shows refund R-77") \
        is State.EXECUTED
    assert len(gw.calls) == 1  # reconciliation records a fact; it runs nothing
    assert "gateway shows refund R-77" in restarted.get(item_id).outcome_note


# ---------------------------------------------------------------- 16. uncertain action failure
def test_action_failure_is_outcome_unknown(guard, queue, audit):
    item_id = approved(guard, queue)
    gw = Gateway(fail_with=TimeoutError("gateway timed out"))
    result = execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert result.state is State.OUTCOME_UNKNOWN and not result.executed
    assert "reconciliation required" in result.detail
    with pytest.raises(DecisionError):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert queue.reconcile(item_id, "failed", "Ops Lead", "no refund in gateway log") \
        is State.EXECUTION_FAILED
    assert len(gw.calls) == 1
    with pytest.raises(DecisionError):
        queue.reconcile(item_id, "succeeded", "Ops Lead", "changed my mind")  # terminal


# ---------------------------------------------------------------- 17. EXECUTED not persisted
def test_executed_state_write_failure_never_reruns(guard, queue, audit, monkeypatch):
    item_id = approved(guard, queue)
    gw = Gateway(after=lambda: _fail_saves(queue, monkeypatch))
    result = execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert result.executed and not result.state_recorded and result.state is State.EXECUTING
    assert "will not run again" in result.detail
    monkeypatch.undo()
    assert on_disk(queue, audit, item_id).state is State.EXECUTING
    with pytest.raises(DecisionError):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert len(gw.calls) == 1


# ---------------------------------------------------------------- 18. duplicate execution
def test_duplicate_execution_is_prevented(guard, queue):
    item_id = approved(guard, queue)
    gw = Gateway()
    assert execute_approved(queue, guard, item_id, HIGH, gw.issue).executed
    for _ in range(3):
        with pytest.raises(DecisionError, match="only APPROVED"):
            execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert len(gw.calls) == 1


def test_idempotency_key_is_stable_and_recorded(guard, queue):
    item_id = approved(guard, queue)
    gw = Gateway()
    execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert queue.get(item_id).execution_key == gw.calls[0]
    assert gw.calls[0].startswith(f"{item_id}:")


# ---------------------------------------------------------------- 20b-c. audit failures
def test_audit_failure_before_execution_blocks_the_action(guard, queue, audit, monkeypatch):
    item_id = approved(guard, queue)

    def broken(*_a, **_k):
        raise AuditError("audit volume missing")

    monkeypatch.setattr(queue.audit, "append", broken)
    gw = Gateway()
    with pytest.raises(GuardrailInfrastructureError, match="not executed"):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert gw.calls == []
    assert on_disk(queue, audit, item_id).state is State.APPROVED


def test_audit_failure_after_execution_is_reported_not_hidden(guard, queue, audit,
                                                               monkeypatch):
    item_id = approved(guard, queue)
    real_append = queue.audit.append

    def fail_completion(event, *a, **k):
        if event == "execution.executed":
            raise AuditError("audit volume missing")
        return real_append(event, *a, **k)

    monkeypatch.setattr(queue.audit, "append", fail_completion)
    gw = Gateway()
    with pytest.raises(GuardrailInfrastructureError, match="audit record could not be written"):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert len(gw.calls) == 1
    assert on_disk(queue, audit, item_id).state is State.EXECUTED


# ---------------------------------------------------------------- reconciliation rules
def test_reconciliation_rules(guard, queue):
    item_id = approved(guard, queue)
    with pytest.raises(DecisionError, match="only EXECUTING or OUTCOME_UNKNOWN"):
        queue.reconcile(item_id, "succeeded", "Ops Lead", "evidence")  # APPROVED: not allowed
    execute_approved(queue, guard, item_id, HIGH, Gateway(fail_with=RuntimeError()).issue)
    with pytest.raises(DecisionError, match="requires a reviewer and evidence"):
        queue.reconcile(item_id, "succeeded", "Ops Lead", "  ")


def test_reconcile_rejects_unknown_outcome(guard, queue):
    item_id = approved(guard, queue)
    execute_approved(queue, guard, item_id, HIGH, Gateway(fail_with=RuntimeError()).issue)
    with pytest.raises(DecisionError, match="unknown reconciliation outcome"):
        queue.reconcile(item_id, "maybe", "Ops Lead", "evidence")
    assert queue.get(item_id).state is State.OUTCOME_UNKNOWN
