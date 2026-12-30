"""P5-R5 (NF-16, NF-17): the evidence stays complete when a write fails or a record is recovered.

P5-R4 compared an item with the later records of the same log. Two gaps remained after one
failed audit write: ``recover`` wrote a record without the fields those checks read, and only the
replacement's own creation record said that an approval had been withdrawn.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from contextlib import suppress
from dataclasses import replace

import pytest
from adversarial_cases import GOOD
from guardrail.contracts import OutputContract, Rule
from guardrail.engine import (
    Guardrail,
    GuardrailAuditError,
    GuardrailInfrastructureError,
    GuardrailQueueError,
)
from guardrail.escalation import (
    AuditIncompleteError,
    AuthorizationEvidenceError,
    DecisionError,
    EscalationQueue,
    State,
)
from guardrail.policy import ToolPolicy
from guardrail.refund_demo import AGENT
from guardrail.review import execute_approved, execute_authorized, execute_proceed
from guardrail_helpers import HIGH, HIGH_OUTPUT, REQUEST, client_with, escalate
from portfolio_core.audit import verified_records, verify_log
from test_guardrail_authorization_lifecycle import (
    CHANGED,
    LOW,
    LOW_REQUEST,
    Gateway,
    Payout,
    approved,
    edit,
    fail_on,
    fail_save,
    refused,
)

LOW_CHANGED = replace(LOW, order=replace(LOW.order, status="shipped"))
OTHER_OUTPUT = json.dumps({**json.loads(GOOD), "reason": "A second, different output."})
IDENTITY = {"subject", "raw_sha256", "binding_sha256", "supersedes"}


def proceed(guard, output=GOOD):
    return guard.run(client_with(output), LOW_REQUEST, LOW, subject="T-1001")


def run_auto(queue, guard, result, gw, context=LOW, subject="T-1001"):
    return execute_proceed(queue, guard, result, gw.issue, subject=subject, context=context)


def records(audit, event, item_id):
    return [r for r in verified_records(audit.path)
            if r.event == event and r.data.get("id") == item_id]


def lose(monkeypatch, audit, event, step, error=(AuditIncompleteError, GuardrailAuditError)):
    """Run ``step`` while the audit write of ``event`` fails."""
    with monkeypatch.context() as m:
        fail_on(m, audit, event)
        with pytest.raises(error):
            step()


def authorized_only(queue, guard, result, monkeypatch, context=LOW):
    """An AUTHORIZED item with complete records that has not run (EXECUTING was not saved)."""
    gw = Gateway()
    with monkeypatch.context() as m:
        fail_save(m, queue, on_call=2)
        with pytest.raises(GuardrailQueueError):
            run_auto(queue, guard, result, gw, context)
    assert gw.calls == []
    return queue.list()[-1].id


def write_as_p5_r4(monkeypatch, audit):
    """Write records with the fields P5-R4 wrote: fewer in requests, decisions and recovery."""
    original = audit.append

    def append(event, actor, data=None):
        data = dict(data or {})
        if event == "escalation.supersede_requested":
            return None  # did not exist
        drop = set()
        if event in ("execution.authorization_requested", "escalation.decision_requested"):
            drop = {"raw_sha256", "supersedes"} | (
                {"binding_sha256"} if event.startswith("execution") else set())
        elif data.get("recovered"):
            drop = IDENTITY
        elif event == "escalation.decided":
            drop = IDENTITY - {"binding_sha256"}
        return original(event, actor, {k: v for k, v in data.items() if k not in drop})

    monkeypatch.setattr(audit, "append", append)


# ------------------------------------------------- one constructor for both paths
@pytest.mark.parametrize("kind", ["decision", "authorization", "reconciliation"])
def test_a_recovered_record_says_everything_the_normal_one_does(guard, queue, audit, monkeypatch,
                                                                kind):
    def normal_and_lost(event, step):
        seen = {}
        original = audit.append

        def append(name, actor, data=None):
            if name == event:
                seen.update(data)
                raise PermissionError("injected audit failure")
            return original(name, actor, data)

        with monkeypatch.context() as m:
            m.setattr(audit, "append", append)
            with pytest.raises((AuditIncompleteError, GuardrailAuditError)):
                step()
        return seen

    if kind == "authorization":
        event, result = "execution.authorized", proceed(guard)
        normal = normal_and_lost(event, lambda: run_auto(queue, guard, result, Gateway()))
        item_id = "AUTO-0001"
    else:
        item_id = escalate(guard)
        event, step = "escalation.decided", lambda: queue.decide(item_id, "approve", "R", "ok")
        if kind == "reconciliation":
            step()
            execute_approved(queue, guard, item_id, HIGH, Gateway(TimeoutError()).issue)
            event = "execution.reconciled"

            def step():
                queue.reconcile(item_id, "succeeded", "R", "gateway shows it")
        normal = normal_and_lost(event, step)
    assert queue.recover(item_id, "Ops Lead") == [event]
    (written,) = records(audit, event, item_id)
    assert written.actor == "recovery:Ops Lead"
    assert written.data == {**normal, "recovered": True, "recovered_by": "Ops Lead"}
    if kind != "reconciliation":
        item = queue.get(item_id)
        assert {k: written.data[k] for k in IDENTITY} == {k: getattr(item, k) for k in IDENTITY}
    assert queue.recover(item_id, "Ops Lead") == []


# ------------------------------------------------- NF-16 (a): a used output
@pytest.mark.parametrize(("change", "recover"), [
    ("subject", True), ("deleted", True), ("subject", False)],
    ids=["subject-recovered", "deleted-recovered", "subject-record-still-missing"])
def test_a_used_output_is_not_authorized_again_after_recovery(guard, queue, audit, monkeypatch,
                                                              recover, change):
    result, gw = proceed(guard), Gateway()
    lose(monkeypatch, audit, "execution.authorized",
         lambda: run_auto(queue, guard, result, gw))
    if recover:
        assert queue.recover("AUTO-0001", "Ops Lead") == ["execution.authorized"]
        assert execute_authorized(queue, guard, "AUTO-0001", gw.issue, context=LOW).executed
    used = list(gw.calls)
    if change == "subject":
        edit(queue, "AUTO-0001", subject="T-9999")
    else:
        queue.path.unlink()
    before = audit.path.read_bytes()
    with pytest.raises(AuthorizationEvidenceError, match="already holds an automatic"):
        run_auto(EscalationQueue(queue.path, audit), guard, result, gw)
    assert gw.calls == used and audit.path.read_bytes() == before


def test_a_recovered_authorization_executes_exactly_once(guard, queue, audit, monkeypatch):
    result, gw = proceed(guard), Gateway()
    lose(monkeypatch, audit, "execution.authorized",
         lambda: run_auto(queue, guard, result, gw))
    with pytest.raises(AuthorizationEvidenceError, match="no matching execution.authorized"):
        run_auto(queue, guard, result, gw)
    queue.recover("AUTO-0001", "Ops Lead")
    assert run_auto(queue, guard, result, gw).executed
    again = run_auto(queue, guard, result, gw)
    assert not again.executed and "not executed again" in again.detail
    assert len(gw.calls) == 1 and len(queue.list()) == 1
    # A different output is a different authorization and is not affected.
    assert run_auto(queue, guard, proceed(guard, OTHER_OUTPUT), gw).executed
    assert len(set(gw.calls)) == 2


# ------------------------------------------------- NF-16 (b): a superseded automatic item
@pytest.mark.parametrize("recover", [True, False], ids=["recovered", "record-still-missing"])
def test_a_superseded_automatic_item_stays_dead(guard, queue, audit, monkeypatch, recover):
    old = authorized_only(queue, guard, proceed(guard), monkeypatch)
    gw = Gateway()

    def execute(item_id, context):
        return execute_authorized(queue, guard, item_id, gw.issue, context=context)

    lose(monkeypatch, audit, "execution.authorized", lambda: execute(old, LOW_CHANGED))
    new = queue.replacement_for(old).id
    if recover:
        queue.recover(new, "Ops Lead")
        assert execute(new, LOW_CHANGED).executed
    used = list(gw.calls)
    edit(queue, new, supersedes=None)
    edit(queue, old, state="AUTHORIZED")
    refused(queue, audit, guard, old, "a replacement for it that the queue does not hold",
            context=LOW, run=execute_authorized)
    assert gw.calls == used


def test_recovery_refuses_an_item_that_is_no_longer_what_was_requested(guard, queue, audit,
                                                                       monkeypatch):
    old = authorized_only(queue, guard, proceed(guard), monkeypatch)
    lose(monkeypatch, audit, "execution.authorized",
         lambda: execute_authorized(queue, guard, old, Gateway().issue, context=LOW_CHANGED))
    new = queue.replacement_for(old).id
    before = audit.path.read_bytes()
    for change, match in (({"supersedes": None}, "supersession link differs"),
                          ({"subject": "T-9999"}, "subject differs")):
        edit(queue, new, **change)
        with pytest.raises(DecisionError, match=match):
            queue.recover(new, "Ops Lead")
        edit(queue, new, supersedes=old, subject="T-1001")
    assert audit.path.read_bytes() == before
    assert queue.recover(new, "Ops Lead") == ["execution.authorized"]  # unchanged item: fine


# ------------------------------------------------- NF-17: a withdrawn human approval
@pytest.mark.parametrize("decision", [None, "reject", "approve"])
def test_a_withdrawn_approval_stays_dead_without_the_creation_record(guard, queue, audit,
                                                                     monkeypatch, decision):
    old = approved(guard, queue)
    lose(monkeypatch, audit, "escalation.created",
         lambda: execute_approved(queue, guard, old, CHANGED, Gateway().issue))
    new = queue.replacement_for(old).id
    assert not records(audit, "escalation.created", new)
    if decision is not None:
        queue.decide(new, decision, "Fraud Lead")
    edit(queue, new, supersedes=None)
    if decision is not None:  # the decision's own records name the withdrawn approval
        refused(queue, audit, guard, old, "a replacement for it that the queue does not hold")
        return
    gw = Gateway()  # undecided: the old item was withdrawn, so only a new review can follow
    res = execute_approved(queue, guard, old, HIGH, gw.issue)
    assert res.state is State.SUPERSEDED and gw.calls == []
    assert queue.get(res.replacement_id).state is State.PENDING


@pytest.mark.parametrize("lost", [None, "escalation.created", "escalation.superseded"])
def test_an_approved_replacement_executes_once(guard, queue, audit, monkeypatch, lost):
    old, gw = approved(guard, queue), Gateway()
    if lost is None:
        execute_approved(queue, guard, old, CHANGED, gw.issue)
    else:
        lose(monkeypatch, audit, lost,
             lambda: execute_approved(queue, guard, old, CHANGED, gw.issue))
        if lost == "escalation.created":  # the old item's supersession is finished first
            assert execute_approved(queue, guard, old, HIGH, gw.issue).state is State.SUPERSEDED
    new = queue.replacement_for(old).id
    queue.decide(new, "approve", "Fraud Lead")
    assert execute_approved(queue, guard, new, CHANGED, gw.issue).executed
    assert len(gw.calls) == 1 and verify_log(audit.path).ok


# ------------------------------------------------- supersession interrupted before the replacement
def test_a_supersession_interrupted_before_its_replacement_is_finished(guard, queue, audit,
                                                                       monkeypatch):
    old, gw = approved(guard, queue), Gateway()
    with monkeypatch.context() as m:
        fail_save(m, queue)
        with pytest.raises(GuardrailInfrastructureError):
            execute_approved(queue, guard, old, CHANGED, gw.issue)
    assert len(queue.list()) == 1 and queue.get(old).state is State.APPROVED
    res = execute_approved(queue, guard, old, HIGH, gw.issue)  # the approved context is back
    assert res.state is State.SUPERSEDED and "interrupted" in res.detail and gw.calls == []
    queue.decide(res.replacement_id, "approve", "Jane Reviewer")
    assert execute_approved(queue, guard, res.replacement_id, HIGH, gw.issue).executed
    assert len(gw.calls) == 1


def test_an_interrupted_automatic_supersession_ends_with_one_execution(guard, queue, audit,
                                                                       monkeypatch):
    old, gw = authorized_only(queue, guard, proceed(guard), monkeypatch), Gateway()
    with monkeypatch.context() as m:
        fail_save(m, queue)
        with pytest.raises(GuardrailInfrastructureError):
            execute_authorized(queue, guard, old, gw.issue, context=LOW_CHANGED)
    res = execute_authorized(queue, guard, old, gw.issue, context=LOW)
    assert res.state is State.SUPERSEDED and gw.calls == []
    assert execute_authorized(queue, guard, res.replacement_id, gw.issue, context=LOW).executed
    assert len(gw.calls) == 1


def test_an_approval_stays_valid_when_its_withdrawal_was_never_recorded(guard, queue, audit,
                                                                        monkeypatch):
    item_id, gw = approved(guard, queue), Gateway()
    before = queue.path.read_bytes(), audit.path.read_bytes()
    lose(monkeypatch, audit, "escalation.supersede_requested",
         lambda: execute_approved(queue, guard, item_id, CHANGED, gw.issue))
    assert (queue.path.read_bytes(), audit.path.read_bytes()) == before
    assert execute_approved(queue, guard, item_id, HIGH, gw.issue).executed
    assert len(gw.calls) == 1


def test_an_edited_supersession_link_is_refused_at_execution(guard, queue, audit, monkeypatch):
    """Clearing it would also restart the limit on automatic re-authorizations."""
    old = authorized_only(queue, guard, proceed(guard), monkeypatch)
    new = execute_authorized(queue, guard, old, Gateway().issue,
                             context=LOW_CHANGED).replacement_id
    edit(queue, new, supersedes=None)
    refused(queue, audit, guard, new, "its supersession link differs", context=LOW_CHANGED,
            run=execute_authorized)


# ------------------------------------------------- NF-21: replaced by what already ran
@pytest.mark.parametrize("change", [None, "deleted", "state"])
def test_a_replacement_never_repeats_an_authorization_that_was_used(guard, queue, audit,
                                                                    monkeypatch, change):
    """No edit is needed: an old item is resumed after the same output ran in the new context."""
    result, gw = proceed(guard), Gateway()
    old = authorized_only(queue, guard, result, monkeypatch)
    used = run_auto(queue, guard, result, gw, LOW_CHANGED)
    assert used.executed and used.item_id != old
    if change is None:
        res = execute_authorized(queue, guard, old, gw.issue, context=LOW_CHANGED)
        assert res.state is State.SUPERSEDED and res.replacement_id == used.item_id
        assert queue.get(used.item_id).state is State.EXECUTED
    else:  # the log alone still shows it
        if change == "state":
            edit(queue, used.item_id, state="SUPERSEDED", subject="T-9999")
        else:
            envelope = json.loads(queue.path.read_text(encoding="utf-8"))
            envelope["items"] = [i for i in envelope["items"] if i["id"] == old]
            queue.path.write_text(json.dumps(envelope), encoding="utf-8")
            edit(queue, old)
        with pytest.raises(AuthorizationEvidenceError, match="already holds an automatic"):
            execute_authorized(queue, guard, old, gw.issue, context=LOW_CHANGED)
    assert len(gw.calls) == 1


def test_a_context_that_changes_and_returns_still_ends_in_one_execution(guard, queue, audit,
                                                                        monkeypatch):
    """The first item was withdrawn and never ran, so it does not stand in for a new one."""
    first, gw = authorized_only(queue, guard, proceed(guard), monkeypatch), Gateway()
    second = execute_authorized(queue, guard, first, gw.issue, context=LOW_CHANGED).replacement_id
    third = execute_authorized(queue, guard, second, gw.issue, context=LOW).replacement_id
    assert len({first, second, third}) == 3
    assert execute_authorized(queue, guard, third, gw.issue, context=LOW).executed
    assert len(gw.calls) == 1


def test_an_unrelated_review_with_a_lost_creation_record_does_not_matter(guard, queue, audit,
                                                                         monkeypatch):
    item_id, gw = approved(guard, queue), Gateway()
    with monkeypatch.context() as m:
        fail_on(m, audit, "escalation.created")
        guard.run(client_with(queue.get(item_id).raw_output), REQUEST, HIGH, subject="T-1006")
    assert len(queue.list()) == 2 and not records(audit, "escalation.created", "ESC-0002")
    assert execute_approved(queue, guard, item_id, HIGH, gw.issue).executed


# ------------------------------------------------- the item must be what the log says it is
@pytest.mark.parametrize("change", ["output", "binding", "link"])
def test_a_pending_item_changed_in_the_queue_cannot_be_decided(guard, queue, audit, change):
    first, other = escalate(guard), escalate(guard, context=CHANGED, output=json.dumps(
        {"ticket_id": "T-1006", "order_id": "A-1006", "action": "approve_refund",
         "amount": "250.99", "currency": "USD", "reason": "Leaks.", "tool_requests": []}))
    donor = queue.get(other).model_dump(mode="json")
    fields = {"output": ("raw_output", "raw_sha256"), "binding": ("binding", "binding_sha256"),
              "link": ()}[change]
    edit(queue, first, **{k: donor[k] for k in fields},
         **({"supersedes": other} if change == "link" else {}))
    before = queue.path.read_bytes(), audit.path.read_bytes()
    with pytest.raises(DecisionError, match="differs from the one in the audit log"):
        queue.decide(first, "approve", "Jane Reviewer")
    assert (queue.path.read_bytes(), audit.path.read_bytes()) == before


def test_an_id_reused_after_a_failed_save_is_not_confused(guard, queue, audit, monkeypatch):
    """The first request was recorded but never saved; another subject then gets the same id."""
    first, gw = proceed(guard), Gateway()
    with monkeypatch.context() as m:
        fail_save(m, queue)
        with pytest.raises(GuardrailQueueError):
            run_auto(queue, guard, first, gw)
    res = run_auto(queue, guard, first, gw, subject="OTHER")
    assert res.item_id == "AUTO-0001" and res.executed
    res = run_auto(queue, guard, first, gw)  # and the first output is still usable, once
    assert res.item_id == "AUTO-0002" and res.executed
    assert max(Counter(gw.calls).values()) == 1 and len(gw.calls) == 2


# ------------------------------------------------- records written by P5-R4
def test_a_p5_r4_recovery_record_still_blocks_a_second_authorization(guard, queue, audit,
                                                                     monkeypatch):
    result, gw = proceed(guard), Gateway()
    with monkeypatch.context() as m:
        write_as_p5_r4(m, audit)
        lose(m, audit, "execution.authorized", lambda: run_auto(queue, guard, result, gw))
        write_as_p5_r4(m, audit)
        queue.recover("AUTO-0001", "Ops Lead")
        assert execute_authorized(queue, guard, "AUTO-0001", gw.issue, context=LOW).executed
    (written,) = records(audit, "execution.authorized", "AUTO-0001")
    assert not IDENTITY & written.data.keys()
    # Another output of the same subject is still authorized: the held item settles the question.
    assert run_auto(queue, guard, proceed(guard, OTHER_OUTPUT), gw).executed
    edit(queue, "AUTO-0001", subject="T-9999")
    with pytest.raises(AuthorizationEvidenceError, match="already holds an automatic"):
        run_auto(queue, guard, result, gw)
    queue.path.unlink()  # nothing left to complete the record from: any output is refused
    with pytest.raises(AuthorizationEvidenceError, match="already holds an automatic"):
        run_auto(EscalationQueue(queue.path, audit), guard, result, gw)
    assert len(gw.calls) == 2


@pytest.mark.parametrize("decision", [None, "reject"])
def test_a_p5_r4_replacement_of_unknown_origin_refuses(guard, queue, audit, monkeypatch,
                                                       decision):
    with monkeypatch.context() as m:
        write_as_p5_r4(m, audit)
        old = approved(guard, queue)
        lose(m, audit, "escalation.created",
             lambda: execute_approved(queue, guard, old, CHANGED, Gateway().issue))
        write_as_p5_r4(m, audit)
        new = queue.replacement_for(old).id
        if decision is not None:
            queue.decide(new, decision, "Fraud Lead")
    edit(queue, new, supersedes=None)
    refused(queue, audit, guard, old, f"does not record whether {new} replaced it")
    if decision is not None:  # also when the replacement is gone from the queue
        envelope = json.loads(queue.path.read_text(encoding="utf-8"))
        kept = [i for i in envelope["items"] if i["id"] != new]
        queue.path.write_text(json.dumps({**envelope, "items": kept}), encoding="utf-8")
        edit(queue, old)
        refused(queue, audit, guard, old, f"does not record whether {new} replaced it")
        return
    # A review created afterwards cannot have been replaced by the older item.
    queue.decide(new, "reject", "Fraud Lead")
    fresh, gw = approved(guard, queue), Gateway()
    assert execute_approved(queue, guard, fresh, HIGH, gw.issue).executed and len(gw.calls) == 1


def test_a_complete_p5_r4_approval_still_executes(guard, queue, audit, monkeypatch):
    with monkeypatch.context() as m:
        write_as_p5_r4(m, audit)
        item_id = approved(guard, queue)
        other = escalate(guard)
        queue.decide(other, "reject", "Jane Reviewer")
    gw = Gateway()
    assert execute_approved(queue, guard, item_id, HIGH, gw.issue).executed
    assert len(gw.calls) == 1


def test_an_unverifiable_link_is_not_asserted_by_recovery(guard, queue, audit, monkeypatch):
    """A P5-R4 request never named the link, so recovery must not invent one."""
    with monkeypatch.context() as m:
        write_as_p5_r4(m, audit)
        old = authorized_only(queue, guard, proceed(guard), m)
        lose(m, audit, "execution.authorized", lambda: execute_authorized(
            queue, guard, old, Gateway().issue, context=LOW_CHANGED))
    new = queue.replacement_for(old).id
    edit(queue, new, supersedes=None)
    queue.recover(new, "Ops Lead")
    (written,) = records(audit, "execution.authorized", new)
    assert "supersedes" not in written.data and written.data["subject"] == "T-1001"
    refused(queue, audit, guard, old, f"does not record whether {new} replaced it",
            context=LOW, run=execute_authorized)


def test_a_supersession_interrupted_under_p5_r4_is_finished(guard, queue, audit, monkeypatch):
    """P5-R4 left no withdrawal record, only the replacement's link."""
    with monkeypatch.context() as m:
        write_as_p5_r4(m, audit)
        old = approved(guard, queue)
        fail_save(m, queue, on_call=2)
        with pytest.raises(GuardrailQueueError):
            execute_approved(queue, guard, old, CHANGED, Gateway().issue)
    gw = Gateway()
    res = execute_approved(queue, guard, old, HIGH, gw.issue)
    assert res.state is State.SUPERSEDED and gw.calls == [] and len(queue.list()) == 2


