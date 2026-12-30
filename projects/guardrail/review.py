"""Acting on validated AI output: human-approved items and automatic (PROCEED) actions.

Two entry points share one execution core:

* ``execute_approved``: an APPROVED ``review_decision`` item (a human said yes).
* ``execute_proceed``: a PROCEED ``RunResult`` that application code wants to act on without a
  human (P3, G1). The output is re-validated, recorded as an ``auto_execution`` item in state
  AUTHORIZED, and executed through the same core. ``execute_authorized`` resumes such an item
  later (for example after a crash before EXECUTING was written).

The core follows these steps:

1. The item must have the right kind and state (APPROVED or AUTHORIZED), and its decision or
   authorization must be bound to the item's binding. The state alone is not enough (P5-R2,
   FR-01): the verified audit log must hold the decision's or authorization's completion record,
   bound to the item as stored now, and nothing in that log may show that the authorization was
   used, replaced, blocked or contradicted since (P5-R4, NF-7). Otherwise
   ``AuthorizationEvidenceError`` refuses, and nothing changes. If an earlier supersession was
   interrupted after its replacement was saved, it is finished here and nothing executes. If it
   was interrupted before that, the item is still withdrawn: step 5 supersedes it even when the
   approved context has returned (P5-R5, NF-17).
2. The Guardrail is chosen by the item's stored contract name from a trusted
   ``GuardrailRegistry`` (G2). AI output never chooses the contract.
3. The current context comes from the caller, or from a ``context_resolver`` called now (G3).
   A ``ContextLookupError`` (ticket-local, e.g. the order no longer exists) BLOCKS the item.
   Any other resolver exception leaves the item unchanged and raises ``GuardrailContextError``
   (kind UNKNOWN) naming only the exception type.
4. **Every** stage runs again, including risk. A hard failure BLOCKS the item; no new review.
5. The current binding is compared with the bound one. If anything differs, the item is
   SUPERSEDED, once (``escalation.supersede_requested`` is audited before the replacement):
   * a human-approved item gets a fresh human review (D5);
   * an automatic item gets a fresh automatic authorization only if current policy
     independently gives PROCEED, otherwise a human review. Automatic replacement chains are
     limited to ``MAX_AUTO_SUPERSESSIONS``; past that the item is BLOCKED. Each call performs
     at most one supersession and then returns, so there is no loop.
6. Otherwise ``execution.requested`` is audited and **EXECUTING** is persisted *before* the
   action runs (D6). If either fails, the action is not invoked and the item stays ready. Then
   ``execution.started`` is audited: the durable evidence that the authorization is used. If that
   fails, the action is not invoked either, but the item stays EXECUTING until reconciled.
7. The action receives ``execution_key(item)``, a stable idempotency key.
   * It returns: EXECUTED. If that write fails, the item stays EXECUTING, is never re-run
     automatically, and the result reports ``state_recorded=False``.
   * It raises ``ActionRefused``: the downstream system definitively did nothing, so the item
     becomes EXECUTION_FAILED.
   * It raises any other ``Exception``: OUTCOME_UNKNOWN; reconciliation required.
   * The process dies, or a ``BaseException`` escapes: the item stays EXECUTING.

Shared-infrastructure failures raise ``GuardrailInfrastructureError`` subclasses whose ``kind``
(AUDIT, QUEUE, UNKNOWN) is set by exception type. ``ExecutionResult.failure_kind`` reports
ticket-local outcomes (VALIDATION, INTERNAL).

This is single-process local persistence, not a distributed transaction. **Exactly-once
external execution is not guaranteed.** At most one *automatic* invocation per authorization
or approval is, as long as the audit log is intact: a queue file that was edited or restored
alone is caught by comparing it with the log, but restoring both files together is not. A
time-of-check to time-of-use window remains between revalidation and the
downstream action. A real integration needs the downstream system to honour the idempotency
key, to detect repeated business operations, and to provide a way to look up what happened.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from portfolio_core.audit import AuditError

from guardrail.contracts import GuardedOutput
from guardrail.engine import (
    FailureKind,
    Guardrail,
    GuardrailAuditError,
    GuardrailContextError,
    GuardrailQueueError,
    RunResult,
    Verdict,
    sha256_text,
)
from guardrail.escalation import (
    MAX_AUTO_SUPERSESSIONS,
    AuditIncompleteError,
    DecisionError,
    EscalationItem,
    EscalationQueue,
    QueueCorruptedError,
    State,
    execution_key,
)
from guardrail.fingerprint import plain

Action = Callable[[GuardedOutput, str], str]

BINDING_FIELDS = ("agent", "request_sha256", "output_sha256", "contract", "policy",
                  "context_sha256", "risk_reasons")


class ActionRefused(Exception):
    """Raised by an action when the downstream system *definitively* did not act.

    Only for refusals the integration can prove, such as a conflicting idempotency payload
    detected before any side effect. Anything uncertain must raise another exception, which
    leads to OUTCOME_UNKNOWN instead.
    """


class ContextLookupError(Exception):
    """Raised by a context resolver when *this* item's context cannot be found (ticket-local)."""


