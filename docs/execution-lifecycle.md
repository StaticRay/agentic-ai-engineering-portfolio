# Execution lifecycle

How an AI output becomes an action, and what stops it becoming two.

## From verdict to action

| Verdict | Path | Item |
|---|---|---|
| PROCEED, no risk | `execute_proceed`: re-evaluate against current context, then authorize | `auto_execution`, `AUTO-nnnn`, starts AUTHORIZED |
| ESCALATE (risk) | a person decides, then `execute_approved` | `review_decision`, `ESC-nnnn`, starts PENDING |
| ESCALATE (suspicious input, routing mismatch) | a person handles it outside the AI workflow | `manual_handling`, `ESC-nnnn`; can only be RESOLVED |
| REJECT | nothing is authorized or queued | - |

Both executable kinds then follow the same steps:

1. The item must be in its ready state (AUTHORIZED or APPROVED) and bound to its stored output,
   and the verified audit log must hold the completion record of that authorization or
   approval, with an evidence hash that matches the item as stored now (P5-R2). The ready state
   alone is not enough.
2. Current context is read from the trusted source (the context resolver).
3. The stored output is re-evaluated through **every** stage. A hard failure means BLOCKED.
4. The current binding (output, contract, policy, context, risk reasons) is compared with the
   authorized one. Any difference means SUPERSEDED, with exactly one replacement: a new automatic
   authorization if policy still allows it (at most 3 in a chain), otherwise a human review.
5. `execution.requested` is audited and **EXECUTING is persisted**. If either fails, the action is
   not invoked.
6. The action runs once, with the key `<item id>:<first 16 hex of the binding hash>`.
7. The final state is persisted: EXECUTED, EXECUTION_FAILED (a definitive downstream refusal) or
   OUTCOME_UNKNOWN (anything else). Nothing is ever retried automatically.

```mermaid
stateDiagram-v2
    [*] --> AUTHORIZED: automatic (policy)
    [*] --> PENDING: needs a person
    PENDING --> APPROVED
    PENDING --> REJECTED
    PENDING --> RESOLVED: manual handling
    AUTHORIZED --> EXECUTING
    APPROVED --> EXECUTING
    AUTHORIZED --> SUPERSEDED
    APPROVED --> SUPERSEDED
    AUTHORIZED --> BLOCKED
    APPROVED --> BLOCKED
    EXECUTING --> EXECUTED: action returned, or reconciled
    EXECUTING --> EXECUTION_FAILED: definite refusal, or reconciled
    EXECUTING --> OUTCOME_UNKNOWN: action raised
    OUTCOME_UNKNOWN --> EXECUTED: reconciled
    OUTCOME_UNKNOWN --> EXECUTION_FAILED: reconciled
```

## Two layers of idempotency

| | Authorization level (Guardrail) | Business level (DeskFlow ledger) |
|---|---|---|
| identity | the queue item and its execution key | trusted business data, such as `refund:A-2004` |
| stops | one authorization or approval executing twice | one business operation executing under a *new* authorization |
| survives | reloads (the state is on disk) | reloads, restarts and batch re-runs |
| on a repeat | refused (state is no longer ready) | the original result is returned; no new side effect |
| on a conflict | - | different payload, same key or operation: refused, no side effect |
| on uncertainty | OUTCOME_UNKNOWN until reconciled | STARTED blocks every new attempt until reconciled |

Neither layer alone is enough. A different AI output or a new approval creates a new
authorization with a new key, and only the business layer recognises it as the same refund.
Conversely, the business layer cannot tell whether a given approval was already acted on.

## Crash windows

| Failure | Queue item | Ledger | Next step |
|---|---|---|---|
| audit intent fails at authorize, decide or reconcile | unchanged; refused | untouched | fix storage, run it again |
| audit completion fails after the queue save | saved but incomplete; not executable | untouched (decide, authorize) or settled (reconcile) | fix storage, `review recover` |
| audit or queue write fails before EXECUTING | still ready; action not invoked | untouched | fix storage, execute again |
| ledger unreadable or unwritable before the side effect | EXECUTION_FAILED | untouched | fix the ledger; the batch stopped |
| timeout or error after the side effect | OUTCOME_UNKNOWN | STARTED, effect recorded | reconcile from downstream evidence |
| ledger write fails during or after the side effect | OUTCOME_UNKNOWN | STARTED; the effect may be unrecorded | reconcile; the batch stopped |
| process dies during the action | EXECUTING | STARTED | reconcile |

DeskFlow's `review reconcile` settles both layers: it writes the reconciliation intent to the
audit log, then settles the business ledger, then the queue, then writes the completion record.
If the intent cannot be written, neither layer changes. A shared audit failure during a batch
stops the rest of the batch, as any shared failure does.
The mock gateway's own effect record is the authoritative evidence, and the person's claim must
agree with it:

- "succeeded" is refused when no side effect was recorded;
- "failed" is refused when a side effect *was* recorded, or the operation is already COMPLETED. A
  FAILED operation may be attempted again, so accepting this claim would allow a duplicate refund.
- For a refund, the order's `refunded` flag must also agree with the gateway record. If they
  disagree, both outcomes are refused and the operation stays STARTED, blocking new attempts, for
  manual investigation. The tool has no repair command.

Every check runs before either layer changes and before the intent record, so a refused or
invalid claim changes nothing and writes no audit record. Reconciliation never re-runs or reverses anything: a completed refund is
never undone. If a reconciliation is interrupted after the ledger and before the queue, repeating
it with the same outcome finishes the queue, and the opposite outcome is refused. A refund the
ledger has marked COMPLETED can never be repeated, even while the queue item is unsettled.

## What is not guaranteed

- **No exactly-once execution.** This is single-process local persistence, not a transaction.
- **A time-of-check to time-of-use window remains** between the final revalidation (step 3) and
  the side effect. Only a downstream system with conditional updates could close it.
- Binding detects changes to contract and policy *names and versions*. Behaviour changes need a
  version bump.
