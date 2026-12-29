"""P5-R1 (QA-05, QA-11, QA-14): reviewer, note and evidence input is checked before anything.

A blank, whitespace-only, overlong or non-printable reviewer, an overlong note and overlong
reconciliation evidence are refused with a clean ``DecisionError`` (CLI: exit 1, one sanitized
line, no traceback). Nothing is recorded: no decision, no reconciliation, no state change, no
audit record. Input is never truncated to make it fit. Valid reviewers still work.

QA-14 (found during P5-R1): before this change a 95+ character reviewer was persisted as a
decision and only then failed the audit record's actor limit, leaving a state change without an
audit record.
"""

from __future__ import annotations

import pytest
from guardrail import cli
from guardrail.escalation import (
    MAX_EVIDENCE_CHARS,
    MAX_NOTE_CHARS,
    MAX_REVIEWER_CHARS,
    DecisionError,
    EscalationQueue,
    State,
)
from guardrail_helpers import escalate
from portfolio_core.audit import AuditLog, verify_log

BAD_REVIEWERS = {
    "empty": "",
    "whitespace-only": "   \t ",
    "one-over-the-limit": "r" * (MAX_REVIEWER_CHARS + 1),
    "audit-actor-overflow": "r" * 98,  # QA-14
    "newline": "Jane\nReviewer",
    "control-character": "Jane\x1bReviewer",
    "lone-surrogate": "Jane\ud800",
}


def snapshot(directory):
    return {p.name: p.read_bytes() for p in sorted(directory.iterdir()) if p.is_file()}


def run(argv):
    lines: list[str] = []
    code = cli.main(argv, out=lines.append)
    return code, "\n".join(lines)


# ---------------------------------------------------------------- queue level
@pytest.mark.parametrize("reviewer", BAD_REVIEWERS.values(), ids=BAD_REVIEWERS.keys())
def test_invalid_reviewer_is_refused_before_any_change(guard, queue, audit, reviewer):
    item_id = escalate(guard)
    before = (queue.path.read_bytes(), audit.path.read_bytes())
    with pytest.raises(DecisionError, match="reviewer must be 1-64 printable characters"):
        queue.decide(item_id, "approve", reviewer)
    assert (queue.path.read_bytes(), audit.path.read_bytes()) == before
    assert queue.get(item_id).state is State.PENDING
    assert verify_log(audit.path).ok


def test_qa14_long_reviewer_no_longer_leaves_an_unaudited_decision(guard, queue, audit):
    item_id = escalate(guard)
    records = audit.record_count
    with pytest.raises(DecisionError):
        queue.decide(item_id, "reject", "r" * 98)
    reloaded = EscalationQueue(queue.path, AuditLog(audit.path))
    assert reloaded.get(item_id).state is State.PENDING and reloaded.get(item_id).decision is None
    assert AuditLog(audit.path).record_count == records


@pytest.mark.parametrize("reviewer", ["J", "Jane Reviewer", "r" * MAX_REVIEWER_CHARS,
                                      "Zoë Ångström"])
def test_valid_reviewers_are_accepted_and_audited(guard, queue, audit, reviewer):
    item_id = escalate(guard)
    assert queue.decide(item_id, "reject", reviewer) is State.REJECTED
    assert queue.get(item_id).decision.reviewer == reviewer
    assert verify_log(audit.path).ok


def test_reviewer_is_trimmed_not_otherwise_changed(guard, queue):
    item_id = escalate(guard)
    queue.decide(item_id, "reject", "  Jane Reviewer  ")
    assert queue.get(item_id).decision.reviewer == "Jane Reviewer"


def test_overlong_note_is_refused_not_truncated(guard, queue, audit):
    item_id = escalate(guard)
    before = queue.path.read_bytes()
    with pytest.raises(DecisionError, match="note is longer than 1000 characters"):
        queue.decide(item_id, "reject", "Jane Reviewer", "n" * (MAX_NOTE_CHARS + 1))
    assert queue.path.read_bytes() == before
    assert queue.decide(item_id, "reject", "Jane Reviewer", "n" * MAX_NOTE_CHARS)
    assert queue.get(item_id).decision.note == "n" * MAX_NOTE_CHARS