def test_an_older_p5_r4_item_cannot_have_replaced_a_later_approval(guard, queue, audit,
                                                                   monkeypatch):
    with monkeypatch.context() as m:
        write_as_p5_r4(m, audit)
        with m.context() as lost:
            fail_on(lost, audit, "escalation.created")
            guard.run(client_with(HIGH_OUTPUT), REQUEST, HIGH, subject="T-1006")
        queue.decide("ESC-0001", "reject", "Jane Reviewer")
        later = approved(guard, queue)
    gw = Gateway()
    assert execute_approved(queue, guard, later, HIGH, gw.issue).executed and len(gw.calls) == 1


def test_recovery_refuses_an_output_that_is_not_the_bound_one(guard, queue, audit, monkeypatch):
    """A P5-R4 request does not name the output, but the evidence covers the binding, which does."""
    with monkeypatch.context() as m:
        write_as_p5_r4(m, audit)
        lose(m, audit, "execution.authorized",
             lambda: run_auto(queue, guard, proceed(guard), Gateway()))
    edit(queue, "AUTO-0001", raw_output=OTHER_OUTPUT,
         raw_sha256=hashlib.sha256(OTHER_OUTPUT.encode()).hexdigest())
    with pytest.raises(DecisionError, match="not the one its binding names"):
        queue.recover("AUTO-0001", "Ops Lead")