@dataclass(frozen=True)
class ContextKey:
    """What a context resolver is told about the item whose context it must load."""

    contract: str
    agent: str
    subject: str


ContextResolver = Callable[[ContextKey], Any]


@dataclass(frozen=True)
class ExecutionResult:
    item_id: str | None
    executed: bool
    state: State | None
    detail: str
    replacement_id: str | None = None
    state_recorded: bool = True
    failure_kind: FailureKind | None = None


class GuardrailRegistry:
    """Trusted application configuration: contract name -> the Guardrail that enforces it.

    Entries whose key differs from the Guardrail's own contract name are refused, and so are
    unknown names. The name used for lookup comes from the stored item (written by Guardrail when
    the item was created), never from AI output.
    """

    def __init__(self, guardrails: Iterable[Guardrail] | Mapping[str, Guardrail]) -> None:
        pairs = guardrails.items() if isinstance(guardrails, Mapping) else (
            (g.contract.name, g) for g in guardrails)
        self._by_name: dict[str, Guardrail] = {}
        for name, guard in pairs:
            if guard.contract.name != name:
                raise ValueError(f"registry entry {name!r} holds contract "
                                 f"{guard.contract.name!r}")
            if name in self._by_name:
                raise ValueError(f"duplicate registry entry {name!r}")
            self._by_name[name] = guard

    def get(self, name: str) -> Guardrail:
        try:
            return self._by_name[name]
        except KeyError:
            raise DecisionError(f"no trusted Guardrail is registered for contract {name!r}") \
                from None

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._by_name))


_UNSET: Any = object()


