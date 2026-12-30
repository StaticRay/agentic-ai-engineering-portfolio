"""P5-R3 (NF-1): only affirmative authorization evidence makes an item executable.

The P5-R2 review found that the execution gate accepted the complete audit records of a *rejection*:
a person rejected a refund, the queue file's ``state`` was edited to APPROVED and its checksum
recomputed, and the refund executed while the audit log still said "reject". Execution now needs a
human ``approve`` decision bound to its own PENDING -> APPROVED transition (or, for an automatic
item, the policy authorization it was created with), with both its intent and completion records.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from adversarial_cases import GOOD
from guardrail import cli
from guardrail.engine import Guardrail
from guardrail.escalation import (
    AuditIncompleteError,
    AuthorizationEvidenceError,
    DecisionError,
    EscalationQueue,
    State,
    _items_hash,
    _not_affirmative,
    evidence_sha256,
)
from guardrail.policy import ToolPolicy
from guardrail.refund_demo import AGENT, ORDERS, REFUND_CONTRACT, REFUND_POLICY, RefundContext
from guardrail.review import execute_approved, execute_authorized, execute_proceed
from guardrail_helpers import HIGH, client_with, escalate
from portfolio_core.audit import verify_log
from portfolio_core.llm import LLMRequest

LOW = RefundContext("T-1001", ORDERS["A-1001"])
LOW_REQUEST = LLMRequest(agent=AGENT, prompt="Recommend an action for ticket T-1001.")


class Gateway:
    def __init__(self):
        self.calls = []

    def issue(self, value, key):
        self.calls.append(key)
        return f"MOCK refund {value.amount}"


def rewrite_item(queue, item_id, mutate):
    """Edit one stored item and recompute the queue checksum, as a deliberate edit would."""
    envelope = json.loads(queue.path.read_text(encoding="utf-8"))
    item = next(i for i in envelope["items"] if i["id"] == item_id)
    mutate(item)
    envelope["items_sha256"] = _items_hash(envelope["items"])
    queue.path.write_text(json.dumps(envelope), encoding="utf-8")


def fail_on(monkeypatch, audit, *events):
    original = audit.append

    def append(event, actor, data=None):
        if event in events:
            raise PermissionError("injected audit failure")
        return original(event, actor, data)

    monkeypatch.setattr(audit, "append", append)


def rejected(guard, queue):
    item_id = escalate(guard)
    assert queue.decide(item_id, "reject", "Jane Reviewer", "not eligible") is State.REJECTED
    return item_id


def to_approved(item, *, history=False, decision=False):
    """The edits a forger can make to the queue file of a rejected item."""
    item["state"] = "APPROVED"
    if history:  # also claim the recorded transition went to APPROVED
        item["history"][-1]["to_state"] = "APPROVED"
    if decision:  # also claim the person approved
        item["decision"]["decision"] = "approve"


# ------------------------------------------------- 1. the reported reproduction, real CLI
def run(argv):
    lines: list[str] = []
    code = cli.main(argv, out=lines.append)
    return code, "\n".join(lines)


def test_cli_rejected_refund_does_not_execute_after_its_state_is_edited(tmp_path, capsys):
    base = ["--workdir", str(tmp_path), "--fixed-clock"]
    assert run([*base, "demo"])[0] == 0
    assert run([*base, "review", "decide", "ESC-0002", "--decision", "reject",
                "--reviewer", "R"])[0] == 0
    path = tmp_path / "escalations.json"
    envelope = json.loads(path.read_text(encoding="utf-8"))
    next(i for i in envelope["items"] if i["id"] == "ESC-0002")["state"] = "APPROVED"
    envelope["items_sha256"] = _items_hash(envelope["items"])
    path.write_text(json.dumps(envelope), encoding="utf-8")
    before = path.read_bytes(), (tmp_path / "audit.jsonl").read_bytes()
    capsys.readouterr()
    code, text = run([*base, "review", "execute", "ESC-0002"])
    err = capsys.readouterr().err
    assert code == 1 and "EXECUTED" not in text  # before P5-R3: exit 0, "EXECUTED: MOCK refund"
    assert "decision 'reject', not a human approval" in err
    assert (path.read_bytes(), (tmp_path / "audit.jsonl").read_bytes()) == before
    assert run([*base, "audit", "verify"])[0] == 0


# ------------------------------------------------- 2. rejection presented as approval
@pytest.mark.parametrize(("history", "decision", "reason"), [
    (False, False, "decision 'reject', not a human approval"),
    # The transition is edited too: only the decision value still says "reject".
    (True, False, "decision 'reject', not a human approval"),
    # The decision is edited too: it no longer matches any audit record.
    (True, True, "no matching escalation.decided"),
], ids=["state-only", "state-and-transition", "state-transition-and-decision"])
def test_rejection_evidence_never_authorizes(guard, queue, audit, history, decision, reason):
    item_id = rejected(guard, queue)
    rewrite_item(queue, item_id, lambda i: to_approved(i, history=history, decision=decision))
    fresh = EscalationQueue(queue.path, audit)
    assert fresh.get(item_id).state is State.APPROVED
    before = fresh.path.read_bytes(), audit.path.read_bytes()
    gw = Gateway()
    with pytest.raises(AuthorizationEvidenceError, match=reason):
        execute_approved(fresh, guard, item_id, HIGH, gw.issue)
    assert gw.calls == []
    assert (fresh.path.read_bytes(), audit.path.read_bytes()) == before  # nothing written
    assert verify_log(audit.path).ok


def test_an_approval_whose_transition_went_elsewhere_is_refused(guard, queue, audit):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    # The decision is intact and its records exist, but the history no longer shows the
    # PENDING -> APPROVED transition it claims (here: a different actor made it).
    rewrite_item(queue, item_id, lambda i: i["history"][-1].update(actor="human:Someone Else"))
    gw = Gateway()
    with pytest.raises(AuthorizationEvidenceError, match="PENDING -> APPROVED"):
        execute_approved(EscalationQueue(queue.path, audit), guard, item_id, HIGH, gw.issue)
    assert gw.calls == []


# ------------------------------------------------- 3. recovery against rejection evidence
def test_recovery_cannot_turn_a_rejection_into_an_approval(guard, queue, audit, monkeypatch):
    item_id = escalate(guard)
    fail_on(monkeypatch, audit, "escalation.decided")
    with pytest.raises(AuditIncompleteError):
        queue.decide(item_id, "reject", "Jane Reviewer")
    monkeypatch.undo()
    queue_bytes = queue.path.read_bytes()
    assert queue.recover(item_id, "Ops Lead") == ["escalation.decided"]  # completes the REJECTION
    assert queue.path.read_bytes() == queue_bytes and queue.get(item_id).state is State.REJECTED
    rewrite_item(queue, item_id, lambda i: to_approved(i, history=True))
    fresh = EscalationQueue(queue.path, audit)
    assert fresh.recover(item_id, "Ops Lead") == []  # nothing more to write
    gw = Gateway()
    with pytest.raises(AuthorizationEvidenceError, match="decision 'reject'"):
        execute_approved(fresh, guard, item_id, HIGH, gw.issue)
    assert gw.calls == []


# ------------------------------------------------- 4. unrelated transition evidence
def test_reconciliation_evidence_does_not_substitute_for_a_decision(guard, queue, audit,
                                                                     monkeypatch):
    item_id = escalate(guard)
    fail_on(monkeypatch, audit, "escalation.decided")
    with pytest.raises(AuditIncompleteError):
        queue.decide(item_id, "approve", "Jane Reviewer")
    monkeypatch.undo()
    digest = evidence_sha256(queue.get(item_id), "decision")
    transition = queue.get(item_id).decision.transition_id
    # Records of the wrong kind, carrying this decision's own id, transition and evidence hash.
    for event in ("execution.reconciled", "execution.authorized", "escalation.superseded"):
        audit.append(event, "human:Jane Reviewer",
                     {"id": item_id, "transition_id": transition, "evidence_sha256": digest})
    gw = Gateway()
    with pytest.raises(AuthorizationEvidenceError, match="no matching escalation.decided"):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert gw.calls == []


def test_a_completion_record_without_its_intent_does_not_count(guard, queue, audit,
                                                               monkeypatch):
    item_id = escalate(guard)
    original = queue._append

    def skip_intent(event, actor, data):
        if event != "escalation.decision_requested":  # the intent is silently lost
            original(event, actor, data)

    monkeypatch.setattr(queue, "_append", skip_intent)
    queue.decide(item_id, "approve", "Jane Reviewer")
    monkeypatch.undo()
    gw = Gateway()
    with pytest.raises(AuthorizationEvidenceError,
                       match="no matching escalation.decision_requested"):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert gw.calls == []


def test_only_approve_and_automatic_policy_evidence_is_affirmative(guard, queue):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    approved = queue.get(item_id)
    assert _not_affirmative(approved) is None
    assert "no decision" in _not_affirmative(approved.model_copy(update={"decision": None}))
    resolved = approved.decision.model_copy(update={"decision": "resolve"})
    assert "decision 'resolve'" in _not_affirmative(approved.model_copy(
        update={"decision": resolved}))
    assert "manual_handling" in _not_affirmative(approved.model_copy(
        update={"kind": "manual_handling"}))
    result = guard.run(client_with(GOOD), LOW_REQUEST, LOW, subject="T-1001")
    auto_id = queue.authorize(agent=AGENT, subject="T-1001", raw_output=result.raw_output,
                              contract=REFUND_CONTRACT.name,
                              binding={"contract": REFUND_CONTRACT.name, "policy": "p"})
    auto = queue.get(auto_id)
    assert _not_affirmative(auto) is None
    assert "automatic policy authorization" in _not_affirmative(
        auto.model_copy(update={"authorization": None}))
    other = auto.authorization.model_copy(update={"transition_id": f"{item_id}:decision:1"})
    assert "automatic policy authorization" in _not_affirmative(
        auto.model_copy(update={"authorization": other}))


# ------------------------------------------------- 5., 6. legitimate paths still work
def test_a_legitimate_human_approval_executes_exactly_once(guard, queue, audit):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer", "checked")
    gw = Gateway()
    res = execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert res.executed and res.state is State.EXECUTED and len(gw.calls) == 1
    with pytest.raises(DecisionError, match="only APPROVED"):  # duplicate prevention intact
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert len(gw.calls) == 1 and verify_log(audit.path).ok


def test_a_legitimate_automatic_authorization_executes_exactly_once(guard, queue, audit):
    result = guard.run(client_with(GOOD), LOW_REQUEST, LOW, subject="T-1001")
    gw = Gateway()
    res = execute_proceed(queue, guard, result, gw.issue, subject="T-1001", context=LOW)
    assert res.executed and len(gw.calls) == 1
    again = execute_proceed(queue, guard, result, gw.issue, subject="T-1001", context=LOW)
    assert not again.executed and len(gw.calls) == 1
    with pytest.raises(DecisionError):
        execute_authorized(queue, guard, res.item_id, gw.issue, context=LOW)
    assert len(gw.calls) == 1 and verify_log(audit.path).ok


# ------------------------------------------------- 7. stale authorization
def test_a_stale_approval_is_superseded_not_executed(guard, queue):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    changed = replace(HIGH, order=replace(HIGH.order, total=HIGH.order.total + 1))
    gw = Gateway()
    res = execute_approved(queue, guard, item_id, changed, gw.issue)
    assert res.state is State.SUPERSEDED and gw.calls == []
    assert queue.get(res.replacement_id).state is State.PENDING  # needs a new human decision


# ------------------------------------------------- 8. hard validation and permissions
def test_hard_checks_still_block_an_affirmative_approval(guard, queue):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    refunded = replace(HIGH, order=replace(HIGH.order, refunded=True))
    gw = Gateway()
    res = execute_approved(queue, guard, item_id, refunded, gw.issue)
    assert res.state is State.BLOCKED and "already been refunded" in res.detail
    assert gw.calls == []


def test_a_withdrawn_tool_permission_still_blocks_an_affirmative_approval(guard, queue, audit):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    grants = {AGENT: {k: v for k, v in REFUND_POLICY.grants[AGENT].items()
                      if k != "lookup_order"}}
    narrowed = Guardrail(REFUND_CONTRACT, ToolPolicy(name=REFUND_POLICY.name,
                                                     version=REFUND_POLICY.version,
                                                     grants=grants), audit)
    gw = Gateway()
    res = execute_approved(queue, narrowed, item_id, HIGH, gw.issue)
    assert res.state is State.BLOCKED and "lookup_order" in res.detail
    assert gw.calls == []


# ------------------------------------------------- NF-2 (b): recovery advice only where it works
def test_incomplete_decision_still_names_recover(guard, queue, audit, monkeypatch):
    item_id = escalate(guard)
    fail_on(monkeypatch, audit, "escalation.decided")
    with pytest.raises(AuditIncompleteError, match=f"then run 'review recover {item_id}'"):
        queue.decide(item_id, "approve", "Jane Reviewer")


@pytest.mark.parametrize("event", ["escalation.blocked", "escalation.superseded"])
def test_records_recover_cannot_write_are_not_sent_to_recover(guard, queue, audit, monkeypatch,
                                                               event):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    fail_on(monkeypatch, audit, event)
    with pytest.raises(AuditIncompleteError) as info:
        if event == "escalation.blocked":
            queue.block(item_id, "hard check failed")
        else:
            queue.supersede(item_id, "ESC-9999", "context changed")
    message = str(info.value)
    assert "'review recover' cannot recreate this record" in message
    assert "then run 'review recover" not in message
    monkeypatch.undo()
    before = audit.path.read_bytes()
    assert queue.recover(item_id, "Ops Lead") == []  # indeed it cannot: it writes nothing
    assert audit.path.read_bytes() == before and event not in audit.path.read_text("utf-8")


def test_incomplete_creation_is_not_sent_to_recover(guard, queue, audit, monkeypatch):
    fail_on(monkeypatch, audit, "escalation.created")
    with pytest.raises(AuditIncompleteError) as info:
        queue.create(kind="manual_handling", agent=AGENT, subject="T-1006",
                     raw_output=None, reasons=["synthetic"], contract=REFUND_CONTRACT.name)
    assert "'review recover' cannot recreate this record" in str(info.value)