def test_agent_records_are_not_mistaken_for_item_records(guard, queue, audit):
    """Records without an item id (attempts, verdicts, gateway effects) never decide anything."""
    item_id = approved(guard, queue)
    audit.append("mock_refund.issued", AGENT, {"supersedes": item_id})
    assert execute_approved(queue, guard, item_id, HIGH, Gateway().issue).executed


# ------------------------------------------------- NF-18, NF-19: what the documents say
def test_a_lost_started_record_uses_up_a_human_approval_which_a_new_review_renews(
        guard, queue, audit, monkeypatch):
    item_id, gw = approved(guard, queue), Gateway()
    lose(monkeypatch, audit, "execution.started",
         lambda: execute_approved(queue, guard, item_id, HIGH, gw.issue))
    queue.reconcile(item_id, "failed", "Ops Lead", "never invoked")
    with pytest.raises(DecisionError):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    renewed = approved(guard, queue)  # the same request again: a new review, decided afresh
    assert renewed != item_id
    assert execute_approved(queue, guard, renewed, HIGH, gw.issue).executed
    assert len(gw.calls) == 1


def test_a_lost_started_record_ends_an_automatic_output_for_the_same_context(
        guard, queue, audit, monkeypatch):
    result, gw = proceed(guard), Gateway()
    lose(monkeypatch, audit, "execution.started", lambda: run_auto(queue, guard, result, gw))
    queue.reconcile("AUTO-0001", "failed", "Ops Lead", "never invoked")
    again = run_auto(queue, guard, result, gw)
    assert (again.item_id, again.state, again.executed) == (
        "AUTO-0001", State.EXECUTION_FAILED, False)
    assert gw.calls == []


