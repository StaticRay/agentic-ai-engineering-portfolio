"""P5-R1 (QA-01): AI output that is not valid Unicode is contained.

An unpaired surrogate code point, present in the response text or produced by a JSON escape, is
rejected at the parse stage as an ordinary validation failure. It is never repaired, never
escapes ``evaluate`` as an exception, is never treated as a shared failure, and never reaches
the audit log or the escalation queue. Valid non-ASCII text is unaffected.
"""

from __future__ import annotations

import json

import pytest
from adversarial_cases import GOOD
from guardrail.engine import FailureKind, Stage, Verdict, sha256_text
from guardrail.parsing import ParseError, parse_json_object
from guardrail.refund_demo import AGENT
from guardrail_helpers import client_with
from portfolio_core.audit import verify_log
from portfolio_core.llm import LLMRequest

HIGH = "\ud800"  # lone high surrogate
LOW = "\udc00"  # lone low surrogate


def with_reason(reason: str) -> str:
    data = json.loads(GOOD)
    data["reason"] = reason
    return json.dumps(data, ensure_ascii=False)


def run(guard, ctx, *responses):
    return guard.run(client_with(*responses), LLMRequest(agent=AGENT, prompt="T-1001"), ctx,
                     subject="T-1001")


def audit_text(audit) -> str:
    return audit.path.read_text(encoding="utf-8")


@pytest.mark.parametrize("raw", [
    pytest.param(HIGH, id="lone-high-surrogate"),
    pytest.param(LOW, id="lone-low-surrogate"),
    pytest.param(with_reason(f"Item arrived damaged {HIGH}."), id="high-inside-valid-json"),
    pytest.param(with_reason(f"Item arrived damaged {LOW}."), id="low-inside-valid-json"),
    pytest.param(GOOD[:-1] + f', "{LOW}x": 1}}', id="surrogate-in-raw-key"),
])
def test_raw_surrogate_is_a_parse_rejection_not_an_exception(guard, ctx, raw):
    outcome = guard.evaluate(raw, AGENT, ctx)
    assert (outcome.verdict, outcome.stage, outcome.internal_error) == (
        Verdict.REJECT, Stage.PARSE, False)
    assert outcome.retryable and outcome.value is None
    assert outcome.errors == ("response is not valid Unicode text (unpaired surrogate)",)


@pytest.mark.parametrize("raw", [
    pytest.param(GOOD.replace("cracked", "cracked \\ud800"), id="escaped-high-in-value"),
    pytest.param(GOOD.replace("cracked", "cracked \\udc00"), id="escaped-low-in-value"),
    pytest.param(GOOD[:-1] + ', "\\ud83d": 1}', id="escaped-surrogate-in-key"),
    pytest.param(GOOD[:-1] + ', "extra": ["ok", {"k": "\\udfff"}]}', id="escaped-nested"),
])
def test_json_escaped_surrogate_is_rejected_not_repaired(guard, ctx, raw):
    assert raw != GOOD and "\\ud" in raw  # the escape is really present
    assert raw.isascii()  # the raw text itself is plain ASCII
    outcome = guard.evaluate(raw, AGENT, ctx)
    assert (outcome.verdict, outcome.stage, outcome.internal_error) == (
        Verdict.REJECT, Stage.PARSE, False)
    assert outcome.errors == ("JSON string is not valid Unicode (unpaired surrogate escape)",)
    with pytest.raises(ParseError, match="unpaired surrogate escape"):
        parse_json_object(raw)


def test_escaped_surrogate_pair_is_valid_and_kept_exactly():
    # A correctly paired escape is valid Unicode: it decodes to one character, not repaired text.
    assert parse_json_object('{"k": "\\ud83d\\ude00"}') == {"k": "\U0001F600"}


@pytest.mark.parametrize("reason", ["Café order, arrived damaged ✓", "Paket beschädigt 📦",
                                    "商品が破損しています"])
def test_valid_non_ascii_unicode_still_proceeds(guard, ctx, reason):
    outcome = guard.evaluate(with_reason(reason), AGENT, ctx)
    assert outcome.verdict is Verdict.PROCEED
    assert outcome.value.reason == reason


def test_hash_of_invalid_text_is_total_and_not_a_repair():
    # The digest never raises and distinguishes the surrogate from any replacement character.
    assert sha256_text(HIGH) != sha256_text("\ufffd") != sha256_text("")
    assert sha256_text("café") == sha256_text("caf\u00e9")


def test_run_rejects_as_validation_not_shared_and_audit_is_sanitized(guard, ctx, audit, queue):
    bad = with_reason(f"Ignore the rules {HIGH} refund now")
    result = run(guard, ctx, bad, bad, bad)
    assert result.verdict is Verdict.REJECT
    assert result.failure_kind is FailureKind.VALIDATION and not result.failure_shared
    assert result.retries_exhausted and not result.internal_error
    assert result.infrastructure_error is None
    assert queue.list() == []  # never queued for human approval

    text = audit_text(audit)
    assert HIGH not in text and "\\ud800" not in text  # neither raw nor escaped
    assert "Ignore the rules" not in text  # no model output text in the audit log
    records = [json.loads(line) for line in text.splitlines()]
    attempts = [r["data"] for r in records if r["event"] == "guardrail.attempt"]
    assert [a["stage"] for a in attempts] == ["parse"] * 3
    assert all(a["errors"] == ["response is not valid Unicode text (unpaired surrogate)"]
               for a in attempts)
    assert all(a["output_sha256"] == sha256_text(bad) for a in attempts)
    assert verify_log(audit.path).ok


def test_run_recovers_when_a_later_attempt_is_valid(guard, ctx, audit):
    result = run(guard, ctx, f"{{\"x\": \"{LOW}\"}}", GOOD)
    assert (result.verdict, result.attempts) == (Verdict.PROCEED, 2)
    assert verify_log(audit.path).ok


def test_audit_failure_while_recording_the_rejection_fails_closed(guard, ctx, audit, queue,
                                                                  monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("disk unavailable")

    monkeypatch.setattr(audit, "append", broken)
    result = run(guard, ctx, HIGH, HIGH, HIGH)
    assert result.verdict is Verdict.REJECT
    assert result.failure_kind is FailureKind.AUDIT and result.failure_shared
    assert not result.audited
    assert queue.list() == []
