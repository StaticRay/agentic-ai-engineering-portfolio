"""P5-R3 in DeskFlow: NF-1 through the real CLI, and the NF-2 operator messages.

NF-1: a rejected refund executed after only the queue file's ``state`` (and its checksum) was
edited. NF-2: when the business ledger was settled but the queue could not be saved, the CLI said
"Refused", and ``review recover`` then said the item's records were complete.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from deskflow import cli
from deskflow.pipeline import Desk, run_batch
from guardrail.escalation import EscalationQueue, _items_hash
from portfolio_core.audit import AuditLog


def fixed():
    return datetime(2026, 1, 1, tzinfo=UTC)


def run(argv):
    lines: list[str] = []
    code = cli.main(argv, out=lines.append)
    return code, "\n".join(lines)


def effects(workdir):
    return json.loads((workdir / "operations.json").read_text(encoding="utf-8"))["data"][
        "effects"]


def operation(workdir, op_id):
    return json.loads((workdir / "operations.json").read_text(encoding="utf-8"))["data"][
        "operations"][op_id]


def item(workdir, item_id):
    envelope = json.loads((workdir / "escalations.json").read_text(encoding="utf-8"))
    return next(i for i in envelope["items"] if i["id"] == item_id)


def batch_only(workdir):
    """The batch without the demo's scripted reviews: ESC-0001 (T-2005, 249.99) is PENDING and
    AUTO-0003 (T-2008) is OUTCOME_UNKNOWN with its refund applied."""
    run_batch(Desk(workdir, fixed))
    assert item(workdir, "ESC-0001")["state"] == "PENDING"
    assert item(workdir, "AUTO-0003")["state"] == "OUTCOME_UNKNOWN"
    return ["--workdir", str(workdir), "--fixed-clock"]


# ---------------------------------------------------------------- NF-1, the reported reproduction
def test_cli_rejected_refund_does_not_execute_after_its_state_is_edited(tmp_path, capsys):
    base = batch_only(tmp_path)
    assert run([*base, "review", "decide", "ESC-0001", "--decision", "reject",
                "--reviewer", "R"])[0] == 0
    path = tmp_path / "escalations.json"
    envelope = json.loads(path.read_text(encoding="utf-8"))
    next(i for i in envelope["items"] if i["id"] == "ESC-0001")["state"] = "APPROVED"
    envelope["items_sha256"] = _items_hash(envelope["items"])
    path.write_text(json.dumps(envelope), encoding="utf-8")
    side_effects = effects(tmp_path)
    capsys.readouterr()
    code, text = run([*base, "review", "execute", "ESC-0001"])
    err = capsys.readouterr().err
    # Before P5-R3: exit 0, "EXECUTED: MOCK refund 249.99 USD for A-2005", one new side effect.
    assert code == 1 and "EXECUTED" not in text
    assert "decision 'reject', not a human approval" in err
    assert effects(tmp_path) == side_effects
    assert "refund:A-2005" not in json.loads(
        (tmp_path / "operations.json").read_text(encoding="utf-8"))["data"]["operations"]
    assert item(tmp_path, "ESC-0001")["state"] == "APPROVED"  # the edit is left as found
    assert run([*base, "audit", "verify"])[0] == 0


def test_cli_genuine_approval_still_executes_once(tmp_path):
    base = batch_only(tmp_path)
    assert run([*base, "review", "decide", "ESC-0001", "--decision", "approve",
                "--reviewer", "R"])[0] == 0
    before = len(effects(tmp_path))
    code, text = run([*base, "review", "execute", "ESC-0001"])
    assert code == 0 and text.startswith("EXECUTED")
    assert len(effects(tmp_path)) == before + 1
    assert run([*base, "review", "execute", "ESC-0001"])[0] == 1  # never twice
    assert len(effects(tmp_path)) == before + 1


# ---------------------------------------------------------------- NF-2 (a), partial reconciliation
def test_ledger_settled_but_queue_not_saved_is_reported_as_incomplete(tmp_path, capsys,
                                                                     monkeypatch):
    base = batch_only(tmp_path)
    side_effects = effects(tmp_path)
    assert operation(tmp_path, "refund:A-2008")["state"] == "STARTED"
    original = EscalationQueue._save

    def broken(self):
        raise OSError("disk full")

    monkeypatch.setattr(EscalationQueue, "_save", broken)
    capsys.readouterr()
    code, _ = run([*base, "review", "reconcile", "AUTO-0003", "--outcome", "succeeded",
                   "--reviewer", "Ops Lead", "--evidence", "gateway report R-1"])
    err = capsys.readouterr().err
    assert code == 1
    assert err.startswith("INCOMPLETE (ledger settled, queue not saved): AUTO-0003: the "
                          "business ledger records refund:A-2008 as COMPLETED")
    assert "Refused" not in err and "still shows OUTCOME_UNKNOWN" in err
    assert operation(tmp_path, "refund:A-2008")["state"] == "COMPLETED"
    assert item(tmp_path, "AUTO-0003")["state"] == "OUTCOME_UNKNOWN"
    # A second attempt while storage is still failing says the same, not "Refused".
    code, _ = run([*base, "review", "reconcile", "AUTO-0003", "--outcome", "succeeded",
                   "--reviewer", "Ops Lead", "--evidence", "gateway report R-1"])
    assert code == 1 and capsys.readouterr().err.startswith("INCOMPLETE (ledger settled")
    monkeypatch.setattr(EscalationQueue, "_save", original)

    code, text = run([*base, "review", "recover", "AUTO-0003", "--reviewer", "Ops Lead"])
    assert code == 0 and "The item is OUTCOME_UNKNOWN" in text
    assert "recover never settles an execution" in text and "review reconcile AUTO-0003" in text
    assert "its audit records are complete" not in text  # the P5-R2 wording

    code, text = run([*base, "review", "reconcile", "AUTO-0003", "--outcome", "succeeded",
                      "--reviewer", "Ops Lead", "--evidence", "gateway report R-1"])
    assert code == 0 and item(tmp_path, "AUTO-0003")["state"] == "EXECUTED"
    assert effects(tmp_path) == side_effects  # nothing re-run or reversed
    assert run([*base, "audit", "verify"])[0] == 0


def test_a_refusal_before_the_ledger_changes_is_still_reported_as_refused(tmp_path, capsys,
                                                                          monkeypatch):
    base = batch_only(tmp_path)
    original = AuditLog.append

    def append(self, event, actor, data=None):
        if event == "execution.reconcile_requested":
            raise PermissionError("injected")
        return original(self, event, actor, data)

    monkeypatch.setattr(AuditLog, "append", append)
    capsys.readouterr()
    code, _ = run([*base, "review", "reconcile", "AUTO-0003", "--outcome", "succeeded",
                   "--reviewer", "Ops Lead", "--evidence", "gateway report R-1"])
    err = capsys.readouterr().err
    assert code == 1 and err.startswith("Refused (failing closed)")
    assert operation(tmp_path, "refund:A-2008")["state"] == "STARTED"
    assert item(tmp_path, "AUTO-0003")["state"] == "OUTCOME_UNKNOWN"


def test_recover_on_a_complete_item_states_its_state(tmp_path):
    base = batch_only(tmp_path)
    code, text = run([*base, "review", "recover", "AUTO-0001", "--reviewer", "Ops Lead"])
    assert code == 0 and text == ("AUTO-0001: nothing to recover; every saved transition has "
                                  "its audit records. The item is EXECUTED.")