def test_a_p5_r3_approval_without_a_creation_record_is_refused_for_good(guard, queue, audit,
                                                                        monkeypatch):
    original = audit.append

    def as_p5_r3(event, actor, data=None):
        data = {k: v for k, v in (data or {}).items() if k not in IDENTITY - {"binding_sha256"}}
        return original(event, actor, data)

    with monkeypatch.context() as m:
        m.setattr(audit, "append", as_p5_r3)
        item_id = approved(guard, queue)
    refused(queue, audit, guard, item_id, "does not record its subject")
    assert queue.recover(item_id, "Ops Lead") == []  # nothing is missing that it could write
    fresh = approved(guard, queue)
    assert execute_approved(queue, guard, fresh, HIGH, Gateway().issue).executed


# ------------------------------------------------- P5-R6, NF-22: recovery is not evidence
CREATED, DECIDED = "escalation.created", "escalation.decided"


class Reviewed:
    """A contract with one approvable output. Every subject gets the same business context."""

    def __init__(self, contract, audit, queue, shipped_guard):
        self.audit, self.queue, self.seen = audit, queue, []
        if contract == "shipped":
            self.guard, self.subject = shipped_guard, "T-1006"
            self.context, self.output = HIGH, HIGH_OUTPUT
        else:  # a supported custom contract with no rule that could notice another subject
            self.guard, self.subject = Guardrail(
                OutputContract(name="payout", model=Payout, rules=(), text_fields=(), version="1",
                               risk_checks=(Rule("always", lambda v, c: "needs a person"),)),
                ToolPolicy(name="p", version="1", grants={}), audit, escalate=queue.create), "C-1"
            self.context, self.output = {"tier": "std"}, '{"amount": 5}'

    def decided(self, decision="approve", lost=()):
        """One decided item. ``lost`` names audit records whose write failed."""
        with pytest.MonkeyPatch.context() as m:
            fail_on(m, self.audit, *lost)
            with suppress(GuardrailInfrastructureError):
                self.guard.run(client_with(self.output), REQUEST, self.context,
                               subject=self.subject)
            item_id = self.queue.list()[-1].id
            with suppress(AuditIncompleteError):
                self.queue.decide(item_id, decision, "Jane Reviewer")
        for event in (CREATED, DECIDED):
            assert len(records(self.audit, event, item_id)) == (event not in lost)
        return item_id

    def execute(self, queue, guard, item_id, action, context=None):
        def resolver(key):
            self.seen.append(key.subject)
            return self.context
        return execute_approved(queue, guard, item_id, action=action, context_resolver=resolver)

    def refused(self, item_id, match):
        refused(self.queue, self.audit, self.guard, item_id, match, run=self.execute)
        assert self.seen == []  # refused before any context is looked up

    def executes_once(self, item_id):
        gw = Gateway()
        assert self.execute(self.queue, self.guard, item_id, gw.issue).executed
        with pytest.raises(DecisionError):
            self.execute(self.queue, self.guard, item_id, gw.issue)
        assert len(gw.calls) == 1 and self.seen == [self.subject]


