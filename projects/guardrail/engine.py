"""The Guardrail pipeline.

    untrusted output → size → parse → schema → semantic rules → permissions → risk → verdict

Every stage is mandatory. The first failing stage decides the verdict:

* size / parse / schema / semantic failed: REJECT, retryable (the model may fix its
  own formatting or facts).
* permission failed: REJECT, not retryable. An unauthorized tool request is refused
  outright and never retried into compliance.
* risk flagged: ESCALATE, not retryable. The output is valid, but a human must decide.
* all passed: PROCEED. Validated and authorized; the application may act.

Exception containment (P2-R1): any ordinary ``Exception`` raised inside a stage, whether by the
parser, Pydantic, a contract rule, the tool policy or a risk check, becomes
REJECT with ``internal_error=True`` at that stage. It is never retried, never sent to
the human-approval queue and never PROCEEDs. It is flagged for investigation instead.
``BaseException`` subclasses (KeyboardInterrupt, SystemExit) are deliberately not caught.

``Guardrail.run`` adds input screening (suspicious input → ESCALATE for manual handling,
and the model is never called) and bounded retries. REJECT outcomes are not queued for human
approval: an invalid output is not something a human may approve.

If writing the audit log or the escalation queue fails, ``run`` returns REJECT with
``infrastructure_error`` set and ``audited=False``. No PROCEED is returned without its audit record.

Failure classification (P3, G4): every non-successful ``RunResult`` carries a ``failure_kind``
(VALIDATION, INTERNAL, PROVIDER, AUDIT, QUEUE or UNKNOWN), set from the exception *type* at the
point where it was caught, never by parsing messages. ``failure_shared`` says whether the failure
can affect other work (audit, queue, unknown, or a provider failure that is not a per-request
script problem). Batch callers must stop on shared failures.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from portfolio_core.audit import AuditError, AuditLog
from portfolio_core.llm import (
    FixtureExhaustedError,
    FixtureNotFoundError,
    LLMClient,
    LLMRequest,
    ProviderError,
)
from pydantic import ValidationError

from guardrail.contracts import GuardedOutput, OutputContract
from guardrail.escalation import QueueError
from guardrail.fingerprint import sha256_of
from guardrail.parsing import ParseError, parse_json_object
from guardrail.policy import PolicyDecision, ToolPolicy
from guardrail.screening import screen_text


class Verdict(StrEnum):
    PROCEED = "PROCEED"
    ESCALATE = "ESCALATE"
    REJECT = "REJECT"


class Stage(StrEnum):
    INPUT = "input"
    PROVIDER = "provider"
    SIZE = "size"
    PARSE = "parse"
    SCHEMA = "schema"
    SEMANTIC = "semantic"
    PERMISSION = "permission"
    RISK = "risk"
    COMPLETE = "complete"
    INFRASTRUCTURE = "infrastructure"


RETRYABLE_STAGES = frozenset({Stage.SIZE, Stage.PARSE, Stage.SCHEMA, Stage.SEMANTIC})


class FailureKind(StrEnum):
    VALIDATION = "VALIDATION"  # the AI output failed a check (ticket-local)
    INTERNAL = "INTERNAL"  # a validation stage raised unexpectedly (ticket-local, investigate)
    PROVIDER = "PROVIDER"  # the model call failed
    AUDIT = "AUDIT"  # the audit log could not be written (shared)
    QUEUE = "QUEUE"  # the escalation/execution queue failed (shared)
    UNKNOWN = "UNKNOWN"  # anything unclassified (treated as shared: fail closed)


SHARED_FAILURES = frozenset({FailureKind.AUDIT, FailureKind.QUEUE, FailureKind.UNKNOWN})
# Mock-provider errors that concern only the scripted responses for one request.
REQUEST_LOCAL_PROVIDER_ERRORS: tuple[type[ProviderError], ...] = (
    FixtureExhaustedError, FixtureNotFoundError)


class GuardrailInfrastructureError(Exception):
    """Audit, persistence or another shared dependency failed. Nothing may proceed."""

    kind: FailureKind = FailureKind.UNKNOWN


class GuardrailAuditError(GuardrailInfrastructureError):
    kind = FailureKind.AUDIT


class GuardrailQueueError(GuardrailInfrastructureError):
    kind = FailureKind.QUEUE


class GuardrailContextError(GuardrailInfrastructureError):
    """The context source failed in a way that is not a ticket-local lookup miss."""

    kind = FailureKind.UNKNOWN


class _StageError(Exception):
    """Internal wrapper: an unexpected exception raised inside ``stage``."""

    def __init__(self, stage: Stage, original: Exception) -> None:
        super().__init__(f"{stage}: {type(original).__name__}")
        self.stage = stage
        self.original = original


def sha256_text(text: str) -> str:
    """SHA-256 of the exact code points of ``text``. Never raises for a ``str``.

    ``surrogatepass`` only makes the hash total: for valid Unicode the bytes are ordinary UTF-8,
    and an unpaired surrogate is hashed as itself, not replaced or repaired. Such text is then
    rejected by the parse stage (P5-R1, QA-01).
    """
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass(frozen=True)
class ValidationOutcome:
    """The result of checking one AI output."""

    verdict: Verdict
    stage: Stage
    errors: tuple[str, ...] = ()
    risk_reasons: tuple[str, ...] = ()
    value: GuardedOutput | None = None
    authorized_tools: tuple[str, ...] = ()
    output_sha256: str = ""
    internal_error: bool = False

    @property
    def retryable(self) -> bool:
        return (self.verdict is Verdict.REJECT and self.stage in RETRYABLE_STAGES
                and not self.internal_error)

    @property
    def data_valid(self) -> bool:
        """Parse, schema and semantic stages passed (the data itself is valid)."""
        if self.internal_error:
            return self.stage in (Stage.PERMISSION, Stage.RISK)
        return self.stage in (Stage.PERMISSION, Stage.RISK, Stage.COMPLETE)

    @property
    def authorized(self) -> bool:
        """Data valid AND every requested tool is permitted: all hard checks passed."""
        return (self.stage in (Stage.RISK, Stage.COMPLETE) and self.value is not None
                and not self.internal_error)


@dataclass
class RunResult:
    """The result of a full run, including retries and any escalation."""

    verdict: Verdict
    outcome: ValidationOutcome | None
    attempts: int
    model_called: bool
    escalation_id: str | None = None
    input_flags: tuple[str, ...] = ()
    history: list[ValidationOutcome] = field(default_factory=list)
    internal_error: bool = False
    infrastructure_error: str | None = None
    audited: bool = True
    retries_exhausted: bool = False
    failure_kind: FailureKind | None = None
    failure_shared: bool = False
    raw_output: str | None = None  # the final response text that was evaluated
    request_sha256: str | None = None  # hash of the request that produced it
    agent: str | None = None

    @property
    def needs_investigation(self) -> bool:
        return self.internal_error or self.infrastructure_error is not None


def _kind_of(outcome: ValidationOutcome) -> FailureKind | None:
    if outcome.verdict is not Verdict.REJECT:
        return None
    return FailureKind.INTERNAL if outcome.internal_error else FailureKind.VALIDATION


MAX_REPORTED_ERRORS = 10
MAX_ERROR_CHARS = 200
# Pydantic error types whose message can quote part of the input.
_MESSAGE_QUOTES_INPUT = frozenset({"union_tag_invalid"})


def _field_names(model: type) -> frozenset[str]:
    """Every field name of a Pydantic model and of the models nested in its annotations."""
    names: set[str] = set()
    stack, seen = [model], set()
    while stack:
        current = stack.pop()
        if current in seen or not hasattr(current, "model_fields"):
            continue
        seen.add(current)
        for name, info in current.model_fields.items():
            names.add(name)
            if info.alias:
                names.add(info.alias)
            pending = [info.annotation]
            while pending:
                tp = pending.pop()
                if isinstance(tp, type) and hasattr(tp, "model_fields"):
                    stack.append(tp)
                pending.extend(getattr(tp, "__args__", ()) or ())
    return frozenset(names)


def _safe_location(loc: tuple, data: Any, trusted: frozenset[str]) -> str:
    """Show only trusted names. A key that came from the model's output and is not a schema
    field name is replaced (P5-R2, FR-03); locations Pydantic generates itself are kept."""
    parts, node = [], data
    for part in loc:
        if isinstance(node, dict) and isinstance(part, str) and part in node:
            parts.append(part if part in trusted else "<unexpected key>")
            node = node[part]
        elif isinstance(node, list) and isinstance(part, int) and 0 <= part < len(node):
            parts.append(str(part))
            node = node[part]
        else:
            parts.append(str(part))
            node = None
    return ".".join(parts) or "<root>"


def _schema_errors(exc: ValidationError, data: Any, model: type) -> tuple[str, ...]:
    """Location and message only, never the rejected value or a model-chosen key name, and at
    most ``MAX_REPORTED_ERRORS`` of ``MAX_ERROR_CHARS`` each (P5-R2, FR-03)."""
    trusted = _field_names(model)
    errors = exc.errors(include_url=False)
    shown = [
        f"{_safe_location(tuple(err['loc']), data, trusted)}: "
        f"{err['type'] if err['type'] in _MESSAGE_QUOTES_INPUT else err['msg']}"[:MAX_ERROR_CHARS]
        for err in errors[:MAX_REPORTED_ERRORS]
    ]
    if len(errors) > MAX_REPORTED_ERRORS:
        shown.append(f"... and {len(errors) - MAX_REPORTED_ERRORS} more schema error(s)")
    return tuple(shown)


def _guarded(stage: Stage, fn: Callable[[], Any], expected: tuple[type[Exception], ...] = ()):
    """Run one stage. Expected validation errors pass through; anything else is wrapped."""
    try:
        return fn()
    except expected:
        raise
    except Exception as exc:  # noqa: BLE001 - containment is the purpose of this helper
        raise _StageError(stage, exc) from exc


class Guardrail:
    def __init__(
        self,
        contract: OutputContract,
        policy: ToolPolicy,
        audit: AuditLog,
        *,
        max_retries: int = 2,
        escalate: Callable[..., str] | None = None,
    ) -> None:
        if not 0 <= max_retries <= 5:
            raise ValueError("max_retries must be between 0 and 5")
        self.contract = contract
        self.policy = policy
        self.audit = audit
        self.max_retries = max_retries
        self._escalate = escalate

    # ------------------------------------------------------------------ evaluation
    def evaluate(self, raw: str, agent: str, context: Any) -> ValidationOutcome:
        """Run every stage on one output and return a verdict. Never raises ``Exception``."""
        digest = sha256_text(raw) if isinstance(raw, str) else ""
        try:
            return self._evaluate(raw, agent, context, digest)
        except _StageError as err:
            return ValidationOutcome(
                Verdict.REJECT, err.stage,
                (f"internal validation error in {err.stage} stage "
                 f"({type(err.original).__name__}); flagged for investigation",),
                output_sha256=digest, internal_error=True,
            )

    def _evaluate(self, raw: Any, agent: str, context: Any, digest: str) -> ValidationOutcome:
        c = self.contract

        def fail(stage: Stage, *errors: str) -> ValidationOutcome:
            return ValidationOutcome(Verdict.REJECT, stage, tuple(errors), output_sha256=digest)

        if not isinstance(raw, str):
            return fail(Stage.SIZE, f"response must be text, got {type(raw).__name__}")
        if len(raw) > c.max_chars:
            return fail(Stage.SIZE, f"response has {len(raw)} chars; limit is {c.max_chars}")
        try:
            data = _guarded(Stage.PARSE, lambda: parse_json_object(
                raw, allow_fence=c.allow_fence, max_depth=c.max_depth), (ParseError,))
        except ParseError as exc:
            return fail(Stage.PARSE, str(exc))
        try:
            value = _guarded(Stage.SCHEMA, lambda: c.model.model_validate(data),
                             (ValidationError,))
        except ValidationError as exc:
            return fail(Stage.SCHEMA, *_schema_errors(exc, data, c.model))

        problems = _guarded(Stage.SEMANTIC, lambda: [
            f"{r.name}: {msg}" for r in c.rules if (msg := r.check(value, context))])
        if problems:
            return fail(Stage.SEMANTIC, *problems)

        decisions: list[PolicyDecision] = _guarded(Stage.PERMISSION, lambda: [
            self.policy.check(agent, req, context) for req in value.tool_requests])
        denied = [f"{d.tool}: {d.reason}" for d in decisions if not d.allowed]
        if denied:
            return fail(Stage.PERMISSION, *denied)
        authorized = tuple(d.tool for d in decisions)

        def risk() -> list[str]:
            reasons = [f"{r.name}: {m}" for r in c.risk_checks if (m := r.check(value, context))]
            for name in c.text_fields:
                flags = screen_text(str(getattr(value, name, "") or ""))
                if flags:
                    reasons.append(f"suspicious-text in {name}: {', '.join(flags)}")
            return reasons

        reasons = _guarded(Stage.RISK, risk)
        if reasons:
            return ValidationOutcome(
                Verdict.ESCALATE, Stage.RISK, (), tuple(reasons), value, authorized, digest
            )
        return ValidationOutcome(Verdict.PROCEED, Stage.COMPLETE, (), (), value, authorized, digest)

    # ------------------------------------------------------------------ binding
    def binding(
        self, *, agent: str, request_sha256: str, output_sha256: str, context: Any,
        risk_reasons: tuple[str, ...] | list[str],
    ) -> dict[str, Any]:
        """Everything a human approval is bound to (see README, "Approval binding")."""
        view = self.contract.context_view(context)
        return {
            "agent": agent,
            "request_sha256": request_sha256,
            "output_sha256": output_sha256,
            "contract": {"name": self.contract.name, "version": self.contract.version,
                         "fingerprint": self.contract.fingerprint()},
            "policy": {"name": self.policy.name, "version": self.policy.version,
                       "fingerprint": self.policy.fingerprint()},
            "context": view,
            "context_sha256": sha256_of(view),
            "risk_reasons": sorted(risk_reasons),
        }

    # ------------------------------------------------------------------ full run
    def run(
        self,
        client: LLMClient,
        request: LLMRequest,
        context: Any,
        *,
        untrusted_input: str = "",
        subject: str = "",
    ) -> RunResult:
        """Screen the input, call the model, validate, retry within the limit, and escalate.

        Never returns PROCEED unless every attempt and the verdict were audited.
        """
        try:
            return self._run(client, request, context, untrusted_input, subject)
        except (AuditError, QueueError, OSError, GuardrailInfrastructureError) as exc:
            # The audit trail or queue is unavailable or incomplete, so the result says so.
            if isinstance(exc, GuardrailInfrastructureError):
                kind = exc.kind
            elif isinstance(exc, AuditError):
                kind = FailureKind.AUDIT
            else:  # QueueError / OSError: _log converts audit OSErrors, so these are the queue
                kind = FailureKind.QUEUE
            return RunResult(Verdict.REJECT, None, 0, False, internal_error=True,
                             infrastructure_error=f"{type(exc).__name__}: {str(exc)[:200]}",
                             audited=False, failure_kind=kind, failure_shared=True,
                             agent=request.agent)
        except Exception as exc:  # noqa: BLE001 - e.g. a context_view that cannot read context
            # Sanitized: the exception type only, never its message. Unclassified: shared.
            audited = True
            try:
                self._log("guardrail.verdict", request.agent, subject=subject, verdict="REJECT",
                          stage="internal", internal_error=True, error_type=type(exc).__name__,
                          failure_kind=FailureKind.UNKNOWN)
            except (AuditError, OSError, GuardrailInfrastructureError):
                audited = False
            return RunResult(Verdict.REJECT, None, 0, False, internal_error=True,
                             audited=audited, failure_kind=FailureKind.UNKNOWN,
                             failure_shared=True, agent=request.agent)

    def _run(self, client, request, context, untrusted_input, subject) -> RunResult:
        agent = request.agent
        flags = tuple(screen_text(untrusted_input))
        if flags:
            self._log("guardrail.input_flagged", agent, subject=subject, flags=list(flags))
            esc = self._make_escalation(
                "manual_handling", agent, subject, None,
                [f"suspicious input: {', '.join(flags)}"], None,
            )
            self._log("guardrail.verdict", agent, subject=subject, verdict="ESCALATE",
                      stage=Stage.INPUT, attempts=0, model_called=False, escalation_id=esc)
            return RunResult(Verdict.ESCALATE, None, 0, False, esc, flags, agent=agent)

        history: list[ValidationOutcome] = []
        current = request
        for attempt in range(1, self.max_retries + 2):
            try:
                response = client.complete(current)
            except ProviderError as exc:
                shared = not isinstance(exc, REQUEST_LOCAL_PROVIDER_ERRORS)
                self._log("guardrail.provider_error", agent, subject=subject, attempt=attempt,
                          error=type(exc).__name__, shared=shared)
                return self._finish(Verdict.REJECT, None, attempt, None, history, agent,
                                    subject, Stage.PROVIDER, internal=True,
                                    kind=FailureKind.PROVIDER, shared=shared,
                                    request_sha256=current.prompt_sha256())
            outcome = self.evaluate(response.text, agent, context)
            history.append(outcome)
            last_raw, last_request = response.text, current.prompt_sha256()
            self._log("guardrail.attempt", agent, subject=subject, attempt=attempt,
                      mode=response.mode, output_sha256=outcome.output_sha256,
                      stage=outcome.stage, verdict=outcome.verdict,
                      internal_error=outcome.internal_error,
                      errors=list(outcome.errors), risk=list(outcome.risk_reasons))

            if outcome.verdict is Verdict.ESCALATE:
                binding = self.binding(agent=agent, request_sha256=current.prompt_sha256(),
                                       output_sha256=outcome.output_sha256, context=context,
                                       risk_reasons=outcome.risk_reasons)
                esc = self._make_escalation("review_decision", agent, subject, response.text,
                                            list(outcome.risk_reasons), binding)
                return self._finish(Verdict.ESCALATE, outcome, attempt, esc, history, agent,
                                    subject, outcome.stage, raw=response.text,
                                    request_sha256=current.prompt_sha256())
            if not outcome.retryable:
                return self._finish(outcome.verdict, outcome, attempt, None, history, agent,
                                    subject, outcome.stage, internal=outcome.internal_error,
                                    kind=_kind_of(outcome), raw=response.text,
                                    request_sha256=current.prompt_sha256())
            if attempt > self.max_retries:
                break
            current = LLMRequest(agent=agent, system=request.system,
                                 prompt=self._repair_prompt(request.prompt, outcome))

        last = history[-1]
        return self._finish(Verdict.REJECT, last, len(history), None, history, agent, subject,
                            last.stage, retries_exhausted=True, kind=FailureKind.VALIDATION,
                            raw=last_raw, request_sha256=last_request)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _repair_prompt(original: str, outcome: ValidationOutcome) -> str:
        errors = "\n".join(f"- {e}" for e in outcome.errors[:10])
        return (
            f"{original}\n\nYour previous response was rejected at the {outcome.stage} stage:\n"
            f"{errors}\nRespond again with only one JSON object that satisfies the contract."
        )

    def _make_escalation(self, kind, agent, subject, raw, reasons, binding) -> str | None:
        if self._escalate is None:
            return None
        return self._escalate(kind=kind, agent=agent, subject=subject, raw_output=raw,
                              reasons=reasons, contract=self.contract.name, binding=binding)

    def _finish(self, verdict, outcome, attempts, esc, history, agent, subject, stage, *,
                internal=False, retries_exhausted=False, kind=None, shared=False, raw=None,
                request_sha256=None):
        self._log("guardrail.verdict", agent, subject=subject, verdict=verdict, stage=stage,
                  attempts=attempts, model_called=True, escalation_id=esc,
                  internal_error=internal, retries_exhausted=retries_exhausted,
                  failure_kind=kind)
        return RunResult(verdict, outcome, attempts, True, esc, (), history,
                         internal_error=internal, retries_exhausted=retries_exhausted,
                         failure_kind=kind, failure_shared=shared, raw_output=raw,
                         request_sha256=request_sha256, agent=agent)

    def _log(self, event: str, actor: str, **data: Any) -> None:
        try:
            self.audit.append(event, actor, {k: str(v) if isinstance(v, StrEnum) else v
                                             for k, v in data.items()})
        except OSError as exc:  # classify by type: a write failure of the audit log
            raise GuardrailAuditError(f"audit write failed ({type(exc).__name__})") from exc
