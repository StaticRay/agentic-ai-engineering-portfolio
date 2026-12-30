"""P3-A: Guardrail interface changes G1 (automatic execution lifecycle, with the G5 key helper),
G2 (contract registry), G3 (context resolver) and G4 (failure classification)."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from adversarial_cases import GOOD, dumps
from guardrail.engine import (
    FailureKind,
    Guardrail,
    GuardrailAuditError,
    GuardrailContextError,
    GuardrailQueueError,
    Verdict,
)
from guardrail.escalation import (
    FORMAT_VERSION,
    DecisionError,
    EscalationQueue,
    QueueCorruptedError,
    State,
    execution_key,
)
from guardrail.refund_demo import AGENT, ORDERS, REFUND_CONTRACT, REFUND_POLICY, RefundContext
from guardrail.review import (
    ActionRefused,
    ContextLookupError,
    GuardrailRegistry,
    execute_approved,
    execute_authorized,
    execute_proceed,
)
from guardrail_helpers import FRAUD_CONTRACT, HIGH, FraudContext, client_with, escalate, make_clock
from portfolio_core.audit import AuditError, AuditLog
from portfolio_core.llm import LLMRequest, ProviderError

LOW = RefundContext("T-1001", ORDERS["A-1001"])
REQUEST = LLMRequest(agent=AGENT, prompt="Recommend an action for ticket T-1001.")


class Gateway:
    def __init__(self, fail_with: BaseException | None = None, after=None):
        self.calls: list[str] = []
        self.fail_with, self.after = fail_with, after

    def issue(self, value, key):
        self.calls.append(key)
        if self.after:
            self.after()
        if self.fail_with is not None:
            raise self.fail_with
        return f"mock refund {value.amount}"


class Source:
    """A mutable, trusted source of current context, read through the resolver."""

    def __init__(self, ctx):
        self.ctx, self.calls = ctx, 0

    def __call__(self, key):
        self.calls += 1
        return self.ctx


def proceed(guard, ctx=LOW, output=GOOD):
    result = guard.run(client_with(output), REQUEST, ctx, subject=ctx.ticket_id)
    assert result.verdict is Verdict.PROCEED, result
    return result


def events(audit):
    return [json.loads(x)["event"] for x in audit.path.read_text(encoding="utf-8").splitlines()]


# ============================================================ G1 automatic execution
def test_proceed_executes_once_with_lifecycle_and_stable_key(guard, queue, audit):
    gw, src = Gateway(), Source(LOW)
    res = execute_proceed(queue, guard, proceed(guard), gw.issue, subject="T-1001",
                          context_resolver=src)
    assert res.executed and res.state is State.EXECUTED and res.item_id == "AUTO-0001"
    item = queue.get("AUTO-0001")
    assert item.kind == "auto_execution" and item.authorization.binding_sha256 == \
        item.binding_sha256
    assert gw.calls == [execution_key(item)] == [f"AUTO-0001:{item.binding_sha256[:16]}"]
    assert [h.to_state for h in item.history] == [State.EXECUTING, State.EXECUTED]
    tail = events(audit)[-4:]
    assert tail == ["execution.authorized", "execution.requested", "execution.started",
                    "execution.executed"]


def test_rerun_of_the_same_result_never_executes_again(guard, queue, audit):
    gw = Gateway()
    result = proceed(guard)
    execute_proceed(queue, guard, result, gw.issue, subject="T-1001", context=LOW)
    for _ in range(3):
        again = execute_proceed(queue, guard, result, gw.issue, subject="T-1001", context=LOW)
        assert not again.executed and "already recorded as EXECUTED" in again.detail
    # A fresh run of the same deterministic ticket gets the same authorization, too.
    again = execute_proceed(queue, guard, proceed(guard), gw.issue, subject="T-1001",
                            context=LOW)
    assert again.item_id == "AUTO-0001" and not again.executed
    assert len(gw.calls) == 1 and len(queue.list()) == 1


@pytest.mark.parametrize("make", [
    lambda guard: guard.run(client_with("not json", "not json", "not json"), REQUEST, LOW,
                            subject="T-1001"),
    lambda guard: guard.run(client_with(*[dumps(amount="99.00")] * 3), REQUEST, LOW,
                            subject="T-1001"),
], ids=["reject", "reject-semantic"])
def test_reject_results_are_refused(guard, queue, make):
    gw = Gateway()
    with pytest.raises(DecisionError, match="only a PROCEED"):
        execute_proceed(queue, guard, make(guard), gw.issue, subject="T-1001", context=LOW)
    assert gw.calls == [] and queue.list() == []


def test_escalate_results_are_refused(guard, queue):
    from guardrail_helpers import HIGH_OUTPUT

    result = guard.run(client_with(HIGH_OUTPUT), REQUEST, HIGH, subject="T-1006")
    with pytest.raises(DecisionError, match="only a PROCEED"):
        execute_proceed(queue, guard, result, Gateway().issue, subject="T-1006", context=HIGH)
    assert [i.kind for i in queue.list()] == ["review_decision"]  # only the review


@pytest.mark.parametrize("tamper", [
    {"audited": False},
    {"internal_error": True},
    {"failure_kind": FailureKind.UNKNOWN},
    {"raw_output": GOOD.replace("24.99", "20.00")},
    {"raw_output": None},
    {"escalation_id": "ESC-0009"},
], ids=["unaudited", "investigation", "failure-kind", "raw-not-the-validated-output",
        "no-raw", "escalated"])
def test_caller_supplied_fields_cannot_authorize(guard, queue, tamper):
    gw = Gateway()
    result = replace(proceed(guard), **tamper)
    with pytest.raises(DecisionError):
        execute_proceed(queue, guard, result, gw.issue, subject="T-1001", context=LOW)
    assert gw.calls == [] and queue.list() == []


def test_proceed_is_revalidated_against_current_context(guard, queue):
    """A PROCEED result is not trusted: the order was refunded since the run."""
    gw = Gateway()
    refunded = replace(LOW, order=replace(LOW.order, refunded=True))
    res = execute_proceed(queue, guard, proceed(guard), gw.issue, subject="T-1001",
                          context=refunded)
    assert not res.executed and res.item_id is None and res.failure_kind is FailureKind.VALIDATION
    assert "already been refunded" in res.detail and gw.calls == [] and queue.list() == []


def test_new_risk_at_authorization_opens_one_human_review(audit, queue):
    guard = Guardrail(FRAUD_CONTRACT, REFUND_POLICY, audit, escalate=queue.create)
    clean = FraudContext("T-1001", ORDERS["A-1001"])
    result = guard.run(client_with(GOOD), REQUEST, clean, subject="T-1001")
    flagged = replace(clean, fraud_flag=True)
    gw = Gateway()
    first = execute_proceed(queue, guard, result, gw.issue, subject="T-1001", context=flagged)
    second = execute_proceed(queue, guard, result, gw.issue, subject="T-1001", context=flagged)
    assert first.state is State.PENDING and first.item_id == second.item_id == "ESC-0001"
    assert queue.get("ESC-0001").kind == "review_decision" and gw.calls == []


def _authorized(guard, queue, ctx=LOW):
    """Record an automatic authorization whose EXECUTING write then fails (a crash window)."""
    result = proceed(guard, ctx)
    original = queue.begin_execution

    def broken(*_a, **_k):
        raise OSError("disk unavailable")

    queue.begin_execution = broken
    try:
        with pytest.raises(GuardrailQueueError, match="action NOT invoked"):
            execute_proceed(queue, guard, result, Gateway().issue, subject=ctx.ticket_id,
                            context=ctx)
    finally:
        queue.begin_execution = original
    return "AUTO-0001"


def test_executing_write_failure_never_invokes_and_can_resume(guard, queue, audit):
    item_id = _authorized(guard, queue)
    assert queue.get(item_id).state is State.AUTHORIZED
    reopened = EscalationQueue(queue.path, audit, clock=make_clock())
    gw = Gateway()
    res = execute_authorized(reopened, guard, item_id, gw.issue, context=LOW)
    assert res.executed and len(gw.calls) == 1


def test_auto_interruption_and_uncertain_outcomes_need_reconciliation(guard, queue, audit):
    gw = Gateway(fail_with=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        execute_proceed(queue, guard, proceed(guard), gw.issue, subject="T-1001", context=LOW)
    reopened = EscalationQueue(queue.path, audit, clock=make_clock())
    assert reopened.get("AUTO-0001").state is State.EXECUTING
    with pytest.raises(DecisionError):
        execute_authorized(reopened, guard, "AUTO-0001", gw.issue, context=LOW)
    again = execute_proceed(reopened, guard, proceed(guard), gw.issue, subject="T-1001",
                            context=LOW)
    assert not again.executed and "EXECUTING" in again.detail and len(gw.calls) == 1
    assert reopened.reconcile("AUTO-0001", "succeeded", "Ops Lead", "gateway log entry 7") \
        is State.EXECUTED


def test_auto_action_error_is_outcome_unknown(guard, queue):
    gw = Gateway(fail_with=TimeoutError())
    res = execute_proceed(queue, guard, proceed(guard), gw.issue, subject="T-1001", context=LOW)
    assert res.state is State.OUTCOME_UNKNOWN and not res.executed
    again = execute_proceed(queue, guard, proceed(guard), gw.issue, subject="T-1001",
                            context=LOW)
    assert not again.executed and len(gw.calls) == 1


def test_auto_executed_write_failure_never_reruns(guard, queue, audit, monkeypatch):
    def fail_saves():
        monkeypatch.setattr(queue, "_save", lambda: (_ for _ in ()).throw(OSError("disk")))

    gw = Gateway(after=fail_saves)
    res = execute_proceed(queue, guard, proceed(guard), gw.issue, subject="T-1001", context=LOW)
    assert res.executed and not res.state_recorded and res.state is State.EXECUTING
    monkeypatch.undo()
    reopened = EscalationQueue(queue.path, audit, clock=make_clock())
    assert reopened.get("AUTO-0001").state is State.EXECUTING
    with pytest.raises(DecisionError):
        execute_authorized(reopened, guard, "AUTO-0001", gw.issue, context=LOW)
    assert len(gw.calls) == 1


def test_definitive_downstream_refusal_is_execution_failed(guard, queue):
    gw = Gateway(fail_with=ActionRefused("conflicting payload for this idempotency key"))
    res = execute_proceed(queue, guard, proceed(guard), gw.issue, subject="T-1001", context=LOW)
    assert res.state is State.EXECUTION_FAILED and "conflicting payload" in res.detail
    assert queue.get("AUTO-0001").state is State.EXECUTION_FAILED


def test_stale_automatic_authorization_is_reauthorized_once(guard, queue, audit):
    item_id = _authorized(guard, queue)
    changed = replace(LOW, order=replace(LOW.order, total=LOW.order.total + 5))  # still low risk
    gw = Gateway()
    res = execute_authorized(queue, guard, item_id, gw.issue, context=changed)
    assert res.state is State.SUPERSEDED and gw.calls == []
    replacement = queue.get(res.replacement_id)
    assert replacement.kind == "auto_execution" and replacement.supersedes == item_id
    with pytest.raises(DecisionError):  # the superseded authorization cannot run
        execute_authorized(queue, guard, item_id, gw.issue, context=changed)
    assert queue.authorize(agent=AGENT, subject="T-1001", raw_output=replacement.raw_output,
                           contract=REFUND_CONTRACT.name, binding=replacement.binding,
                           supersedes=item_id) == replacement.id  # no duplicate replacement
    done = execute_authorized(queue, guard, replacement.id, gw.issue, context=changed)
    assert done.executed and len(gw.calls) == 1
    assert "escalation.superseded" in events(audit)


def test_stale_automatic_authorization_with_new_risk_goes_to_a_human(audit, queue):
    guard = Guardrail(FRAUD_CONTRACT, REFUND_POLICY, audit, escalate=queue.create)
    clean = FraudContext("T-1001", ORDERS["A-1001"])
    item_id = _authorized(guard, queue, clean)
    gw = Gateway()
    res = execute_authorized(queue, guard, item_id, gw.issue,
                             context=replace(clean, fraud_flag=True))
    assert res.state is State.SUPERSEDED and gw.calls == []
    assert queue.get(res.replacement_id).kind == "review_decision"
    assert queue.get(res.replacement_id).state is State.PENDING


def test_automatic_supersession_chain_is_bounded(guard, queue):
    item_id = _authorized(guard, queue)
    gw, total = Gateway(), LOW.order.total
    for step in range(1, 4):
        ctx = replace(LOW, order=replace(LOW.order, total=total + step))
        res = execute_authorized(queue, guard, item_id, gw.issue, context=ctx)
        assert res.state is State.SUPERSEDED
        item_id = res.replacement_id
    ctx = replace(LOW, order=replace(LOW.order, total=total + 10))
    res = execute_authorized(queue, guard, item_id, gw.issue, context=ctx)
    assert res.state is State.BLOCKED and "limit reached" in res.detail and gw.calls == []


def test_hard_failure_on_automatic_resume_blocks(guard, queue):
    item_id = _authorized(guard, queue)
    refunded = replace(LOW, order=replace(LOW.order, refunded=True))
    res = execute_authorized(queue, guard, item_id, Gateway().issue, context=refunded)
    assert res.state is State.BLOCKED and queue.replacement_for(item_id) is None


def test_automatic_items_cannot_be_decided_or_resolved(guard, queue):
    execute_proceed(queue, guard, proceed(guard), Gateway().issue, subject="T-1001", context=LOW)
    for decision in ("approve", "reject", "resolve"):
        with pytest.raises(DecisionError):
            queue.decide("AUTO-0001", decision, "Jane Reviewer")


# ---------------------------------------------------------------- G5 execution key helper
def test_execution_keys_are_stable_distinct_and_unchanged_for_reviews(guard, queue, audit):
    review_id = escalate(guard)
    queue.decide(review_id, "approve", "Jane Reviewer")
    gw = Gateway()
    execute_approved(queue, guard, review_id, HIGH, gw.issue)
    review = queue.get(review_id)
    assert gw.calls == [f"ESC-0001:{review.binding_sha256[:16]}"] == [review.execution_key]
    execute_proceed(queue, guard, proceed(guard), gw.issue, subject="T-1001", context=LOW)
    reopened = EscalationQueue(queue.path, audit, clock=make_clock())
    auto = reopened.get("AUTO-0001")
    assert execution_key(auto) == auto.execution_key == gw.calls[1]
    assert execution_key(reopened.get(review_id)) == review.execution_key
    assert len(set(gw.calls)) == 2


# ---------------------------------------------------------------- G1 queue integrity
def _rewrite(path, mutate):
    from guardrail.escalation import _items_hash

    envelope = json.loads(path.read_text(encoding="utf-8"))
    mutate(envelope["items"])
    envelope["items_sha256"] = _items_hash(envelope["items"])
    path.write_text(json.dumps(envelope), encoding="utf-8")


@pytest.mark.parametrize("mutate", [
    lambda items: items[0].update(authorization=None),
    lambda items: items[0]["authorization"].update(binding_sha256="0" * 64),
    lambda items: items[0].update(id="ESC-0001"),
    lambda items: items[0].update(kind="review_decision"),
], ids=["no-authorization", "unbound-authorization", "id-kind-mismatch", "kind-swapped"])
def test_forged_automatic_items_fail_closed(guard, queue, audit, mutate):
    execute_proceed(queue, guard, proceed(guard), Gateway().issue, subject="T-1001", context=LOW)
    _rewrite(queue.path, mutate)
    with pytest.raises(QueueCorruptedError):
        EscalationQueue(queue.path, audit)


# ============================================================ G2 contract registry
def test_registry_refuses_mismatched_and_duplicate_entries(audit):
    guard = Guardrail(REFUND_CONTRACT, REFUND_POLICY, audit)
    with pytest.raises(ValueError, match="holds contract"):
        GuardrailRegistry({"triage-v1": guard})
    with pytest.raises(ValueError, match="duplicate"):
        GuardrailRegistry([guard, guard])


def test_registry_refuses_unknown_contract_without_state_change(guard, queue, audit):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    other = Guardrail(replace(REFUND_CONTRACT, name="other-contract"), REFUND_POLICY, audit)
    gw = Gateway()
    with pytest.raises(DecisionError, match="no trusted Guardrail"):
        execute_approved(queue, GuardrailRegistry([other]), item_id, HIGH, gw.issue)
    assert queue.get(item_id).state is State.APPROVED and gw.calls == []


def test_registry_selects_by_stored_contract(guard, queue, audit):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    other = Guardrail(replace(REFUND_CONTRACT, name="other-contract"), REFUND_POLICY, audit)
    gw = Gateway()
    res = execute_approved(queue, GuardrailRegistry([other, guard]), item_id, HIGH, gw.issue)
    assert res.executed and len(gw.calls) == 1


def test_a_more_permissive_contract_under_the_same_name_cannot_execute(guard, queue, audit):
    """A registry entry with the right name but weaker rules changes the fingerprint: stale."""
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    lenient = Guardrail(replace(REFUND_CONTRACT, risk_checks=()), REFUND_POLICY, audit,
                        escalate=queue.create)
    gw = Gateway()
    res = execute_approved(queue, GuardrailRegistry([lenient]), item_id, HIGH, gw.issue)
    assert res.state is State.SUPERSEDED and gw.calls == []


# ============================================================ G3 context resolver
def test_context_and_resolver_are_mutually_exclusive(guard, queue):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    with pytest.raises(ValueError, match="not both"):
        execute_approved(queue, guard, item_id, HIGH, Gateway().issue,
                         context_resolver=Source(HIGH))
    with pytest.raises(ValueError, match="required"):
        execute_approved(queue, guard, item_id, action=Gateway().issue)


def test_resolver_reads_current_context_after_state_checks(guard, queue):
    item_id = escalate(guard)
    src = Source(HIGH)
    with pytest.raises(DecisionError):  # PENDING: refused before any context read
        execute_approved(queue, guard, item_id, action=Gateway().issue, context_resolver=src)
    assert src.calls == 0
    queue.decide(item_id, "approve", "Jane Reviewer")
    src.ctx = replace(HIGH, order=replace(HIGH.order, total=HIGH.order.total + 1))
    res = execute_approved(queue, guard, item_id, action=Gateway().issue, context_resolver=src)
    assert res.state is State.SUPERSEDED and src.calls == 1


def test_ticket_local_lookup_failure_blocks(guard, queue):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")

    def missing(_key):
        raise ContextLookupError("order A-1006 for customer Taylor not found")

    gw = Gateway()
    res = execute_approved(queue, guard, item_id, action=gw.issue, context_resolver=missing)
    assert res.state is State.BLOCKED and res.failure_kind is FailureKind.VALIDATION
    assert "Taylor" not in res.detail and gw.calls == []


def test_shared_context_source_failure_stops_without_state_change(guard, queue):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")

    def broken(_key):
        raise OSError("store at secret-host unreadable")

    gw = Gateway()
    with pytest.raises(GuardrailContextError) as err:
        execute_approved(queue, guard, item_id, action=gw.issue, context_resolver=broken)
    assert err.value.kind is FailureKind.UNKNOWN and "secret" not in str(err.value)
    assert queue.get(item_id).state is State.APPROVED and gw.calls == []


# ============================================================ G4 failure classification
class SharedOutage(ProviderError):
    """A provider error that is not about one request's scripted responses."""


