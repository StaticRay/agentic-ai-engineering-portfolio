"""P2-R1 / R1 (finding F1): every failure inside validation becomes an explicit, audited,
non-proceed verdict. Unexpected internal failures are flagged for investigation and never queued
for human approval."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from adversarial_cases import GOOD
from guardrail.contracts import GuardedOutput, OutputContract, Rule
from guardrail.engine import Guardrail, Stage, Verdict
from guardrail.parsing import DEFAULT_MAX_DEPTH, ParseError, parse_json_object
from guardrail.policy import ToolGrant, ToolPolicy
from guardrail.refund_demo import AGENT, REFUND_CONTRACT, REFUND_POLICY
from guardrail_helpers import client_with
from portfolio_core.audit import AuditError
from pydantic import field_validator

REQ_PROMPT = "Recommend an action for ticket T-1001."


def run(guard, ctx, *responses):
    from portfolio_core.llm import LLMRequest

    return guard.run(client_with(*responses), LLMRequest(agent=AGENT, prompt=REQ_PROMPT), ctx,
                     subject="T-1001")


def events(audit):
    return [json.loads(x) for x in audit.path.read_text(encoding="utf-8").splitlines()]


def nested(depth: int) -> str:
    """A refund output whose reason sits inside ``depth`` levels of objects."""
    inner = '"x"'
    for _ in range(depth - 1):
        inner = '{"k": ' + inner + "}"
    return GOOD[:-1] + ', "extra": ' + inner + "}"


# ---------------------------------------------------------------- 1. 5,000-digit integer
def test_huge_integer_is_rejected_not_raised(guard, ctx):
    raw = '{"x": ' + "9" * 5000 + "}"
    outcome = guard.evaluate(raw, AGENT, ctx)
    assert (outcome.verdict, outcome.stage, outcome.internal_error) == (
        Verdict.REJECT, Stage.PARSE, False)
    assert "invalid JSON value" in outcome.errors[0]


def test_huge_integer_through_run_is_audited_and_not_queued(guard, ctx, audit, queue):
    result = run(guard, ctx, '{"x": ' + "9" * 5000 + "}", GOOD)
    assert (result.verdict, result.attempts) == (Verdict.PROCEED, 2)  # retried, then fixed
    assert [e["data"]["stage"] for e in events(audit) if e["event"] == "guardrail.attempt"] == [
        "parse", "complete"]
    assert queue.list() == []


# ---------------------------------------------------------------- 2. oversized payload
def test_oversized_payload_is_rejected_before_parsing(guard, ctx):
    outcome = guard.evaluate(" " * 7_990 + GOOD, AGENT, ctx)
    assert (outcome.verdict, outcome.stage) == (Verdict.REJECT, Stage.SIZE)


# ---------------------------------------------------------------- 3. nesting depth
def test_nesting_at_the_limit_parses_and_beyond_is_rejected():
    assert DEFAULT_MAX_DEPTH == 16
    assert parse_json_object(nested(DEFAULT_MAX_DEPTH))  # exactly at the limit: allowed
    with pytest.raises(ParseError, match="nesting depth"):
        parse_json_object(nested(DEFAULT_MAX_DEPTH + 1))


def test_excessive_nesting_is_a_parse_rejection(guard, ctx):
    outcome = guard.evaluate(nested(40), AGENT, ctx)
    assert (outcome.verdict, outcome.stage) == (Verdict.REJECT, Stage.PARSE)
    assert "nesting depth" in outcome.errors[0]


def test_decoder_stack_overflow_becomes_parse_error():
    with pytest.raises(ParseError, match="nested too deeply"):
        parse_json_object('{"a":' + "[" * 200_000 + "]" * 200_000 + "}")


# ---------------------------------------------------------------- 4-6. failing evaluators
def _boom(*_args):
    raise KeyError("lookup table missing")


def guard_with(audit, queue, **contract_changes) -> Guardrail:
    policy = contract_changes.pop("policy", REFUND_POLICY)
    return Guardrail(replace(REFUND_CONTRACT, **contract_changes), policy, audit,
                     escalate=queue.create)


@pytest.mark.parametrize(
    ("label", "changes", "stage"),
    [
        ("semantic rule", {"rules": REFUND_CONTRACT.rules + (Rule("buggy", _boom),)},
         Stage.SEMANTIC),
        ("risk check", {"risk_checks": (Rule("buggy", _boom),)}, Stage.RISK),
        ("permission constraint",
         {"policy": ToolPolicy({AGENT: {"lookup_order": ToolGrant(
             frozenset({"order_id"}), frozenset({"order_id"}), _boom)}})},
         Stage.PERMISSION),
    ],
)
def test_evaluator_exceptions_are_contained(audit, queue, ctx, label, changes, stage):
    guard = guard_with(audit, queue, **changes)
    outcome = guard.evaluate(GOOD, AGENT, ctx)
    assert outcome.verdict is Verdict.REJECT and outcome.stage is stage
    assert outcome.internal_error and not outcome.retryable and not outcome.authorized
    assert "flagged for investigation" in outcome.errors[0]
    assert "lookup table missing" not in outcome.errors[0]  # sanitized: type only

    result = run(guard, ctx, GOOD, GOOD)
    assert result.verdict is Verdict.REJECT and result.attempts == 1  # internal: not retried
    assert result.needs_investigation and result.escalation_id is None
    assert queue.list() == []  # never offered to a human for approval
    verdict = [e for e in events(audit) if e["event"] == "guardrail.verdict"][-1]["data"]
    assert verdict["internal_error"] is True and verdict["stage"] == str(stage)


def test_unexpected_schema_failure_is_contained(audit, queue, ctx):
    class Buggy(GuardedOutput):
        ticket_id: str

        @field_validator("ticket_id")
        @classmethod
        def explode(cls, value):
            raise RuntimeError("bug in validator")  # not a ValueError: Pydantic re-raises it

    guard = Guardrail(OutputContract(name="buggy", model=Buggy), ToolPolicy(), audit)
    outcome = guard.evaluate('{"ticket_id": "T-1"}', AGENT, ctx)
    assert (outcome.verdict, outcome.stage, outcome.internal_error) == (
        Verdict.REJECT, Stage.SCHEMA, True)


def test_base_exceptions_are_not_swallowed(audit, queue, ctx):
    def interrupt(*_):
        raise KeyboardInterrupt

    guard = guard_with(audit, queue, rules=(Rule("interrupt", interrupt),))
    with pytest.raises(KeyboardInterrupt):
        guard.evaluate(GOOD, AGENT, ctx)


# ---------------------------------------------------------------- 20a. audit failure in run()
def test_audit_failure_blocks_and_is_reported_honestly(guard, ctx, monkeypatch):
    def broken(*_a, **_k):
        raise AuditError("disk full")

    monkeypatch.setattr(guard.audit, "append", broken)
    result = run(guard, ctx, GOOD)
    assert result.verdict is Verdict.REJECT  # a valid output, but it cannot be audited
    assert result.audited is False and "disk full" in result.infrastructure_error


def test_queue_failure_during_escalation_blocks(guard, monkeypatch):
    from guardrail_helpers import HIGH, HIGH_OUTPUT

    def broken():
        raise OSError("read-only file system")

    monkeypatch.setattr(guard._escalate.__self__, "_save", broken)
    result = run(guard, HIGH, HIGH_OUTPUT)
    assert result.verdict is Verdict.REJECT and result.escalation_id is None
    assert "read-only" in result.infrastructure_error


def test_internal_failure_outside_stages_is_audited_and_sanitized(audit, queue):
    """A context_view that cannot read the context fails while building the review binding."""
    from guardrail_helpers import HIGH, HIGH_OUTPUT

    def broken_view(_ctx):
        raise TypeError("customer secret 42 leaked in message")

    guard = guard_with(audit, queue, context_view=broken_view)
    result = run(guard, HIGH, HIGH_OUTPUT)
    assert result.verdict is Verdict.REJECT and result.needs_investigation
    assert result.audited is True and result.escalation_id is None and queue.list() == []
    last = events(audit)[-1]
    assert last["event"] == "guardrail.verdict" and last["data"]["stage"] == "internal"
    assert last["data"]["error_type"] == "TypeError"
    assert "secret" not in audit.path.read_text(encoding="utf-8")