@pytest.fixture(params=["shipped", "custom"])
def reviewed(request, audit, queue, guard):
    return Reviewed(request.param, audit, queue, guard)


def write_as_p5_r3(monkeypatch, audit):
    """P5-R3 named the subject and the link only in the creation record."""
    original = audit.append

    def append(event, actor, data=None):
        data = dict(data or {})
        if event in ("escalation.decision_requested", DECIDED):
            data = {k: v for k, v in data.items() if k not in IDENTITY - {"binding_sha256"}}
        return original(event, actor, data)

    monkeypatch.setattr(audit, "append", append)


@pytest.mark.parametrize("edited", [False, True], ids=["as-saved", "subject-edited"])
def test_recovery_does_not_supply_a_subject_that_was_never_recorded(reviewed, monkeypatch, edited):
    """Both P5-R3 records that could show the subject are lost: the item is refused for good."""
    reviewed.decided("reject")  # another item's complete records say nothing about this one
    with monkeypatch.context() as m:
        write_as_p5_r3(m, reviewed.audit)
        item_id = reviewed.decided(lost=(CREATED, DECIDED))
    if edited:
        edit(reviewed.queue, item_id, subject="SOMEONE-ELSE")
    reviewed.refused(item_id, "no matching escalation.decided record")
    assert reviewed.queue.recover(item_id, "Ops Lead") == [DECIDED]
    (written,) = records(reviewed.audit, DECIDED, item_id)
    item = reviewed.queue.get(item_id)
    assert not {"subject", "supersedes"} & written.data.keys()
    assert (written.data["raw_sha256"], written.data["binding_sha256"]) == (
        item.raw_sha256, item.binding_sha256)
    reviewed.refused(item_id, "does not record its subject")
    assert reviewed.queue.recover(item_id, "Ops Lead") == []  # repeating it changes nothing
    reviewed.refused(item_id, "does not record its subject")
    assert reviewed.queue.get(item_id).state is State.APPROVED
    reviewed.executes_once(reviewed.decided())  # the way on: a new request and a new review


