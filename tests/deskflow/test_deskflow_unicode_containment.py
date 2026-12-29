"""P5-R1 (QA-01): malformed Unicode in one ticket's AI output does not stop the batch.

Before P5-R1 an unpaired surrogate in a model response escaped ``Guardrail.evaluate`` as a
``UnicodeEncodeError``, was classified as an unknown (shared) failure and stopped the whole batch,
leaving unrelated tickets unprocessed. Now it is an ordinary, audited rejection of that ticket.
"""

from __future__ import annotations

import pytest
from deskflow.pipeline import run_batch
from deskflow_helpers import (
    R,
    S,
    T,
    audit_records,
    counting,
    make_desk,
    refund,
    status,
    ticket,
    triage,
)
from guardrail.escalation import State
from portfolio_core.audit import verify_log

BAD_TID, GOOD_TID = "T-3101", "T-3102"
SURROGATE_MESSAGE = "Your order A-2001 has shipped \ud800 with tracking TRK-55501."
ESCAPED_MESSAGE = "Your order A-2001 has shipped \\ud800 with tracking TRK-55501."


def batch(tmp_path, bad_output: str):
    tickets = [ticket(BAD_TID, "C-301", "order_question", "Where is A-2001?"),
               ticket(GOOD_TID, "C-304", "refund_request", "A-2004 arrived broken.")]
    responses = {
        BAD_TID: {T: [triage(BAD_TID, "order_status", "A-2001")], S: [bad_output] * 3},
        GOOD_TID: {T: [triage(GOOD_TID, "refund", "A-2004")],
                   R: [refund(GOOD_TID, "A-2004", "42.00")]},
    }
    return make_desk(tmp_path, tickets, responses)


def raw_surrogate_output() -> str:
    # status() serializes with ensure_ascii, so build the raw text with a literal surrogate.
    return status(BAD_TID, "A-2001", "shipped", "TRK-55501", "MSG").replace(
        '"MSG"', '"' + SURROGATE_MESSAGE + '"')


@pytest.mark.parametrize("bad_output", [
    pytest.param(raw_surrogate_output(), id="raw-surrogate"),
    pytest.param(status(BAD_TID, "A-2001", "shipped", "TRK-55501", "MSG").replace(
        '"MSG"', '"' + ESCAPED_MESSAGE + '"'), id="json-escaped-surrogate"),
])
def test_batch_continues_after_invalid_unicode_output(tmp_path, bad_output):
    desk = batch(tmp_path, bad_output)
    calls = counting(desk)
    report = run_batch(desk)
    out = {o.ticket_id: o for o in report.outcomes}

    assert report.stopped is None and report.exit_code == 0
    assert out[BAD_TID].status == "REJECTED" and out[BAD_TID].verdict == "REJECT"
    assert not out[BAD_TID].executed
    assert out[GOOD_TID].status == "AUTO EXECUTED"  # the unrelated ticket was still handled

    effects = desk.ledger.read()["effects"]
    assert len(effects) == 1 and "A-2004" in effects[0]["effect"]  # only the valid refund
    assert len(calls) == 1  # one action invocation: the valid refund, never the rejected ticket
    items = desk.queue.list()
    assert all(i.subject != BAD_TID for i in items)  # nothing queued for the bad output
    assert [i.state for i in items if i.subject == GOOD_TID] == [State.EXECUTED]


def test_rejection_is_audited_without_the_malformed_text(tmp_path):
    desk = batch(tmp_path, raw_surrogate_output())
    run_batch(desk)
    raw = desk.audit.path.read_text(encoding="utf-8")
    assert "\ud800" not in raw and "\\ud800" not in raw
    assert "has shipped" not in raw  # model output text is never copied into the audit log
    attempts = [r["data"] for r in audit_records(desk)
                if r["event"] == "guardrail.attempt" and r["data"].get("subject") == BAD_TID
                and r["actor"] == "status_agent"]
    assert [a["stage"] for a in attempts] == ["parse"] * 3
    assert all(a["errors"] == ["response is not valid Unicode text (unpaired surrogate)"]
               for a in attempts)
    assert verify_log(desk.audit.path).ok


def test_audit_failure_while_rejecting_invalid_unicode_stops_the_batch(tmp_path, monkeypatch):
    desk = batch(tmp_path, raw_surrogate_output())
    calls = counting(desk)
    original = desk.audit.append

    def append(event, actor, data=None):
        if event == "guardrail.attempt" and actor == "status_agent":
            raise OSError("audit device unavailable")
        return original(event, actor, data)

    monkeypatch.setattr(desk.audit, "append", append)
    report = run_batch(desk)
    out = {o.ticket_id: o for o in report.outcomes}

    assert report.exit_code == 3 and report.stopped  # shared failure: fail closed
    assert out[GOOD_TID].status == "NOT PROCESSED"
    assert calls == [] and desk.ledger.read()["effects"] == []