def executing_item(guard, queue) -> str:
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    queue.begin_execution(item_id, f"{item_id}:test")
    return item_id


@pytest.mark.parametrize(("reviewer", "evidence", "message"), [
    ("Ops Lead", "e" * (MAX_EVIDENCE_CHARS + 1), "evidence is longer than 1000 characters"),
    ("Ops Lead", "   ", "requires a reviewer and evidence"),
    ("   ", "gateway R-1", "requires a reviewer and evidence"),
    ("r" * 98, "gateway R-1", "reviewer must be"),
    ("Ops Lead", "gateway \ud800", "evidence must be valid text"),
])
def test_invalid_reconciliation_settles_nothing(guard, queue, audit, reviewer, evidence,
                                                message):
    item_id = executing_item(guard, queue)
    before = (queue.path.read_bytes(), audit.path.read_bytes())
    with pytest.raises(DecisionError, match=message):
        queue.reconcile(item_id, "succeeded", reviewer, evidence)
    assert (queue.path.read_bytes(), audit.path.read_bytes()) == before
    assert queue.get(item_id).state is State.EXECUTING


def test_valid_reconciliation_at_the_evidence_limit(guard, queue, audit):
    item_id = executing_item(guard, queue)
    evidence = "e" * MAX_EVIDENCE_CHARS
    assert queue.reconcile(item_id, "succeeded", "Ops Lead", evidence) is State.EXECUTED
    assert queue.get(item_id).outcome_note == f"reconciled by Ops Lead: {evidence}"
    assert verify_log(audit.path).ok


# ---------------------------------------------------------------- CLI
@pytest.mark.parametrize("reviewer", ["", "   ", "r" * 65, "r" * 98],
                         ids=["empty", "whitespace", "65-chars", "98-chars"])
def test_cli_decide_refuses_invalid_reviewer_cleanly(tmp_path, capsys, reviewer):
    base = ["--workdir", str(tmp_path), "--fixed-clock"]
    assert run([*base, "demo"])[0] == 0
    capsys.readouterr()
    before = snapshot(tmp_path)
    code, text = run([*base, "review", "decide", "ESC-0002", "--decision", "approve",
                      "--reviewer", reviewer])
    err = capsys.readouterr().err
    assert code == 1 and text == ""
    assert err.startswith("Refused (failing closed): reviewer must be 1-64 printable characters")
    assert "Traceback" not in err and "ValidationError" not in err
    assert snapshot(tmp_path) == before  # no decision, no audit record, no other file change
    assert run([*base, "audit", "verify"])[0] == 0

    code, text = run([*base, "review", "decide", "ESC-0002", "--decision", "approve",
                      "--reviewer", "Jane Reviewer"])
    assert code == 0 and "APPROVED" in text  # a valid reviewer still works afterwards


def test_cli_reconcile_refuses_oversized_evidence(tmp_path, capsys):
    base = ["--workdir", str(tmp_path), "--fixed-clock"]
    run([*base, "demo"])
    audit = AuditLog(tmp_path / "audit.jsonl")
    queue = EscalationQueue(tmp_path / "escalations.json", audit)
    queue.decide("ESC-0002", "approve", "Jane Reviewer")
    queue.begin_execution("ESC-0002", "ESC-0002:test")
    capsys.readouterr()
    before = snapshot(tmp_path)

    code, _ = run([*base, "review", "reconcile", "ESC-0002", "--outcome", "succeeded",
                   "--reviewer", "Ops Lead", "--evidence", "e" * 1001])
    err = capsys.readouterr().err
    assert code == 1 and "evidence is longer than 1000 characters" in err
    assert "Traceback" not in err and "e" * 100 not in err  # the evidence is not echoed
    assert snapshot(tmp_path) == before

    code, text = run([*base, "review", "reconcile", "ESC-0002", "--outcome", "succeeded",
                      "--reviewer", "Ops Lead", "--evidence", "gateway R-1"])
    assert code == 0 and "EXECUTED" in text