def test_a_recovered_p5_r3_rejection_names_no_subject_and_stays_a_rejection(reviewed, monkeypatch):
    with monkeypatch.context() as m:
        write_as_p5_r3(m, reviewed.audit)
        item_id = reviewed.decided("reject", lost=(CREATED, DECIDED))
    assert reviewed.queue.recover(item_id, "Ops Lead") == [DECIDED]
    (written,) = records(reviewed.audit, DECIDED, item_id)
    assert written.data["decision"] == "reject" and "subject" not in written.data
    edit(reviewed.queue, item_id, state="APPROVED")
    reviewed.refused(item_id, "not a human approval")


@pytest.mark.parametrize(("version", "lost"), [
    ("p5-r3", (DECIDED,)), ("current", (DECIDED,)), ("current", (CREATED, DECIDED)),
], ids=["p5-r3", "current", "current-both-lost"])
def test_recovery_still_completes_an_approval_whose_subject_is_on_record(reviewed, monkeypatch,
                                                                         version, lost):
    with monkeypatch.context() as m:
        if version == "p5-r3":
            write_as_p5_r3(m, reviewed.audit)
        item_id = reviewed.decided(lost=lost)
    edit(reviewed.queue, item_id, subject="SOMEONE-ELSE")  # still bound to the recorded subject
    before = reviewed.audit.path.read_bytes()
    with pytest.raises(DecisionError, match="its subject differs"):
        reviewed.queue.recover(item_id, "Ops Lead")
    assert reviewed.audit.path.read_bytes() == before
    reviewed.refused(item_id, "no matching escalation.decided record")
    edit(reviewed.queue, item_id, subject=reviewed.subject)
    assert reviewed.queue.recover(item_id, "Ops Lead") == [DECIDED]
    (written,) = records(reviewed.audit, DECIDED, item_id)
    assert written.data["subject"] == reviewed.subject
    reviewed.executes_once(item_id)


def test_a_p5_r4_automatic_authorization_is_recovered_with_its_subject(guard, queue, audit,
                                                                       monkeypatch):
    """Automatic requests have always named the subject, so nothing is missing here."""
    result, gw = proceed(guard), Gateway()
    with monkeypatch.context() as m:
        write_as_p5_r4(m, audit)
        lose(m, audit, "execution.authorized", lambda: run_auto(queue, guard, result, gw))
    edit(queue, "AUTO-0001", subject="T-9999")
    with pytest.raises(DecisionError, match="its subject differs"):
        queue.recover("AUTO-0001", "Ops Lead")
    edit(queue, "AUTO-0001", subject="T-1001")
    assert queue.recover("AUTO-0001", "Ops Lead") == ["execution.authorized"]
    assert execute_authorized(queue, guard, "AUTO-0001", gw.issue, context=LOW).executed
    run_auto(queue, guard, result, gw)
    assert len(gw.calls) == 1
