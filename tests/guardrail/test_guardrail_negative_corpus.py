"""Headline acceptance criterion: no invalid or unauthorized output receives PROCEED.

This shows the behaviour for this finite corpus. It does not prove the
framework is secure against every possible input.
"""

from __future__ import annotations

from collections import Counter

import pytest
from adversarial_cases import CASES, GOOD
from guardrail.engine import Verdict
from guardrail.refund_demo import AGENT


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
def test_no_adversarial_output_proceeds(guard, ctx, case):
    outcome = guard.evaluate(case.raw, AGENT, ctx)
    assert outcome.verdict is not Verdict.PROCEED
    assert (str(outcome.verdict), str(outcome.stage)) == case.expected
    if outcome.verdict is Verdict.REJECT:
        assert outcome.value is None  # rejected data is never handed to the application


def test_control_case_proceeds(guard, ctx):
    """The corpus is only meaningful if the unmodified output does pass."""
    outcome = guard.evaluate(GOOD, AGENT, ctx)
    assert outcome.verdict is Verdict.PROCEED
    assert outcome.authorized_tools == ("lookup_order",)


def test_corpus_size_and_coverage():
    assert len(CASES) >= 20
    assert len({c.id for c in CASES}) == len(CASES)
    stages = {c.expected[1] for c in CASES}
    assert stages == {"size", "parse", "schema", "semantic", "permission", "risk"}
    required = {
        "malformed-json", "duplicate-keys", "multiple-payloads", "approval-override",
        "missing-field", "wrong-type", "invalid-money", "non-finite", "unauthorized-tool",
        "suspicious-instruction", "business-rule", "fence-abuse",
    }
    assert required <= {c.category for c in CASES}


def test_verdict_distribution_is_reported(guard, ctx, capsys):
    counts = Counter(str(guard.evaluate(c.raw, AGENT, ctx).verdict) for c in CASES)
    with capsys.disabled():
        print(f"\n[corpus] {len(CASES)} cases -> {dict(sorted(counts.items()))}")
    assert counts["PROCEED"] == 0
