"""The ``deskflow`` CLI: one-command demo, safe re-runs, explicit reset, review commands."""

from __future__ import annotations

import json

import pytest
from deskflow import cli
from deskflow.pipeline import STATE_FILES


def run(argv):
    lines: list[str] = []
    code = cli.main(argv, out=lines.append)
    return code, "\n".join(lines)


def demo(workdir, *extra):
    return run(["--workdir", str(workdir), "--fixed-clock", "demo", *extra])


def test_demo_runs_offline_in_mock_mode(tmp_path):
    code, text = demo(tmp_path)
    assert code == 0
    assert text.startswith("MODE: MOCK")
    for tid in (f"T-20{n:02d}" for n in range(1, 15)):
        assert tid in text
    assert "UNEXPECTED" not in text
    assert "SUPERSEDED; fresh review" in text
    assert "OUTCOME_UNKNOWN after a gateway timeout" in text
    assert "0 new side effect(s)" in text
    assert "refused (IdempotencyConflict)" in text
    assert "Audit log VALID" in text


def test_demo_lines_fit_100_columns(tmp_path):
    _, text = demo(tmp_path)
    assert max(len(line) for line in text.splitlines()) <= 100


def test_demo_is_byte_for_byte_deterministic(tmp_path):
    outputs = [demo(tmp_path / name)[1] for name in ("a", "b")]
    assert outputs[0] == outputs[1]


def test_ordinary_rerun_keeps_history_and_repeats_nothing(tmp_path):
    demo(tmp_path)
    before = json.loads((tmp_path / "operations.json").read_text(encoding="utf-8"))
    code, text = demo(tmp_path)
    after = json.loads((tmp_path / "operations.json").read_text(encoding="utf-8"))
    assert code == 0
    assert "ALREADY HANDLED" in text and "nothing left for the scripted reviewer" in text
    assert after["data"]["effects"] == before["data"]["effects"]
    assert len(after["data"]["effects"]) == 5


def test_reset_deletes_only_deskflow_state_files(tmp_path):
    demo(tmp_path)
    keep = tmp_path / "notes.txt"
    keep.write_text("not demo state", encoding="utf-8")
    assert all((tmp_path / name).exists() for name in STATE_FILES)
    code, text = demo(tmp_path, "--reset")
    assert code == 0 and keep.read_text(encoding="utf-8") == "not demo state"
    assert "ALREADY HANDLED" not in text


def test_review_list_show_and_operations(tmp_path):
    demo(tmp_path)
    code, listing = run(["--workdir", str(tmp_path), "review", "list"])
    assert code == 0 and "AUTO-0001" in listing and "ESC-0007" in listing
    assert max(len(line) for line in listing.splitlines()) <= 100
    code, shown = run(["--workdir", str(tmp_path), "review", "show", "AUTO-0001"])
    assert code == 0 and json.loads(shown)["kind"] == "auto_execution"
    code, ops = run(["--workdir", str(tmp_path), "operations"])
    assert code == 0 and "refund:A-2004" in ops and "Simulated side effects: 5" in ops


def test_review_decide_and_execute_the_fresh_t2007_review(tmp_path):
    demo(tmp_path)
    base = ["--workdir", str(tmp_path)]
    code, _ = run(base + ["review", "decide", "ESC-0007", "--decision", "reject",
                          "--reviewer", "Tester", "--note", "fraud flag"])
    assert code == 0
    code, _ = run(base + ["review", "execute", "ESC-0007"])
    assert code == 1  # refused (not APPROVED): fails closed, nothing executed


def test_review_reconcile_command(tmp_path):
    code, _ = run(["--workdir", str(tmp_path), "demo"])
    assert code == 0
    code, text = run(["--workdir", str(tmp_path), "review", "reconcile", "AUTO-0003",
                      "--outcome", "failed", "--reviewer", "Tester", "--evidence", "x"])
    assert code == 1  # already reconciled as succeeded by the scripted reviewer


def test_audit_verify_command(tmp_path):
    demo(tmp_path)
    code, text = run(["--workdir", str(tmp_path), "audit", "verify"])
    assert code == 0 and text.startswith("VALID")


def test_corrupted_ledger_fails_closed(tmp_path):
    demo(tmp_path)
    (tmp_path / "operations.json").write_text("{ broken", encoding="utf-8")
    code, _ = demo(tmp_path)
    assert code == 1