class OutageClient:
    mode = "mock"

    def complete(self, request):
        raise SharedOutage("provider down")


def test_failure_kinds_on_the_validation_path(guard, audit, queue, monkeypatch):
    ok = guard.run(client_with(GOOD), REQUEST, LOW, subject="T-1001")
    assert ok.failure_kind is None and not ok.failure_shared
    bad = guard.run(client_with(*[dumps(amount="99.00")] * 3), REQUEST, LOW, subject="T-1001")
    assert (bad.failure_kind, bad.failure_shared) == (FailureKind.VALIDATION, False)
    exhausted = guard.run(client_with("x", "x", "x"), REQUEST, LOW, subject="T-1001")
    assert exhausted.failure_kind is FailureKind.VALIDATION and exhausted.retries_exhausted
    script = client_with(GOOD)
    script.complete(REQUEST)
    local = guard.run(script, REQUEST, LOW, subject="T-1001")
    assert (local.failure_kind, local.failure_shared) == (FailureKind.PROVIDER, False)
    shared = guard.run(OutageClient(), REQUEST, LOW, subject="T-1001")
    assert (shared.failure_kind, shared.failure_shared) == (FailureKind.PROVIDER, True)


def test_internal_failure_kind(audit, queue):
    from guardrail.contracts import Rule

    def boom(*_):
        raise KeyError("x")

    guard = Guardrail(replace(REFUND_CONTRACT, rules=(Rule("b", boom),)), REFUND_POLICY, audit)
    res = guard.run(client_with(GOOD), REQUEST, LOW, subject="T-1001")
    assert (res.failure_kind, res.failure_shared) == (FailureKind.INTERNAL, False)


