"""P5-R4 (NF-6, NF-7, NF-8, NF-10): an authorization must still be valid, not just once given.

The P5-R3 gate proved that a person (or the automatic policy) said *yes*. It did not look at what
the same audit log said afterwards, so resetting the queue file, by an edit or by restoring an
older copy, made a used, replaced or contradicted authorization executable again.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from adversarial_cases import GOOD
from guardrail import cli
from guardrail.contracts import GuardedOutput, OutputContract, Rule
from guardrail.engine import Guardrail, GuardrailAuditError, GuardrailQueueError
from guardrail.escalation import (
    AuditIncompleteError,
    AuthorizationEvidenceError,
    DecisionError,
    EscalationQueue,
    State,
    _items_hash,
)
from guardrail.policy import ToolPolicy
from guardrail.refund_demo import AGENT, ORDERS, RefundContext
from guardrail.review import (
    ActionRefused,
    execute_approved,
    execute_authorized,
    execute_proceed,
)
from guardrail_helpers import FRAUD_CONTRACT, HIGH, REQUEST, client_with, escalate
from portfolio_core.audit import AuditIntegrityError, verify_log
from portfolio_core.llm import LLMRequest

LOW = RefundContext("T-1001", ORDERS["A-1001"])
LOW_REQUEST = LLMRequest(agent=AGENT, prompt="Recommend an action for ticket T-1001.")
CHANGED = replace(HIGH, order=replace(HIGH.order, total=HIGH.order.total + 1))


class Gateway:
    def __init__(self, error: BaseException | None = None):
        self.calls: list[str] = []
        self.error = error

    def issue(self, value, key):
        self.calls.append(key)
        if self.error is not None:
            raise self.error
        return "MOCK refund"


def edit(queue, item_id, **fields):
    """Change one stored item and recompute the checksum, as a deliberate edit would."""
    envelope = json.loads(queue.path.read_text(encoding="utf-8"))
    next(i for i in envelope["items"] if i["id"] == item_id).update(fields)
    envelope["items_sha256"] = _items_hash(envelope["items"])
    queue.path.write_text(json.dumps(envelope), encoding="utf-8")


def fail_on(monkeypatch, audit, *events):
    original = audit.append

    def append(event, actor, data=None):
        if event in events:
            raise PermissionError("injected audit failure")
        return original(event, actor, data)

    monkeypatch.setattr(audit, "append", append)


def fail_save(monkeypatch, queue, *, on_call=1):
    """Make the ``on_call``-th queue save fail (nothing is written)."""
    original, count = queue._save, [0]

    def save():
        count[0] += 1
        if count[0] == on_call:
            raise PermissionError("injected queue failure")
        original()

    monkeypatch.setattr(queue, "_save", save)


def approved(guard, queue):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    return item_id


def refused(queue, audit, guard, item_id, match, *, context=HIGH, run=execute_approved):
    """The item is refused, the action is not called and neither file changes."""
    before = queue.path.read_bytes(), audit.path.read_bytes()
    gw = Gateway()
    with pytest.raises(AuthorizationEvidenceError, match=match):
        run(EscalationQueue(queue.path, audit), guard, item_id, context=context, action=gw.issue)
    assert gw.calls == []
    assert (queue.path.read_bytes(), audit.path.read_bytes()) == before
    assert verify_log(audit.path).ok


# ------------------------------------------------- consumed authorizations
@pytest.mark.parametrize(("error", "state"), [
    (None, State.EXECUTED),
    (TimeoutError(), State.OUTCOME_UNKNOWN),
    (ActionRefused("no"), State.EXECUTION_FAILED),
], ids=["executed", "outcome-unknown", "failed"])
@pytest.mark.parametrize("how", ["state-edit", "older-copy"])
def test_a_used_approval_never_runs_again(guard, queue, audit, error, state, how):
    item_id = approved(guard, queue)
    older = queue.path.read_bytes()
    assert execute_approved(queue, guard, item_id, HIGH, Gateway(error).issue).state is state
    if how == "older-copy":
        queue.path.write_bytes(older)
    else:
        edit(queue, item_id, state="APPROVED")
    refused(queue, audit, guard, item_id, "already holds execution.started")


@pytest.mark.parametrize("how", ["state-edit", "deleted-queue", "subject-edit"])
def test_a_used_automatic_authorization_never_runs_again(guard, queue, audit, how):
    result = guard.run(client_with(GOOD), LOW_REQUEST, LOW, subject="T-1001")
    gw = Gateway()
    item_id = execute_proceed(queue, guard, result, gw.issue, subject="T-1001",
                              context=LOW).item_id
    if how == "state-edit":
        edit(queue, item_id, state="AUTHORIZED")
        refused(queue, audit, guard, item_id, "already holds execution.started", context=LOW,
                run=execute_authorized)
    else:  # the re-run no longer finds the used item; the log still records it
        if how == "deleted-queue":
            queue.path.unlink()
        else:
            edit(queue, item_id, subject="T-9999")
        before = audit.path.read_bytes()
        with pytest.raises(AuthorizationEvidenceError, match="already holds an automatic"):
            execute_proceed(EscalationQueue(queue.path, audit), guard, result, gw.issue,
                            subject="T-1001", context=LOW)
        assert audit.path.read_bytes() == before
    assert len(gw.calls) == 1


def test_an_action_interrupted_by_a_crash_is_not_repeated_after_a_state_edit(guard, queue, audit):
    item_id = approved(guard, queue)
    gw = Gateway(KeyboardInterrupt())  # the process dies after the side effect
    with pytest.raises(KeyboardInterrupt):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert queue.get(item_id).state is State.EXECUTING and len(gw.calls) == 1
    edit(queue, item_id, state="APPROVED")
    refused(queue, audit, guard, item_id, "already holds execution.started")


@pytest.mark.parametrize("event", ["execution.executed", "execution.outcome_unknown",
                                   "execution.execution_failed", "execution.reconcile_requested",
                                   "execution.reconciled"])
def test_outcomes_logged_before_execution_started_existed_still_count(guard, queue, audit, event):
    """A log written before P5-R4 has the outcome record, but no execution.started."""
    item_id = approved(guard, queue)
    audit.append(event, "guardrail", {"id": item_id})
    refused(queue, audit, guard, item_id, f"already holds {event}")


@pytest.mark.parametrize("gate", ["require_authorization_evidence",
                                  "require_current_authorization"])
def test_each_gate_refuses_a_log_that_does_not_verify(guard, queue, audit, gate):
    """Tested one by one: in ``execute`` the second gate would hide a hole in the first."""
    item_id = approved(guard, queue)
    getattr(queue, gate)(item_id)  # does not raise
    text = audit.path.read_text(encoding="utf-8")
    audit.path.write_text(text.replace("T-1006", "T-1007", 1), encoding="utf-8", newline="\n")
    with pytest.raises(AuditIntegrityError):
        getattr(queue, gate)(item_id)


# ------------------------------------------------- execution.started
def test_a_failed_executing_save_does_not_use_up_the_approval(guard, queue, monkeypatch):
    item_id = approved(guard, queue)
    fail_save(monkeypatch, queue)
    gw = Gateway()
    with pytest.raises(GuardrailQueueError, match="NOT invoked"):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert gw.calls == [] and queue.get(item_id).state is State.APPROVED
    assert execute_approved(queue, guard, item_id, HIGH, gw.issue).executed  # documented retry
    assert len(gw.calls) == 1


def test_the_action_needs_its_started_record(guard, queue, audit, monkeypatch):
    item_id = approved(guard, queue)
    fail_on(monkeypatch, audit, "execution.started")
    gw = Gateway()
    with pytest.raises(GuardrailAuditError, match="NOT invoked.*reconcile"):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    monkeypatch.undo()
    assert gw.calls == [] and queue.get(item_id).state is State.EXECUTING
    with pytest.raises(DecisionError):  # uncertain states are never retried
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert queue.reconcile(item_id, "failed", "Ops", "never invoked") is State.EXECUTION_FAILED
    assert gw.calls == []


# ------------------------------------------------- superseded and blocked authorizations
@pytest.fixture
def fraud_guard(audit, queue):
    return Guardrail(FRAUD_CONTRACT, ToolPolicy(name="p", version="1", grants={
        AGENT: cli.REFUND_POLICY.grants[AGENT]}), audit, escalate=queue.create)


@pytest.mark.parametrize("decision", [None, "reject", "approve"])
def test_a_superseded_approval_stays_dead_when_the_context_returns(guard, queue, audit, decision):
    item_id = approved(guard, queue)
    replacement = execute_approved(queue, guard, item_id, CHANGED, Gateway().issue).replacement_id
    if decision is not None:
        queue.decide(replacement, decision, "Fraud Lead")
    edit(queue, item_id, state="APPROVED")
    # HIGH is again exactly what the reviewer approved: policy revalidation would accept it.
    refused(queue, audit, guard, item_id, "already holds escalation.superseded")
    if decision == "approve":  # the replacement itself is a new, valid authorization
        gw = Gateway()
        assert execute_approved(queue, guard, replacement, CHANGED, gw.issue).executed
        assert len(gw.calls) == 1


def test_a_blocked_approval_stays_dead(guard, queue, audit):
    item_id = approved(guard, queue)
    refunded = replace(HIGH, order=replace(HIGH.order, refunded=True))
    assert execute_approved(queue, guard, item_id, refunded, Gateway().issue).state \
        is State.BLOCKED
    edit(queue, item_id, state="APPROVED")
    refused(queue, audit, guard, item_id, "already holds escalation.blocked")


@pytest.mark.parametrize("failure", ["queue-save", "superseded-record"])
def test_an_interrupted_supersession_is_finished_not_executed(guard, queue, audit, monkeypatch,
                                                              failure):
    item_id = approved(guard, queue)
    if failure == "queue-save":  # the replacement is saved, the old item is not
        fail_save(monkeypatch, queue, on_call=2)
    else:  # both are saved, but not the record that says so
        fail_on(monkeypatch, audit, "escalation.superseded")
    with pytest.raises((GuardrailQueueError, GuardrailAuditError)):
        execute_approved(queue, guard, item_id, CHANGED, Gateway().issue)
    monkeypatch.undo()
    if failure == "superseded-record":
        edit(queue, item_id, state="APPROVED")
    gw = Gateway()
    res = execute_approved(queue, guard, item_id, HIGH, gw.issue)  # original context is back
    assert res.state is State.SUPERSEDED and gw.calls == []
    assert queue.get(res.replacement_id).state is State.PENDING
    assert len(queue.list()) == 2


def test_a_logged_replacement_missing_from_the_queue_refuses(guard, queue, audit, monkeypatch):
    item_id = approved(guard, queue)
    older = queue.path.read_bytes()
    fail_save(monkeypatch, queue, on_call=2)
    with pytest.raises(GuardrailQueueError):
        execute_approved(queue, guard, item_id, CHANGED, Gateway().issue)
    monkeypatch.undo()
    queue.path.write_bytes(older)
    refused(queue, audit, guard, item_id, "a replacement for it that the queue does not hold")


# ------------------------------------------------- conflicting decisions
def test_an_approval_restored_over_a_later_rejection_is_refused(guard, queue, audit):
    item_id = escalate(guard)
    pending = queue.path.read_bytes()
    queue.decide(item_id, "approve", "Jane Reviewer")
    approved_copy = queue.path.read_bytes()
    queue.path.write_bytes(pending)
    # Deciding again is refused before anything is written ...
    with pytest.raises(DecisionError, match="already holds a completed decision"):
        queue.decide(item_id, "reject", "Second Reviewer")
    # ... and if another decision is in the log all the same, neither may execute.
    audit.append("escalation.decided", "human:Second Reviewer",
                 {"id": item_id, "evidence_sha256": "f" * 64, "decision": "reject"})
    queue.path.write_bytes(approved_copy)
    refused(queue, audit, guard, item_id, "a different completed decision")


@pytest.mark.parametrize("first", ["approve", "reject"])
def test_a_decided_item_reset_to_pending_cannot_be_decided_again(guard, queue, audit, first):
    item_id = escalate(guard)
    pending = queue.path.read_bytes()
    queue.decide(item_id, first, "Jane Reviewer")
    queue.path.write_bytes(pending)
    before = audit.path.read_bytes()
    with pytest.raises(DecisionError, match="already holds a completed decision"):
        queue.decide(item_id, "approve", "Mallory")
    assert queue.path.read_bytes() == pending and audit.path.read_bytes() == before


def test_a_later_unfinished_rejection_also_invalidates_an_approval(guard, queue, audit):
    item_id = approved(guard, queue)
    audit.append("escalation.decision_requested", "human:Second Reviewer",
                 {"id": item_id, "evidence_sha256": "f" * 64, "decision": "reject"})
    refused(queue, audit, guard, item_id, "a later, different decision request")


def test_a_valid_decision_after_a_failed_attempt_still_executes(guard, queue, audit, monkeypatch):
    item_id = escalate(guard)
    fail_save(monkeypatch, queue)
    with pytest.raises(PermissionError):
        queue.decide(item_id, "reject", "Jane Reviewer")  # requested, never saved
    queue.decide(item_id, "approve", "Jane Reviewer")
    gw = Gateway()
    assert execute_approved(queue, guard, item_id, HIGH, gw.issue).executed
    assert len(gw.calls) == 1 and verify_log(audit.path).ok


def test_another_items_history_does_not_matter(guard, queue):
    first, second = approved(guard, queue), approved(guard, queue)
    gw = Gateway()
    assert execute_approved(queue, guard, first, HIGH, gw.issue).executed
    assert execute_approved(queue, guard, second, HIGH, gw.issue).executed
    assert len(set(gw.calls)) == 2


# ------------------------------------------------- NF-8: recovery
def abandoned_approval(guard, queue, monkeypatch):
    """An approval whose intent was recorded but whose save failed; returns its queue fields."""
    item_id = escalate(guard)
    saved = {}
    with monkeypatch.context() as m:
        def save():
            saved.update(queue._items[item_id].model_dump(mode="json"))
            raise PermissionError("injected queue failure")
        m.setattr(queue, "_save", save)
        with pytest.raises(PermissionError):
            queue.decide(item_id, "approve", "Jane Reviewer")
    return item_id, {k: saved[k] for k in ("state", "decision", "history")}


@pytest.mark.parametrize("complete", [True, False], ids=["decided", "only-requested"])
def test_recovery_cannot_revive_an_approval_after_a_rejection(guard, queue, audit, monkeypatch,
                                                              complete):
    item_id, fields = abandoned_approval(guard, queue, monkeypatch)
    if complete:
        queue.decide(item_id, "reject", "Jane Reviewer")
    else:  # the rejection was saved, but its completion record was not written
        with monkeypatch.context() as m:
            fail_on(m, audit, "escalation.decided")
            with pytest.raises(AuditIncompleteError):
                queue.decide(item_id, "reject", "Jane Reviewer")
    edit(queue, item_id, **fields)
    before = audit.path.read_bytes()
    with pytest.raises(DecisionError, match="different (completed )?decision"):
        queue.recover(item_id, "Ops Lead")
    assert audit.path.read_bytes() == before
    refused(queue, audit, guard, item_id, "no matching escalation.decided")


@pytest.mark.parametrize("event", ["escalation.superseded", "escalation.blocked",
                                   "execution.started"])
def test_recovery_cannot_complete_an_ended_approval(guard, queue, audit, monkeypatch, event):
    item_id, fields = abandoned_approval(guard, queue, monkeypatch)
    edit(queue, item_id, **fields)
    audit.append(event, "guardrail", {"id": item_id})
    with pytest.raises(DecisionError, match=f"already holds {event}"):
        queue.recover(item_id, "Ops Lead")


def test_recovery_cannot_complete_a_replaced_approval(guard, queue, audit, monkeypatch):
    item_id, fields = abandoned_approval(guard, queue, monkeypatch)
    edit(queue, item_id, **fields)
    audit.append("escalation.created", AGENT, {"id": "ESC-0002", "supersedes": item_id})
    with pytest.raises(DecisionError, match="records a replacement"):
        queue.recover(item_id, "Ops Lead")


def test_recovery_cannot_complete_an_approval_for_another_subject(guard, queue, monkeypatch):
    item_id, fields = abandoned_approval(guard, queue, monkeypatch)
    edit(queue, item_id, subject="T-9999", **fields)
    with pytest.raises(DecisionError, match="its subject differs"):
        queue.recover(item_id, "Ops Lead")


def test_recovery_of_an_interrupted_approval_still_works(guard, queue, audit, monkeypatch):
    item_id = escalate(guard)
    with monkeypatch.context() as m:
        fail_on(m, audit, "escalation.decided")
        with pytest.raises(AuditIncompleteError):
            queue.decide(item_id, "approve", "Jane Reviewer")
    assert queue.recover(item_id, "Ops Lead") == ["escalation.decided"]
    assert queue.recover(item_id, "Ops Lead") == []
    gw = Gateway()
    assert execute_approved(queue, guard, item_id, HIGH, gw.issue).executed
    assert queue.recover(item_id, "Ops Lead") == []
    with pytest.raises(DecisionError):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert len(gw.calls) == 1


def test_recovery_of_a_settled_reconciliation_still_works(guard, queue, audit, monkeypatch):
    """The authorization is used, but this only repairs the record of a settled effect."""
    item_id = approved(guard, queue)
    execute_approved(queue, guard, item_id, HIGH, Gateway(TimeoutError()).issue)
    with monkeypatch.context() as m:
        fail_on(m, audit, "execution.reconciled")
        with pytest.raises(AuditIncompleteError):
            queue.reconcile(item_id, "succeeded", "Ops", "gateway shows it")
    assert queue.recover(item_id, "Ops") == ["execution.reconciled"]
    assert queue.get(item_id).state is State.EXECUTED
    edit(queue, item_id, state="APPROVED")
    refused(queue, audit, guard, item_id, "already holds execution.started")


def test_recovery_cannot_complete_a_contradicted_reconciliation(guard, queue, audit, monkeypatch):
    item_id = approved(guard, queue)
    execute_approved(queue, guard, item_id, HIGH, Gateway(TimeoutError()).issue)
    with monkeypatch.context() as m:
        fail_on(m, audit, "execution.reconciled")
        with pytest.raises(AuditIncompleteError):
            queue.reconcile(item_id, "failed", "Ops", "not found")
    audit.append("execution.reconciled", "human:Ops", {"id": item_id, "evidence_sha256": "f" * 64})
    with pytest.raises(DecisionError, match="different completed reconciliation"):
        queue.recover(item_id, "Ops")


# ------------------------------------------------- NF-10: the subject
class Payout(GuardedOutput):
    amount: int


def test_a_changed_subject_cannot_redirect_an_approval(audit, queue):
    """A custom contract that never mentions its subject: no rule can notice the change."""
    guard = Guardrail(
        OutputContract(name="payout", model=Payout, rules=(), text_fields=(), version="1",
                       risk_checks=(Rule("always", lambda v, c: "needs a person"),)),
        ToolPolicy(name="p", version="1", grants={}), audit, escalate=queue.create)

    def pending():
        return guard.run(client_with('{"amount": 5}'), REQUEST, {"tier": "std"},
                         subject="CUST-1").escalation_id

    seen = []

    def run(q, g, item_id, context, action):
        return execute_approved(q, g, item_id, action=action, context_resolver=lambda key: (
            seen.append(key.subject), {"tier": "std"})[1])

    item_id = pending()
    queue.decide(item_id, "approve", "Jane Reviewer")
    edit(queue, item_id, subject="CUST-2")
    refused(queue, audit, guard, item_id, "its subject differs", run=run)
    assert seen == []
    edit(queue, item_id, subject="CUST-1")  # unchanged subject: the same approval is fine
    assert run(queue, guard, item_id, None, Gateway().issue).executed and seen == ["CUST-1"]

    other = pending()  # changed while still PENDING: refused at the decision already
    edit(queue, other, subject="CUST-2")
    with pytest.raises(DecisionError, match="its subject differs"):
        queue.decide(other, "approve", "Jane Reviewer")


def test_an_approval_with_no_recorded_subject_is_refused(guard, queue, audit, monkeypatch):
    original = audit.append

    def without_subject(event, actor, data=None):
        return original(event, actor, {k: v for k, v in (data or {}).items() if k != "subject"})

    monkeypatch.setattr(audit, "append", without_subject)
    item_id = approved(guard, queue)
    monkeypatch.undo()
    refused(queue, audit, guard, item_id, "does not record its subject")


def test_a_decision_records_its_subject_even_if_the_creation_record_was_lost(guard, queue, audit,
                                                                             monkeypatch):
    with monkeypatch.context() as m:
        fail_on(m, audit, "escalation.created")
        guard.run(client_with(json.dumps({
            "ticket_id": "T-1006", "order_id": "A-1006", "action": "approve_refund",
            "amount": "249.99", "currency": "USD", "reason": "Leaks.", "tool_requests": []})),
            REQUEST, HIGH, subject="T-1006")
    (item,) = queue.list()
    queue.decide(item.id, "approve", "Jane Reviewer")
    assert execute_approved(queue, guard, item.id, HIGH, Gateway().issue).executed


# ------------------------------------------------- NF-11: the transition's own two states
@pytest.mark.parametrize("change", [{"from_state": "REJECTED"}, {"to_state": "REJECTED"}])
def test_an_approval_needs_its_exact_transition(guard, queue, audit, change):
    item_id = approved(guard, queue)
    history = queue.get(item_id).model_dump(mode="json")["history"]
    history[-1].update(change)
    edit(queue, item_id, history=history)
    refused(queue, audit, guard, item_id, "PENDING -> APPROVED")


# ------------------------------------------------- the reported sequence, through the CLI
@pytest.mark.parametrize("how", ["state-edit", "older-copy", "pending-copy"])
def test_cli_an_executed_refund_is_not_issued_twice(tmp_path, capsys, how):
    lines: list[str] = []
    path, log = tmp_path / "escalations.json", tmp_path / "audit.jsonl"

    def run(*argv):
        return cli.main(["--workdir", str(tmp_path), *argv], out=lines.append)

    assert run("demo") == 0
    approve = ("review", "decide", "ESC-0002", "--decision", "approve", "--reviewer", "R")
    pending = path.read_bytes()
    assert run(*approve) == 0
    ready = path.read_bytes()
    assert run("review", "execute", "ESC-0002") == 0
    issued = log.read_text(encoding="utf-8").count('"mock_refund.issued"')
    if how == "state-edit":
        envelope = json.loads(path.read_text(encoding="utf-8"))
        next(i for i in envelope["items"] if i["id"] == "ESC-0002")["state"] = "APPROVED"
        envelope["items_sha256"] = _items_hash(envelope["items"])
        path.write_text(json.dumps(envelope), encoding="utf-8")
    else:
        path.write_bytes(ready if how == "older-copy" else pending)
    if how == "pending-copy":
        assert run(*approve) == 1
    before = path.read_bytes(), log.read_bytes()
    assert run("review", "execute", "ESC-0002") == 1
    assert "Refused" in capsys.readouterr().err
    assert (path.read_bytes(), log.read_bytes()) == before
    assert log.read_text(encoding="utf-8").count('"mock_refund.issued"') == issued
    assert run("audit", "verify") == 0
