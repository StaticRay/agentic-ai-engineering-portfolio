from __future__ import annotations

import pytest
from guardrail.engine import Guardrail
from guardrail.escalation import EscalationQueue
from guardrail.refund_demo import ORDERS, REFUND_CONTRACT, REFUND_POLICY, RefundContext
from guardrail_helpers import make_clock
from portfolio_core.audit import AuditLog


@pytest.fixture
def ctx():
    return RefundContext("T-1001", ORDERS["A-1001"])


@pytest.fixture
def audit(tmp_path):
    return AuditLog(tmp_path / "audit.jsonl", clock=make_clock())


@pytest.fixture
def queue(tmp_path, audit):
    return EscalationQueue(tmp_path / "escalations.json", audit, clock=make_clock())


@pytest.fixture
def guard(audit, queue):
    return Guardrail(REFUND_CONTRACT, REFUND_POLICY, audit, max_retries=2, escalate=queue.create)