@pytest.mark.parametrize("error", [AuditError("full"), OSError("disk")], ids=["audit", "oserror"])
def test_audit_failures_are_shared(guard, monkeypatch, error):
    def broken(*_a, **_k):
        raise error

    monkeypatch.setattr(guard.audit, "append", broken)
    res = guard.run(client_with(GOOD), REQUEST, LOW, subject="T-1001")
    assert (res.failure_kind, res.failure_shared, res.audited) == (FailureKind.AUDIT, True, False)


def test_queue_failure_is_shared(guard, queue, monkeypatch):
    from guardrail_helpers import HIGH_OUTPUT

    monkeypatch.setattr(queue, "_save", lambda: (_ for _ in ()).throw(OSError("ro")))
    res = guard.run(client_with(HIGH_OUTPUT), REQUEST, HIGH, subject="T-1006")
    assert (res.failure_kind, res.failure_shared) == (FailureKind.QUEUE, True)


def test_unknown_failure_is_shared(audit, queue):
    def broken_view(_ctx):
        raise TypeError("cannot view")

    guard = Guardrail(replace(REFUND_CONTRACT, context_view=broken_view), REFUND_POLICY, audit,
                      escalate=queue.create)
    from guardrail_helpers import HIGH_OUTPUT

    res = guard.run(client_with(HIGH_OUTPUT), REQUEST, HIGH, subject="T-1006")
    assert (res.failure_kind, res.failure_shared) == (FailureKind.UNKNOWN, True)


