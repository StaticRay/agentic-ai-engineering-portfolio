"""P5-R2 (FR-01) in DeskFlow: automatic authorizations, batches, reconciliation and the CLI.

An automatic authorization is executable only with its completion audit record. A shared audit
failure stops the batch. Nothing is executed twice after an interruption, and a reconciliation
whose audit intent cannot be written changes neither the business ledger nor the queue.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from deskflow import cli
from deskflow.pipeline import Desk, run_batch
from guardrail.escalation import AuthorizationEvidenceError, State
from portfolio_core.audit import AuditLog, verify_log


def fixed():
    return datetime(2026, 1, 1, tzinfo=UTC)


def fail_class_on(monkeypatch, *events):
    """Every AuditLog (including those the CLI opens) fails for the named events only."""
    original = AuditLog.append

    def append(self, event, actor, data=None):
        if event in events:
            raise PermissionError("injected audit failure")
        return original(self, event, actor, data)

    monkeypatch.setattr(AuditLog, "append", append)


def effects(workdir):
    if not (workdir / "operations.json").exists():
        return []
    return json.loads((workdir / "operations.json").read_text(encoding="utf-8"))["data"][
        "effects"]


def items(workdir):
    if not (workdir / "escalations.json").exists():
        return []
    return json.loads((workdir / "escalations.json").read_text(encoding="utf-8"))["items"]


def run(argv):
    lines: list[str] = []
    code = cli.main(argv, out=lines.append)
    return code, "\n".join(lines)


# ---------------------------------------------------------------- 17. valid automatic path
def test_every_executed_automatic_item_has_complete_evidence(tmp_path):
    desk = Desk(tmp_path, fixed)
    assert run_batch(desk).exit_code == 0
    autos = [i for i in desk.queue.list() if i.kind == "auto_execution"]
    assert autos and all(i.authorization.transition_id for i in autos)
    for item in autos:
        desk.queue.require_authorization_evidence(item.id)  # does not raise
    assert verify_log(desk.audit.path).ok


# ------------------------------------------------------- 3., 18. authorization intent fails
def test_authorization_intent_failure_saves_nothing_and_stops_the_batch(tmp_path, monkeypatch):
    fail_class_on(monkeypatch, "execution.authorization_requested")
    report = run_batch(Desk(tmp_path, fixed))
    monkeypatch.undo()
    assert report.exit_code == 3 and "AUDIT" in report.stopped
    assert any(o.status == "NOT PROCESSED" for o in report.outcomes)
    assert [i for i in items(tmp_path) if i["kind"] == "auto_execution"] == []
    assert effects(tmp_path) == []


# ---------------------------------------------------------------- 3., 4., 10. completion fails
def test_incomplete_automatic_authorization_stops_and_never_executes(tmp_path, monkeypatch):
    fail_class_on(monkeypatch, "execution.authorized")
    report = run_batch(Desk(tmp_path, fixed))
    monkeypatch.undo()
    assert report.exit_code == 3 and "was SAVED" in report.stopped
    autos = [i for i in items(tmp_path) if i["kind"] == "auto_execution"]
    assert [i["state"] for i in autos] == ["AUTHORIZED"] and effects(tmp_path) == []

    desk = Desk(tmp_path, fixed)  # restart
    with pytest.raises(AuthorizationEvidenceError, match="no matching execution.authorized"):
        desk.execute_item(autos[0]["id"])
    assert effects(tmp_path) == []
    assert desk.queue.get(autos[0]["id"]).state is State.AUTHORIZED


# ---------------------------------------------------------------- 19. no duplicate side effects
def test_rerun_after_interruption_and_recovery_repeats_no_side_effect(tmp_path, monkeypatch):
    baseline = tmp_path / "baseline"
    run_batch(Desk(baseline, fixed))
    expected = [e["effect"] for e in effects(baseline)]

    work = tmp_path / "work"
    fail_class_on(monkeypatch, "execution.authorized")
    run_batch(Desk(work, fixed))
    monkeypatch.undo()
    auto_id = next(i["id"] for i in items(work) if i["kind"] == "auto_execution")
    desk = Desk(work, fixed)
    assert desk.queue.recover(auto_id, "Ops Lead") == ["execution.authorized"]
    assert desk.execute_item(auto_id).executed
    run_batch(Desk(work, fixed))  # finish the rest of the batch
    run_batch(Desk(work, fixed))  # and replay it once more
    produced = [e["effect"] for e in effects(work)]
    assert sorted(produced) == sorted(expected) and len(produced) == len(set(produced))
    assert verify_log(work / "audit.jsonl").ok


# ---------------------------------------------------------------- 9. reconciliation, both layers
def unresolved(tmp_path):
    desk = Desk(tmp_path, fixed)
    run_batch(desk)  # no scripted reviewer: AUTO-0003 (T-2008) is OUTCOME_UNKNOWN, ledger STARTED
    assert desk.queue.get("AUTO-0003").state is State.OUTCOME_UNKNOWN
    return desk


def ledger_state(tmp_path):
    ops = json.loads((tmp_path / "operations.json").read_text(encoding="utf-8"))["data"][
        "operations"]
    return {k: v["state"] for k, v in ops.items() if k.startswith("refund:")}


def test_reconcile_with_audit_unavailable_changes_neither_layer(tmp_path, monkeypatch):
    unresolved(tmp_path)
    before = {n: (tmp_path / n).read_bytes() for n in
              ("operations.json", "escalations.json", "audit.jsonl", "store.json")}
    fail_class_on(monkeypatch, "execution.reconcile_requested")
    base = ["--workdir", str(tmp_path), "--fixed-clock", "review", "reconcile", "AUTO-0003",
            "--outcome", "succeeded", "--reviewer", "Tester", "--evidence", "gateway report"]
    code, _ = run(base)
    monkeypatch.undo()
    assert code == 1
    assert {n: (tmp_path / n).read_bytes() for n in before} == before  # ledger still STARTED


def test_reconcile_completion_failure_is_saved_and_recoverable(tmp_path, monkeypatch, capsys):
    unresolved(tmp_path)
    fail_class_on(monkeypatch, "execution.reconciled")
    base = ["--workdir", str(tmp_path), "--fixed-clock", "review"]
    capsys.readouterr()
    code, text = run([*base, "reconcile", "AUTO-0003", "--outcome", "succeeded",
                      "--reviewer", "Tester", "--evidence", "gateway report"])
    err = capsys.readouterr().err
    monkeypatch.undo()
    assert code == 1 and text == ""
    assert err.startswith("INCOMPLETE (state saved, audit record missing): AUTO-0003 EXECUTED")
    assert "COMPLETED" in ledger_state(tmp_path).values()  # both layers settled, consistently
    code, _ = run([*base, "reconcile", "AUTO-0003", "--outcome", "succeeded",
                   "--reviewer", "Tester", "--evidence", "gateway report"])
    assert code == 1  # never settled twice
    code, text = run([*base, "recover", "AUTO-0003", "--reviewer", "Tester"])
    assert code == 0 and "execution.reconciled" in text
    assert len(effects(tmp_path)) == len({e["effect"] for e in effects(tmp_path)})


# ---------------------------------------------------------------- 1., 20. DeskFlow CLI approval
def test_cli_approval_with_audit_unavailable_is_a_true_refusal(tmp_path, monkeypatch, capsys):
    unresolved(tmp_path)
    pending = next(i["id"] for i in items(tmp_path)
                   if i["state"] == "PENDING" and i["kind"] == "review_decision")
    fail_class_on(monkeypatch, "escalation.decision_requested")
    base = ["--workdir", str(tmp_path), "--fixed-clock", "review"]
    capsys.readouterr()
    code, _ = run([*base, "decide", pending, "--decision", "approve", "--reviewer", "R"])
    err = capsys.readouterr().err
    monkeypatch.undo()
    assert code == 1 and err.startswith("Refused (failing closed)")
    assert next(i["state"] for i in items(tmp_path) if i["id"] == pending) == "PENDING"
    before = len(effects(tmp_path))
    assert run([*base, "execute", pending])[0] == 1
    assert len(effects(tmp_path)) == before
