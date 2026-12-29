"""Guardrail: validation and safety checks for AI output.

Untrusted AI output passes through mandatory stages: parse → schema → semantic
rules → tool permissions → risk. The result is one explicit verdict: PROCEED,
ESCALATE or REJECT. Guardrail never executes anything the model asks for.
"""

from guardrail.contracts import GuardedOutput, OutputContract, Rule, ToolRequest
from guardrail.engine import Guardrail, RunResult, Stage, ValidationOutcome, Verdict
from guardrail.escalation import (
    DecisionError,
    EscalationQueue,
    QueueCorruptedError,
    QueueError,
    State,
)
from guardrail.money import Money, to_money
from guardrail.parsing import ParseError, parse_json_object
from guardrail.policy import PolicyDecision, ToolGrant, ToolPolicy
from guardrail.review import ExecutionResult, execute_approved
from guardrail.screening import screen_text

__all__ = [
    "DecisionError",
    "EscalationQueue",
    "ExecutionResult",
    "GuardedOutput",
    "Guardrail",
    "Money",
    "OutputContract",
    "ParseError",
    "PolicyDecision",
    "QueueCorruptedError",
    "QueueError",
    "Rule",
    "RunResult",
    "Stage",
    "State",
    "ToolGrant",
    "ToolPolicy",
    "ToolRequest",
    "ValidationOutcome",
    "Verdict",
    "execute_approved",
    "parse_json_object",
    "screen_text",
    "to_money",
]
