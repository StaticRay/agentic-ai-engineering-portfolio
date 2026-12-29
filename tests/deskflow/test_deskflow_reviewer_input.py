"""P5-R1 (QA-05, QA-11): the DeskFlow review commands refuse invalid reviewer and evidence input.

Refusal happens before either layer changes: no decision, no reconciliation, no queue, ledger,
store or audit change, and no side effect. Evidence is never truncated to make it fit.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from deskflow import cli
from deskflow.pipeline import Desk, run_batch
from guardrail.escalation import State


def run(argv):
    lines: list[str] = []
    code = cli.main(argv, out=lines.append)
    return code, "\n".join(lines)


def snapshot(directory):
    return {p.name: p.read_bytes() for p in sorted(directory.iterdir()) if p.is_file()}


@pytest.fixture
def batch_without_reviews(tmp_path):
    desk = Desk(tmp_path, lambda: datetime(2026, 1, 1, tzinfo=UTC))
    run_batch(desk)  # no scripted reviewer: review items stay PENDING, AUTO-0003 is unresolved
    pending = [i.id for i in desk.queue.list() if i.state is State.PENDING]
    assert pending and desk.queue.get("AUTO-0003").state is State.OUTCOME_UNKNOWN
    return tmp_path, pending[0]


@pytest.mark.parametrize("reviewer", ["", "   ", "r" * 65, "r" * 98, "Tester\nroot"],
                         ids=["empty", "whitespace", "65-chars", "98-chars", "newline"])
def test_decide_refuses_invalid_reviewer(batch_without_reviews, capsys, reviewer):
    workdir, item_id = batch_without_reviews
    base = ["--workdir", str(workdir), "--fixed-clock", "review", "decide", item_id,
            "--decision", "reject", "--reviewer"]
    capsys.readouterr()
    before = snapshot(workdir)
    code, text = run([*base, reviewer])
    err = capsys.readouterr().err
    assert code == 1 and text == ""
    assert err.startswith("Refused (failing closed): reviewer must be 1-64 printable characters")
    assert "Traceback" not in err and "ValidationError" not in err
    assert snapshot(workdir) == before

    code, text = run([*base, "Tester"])
    assert code == 0 and "REJECTED" in text  # a valid reviewer still works


@pytest.mark.parametrize(("reviewer", "evidence", "message"), [
    ("Tester", "e" * 1001, "evidence is longer than 1000 characters"),
    ("Tester", "   ", "reconciliation requires a reviewer and evidence"),
    ("", "mock gateway report", "reconciliation requires a reviewer and evidence"),
    ("r" * 98, "mock gateway report", "reviewer must be 1-64 printable characters"),
])
def test_reconcile_refuses_invalid_input_and_settles_nothing(batch_without_reviews, capsys,
                                                             reviewer, evidence, message):
    workdir, _ = batch_without_reviews
    base = ["--workdir", str(workdir), "--fixed-clock", "review", "reconcile", "AUTO-0003",
            "--outcome", "succeeded"]
    capsys.readouterr()
    before = snapshot(workdir)
    code, _ = run([*base, "--reviewer", reviewer, "--evidence", evidence])
    err = capsys.readouterr().err
    assert code == 1 and message in err
    assert "Traceback" not in err and "e" * 100 not in err  # the evidence is not echoed
    assert snapshot(workdir) == before  # queue, ledger (still STARTED), store and audit intact

    code, text = run([*base, "--reviewer", "Tester", "--evidence", "e" * 1000])
    assert code == 0 and "AUTO-0003 -> EXECUTED" in text  # at the limit: accepted, whole