def changed_fields(approved: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """Names of binding fields that differ. Unknown keys are compared too, never ignored."""
    extra = sorted((set(approved) | set(current)) - set(BINDING_FIELDS) - {"context"})
    return [f for f in (*BINDING_FIELDS, *extra) if approved.get(f) != current.get(f)]


def _registry(guardrails: Guardrail | GuardrailRegistry) -> GuardrailRegistry:
    if isinstance(guardrails, GuardrailRegistry):
        return guardrails
    return GuardrailRegistry([guardrails])


def _context_source(context: Any, resolver: ContextResolver | None) -> ContextResolver:
    if context is not _UNSET and resolver is not None:
        raise ValueError("pass either context or context_resolver, not both")
    if resolver is not None:
        return resolver
    if context is _UNSET:
        raise ValueError("a current context or a context_resolver is required")
    return lambda _key: context


# ---------------------------------------------------------------------------------- entry points
def execute_approved(
    queue: EscalationQueue, guardrail: Guardrail | GuardrailRegistry, item_id: str,
    context: Any = _UNSET, action: Action | None = None, *,
    context_resolver: ContextResolver | None = None,
) -> ExecutionResult:
    """Execute an APPROVED human-reviewed item. See the module docstring."""
    return _execute(queue, guardrail, item_id, context, action, context_resolver,
                    "review_decision")


def execute_authorized(
    queue: EscalationQueue, guardrail: Guardrail | GuardrailRegistry, item_id: str,
    action: Action, *, context: Any = _UNSET, context_resolver: ContextResolver | None = None,
) -> ExecutionResult:
    """Execute, or resume, an AUTHORIZED automatic item."""
    return _execute(queue, guardrail, item_id, context, action, context_resolver,
                    "auto_execution")


def execute_proceed(
    queue: EscalationQueue, guardrail: Guardrail, result: RunResult, action: Action, *,
    subject: str, context: Any = _UNSET, context_resolver: ContextResolver | None = None,
) -> ExecutionResult:
    """Act automatically on a PROCEED result, with full execution-lifecycle protection.

    The result's own fields are checked, but they are not treated as sufficient: the output is
    re-evaluated now, against current context, by ``guardrail``. Only a fresh PROCEED with no
    risk reasons is authorized. A fresh ESCALATE opens a human review; anything else is refused.
    """
    if action is None:
        raise ValueError("an action is required")
    source = _context_source(context, context_resolver)
    outcome = result.outcome
    if (result.verdict is not Verdict.PROCEED or outcome is None
            or outcome.verdict is not Verdict.PROCEED or outcome.value is None):
        raise DecisionError("only a PROCEED result can be executed automatically")
    if not result.audited or result.needs_investigation or result.failure_kind is not None:
        raise DecisionError("result is unaudited or flagged for investigation; not executable")
    if outcome.risk_reasons or result.escalation_id is not None:
        raise DecisionError("result carries risk reasons; it needs a human decision")
    if (result.raw_output is None or result.request_sha256 is None or result.agent is None
            or sha256_text(result.raw_output) != outcome.output_sha256):
        raise DecisionError("result does not carry the output it claims to have validated")
    key = ContextKey(guardrail.contract.name, result.agent, subject)
    return _guard_infrastructure(
        lambda: _authorize_then_execute(queue, guardrail, result, key, source, action))


def _authorize_then_execute(queue, guardrail, result, key, source, action) -> ExecutionResult:
    raw = result.raw_output
    current = _resolve(source, key)
    if isinstance(current, ExecutionResult):  # ticket-local lookup failure; nothing recorded
        return current
    fresh = guardrail.evaluate(raw, result.agent, current)
    if fresh.verdict is Verdict.REJECT or fresh.value is None:
        kind = FailureKind.INTERNAL if fresh.internal_error else FailureKind.VALIDATION
        return ExecutionResult(None, False, None,
                               f"not authorized: revalidation failed at {fresh.stage}: "
                               f"{'; '.join(fresh.errors)}", failure_kind=kind)
    binding = plain(guardrail.binding(
        agent=result.agent, request_sha256=result.request_sha256,
        output_sha256=fresh.output_sha256, context=current, risk_reasons=fresh.risk_reasons))
    if fresh.verdict is Verdict.ESCALATE:
        review = queue.create(
            kind="review_decision", agent=result.agent, subject=key.subject, raw_output=raw,
            reasons=list(fresh.risk_reasons) + ["risk found at automatic authorization"],
            contract=guardrail.contract.name, binding=binding, dedupe=True)
        return ExecutionResult(review, False, queue.get(review).state,
                               "not executed: current context needs a human decision",
                               replacement_id=review)
    item_id = queue.authorize(agent=result.agent, subject=key.subject, raw_output=raw,
                              contract=guardrail.contract.name, binding=binding)
    item = queue.get(item_id)
    if item.state is not State.AUTHORIZED:
        return ExecutionResult(item_id, False, item.state,
                               f"already recorded as {item.state}; not executed again")
    return _execute_core(queue, _registry(guardrail), item_id, source, action, "auto_execution")


# ---------------------------------------------------------------------------------- core
def _execute(queue, guardrail, item_id, context, action, resolver, kind) -> ExecutionResult:
    if action is None:
        raise ValueError("an action is required")
    source = _context_source(context, resolver)
    registry = _registry(guardrail)
    return _guard_infrastructure(
        lambda: _execute_core(queue, registry, item_id, source, action, kind))


def _guard_infrastructure(fn: Callable[[], ExecutionResult]) -> ExecutionResult:
    """Classify shared failures by exception type. DecisionError (misuse) passes through."""
    try:
        return fn()
    except AuditIncompleteError as exc:  # a state WAS saved: say so, never "unavailable" only
        raise GuardrailAuditError(str(exc)) from exc
    except AuditError as exc:
        raise GuardrailAuditError(f"audit unavailable ({type(exc).__name__})") from exc
    except (QueueCorruptedError, OSError) as exc:
        raise GuardrailQueueError(f"queue unavailable ({type(exc).__name__})") from exc


def _resolve(source: ContextResolver, key: ContextKey) -> Any:
    try:
        return source(key)
    except ContextLookupError as exc:
        return ExecutionResult(None, False, None,
                               f"current context unavailable ({type(exc).__name__})",
                               failure_kind=FailureKind.VALIDATION)
    except Exception as exc:  # noqa: BLE001 - shared or unknown context-source failure
        raise GuardrailContextError(
            f"context source failed ({type(exc).__name__}); nothing executed") from exc


def _bound(item: EscalationItem) -> bool:
    if item.raw_output is None or item.binding is None:
        return False
    if item.kind == "review_decision":
        return item.decision is not None and item.decision.binding_sha256 == item.binding_sha256
    return (item.authorization is not None
            and item.authorization.binding_sha256 == item.binding_sha256)


def _execute_core(queue: EscalationQueue, registry: GuardrailRegistry, item_id: str,
                  source: ContextResolver, action: Action, kind: str) -> ExecutionResult:
    item = queue.get(item_id)
    ready = State.APPROVED if kind == "review_decision" else State.AUTHORIZED
    if item.kind != kind:
        if item.kind == "manual_handling":
            raise DecisionError(f"{item_id} is {item.kind}; there is no AI action to execute")
        raise DecisionError(f"{item_id} is {item.kind}, not {kind}")
    if item.state is not ready:
        raise DecisionError(f"{item_id} is {item.state}; only {ready} items can execute")
    guardrail = registry.get(item.contract)
    if not _bound(item):
        raise DecisionError(f"{item_id} has no approval bound to a stored output")
    queue.require_authorization_evidence(item_id)  # before anything may change
    replacement = queue.require_current_authorization(item_id)  # not used, replaced, contradicted
    if replacement is not None:
        reason = "an interrupted supersession was completed; the replacement decides"
        queue.supersede(item_id, replacement, reason)
        return ExecutionResult(item_id, False, State.SUPERSEDED, reason, replacement)
    withdrawn = queue.supersession_requested(item_id)  # requested, but no replacement was saved
    if item.raw_sha256 != item.binding.get("output_sha256"):
        reason = "stored output does not match the approved output"
        queue.block(item_id, reason)
        return ExecutionResult(item_id, False, State.BLOCKED, reason,
                               failure_kind=FailureKind.VALIDATION)

    current_context = _resolve(source, ContextKey(item.contract, item.agent, item.subject))
    if isinstance(current_context, ExecutionResult):
        queue.block(item_id, current_context.detail)
        return ExecutionResult(item_id, False, State.BLOCKED, current_context.detail,
                               failure_kind=FailureKind.VALIDATION)

    # Full revalidation: every stage, risk included.
    outcome = guardrail.evaluate(item.raw_output, item.agent, current_context)
    if outcome.verdict is Verdict.REJECT or outcome.value is None:
        label = "internal error" if outcome.internal_error else "hard check failed"
        reason = f"revalidation {label} at {outcome.stage}: {'; '.join(outcome.errors)}"
        queue.block(item_id, reason)
        return ExecutionResult(item_id, False, State.BLOCKED, reason,
                               failure_kind=FailureKind.INTERNAL if outcome.internal_error
                               else FailureKind.VALIDATION)

    try:
        current = plain(guardrail.binding(
            agent=item.agent, request_sha256=item.binding["request_sha256"],
            output_sha256=outcome.output_sha256, context=current_context,
            risk_reasons=outcome.risk_reasons))
    except Exception as exc:  # noqa: BLE001 - e.g. context_view cannot read this context
        reason = f"cannot compute current binding ({type(exc).__name__})"
        queue.block(item_id, reason)
        return ExecutionResult(item_id, False, State.BLOCKED, reason,
                               failure_kind=FailureKind.INTERNAL)
    diff = changed_fields(item.binding, current)
    if withdrawn and not diff:  # the approved context is back, but the item was withdrawn
        diff = ["an earlier supersession was interrupted"]
    if diff:
        return _supersede(queue, item, outcome, current, diff)

    # EXECUTING is persisted before the action. The audit record comes first, so an audit
    # failure means the action is never attempted.
    key = execution_key(item)
    try:
        queue.audit.append("execution.requested", "guardrail",
                           {"id": item_id, "execution_key": key, "kind": item.kind})
    except (AuditError, OSError) as exc:
        raise GuardrailAuditError(
            f"audit unavailable; {item_id} not executed and still {ready}") from exc
    try:
        queue.begin_execution(item_id, key)
    except (OSError, DecisionError, QueueCorruptedError) as exc:
        raise GuardrailQueueError(
            f"could not persist EXECUTING for {item_id}; action NOT invoked") from exc

    # Durable evidence that this authorization is used, written before the action can have any
    # effect. ``execution.requested`` cannot be that evidence: it precedes the save above.
    try:
        queue.audit.append("execution.started", "guardrail", {"id": item_id, "execution_key": key})
    except (AuditError, OSError) as exc:
        raise GuardrailAuditError(
            f"audit unavailable; {item_id} is EXECUTING but its action was NOT invoked. Restore "
            f"audit storage, then reconcile {item_id} as failed") from exc

    # The only automatic invocation for this approval or authorization.
    try:
        detail = action(outcome.value, key)
    except ActionRefused as exc:
        note = f"action refused by the downstream system: {exc}"[:300]
        recorded = _finish(queue, item_id, State.EXECUTION_FAILED, note)
        return ExecutionResult(item_id, False,
                               State.EXECUTION_FAILED if recorded else State.EXECUTING, note,
                               state_recorded=recorded)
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


def _supersede(queue: EscalationQueue, item: EscalationItem, outcome, current: dict,
               diff: list[str]) -> ExecutionResult:
    reason = f"approval is stale; changed: {', '.join(diff)}"
    if item.kind == "auto_execution" and outcome.verdict is Verdict.PROCEED:
        if queue.supersession_depth(item.id) >= MAX_AUTO_SUPERSESSIONS:
            reason = f"automatic re-authorization limit reached ({reason})"
            queue.block(item.id, reason)
            return ExecutionResult(item.id, False, State.BLOCKED, reason,
                                   failure_kind=FailureKind.VALIDATION)
        queue.request_supersession(item.id, reason)  # before the replacement exists
        replacement = queue.authorize(
            agent=item.agent, subject=item.subject, raw_output=item.raw_output,
            contract=item.contract, binding=current, supersedes=item.id)
    else:
        reasons = list(outcome.risk_reasons) + [f"renewed review required ({reason})"]
        queue.request_supersession(item.id, reason)
        replacement = queue.create(
            kind="review_decision", agent=item.agent, subject=item.subject,
            raw_output=item.raw_output, reasons=reasons, contract=item.contract,
            binding=current, supersedes=item.id)
    queue.supersede(item.id, replacement, reason)
    return ExecutionResult(item.id, False, State.SUPERSEDED, reason, replacement)


def _finish(queue: EscalationQueue, item_id: str, state: State, note: str) -> bool:
    """Persist the final state and audit it. Returns False if the state could not be saved."""
    try:
        queue.finish_execution(item_id, state, note)
    except (OSError, QueueCorruptedError):
        return False
    try:
        queue.audit.append(f"execution.{state.lower()}", "guardrail",
                           {"id": item_id, "note": note})
    except (AuditError, OSError) as exc:
        raise GuardrailAuditError(
            f"{item_id} is {state} on disk, but its audit record could not be written") from exc
    return True