def test_failure_kinds_on_the_execution_path(guard, queue, monkeypatch):
    item_id = escalate(guard)
    queue.decide(item_id, "approve", "Jane Reviewer")
    monkeypatch.setattr(queue.audit, "append", lambda *a, **k: (_ for _ in ()).throw(
        AuditError("x")))
    with pytest.raises(GuardrailAuditError) as err:
        execute_approved(queue, guard, item_id, HIGH, Gateway().issue)
    assert err.value.kind is FailureKind.AUDIT


# ============================================================ P2-format compatibility
P2_FORMAT = Path(__file__).parent / "data" / "p2-format"


def test_real_p2_format_queue_loads_and_executes(tmp_path):
    """Files written by the committed P2 code (format 2) load, and their approvals execute."""
    for name in ("escalations.json", "audit.jsonl"):
        shutil.copy(P2_FORMAT / name, tmp_path / name)
    assert json.loads((tmp_path / "escalations.json").read_text(encoding="utf-8"))["format"] == 2
    audit = AuditLog(tmp_path / "audit.jsonl", clock=make_clock())
    queue = EscalationQueue(tmp_path / "escalations.json", audit, clock=make_clock())
    assert [(i.id, i.kind, i.state) for i in queue.list()] == [
        ("ESC-0001", "manual_handling", State.PENDING),
        ("ESC-0002", "review_decision", State.PENDING),
        ("ESC-0003", "review_decision", State.PENDING)]
    guard = Guardrail(REFUND_CONTRACT, REFUND_POLICY, audit, escalate=queue.create)
    queue.decide("ESC-0002", "approve", "Jane Reviewer")
    gw = Gateway()
    res = execute_approved(queue, guard, "ESC-0002", HIGH, gw.issue)
    assert res.executed and len(gw.calls) == 1
    written = json.loads((tmp_path / "escalations.json").read_text(encoding="utf-8"))
    assert written["format"] == FORMAT_VERSION == 4  # re-written as format 4 (one-way, P5-R2)
