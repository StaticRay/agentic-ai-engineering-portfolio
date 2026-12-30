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

1. The item must be in its ready state (AUTHORIZED or APPROVED) and bound to its stored output.
   Its evidence must be affirmative (P5-R3): a human `approve` decision recorded by its own
   PENDING -> APPROVED transition, or the automatic policy authorization. A rejection,
   reconciliation or recovery never counts. The verified audit log must hold that evidence's
   intent and completion records, with an evidence hash that matches the item as stored now
   (P5-R2). The ready state alone is not enough. The authorization must also still be **valid**
   (P5-R4): if the same log shows that it was used, superseded, blocked, contradicted by another
   decision or recorded for another subject, it is refused, whatever the queue file says. An item
   whose supersession was started but not finished is superseded now, never executed (P5-R5).
2. Current context is read from the trusted source (the context resolver).
3. The stored output is re-evaluated through **every** stage. A hard failure means BLOCKED.
4. The current binding (output, contract, policy, context, risk reasons) is compared with the
   authorized one. Any difference means SUPERSEDED, with exactly one replacement: a new automatic
   authorization if policy still allows it (at most 3 in a chain), otherwise a human review. If
   the same output was already authorized for the current context, that item is the replacement,
   even if it has already run (P5-R5). `escalation.supersede_requested` is audited before the
   replacement is saved; if that write fails, nothing changes.
5. `execution.requested` is audited and **EXECUTING is persisted**. If either fails, the action is
   not invoked and the item stays ready. `execution.started` is then audited, as the durable
   evidence that the authorization is used; if that fails, the action is not invoked and the
   item stays EXECUTING until a person reconciles it.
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

## Which record proves what

The queue's `state` says where an item is. The audit log is what the state is checked against.

| Question | Audit record |
|---|---|
| Was a decision or authorization asked for? | `escalation.decision_requested`, `execution.authorization_requested`: an attempt only |
| Was it given? | `escalation.decided` (approve), `execution.authorized`, with the matching request |
| Was an execution attempted? | `execution.requested`: the action has **not** run yet; may be tried again |
| Is it used? | `execution.started`, and every outcome or reconciliation record |
| Was it withdrawn? | `escalation.supersede_requested`, `escalation.superseded`, `escalation.blocked`, a replacement naming it in `supersedes`, or a different later decision |
| What is the item about? | subject, output hash, binding hash and `supersedes`, in `escalation.created` and in the request and completion records of a decision or an authorization |
| How did it end? | `execution.executed`, `execution.execution_failed`, `execution.outcome_unknown`, `execution.reconciled` |

Execution needs "given" and none of "used" or "withdrawn". Recovery (`review recover`) may complete
the record of a decision only under the same condition, and only for an item that still is what the
log says it is. It writes the same record as the normal path, plus who recovered it (P5-R5),
but leaves out a subject or link that no earlier record names (P5-R6). It may always complete
the record of a reconciliation that nothing contradicts, since that describes a settled effect and
enables none.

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
| queue save fails during reconcile, after the ledger is settled | unchanged (still uncertain) | settled | reported as `INCOMPLETE (ledger settled, queue not saved)`; fix storage, reconcile again with the ledger's outcome |
| audit or queue write fails before EXECUTING | still ready; action not invoked | untouched | fix storage, execute again |
| ledger unreadable or unwritable before the side effect | EXECUTION_FAILED | untouched | fix the ledger; the batch stopped |
| audit write of `execution.started` fails | EXECUTING; action not invoked | untouched | fix storage, reconcile as failed |
| crash or failed save during a supersession, before or after the replacement is saved | still ready, but withdrawn | untouched | execute the old item: it becomes SUPERSEDED and nothing runs, even if its approved context has returned |
| timeout or error after the side effect | OUTCOME_UNKNOWN | STARTED, effect recorded | reconcile from downstream evidence |
| ledger write fails during or after the side effect | OUTCOME_UNKNOWN | STARTED; the effect may be unrecorded | reconcile; the batch stopped |
| process dies during the action | EXECUTING | STARTED | reconcile |

### Used up without running

An approval or automatic authorization is **used** when its attempt reaches `execution.started`,
which is written after EXECUTING is saved and before the action is invoked. Up to that point a
failure leaves the item ready, and you execute it again.

If writing `execution.started` itself fails, the action was not invoked, but the item stays
EXECUTING. The tool does not retry it: a state file cannot prove afterwards that nothing ran.
Restore the audit storage and reconcile the item. The outcome is "failed", because nothing ran. The
item becomes EXECUTION_FAILED, which is final. The approval is gone although no effect happened.
This is deliberate: it costs availability, never a second effect.

No command renews an approval. What is possible:

| Item | Way on |
|---|---|
| Guardrail, human review | the application runs the request again; that creates a new review, which a person decides afresh |
| Guardrail, automatic output | submitting the same output in the same context returns the EXECUTION_FAILED item every time. A different output, or a changed context, is authorized separately |
| DeskFlow ticket | a replay reports `ALREADY HANDLED`. The ticket cannot be reopened. New work on the same order needs a new ticket, which is validated and authorized from the start. The demo command has no option to add one |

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
never undone. If a reconciliation is interrupted after the ledger and before the queue, the CLI
reports `INCOMPLETE (ledger settled, queue not saved)` with exit status 1, not a refusal.
Repeating it with the same outcome usually finishes the queue, and the opposite outcome is
refused. A refund the ledger has marked COMPLETED can never be repeated, even while the queue
item is unsettled.

**Historical outcomes cannot always be reconstructed.** The ledger keeps one state per business
operation, not per attempt. Suppose attempt A fails before any refund, its "failed"
reconciliation settles the ledger but the queue save fails, and a second authorization then
refunds the same order. The operation is now COMPLETED, so finishing A as "failed" (the truth) is
refused, while "succeeded" is accepted and marks A EXECUTED although A did nothing. Exactly one
refund exists throughout; only A's recorded outcome is wrong. Finish such an item with a note
that names the real sequence, and treat the audit log's intent record for A as the evidence of
what was claimed at the time.

**`ALREADY HANDLED` does not mean complete.** A replay reports every item that already has a
queue item as `ALREADY HANDLED` and repeats nothing, with exit status 0, even when an AUTHORIZED
or APPROVED item is missing its audit completion record. To investigate:

1. `review list` shows each item's state; an AUTHORIZED or APPROVED item after a finished run
   deserves a look.
2. `review execute ID` either runs it (if its evidence is complete) or refuses and names the
   missing record and `review recover ID`.
3. `review recover ID --reviewer NAME` completes the record only when the matching intent is in
   the log; it never changes state, settles an execution or runs an action.
4. For EXECUTING or OUTCOME_UNKNOWN items, compare `operations` (DeskFlow's ledger) with the
   queue and use `review reconcile`; `recover` reports such an item's state and says so.

## What is not guaranteed

- **No exactly-once execution.** This is single-process local persistence, not a transaction.
- **No resistance to a coordinated rollback.** An edited or older queue file alone is caught by
  the newer audit log, except where a record never reached it (see
  [limitations](limitations.md#by-design)). Rolling back the queue *and* the log to the same
  moment is not detected.
- **A time-of-check to time-of-use window remains** between the final revalidation (step 3) and
  the side effect. Only a downstream system with conditional updates could close it.
- Binding detects changes to contract and policy *names and versions*. Behaviour changes need a
  version bump.