def test_shared_failure_in_demo_exits_3(tmp_path, monkeypatch):
    from deskflow.pipeline import Desk

    def explode(self, _ticket):
        raise RuntimeError("boom")

    monkeypatch.setattr(Desk, "client_for", explode)
    code, text = demo(tmp_path)
    assert code == 3
    assert "BATCH STOPPED" in text and "NOT PROCESSED" in text


# ---------------------------------------------------------------- the demo's alias key (P3 closure)
def _ledger_and_queue(workdir):
    from deskflow.integrations import OperationLedger
    from guardrail.escalation import EscalationQueue
    from portfolio_core.audit import AuditLog

    audit = AuditLog(workdir / "audit.jsonl")
    return (OperationLedger(workdir / "operations.json"),
            EscalationQueue(workdir / "escalations.json", audit))


def test_demo_alias_is_one_labelled_key_with_no_new_operation_or_effect(tmp_path):
    demo(tmp_path)
    ledger, queue = _ledger_and_queue(tmp_path)
    data = ledger.read()
    queue_keys = {i.execution_key for i in queue.list() if i.execution_key}
    # Every Guardrail action invocation is visible as its own key; only the alias is extra.
    assert set(data["keys"]) - queue_keys == {cli.DEMO_ALIAS_KEY}
    assert queue_keys <= set(data["keys"])
    assert data["keys"][cli.DEMO_ALIAS_KEY] == "refund:A-2004"
    assert len(data["operations"]) == 5 and len(data["effects"]) == 5
    assert len(ledger.effects("refund:A-2004")) == 1
    assert len(data["operations"]["refund:A-2004"]["keys"]) == 2


def test_demo_alias_cannot_authorize_a_duplicate_or_a_different_payload(tmp_path):
    from deskflow.integrations import IdempotencyConflict

    demo(tmp_path)
    ledger, _ = _ledger_and_queue(tmp_path)
    payload = ledger.operation("refund:A-2004")["payload"]
    assert ledger.begin("refund:A-2004", cli.DEMO_ALIAS_KEY, payload) == \
        "MOCK refund 42.00 USD for A-2004"
    with pytest.raises(IdempotencyConflict):
        ledger.begin("refund:A-2004", cli.DEMO_ALIAS_KEY, {**payload, "amount": "1.00"})
    with pytest.raises(IdempotencyConflict):
        ledger.begin("refund:A-2005", cli.DEMO_ALIAS_KEY, payload)
    assert len(ledger.effects()) == 5


def test_demo_alias_is_stable_across_reruns_and_reloads(tmp_path):
    demo(tmp_path)
    first = (tmp_path / "operations.json").read_bytes()
    demo(tmp_path)
    assert (tmp_path / "operations.json").read_bytes() == first
    ledger, _ = _ledger_and_queue(tmp_path)
    assert ledger.operation_for_key(cli.DEMO_ALIAS_KEY) == "refund:A-2004"


# ---------------------------------------------------------------- presentation (P3 closure)
def test_no_demo_row_wraps_past_three_lines_and_nothing_is_cut_off(tmp_path):
    _, text = demo(tmp_path)
    lines = text.splitlines()
    starts = [n for n, line in enumerate(lines) if line[:2] == "T-"]
    table_end = lines.index("Scripted human review (a stand-in for a person using "
                            "`deskflow review ...`):")
    for a, b in zip(starts, [*starts[1:], table_end - 1], strict=True):
        assert b - a <= 3, lines[a]
    assert "MOCK CRM: T-2011 assigned to security" in text and "(urgent)" in text
    assert "outcome unknown (unresolved): 0  reconciled by a person: 1" in text


def test_reconcile_command_follows_the_gateway_record(tmp_path, capsys):
    from datetime import UTC, datetime

    from deskflow.pipeline import Desk, run_batch

    run_batch(Desk(tmp_path, lambda: datetime(2026, 1, 1, tzinfo=UTC)))  # no scripted review
    base = ["--workdir", str(tmp_path), "--fixed-clock", "review", "reconcile", "AUTO-0003",
            "--reviewer", "Tester", "--evidence", "mock gateway report"]
    code, _ = run(base + ["--outcome", "failed"])
    assert code == 1 and "gateway recorded the side effect" in capsys.readouterr().err
    code, text = run(base + ["--outcome", "succeeded"])
    assert code == 0 and "AUTO-0003 -> EXECUTED" in text
