"""Acting on a human-approved escalation.

``execute_approved`` follows these steps:

1. The item must be an APPROVED ``review_decision`` whose decision is bound to the item's
   binding (its stored output, contract, policy, context and risk reasons).
2. **Every** stage runs again, including risk. An approval never skips a stage.
3. A hard validation, permission or internal failure means the item is **BLOCKED**. Nothing
   executes, and no new review is created: a human cannot approve past a hard constraint.
4. The *current* binding is computed and compared with the approved one. If anything differs
   (output, contract, policy, business context or the risk reasons), the approval is stale.
   The item becomes **SUPERSEDED** and one fresh review is created, linked through
   ``supersedes`` (decision D5). Repeat calls never create a second replacement.
5. Otherwise **EXECUTING** is persisted *before* the action runs. If that write fails, the
   action is not invoked (decision D6).
6. The action receives a stable idempotency key (``ESC-nnnn:<binding prefix>``).
   * It returns: EXECUTED is persisted. If that write fails, the item stays EXECUTING on disk, is
     never re-run automatically, and the result reports ``state_recorded=False``.
   * It raises ``Exception``: the item becomes OUTCOME_UNKNOWN and needs reconciliation.
   * The process dies, or a ``BaseException`` escapes: the item stays EXECUTING and needs
     reconciliation.

This is single-process local persistence, not a distributed transaction. **Exactly-once
external execution is not guaranteed.** At most one *automatic* invocation per approval is.
A real integration needs the downstream system to honour the idempotency key and
provide a way to look up what actually happened.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from portfolio_core.audit import AuditError

from guardrail.contracts import GuardedOutput
from guardrail.engine import Guardrail, GuardrailInfrastructureError, Verdict
from guardrail.escalation import DecisionError, EscalationQueue, State
from guardrail.fingerprint import plain

Action = Callable[[GuardedOutput, str], str]

BINDING_FIELDS = ("agent", "request_sha256", "output_sha256", "contract", "policy",
                  "context_sha256", "risk_reasons")


@dataclass(frozen=True)
class ExecutionResult:
    item_id: str
    executed: bool
    state: State
    detail: str
    replacement_id: str | None = None
    state_recorded: bool = True


def changed_fields(approved: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """Names of binding fields that differ. Unknown keys are compared too, never ignored."""
    extra = sorted((set(approved) | set(current)) - set(BINDING_FIELDS) - {"context"})
    return [f for f in (*BINDING_FIELDS, *extra) if approved.get(f) != current.get(f)]


def execute_approved(
    queue: EscalationQueue, guardrail: Guardrail, item_id: str, context: Any, action: Action,
) -> ExecutionResult:
    item = queue.get(item_id)
    if item.kind != "review_decision":
        raise DecisionError(f"{item_id} is {item.kind}; there is no AI action to execute")
    if item.state is not State.APPROVED:
        raise DecisionError(f"{item_id} is {item.state}; only APPROVED items can execute")
    if item.contract != guardrail.contract.name:
        raise DecisionError(f"{item_id} belongs to contract {item.contract!r}")
    if (item.raw_output is None or item.binding is None or item.decision is None
            or item.decision.binding_sha256 != item.binding_sha256):
        raise DecisionError(f"{item_id} has no approval bound to a stored output")
    if item.raw_sha256 != item.binding.get("output_sha256"):
        reason = "stored output does not match the approved output"
        queue.block(item_id, reason)
        return ExecutionResult(item_id, False, State.BLOCKED, reason)

    # 1-2. Full revalidation: every stage, risk included.
    outcome = guardrail.evaluate(item.raw_output, item.agent, context)
    if outcome.verdict is Verdict.REJECT or outcome.value is None:
        kind = "internal error" if outcome.internal_error else "hard check failed"
        reason = f"revalidation {kind} at {outcome.stage}: {'; '.join(outcome.errors)}"
        queue.block(item_id, reason)
        return ExecutionResult(item_id, False, State.BLOCKED, reason)

    # 3. Compare the decision context with what the human approved.
    try:
        current = guardrail.binding(
            agent=item.agent, request_sha256=item.binding["request_sha256"],
            output_sha256=outcome.output_sha256, context=context,
            risk_reasons=outcome.risk_reasons)
    except Exception as exc:  # noqa: BLE001 - e.g. context_view cannot read this context
        reason = f"cannot compute current binding ({type(exc).__name__})"
        queue.block(item_id, reason)
        return ExecutionResult(item_id, False, State.BLOCKED, reason)
    current = plain(current)
    diff = changed_fields(item.binding, current)
    if diff:
        reason = f"approval is stale; changed: {', '.join(diff)}"
        reasons = list(outcome.risk_reasons) + [f"renewed review required ({reason})"]
        replacement = queue.create(
            kind="review_decision", agent=item.agent, subject=item.subject,
            raw_output=item.raw_output, reasons=reasons, contract=item.contract,
            binding=current, supersedes=item_id)
        queue.supersede(item_id, replacement, reason)
        return ExecutionResult(item_id, False, State.SUPERSEDED, reason, replacement)

    # 4. Persist EXECUTING before the action. The audit record comes first, so an audit failure
    #    means the action is never attempted.
    key = f"{item_id}:{item.binding_sha256[:16]}"
    try:
        queue.audit.append("execution.requested", "guardrail",
                           {"id": item_id, "execution_key": key})
    except (AuditError, OSError) as exc:
        raise GuardrailInfrastructureError(
            f"audit unavailable; {item_id} not executed and still APPROVED") from exc
    try:
        queue.begin_execution(item_id, key)
    except (OSError, DecisionError) as exc:
        raise GuardrailInfrastructureError(
            f"could not persist EXECUTING for {item_id}; action NOT invoked") from exc

    # 5. Invoke the action. This is the only automatic invocation for this approval.
    try:
        detail = action(outcome.value, key)
    except Exception as exc:  # noqa: BLE001 - outcome is unknown, record it, never retry
        note = f"action raised {type(exc).__name__}; outcome unknown, reconciliation required"
        recorded = _finish(queue, item_id, State.OUTCOME_UNKNOWN, note)
        return ExecutionResult(item_id, False,
                               State.OUTCOME_UNKNOWN if recorded else State.EXECUTING, note,
                               state_recorded=recorded)

    recorded = _finish(queue, item_id, State.EXECUTED, detail)
    if not recorded:
        detail = (f"{detail} [WARNING: EXECUTED could not be persisted; item remains EXECUTING "
                  "and will not run again; reconcile it]")
    return ExecutionResult(item_id, True, State.EXECUTED if recorded else State.EXECUTING,
                           detail, state_recorded=recorded)


def _finish(queue: EscalationQueue, item_id: str, state: State, note: str) -> bool:
    """Persist the final state and audit it. Returns False if the state could not be saved."""
    try:
        queue.finish_execution(item_id, state, note)
    except OSError:
        return False
    try:
        queue.audit.append(f"execution.{state.lower()}", "guardrail",
                           {"id": item_id, "note": note})
    except (AuditError, OSError) as exc:
        raise GuardrailInfrastructureError(
            f"{item_id} is {state} on disk, but its audit record could not be written") from exc
    return True
