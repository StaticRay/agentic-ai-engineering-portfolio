"""P5-R2 (FR-01): a saved decision is executable only with complete, matching audit evidence.

Before P5-R2 the queue saved APPROVED or AUTHORIZED and only then wrote the audit record. When that
write failed, the CLI said "Refused", yet the approval stayed on disk and later executed, and the
log verified as VALID without any record of the decision. Now each decision, automatic
authorization and reconciliation writes an intent record first, then the state, then a completion
record. Execution requires the completion record, bound to the item as stored now.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path

import pytest
from guardrail import cli
from guardrail.engine import GuardrailAuditError
from guardrail.escalation import (
    FORMAT_VERSION,
    AuditIncompleteError,
    AuthorizationEvidenceError,
    DecisionError,
    EscalationQueue,
    State,
    _items_hash,
    evidence_sha256,
)
from guardrail.refund_demo import REFUND_CONTRACT, REFUND_POLICY
from guardrail.review import execute_approved
from guardrail_helpers import HIGH, escalate, make_clock
from portfolio_core.audit import AuditError, AuditLog, verify_log

P2_FORMAT = Path(__file__).parent / "data" / "p2-format"


class Gateway:
    def __init__(self):
        self.calls = []

    def issue(self, value, key):
        self.calls.append(key)
        return f"MOCK refund {value.amount}"


def fail_on(monkeypatch, audit, *events, exc=PermissionError):
    """Make ``audit.append`` raise for the named events only (an unwritable audit log)."""
    original = audit.append

    def append(event, actor, data=None):
        if event in events:
            raise exc("injected audit failure")
        return original(event, actor, data)

    monkeypatch.setattr(audit, "append", append)


def records(audit, item_id):
    return [json.loads(x) for x in audit.path.read_text(encoding="utf-8").splitlines()
            if json.loads(x)["data"].get("id") == item_id]


def events(audit, item_id):
    return [r["event"] for r in records(audit, item_id)]


def reopened(queue, audit):
    """A restart: fresh objects on the same files."""
    log = AuditLog(audit.path, clock=make_clock())
    return EscalationQueue(queue.path, log, clock=make_clock()), log


def rewrite_item(queue, item_id, mutate):
    envelope = json.loads(queue.path.read_text(encoding="utf-8"))
    item = next(i for i in envelope["items"] if i["id"] == item_id)
    mutate(item)
    envelope["items_sha256"] = _items_hash(envelope["items"])
    queue.path.write_text(json.dumps(envelope), encoding="utf-8")


# ---------------------------------------------------------------- 16. complete, valid approval
def test_complete_approval_has_matching_intent_and_completion_and_executes(guard, queue, audit):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer", "checked")
    recs = [r for r in records(audit, item_id) if "decision" in r["event"] or "decided" in
            r["event"]]
    assert [r["event"] for r in recs] == ["escalation.decision_requested", "escalation.decided"]
    digest = evidence_sha256(queue.get(item_id), "decision")
    assert recs[0]["data"]["evidence_sha256"] == recs[1]["data"]["evidence_sha256"] == digest
    assert recs[1]["actor"] == "human:Jane Reviewer"
    gw = Gateway()
    assert execute_approved(queue, guard, item_id, HIGH, gw.issue).executed
    assert len(gw.calls) == 1 and verify_log(audit.path).ok


# ---------------------------------------------------------------- 1. audit unwritable at decision
def test_unwritable_audit_at_approval_saves_nothing(guard, queue, audit, monkeypatch):
    item_id = escalate(guard)
    before = queue.path.read_bytes(), audit.path.read_bytes()
    fail_on(monkeypatch, audit, "escalation.decision_requested")
    with pytest.raises(AuditError) as info:
        queue.decide(item_id, "approve", "Jane Reviewer")
    assert not isinstance(info.value, AuditIncompleteError)  # a real refusal: nothing saved
    assert (queue.path.read_bytes(), audit.path.read_bytes()) == before
    monkeypatch.undo()
    assert queue.get(item_id).state is State.PENDING
    assert queue.decide(item_id, "approve", "Jane Reviewer") is State.APPROVED  # can be redone


# ---------------------------------------------------------------- 6., 2., 10. completion fails
def test_completion_failure_is_reported_as_saved_and_incomplete(guard, queue, audit,
                                                                 monkeypatch):
    item_id = escalate(guard)
    fail_on(monkeypatch, audit, "escalation.decided")
    with pytest.raises(AuditIncompleteError, match=f"{item_id} APPROVED was SAVED"):
        queue.decide(item_id, "approve", "Jane Reviewer")
    monkeypatch.undo()
    assert queue.get(item_id).state is State.APPROVED  # partial persistence is not hidden
    assert events(audit, item_id)[-1] == "escalation.decision_requested"


def test_restored_audit_does_not_make_an_incomplete_approval_executable(guard, queue, audit,
                                                                        monkeypatch):
    item_id = escalate(guard)
    fail_on(monkeypatch, audit, "escalation.decided")
    with pytest.raises(AuditIncompleteError):
        queue.decide(item_id, "approve", "Jane Reviewer")
    monkeypatch.undo()
    fresh_queue, fresh_audit = reopened(queue, audit)  # restart with the incomplete transition
    before = fresh_queue.path.read_bytes(), fresh_audit.path.read_bytes()
    gw = Gateway()
    with pytest.raises(AuthorizationEvidenceError, match="no matching escalation.decided"):
        execute_approved(fresh_queue, guard, item_id, HIGH, gw.issue)
    assert gw.calls == []
    assert (fresh_queue.path.read_bytes(), fresh_audit.path.read_bytes()) == before


# ---------------------------------------------------------------- 11. recovery, repeated
def test_recovery_completes_the_record_once_and_then_execution_is_allowed(guard, queue, audit,
                                                                          monkeypatch):
    item_id = escalate(guard)
    fail_on(monkeypatch, audit, "escalation.decided")
    with pytest.raises(AuditIncompleteError):
        queue.decide(item_id, "approve", "Jane Reviewer")
    monkeypatch.undo()
    state_before = queue.path.read_bytes()
    assert queue.recover(item_id, "Ops Lead") == ["escalation.decided"]
    assert queue.path.read_bytes() == state_before  # recovery never changes queue state
    last = records(audit, item_id)[-1]
    assert last["actor"] == "recovery:Ops Lead" and last["data"]["recovered"] is True
    assert queue.recover(item_id, "Ops Lead") == []  # repeating it writes nothing
    gw = Gateway()
    assert execute_approved(queue, guard, item_id, HIGH, gw.issue).executed
    assert len(gw.calls) == 1 and verify_log(audit.path).ok


def test_recovery_without_a_matching_intent_is_refused(guard, queue, audit):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    rewrite_item(queue, item_id, lambda i: i["decision"].update(reviewer="Someone Else"))
    with pytest.raises(DecisionError, match="no escalation.decision_requested record matches"):
        queue.recover(item_id, "Ops Lead")


# ---------------------------------------------------------------- 5. queue save fails after intent
def test_queue_save_failure_after_intent_leaves_only_an_attempt(guard, queue, audit,
                                                                monkeypatch):
    item_id = escalate(guard)

    def broken_save():
        raise OSError("disk full")

    monkeypatch.setattr(queue, "_save", broken_save)
    with pytest.raises(OSError):
        queue.decide(item_id, "approve", "Jane Reviewer")
    monkeypatch.undo()
    assert queue.get(item_id).state is State.PENDING
    assert events(audit, item_id)[-1] == "escalation.decision_requested"  # attempt, no completion
    assert "escalation.decided" not in events(audit, item_id)
    assert queue.decide(item_id, "approve", "Jane Reviewer") is State.APPROVED


# ---------------------------------------------------------------- 7. rejection interrupted
def test_interrupted_rejection_is_incomplete_never_executable_and_recoverable(guard, queue, audit,
                                                                              monkeypatch):
    item_id = escalate(guard)
    fail_on(monkeypatch, audit, "escalation.decided")
    with pytest.raises(AuditIncompleteError, match="REJECTED was SAVED"):
        queue.decide(item_id, "reject", "Jane Reviewer")
    monkeypatch.undo()
    with pytest.raises(DecisionError, match="only APPROVED"):
        execute_approved(queue, guard, item_id, HIGH, Gateway().issue)
    assert queue.recover(item_id, "Ops Lead") == ["escalation.decided"]


# ---------------------------------------------------------------- 8. supersede interrupted
def test_interrupted_supersession_reports_the_saved_state_and_creates_one_replacement(
        guard, queue, audit, monkeypatch):
    from dataclasses import replace

    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    bigger = replace(HIGH, order=replace(HIGH.order, total=HIGH.order.total + 50))
    fail_on(monkeypatch, audit, "escalation.superseded")
    gw = Gateway()
    with pytest.raises(GuardrailAuditError, match="SUPERSEDED .not executable. was SAVED"):
        execute_approved(queue, guard, item_id, bigger, gw.issue)
    monkeypatch.undo()
    assert queue.get(item_id).state is State.SUPERSEDED and gw.calls == []
    replacement = queue.replacement_for(item_id)
    assert replacement is not None and replacement.state is State.PENDING
    with pytest.raises(DecisionError):
        execute_approved(queue, guard, item_id, bigger, gw.issue)
    assert [i.supersedes for i in queue.list()].count(item_id) == 1 and gw.calls == []


# ---------------------------------------------------------------- 9. reconciliation interrupted
def executing(guard, queue):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    queue.begin_execution(item_id, f"{item_id}:k")
    return item_id


def test_reconcile_intent_failure_changes_nothing(guard, queue, audit, monkeypatch):
    item_id = executing(guard, queue)
    before = queue.path.read_bytes(), audit.path.read_bytes()
    called = []
    fail_on(monkeypatch, audit, "execution.reconcile_requested")
    with pytest.raises(AuditError):
        queue.reconcile(item_id, "succeeded", "Ops Lead", "gateway R-1",
                        before_state_change=lambda: called.append(1))
    assert called == [] and (queue.path.read_bytes(), audit.path.read_bytes()) == before


def test_reconcile_completion_failure_is_saved_incomplete_and_recoverable(guard, queue, audit,
                                                                          monkeypatch):
    item_id = executing(guard, queue)
    fail_on(monkeypatch, audit, "execution.reconciled")
    with pytest.raises(AuditIncompleteError, match="EXECUTED was SAVED"):
        queue.reconcile(item_id, "succeeded", "Ops Lead", "gateway R-1")
    monkeypatch.undo()
    assert queue.get(item_id).state is State.EXECUTED
    with pytest.raises(DecisionError, match="nothing|only EXECUTING"):
        queue.reconcile(item_id, "succeeded", "Ops Lead", "gateway R-1")  # never twice
    assert queue.recover(item_id, "Ops Lead") == ["execution.reconciled"]
    assert queue.recover(item_id, "Ops Lead") == []


# ---------------------------------------------------------------- 12.-15. evidence checks
def test_edited_decision_no_longer_matches_its_evidence(guard, queue, audit):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer", "checked")
    rewrite_item(queue, item_id, lambda i: i["decision"].update(note="approved by the CFO"))
    gw = Gateway()
    with pytest.raises(AuthorizationEvidenceError, match="no matching"):
        execute_approved(EscalationQueue(queue.path, audit), guard, item_id, HIGH, gw.issue)
    assert gw.calls == []


def test_missing_audit_log_means_missing_evidence(guard, queue, audit, tmp_path):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    audit.path.unlink()  # the whole log deleted
    fresh = EscalationQueue(queue.path, AuditLog(tmp_path / "audit.jsonl"))
    with pytest.raises(AuthorizationEvidenceError, match="no matching"):
        execute_approved(fresh, guard, item_id, HIGH, Gateway().issue)


def test_corrupted_evidence_fails_closed(guard, queue, audit):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    lines = audit.path.read_text(encoding="utf-8").splitlines(keepends=True)
    index = max(i for i, x in enumerate(lines) if '"escalation.decided"' in x)
    lines[index] = lines[index].replace("Jane Reviewer", "Jane Reviewes")
    audit.path.write_text("".join(lines), encoding="utf-8", newline="")
    gw = Gateway()
    with pytest.raises(GuardrailAuditError):
        execute_approved(queue, guard, item_id, HIGH, gw.issue)
    assert gw.calls == []


def test_evidence_of_another_item_does_not_count(guard, queue, audit):
    first = escalate(guard)
    queue.decide(first, "approve", "Jane Reviewer")
    second = escalate(guard)
    queue.decide(second, "reject", "Jane Reviewer")
    first_decision = queue.get(first).decision.model_dump(mode="json")
    # Make the second item claim the first item's approval: same decision, same transition id.
    rewrite_item(queue, second, lambda i: (i.update(state="APPROVED", decision=first_decision)))
    gw = Gateway()
    # P5-R3: the borrowed approval has no PENDING -> APPROVED transition in this item's history,
    # so it is refused before the audit records are consulted (they would not match either).
    with pytest.raises(AuthorizationEvidenceError,
                       match="no matching|not match a recorded PENDING -> APPROVED"):
        execute_approved(EscalationQueue(queue.path, audit), guard, second, HIGH, gw.issue)
    assert gw.calls == []


def test_a_record_with_the_right_hash_but_another_id_does_not_count(guard, queue, audit,
                                                                    monkeypatch):
    item_id = escalate(guard)
    other = escalate(guard)
    fail_on(monkeypatch, audit, "escalation.decided")
    with pytest.raises(AuditIncompleteError):
        queue.decide(item_id, "approve", "Jane Reviewer")
    monkeypatch.undo()
    digest = evidence_sha256(queue.get(item_id), "decision")
    # A completion record carrying this item's evidence hash, but naming another item.
    audit.append("escalation.decided", "human:Jane Reviewer",
                 {"id": other, "transition_id": f"{item_id}:decision:1", "evidence_sha256": digest})
    with pytest.raises(AuthorizationEvidenceError, match="no matching"):
        queue.require_authorization_evidence(item_id)


def test_reconcile_refuses_when_the_item_changed_while_it_was_prepared(guard, queue, audit):
    item_id = executing(guard, queue)
    # The hook (an application's own settlement step) moves the item on before the queue saves.
    with pytest.raises(DecisionError, match="changed state while its transition was prepared"):
        queue.reconcile(item_id, "succeeded", "Ops Lead", "gateway R-1",
                        before_state_change=lambda: queue.finish_execution(
                            item_id, State.OUTCOME_UNKNOWN, "action raised"))
    item = queue.get(item_id)
    assert item.state is State.OUTCOME_UNKNOWN  # the prepared EXECUTING->EXECUTED never saved
    assert "execution.reconciled" not in events(audit, item_id)


@pytest.mark.parametrize("reviewer", ["", "   ", "a\nb", "r" * 65])
def test_recover_refuses_an_invalid_reviewer_and_writes_nothing(guard, queue, audit,
                                                               monkeypatch, reviewer):
    item_id = escalate(guard)
    fail_on(monkeypatch, audit, "escalation.decided")
    with pytest.raises(AuditIncompleteError):
        queue.decide(item_id, "approve", "Jane Reviewer")
    monkeypatch.undo()
    before = audit.path.read_bytes()
    with pytest.raises(DecisionError):
        queue.recover(item_id, reviewer)
    assert audit.path.read_bytes() == before


# ---------------------------------------------------------------- compatibility
def test_legacy_pending_items_get_full_evidence_when_decided(tmp_path):
    for name in ("escalations.json", "audit.jsonl"):
        shutil.copy(P2_FORMAT / name, tmp_path / name)
    audit = AuditLog(tmp_path / "audit.jsonl", clock=make_clock())
    queue = EscalationQueue(tmp_path / "escalations.json", audit, clock=make_clock())
    queue.decide("ESC-0002", "approve", "Jane Reviewer")
    queue.require_authorization_evidence("ESC-0002")  # does not raise
    assert json.loads((tmp_path / "escalations.json").read_text(encoding="utf-8"))[
        "format"] == FORMAT_VERSION == 4


def test_legacy_approved_item_is_refused_not_grandfathered(tmp_path):
    from guardrail.engine import Guardrail

    for name in ("escalations.json", "audit.jsonl"):
        shutil.copy(P2_FORMAT / name, tmp_path / name)
    audit = AuditLog(tmp_path / "audit.jsonl", clock=make_clock())
    queue = EscalationQueue(tmp_path / "escalations.json", audit, clock=make_clock())
    # Simulate an approval written by earlier code: a decision with no transition id.
    rewrite_item(queue, "ESC-0002", lambda i: i.update(state="APPROVED", decision={
        "decision": "approve", "reviewer": "Old Reviewer", "note": "", "ts": "2026-01-01",
        "binding_sha256": i["binding_sha256"]}))
    queue = EscalationQueue(tmp_path / "escalations.json", audit, clock=make_clock())
    guard = Guardrail(REFUND_CONTRACT, REFUND_POLICY, audit)
    gw = Gateway()
    with pytest.raises(AuthorizationEvidenceError, match="format before 4"):
        execute_approved(queue, guard, "ESC-0002", HIGH, gw.issue)
    with pytest.raises(DecisionError, match="no transition evidence"):
        queue.recover("ESC-0002", "Ops Lead")
    assert gw.calls == []


# ------------------------------------------------------- 20. CLI: the reported reproduction
def run(argv):
    lines: list[str] = []
    code = cli.main(argv, out=lines.append)
    return code, "\n".join(lines)


def item_state(workdir, item_id):
    envelope = json.loads((workdir / "escalations.json").read_text(encoding="utf-8"))
    return next(i["state"] for i in envelope["items"] if i["id"] == item_id)


def test_cli_reproduction_read_only_audit_no_longer_saves_an_approval(tmp_path, capsys):
    base = ["--workdir", str(tmp_path), "--fixed-clock"]
    assert run([*base, "demo"])[0] == 0
    log = tmp_path / "audit.jsonl"
    os.chmod(log, stat.S_IREAD)
    try:
        if os.access(log, os.W_OK):  # pragma: no cover - e.g. running as root
            pytest.skip("read-only files are writable for this user")
        capsys.readouterr()
        code, _ = run([*base, "review", "decide", "ESC-0002", "--decision", "approve",
                       "--reviewer", "R"])
        err = capsys.readouterr().err
    finally:
        os.chmod(log, stat.S_IREAD | stat.S_IWRITE)
    assert code == 1 and err.startswith("Refused (failing closed): audit write failed")
    assert item_state(tmp_path, "ESC-0002") == "PENDING"  # the refusal is true now
    code, _ = run([*base, "review", "execute", "ESC-0002"])
    assert code == 1  # nothing executes: it was never approved
    assert run([*base, "audit", "verify"])[0] == 0


def test_cli_incomplete_decision_is_reported_refused_at_execute_and_recoverable(
        tmp_path, capsys, monkeypatch):
    base = ["--workdir", str(tmp_path), "--fixed-clock"]
    run([*base, "demo"])
    original = AuditLog.append

    def append(self, event, actor, data=None):
        if event == "escalation.decided":
            raise PermissionError("injected")
        return original(self, event, actor, data)

    monkeypatch.setattr(AuditLog, "append", append)
    capsys.readouterr()
    code, text = run([*base, "review", "decide", "ESC-0002", "--decision", "approve",
                      "--reviewer", "R"])
    err = capsys.readouterr().err
    monkeypatch.undo()
    assert code == 1 and text == ""  # never reported as a successful decision
    assert err.startswith("INCOMPLETE (state saved, audit record missing): ESC-0002 APPROVED "
                          "was SAVED")
    assert "review recover ESC-0002" in err
    code, text = run([*base, "review", "execute", "ESC-0002"])
    err = capsys.readouterr().err
    assert code == 1 and "no matching escalation.decided record" in err
    code, text = run([*base, "review", "recover", "ESC-0002", "--reviewer", "Ops Lead"])
    assert code == 0 and "audit record completed (escalation.decided)" in text
    code, text = run([*base, "review", "recover", "ESC-0002", "--reviewer", "Ops Lead"])
    assert code == 0 and "nothing to recover" in text
    code, text = run([*base, "review", "execute", "ESC-0002"])
    assert code == 0 and text.startswith("EXECUTED")
    assert run([*base, "audit", "verify"])[0] == 0
