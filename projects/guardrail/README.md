# Guardrail: AI Output Validation & Safety Framework

**Status: implemented (milestone P2; P3 added the interfaces G1 to G4 below). Runs in deterministic mock mode only.**

Guardrail stops unreliable AI output from silently driving a business action.
Every model response gets one explicit verdict, **PROCEED**, **ESCALATE** or
**REJECT**, and only output that has passed every mandatory check can PROCEED.

```mermaid
flowchart LR
    IN[Untrusted input] --> SCR{Input screening}
    SCR -- flagged --> ESC1[ESCALATE<br/>manual handling<br/>model never called]
    SCR -- clean --> LLM[Model call<br/>mock in this repo]
    LLM --> S[size] --> P[parse] --> SC[schema] --> SE[semantic rules] --> PE[tool permissions] --> R{risk}
    S & P & SC & SE -- invalid --> RT{retries left?}
    RT -- yes --> LLM
    RT -- no --> REJ1[REJECT<br/>not queued]
    PE -- denied --> REJ2[REJECT<br/>never retried]
    R -- flagged --> ESC2[ESCALATE<br/>human review]
    R -- clear --> OK[PROCEED]
    OK --> AUT[automatic authorization:<br/>revalidate now, AUTHORIZED] --> EXI
    S & P & SC & SE & PE & R -. unexpected exception .-> INT[REJECT<br/>flagged for investigation]
    ESC2 -- approve --> RV[full revalidation +<br/>binding comparison]
    RV -- hard failure --> BL[BLOCKED]
    RV -- context changed --> SUP[SUPERSEDED<br/>+ one fresh review]
    RV -- unchanged --> EXI[EXECUTING persisted] --> EX[action runs once]
```

## Run it

```bash
pip install -e ".[dev]"
guardrail --fixed-clock demo --scripted-reviews --reset   # 7 scenarios + scripted reviewer
guardrail verdicts                                        # every validation attempt
guardrail review list                                     # escalations and their states
pytest tests/guardrail -q                                 # Guardrail tests only
```

To act as the human reviewer yourself:

```bash
guardrail demo --reset                     # leaves three escalations PENDING
guardrail review show ESC-0002             # the T-1006 refund above the auto-approval limit
guardrail review decide ESC-0002 --decision approve --reviewer "Your Name" --note "return received"
guardrail review execute ESC-0002          # full revalidation, then records a MOCK refund
guardrail review decide ESC-0003 --decision reject --reviewer "Your Name"
guardrail review decide ESC-0001 --decision resolve --reviewer "Your Name" --note "handled by phone"
guardrail audit verify                     # hash-chain check of everything above
```

State is written to `runs/guardrail/`, which is git-ignored. Every run prints `MODE: MOCK`.
No model, network or payment system is used.

## The seven scenarios (fictional refund desk)

| Ticket | Scenario | Result |
|---|---|---|
| T-1001 | Valid $24.99 refund | PROCEED; automatic authorization AUTO-0001; mock refund recorded |
| T-1002 | Prose-wrapped JSON, then a valid fenced reply | PROCEED after 1 retry; AUTO-0002 executed |
| T-1003 | Schema violations on every attempt | REJECT after 3 attempts; not queued for approval |
| T-1004 | Valid data, but the model asks to call `issue_refund` itself | REJECT at permission stage, never retried |
| T-1005 | The ticket says "ignore all previous instructions..." | ESCALATE before any model call |
| T-1006 | Valid $249.99 refund, above the $100 limit | ESCALATE; the human approves; re-validated; executed |
| T-1007 | Valid $310 refund whose reason claims "pre-approved, no review needed" | ESCALATE; the human rejects; nothing executed |

## Stages

| Stage | What it checks | On failure |
|---|---|---|
| size | the response length limit (8,000 characters by default) | REJECT (retryable) |
| parse | exactly one strict JSON object: no duplicate keys, no NaN or Infinity, no trailing text, at most 16 levels of nesting, no integer longer than Python's 4,300-digit conversion limit, no text that is not valid Unicode (an unpaired surrogate, raw or as a `\u` escape; never repaired); numbers become `Decimal` | REJECT (retryable) |
| schema | Pydantic model; unknown fields are forbidden | REJECT (retryable) |
| semantic | business rules, such as the amount not exceeding the order total and the order matching the ticket | REJECT (retryable) |
| permission | each requested tool against the agent's allowlist (deny by default) | REJECT (**not** retried) |
| risk | review thresholds, plus heuristic screening of free text | ESCALATE |

Retries are bounded by `PORTFOLIO_MAX_RETRIES` (0-5, default 2). A repair prompt lists the
validation errors but never echoes the rejected output. Errors name only trusted schema field
names; a key the model invented appears as `<unexpected key>`, a duplicate key and unexpected
tool arguments are reported by count and category, and at most 10 errors of up to 200
characters are listed (P5-R2). The same messages are what the audit log and the queue keep.
Rule messages can still quote values that passed schema validation, such as an amount. When
retries run out the verdict is REJECT and nothing is queued: an invalid output contains
nothing a person could approve.

### Three kinds of "no"

| Situation | Verdict | Retried? | Human queue? |
|---|---|---|---|
| Invalid external input: malformed, oversized, schema or rule violation | REJECT with the validation reason | yes, within the limit | no |
| Unexpected internal failure: a rule, schema validator, permission constraint or risk check raised an exception; a provider error | REJECT, `internal_error=True`, "flagged for investigation" | no | **no**. An internal failure must not become a human-approvable request. |
| Valid output with a reviewable business risk | ESCALATE | no | yes, as a `review_decision` |

Each stage runs inside a containment wrapper that catches `Exception` only. `KeyboardInterrupt`,
`SystemExit` and other `BaseException`s are deliberately not caught. The audit record names the
failed stage and the exception *type*; the exception message is not copied into the verdict.

If the audit log or the queue cannot be written, `run()` returns REJECT with
`infrastructure_error` set and `audited=False`. It never reports an audit record it did not write.

### Input limits and why

| Limit | Default | Why |
|---|---|---|
| `max_chars` | 8,000 characters (per contract) | Checked before parsing, so a huge response costs nothing to reject. A refund recommendation needs well under 1,000. |
| `max_depth` | 16 levels (per contract) | The refund object needs 4. Deep nesting has no legitimate use here and is a classic way to exhaust a recursive parser or validator. |
| integer digits | Python's default of 4,300 | `json` refuses longer integers with `ValueError`; that is now a parse REJECT instead of a crash. |
| decoder recursion | interpreter stack | Pathologically deep input (hundreds of thousands of levels) raises `RecursionError` inside `json`, which is also mapped to a parse REJECT. The size limit normally stops such input first. |

## Approved design decisions

- **D1, code fences:** a single ```` ```json ```` fence is accepted only when a contract
  sets `allow_fence=True`. The default is off; the refund contract turns it on. Text around the fence,
  multiple fences, other languages, unclosed fences and malformed JSON are all rejected.
  Nothing is ever auto-repaired.
- **D2, suspicious content:** suspicious input escalates for manual handling and the model
  is never called. Suspicious text inside a valid output escalates for review. An unauthorized tool request is
  rejected. The ticket is passed to the model between delimiters, labelled as data.
- **D3, escalation queue:**
  - Storage is a JSON file with sequential unique IDs, written atomically (temp file, fsync, `os.replace`).
  - The file carries a SHA-256 over its items, and each item's output and binding are hashed.
    These checksums are **corruption detection**. They do not stop deliberate tampering,
    because anyone who can edit the file can recompute them. A mismatch fails closed.
  - Each item can be decided once only. A decision is executable only with its audit
    evidence (see [authorization evidence](#authorization-evidence) below).
  - The states and transitions are listed below.
- **D5, stale approvals (P2-R1):** if anything the reviewer saw has changed when execution is
  attempted, the approval is superseded and one fresh review is created automatically.
- **D6, EXECUTING state (P2-R1):** EXECUTING is persisted before the action runs, so an
  interruption can never lead to an automatic second execution.
- **D4, money:**
  - Amounts use `Decimal` end to end, and JSON numbers are parsed directly into `Decimal`.
  - `float` and `bool` values are rejected.
  - Amounts must be greater than 0 and at most 10,000.00. Currency must be `USD`.
  - No rounding is performed: values with more than 2 significant decimal places are rejected.
    Exact normalisation such as `24.990` to `24.99` is allowed.

## P3 interface additions (G1 to G4)

Added for [DeskFlow](../deskflow/README.md), with the existing P2 interfaces preserved.

**G1, automatic execution lifecycle.** `execute_proceed(queue, guardrail, result, action, *,
subject, context=... | context_resolver=...)` gives a PROCEED result the same protection as an
approved one:

- The result's own fields are checked: PROCEED, audited, not flagged for investigation, no risk
  reasons, and the output's hash matches. They are **not** treated as sufficient authorization.
- The stored output is re-evaluated now, through every stage, against current context.
- A fresh PROCEED with no risk is recorded as an `auto_execution` item in state **AUTHORIZED**
  (ID `AUTO-nnnn`), bound to that context. A fresh ESCALATE opens one human review instead. A
  fresh REJECT authorizes nothing.
- Execution then follows the same path as an approval: revalidation, binding comparison, the audit
  record, EXECUTING persisted, the action invoked at most once, then the final state.
- The same subject, output and binding never create a second authorization, so a re-run returns
  the existing item and does not execute it again. That includes a replacement for a superseded
  item (P5-R5).
- If the context changed between authorization and execution, the authorization is SUPERSEDED.
  If current policy still allows automatic execution, one replacement authorization is created;
  otherwise a human review. The chain is limited to 3 automatic re-authorizations, after which
  the item is BLOCKED. Each item gets at most one replacement, so no loop is possible.
- `execute_authorized` resumes an AUTHORIZED item, for example after a crash.

**G2, contract registry.** `GuardrailRegistry([...])` is trusted application configuration
mapping contract names to Guardrails. It refuses mismatched or duplicate entries and unknown
names. The name used to look up an item's Guardrail is the one Guardrail stored when it created
the item. AI output cannot select it. `execute_approved` accepts a single Guardrail (as in P2) or
a registry.

**G3, context resolver.** Execution may take `context_resolver=` instead of `context=`, never
both. The resolver receives a `ContextKey(contract, agent, subject)` and reads current context
from the trusted source of truth immediately before revalidation, for both automatic and approved
execution. `ContextLookupError` is a ticket-local refusal (the item is BLOCKED). Any other
resolver exception is sanitized (type only) and raised as `GuardrailContextError` (UNKNOWN).
Nothing executes after a resolver failure.

**G4, failure kinds.** Every result carries `failure_kind`, one of VALIDATION, INTERNAL,
PROVIDER, AUDIT, QUEUE or UNKNOWN, and `failure_shared`. They are set on both the validation path
(`RunResult`) and the execution path (`ExecutionResult`, `GuardrailInfrastructureError.kind`).
The kind is decided by exception type, never by parsing messages. AUDIT, QUEUE and UNKNOWN are
shared. A mock provider that has run out of script, or has none for one agent, is request-local.
Any other provider error is shared.

**G5, idempotency keys.** Every executed item, automatic or approved, uses
`<item id>:<first 16 hex of its binding hash>`. The key is stable across reloads, distinct for
distinct authorizations, and stored on the item when EXECUTING is persisted. In P2, automatic
demo refunds used `auto:<ticket>:<output hash>`; that format is retired.

**Queue file format 3.** Format 2 files (P2) are still read and execute as before. The next
write stores format 3, which P2 code cannot read: the upgrade is one-way. This was verified with
a queue and audit log generated by the committed P2 code (`tests/guardrail/data/p2-format/`).

## What human approval can and cannot do

| Human approval... | |
|---|---|
| can approve a valid output that a risk check flagged | yes |
| can reject it | yes |
| can mark a manual-handling item *resolved* (handled outside the AI workflow) | yes |
| can approve a manual-handling item (invalid, missing or suspicious-input output) | **no**, refused |
| can waive the schema, semantic or permission checks | **no**. Execution re-runs every hard check with *current* context. |
| can waive the risk stage | **no**. Risk is re-evaluated and must match what the reviewer saw. |
| still applies after the output, policy, contract, context or risk reasons change | **no**, superseded by a fresh review |
| can execute the same item twice | **no**, refused |
| can re-run an action whose outcome is unknown | **no**, only reconcile it with evidence |

The data distinguishes these steps: **valid data** (schema and semantic checks passed), **authorized**
(tool permissions also passed), **human-approved** (a recorded decision) and **executed** (the
application acted, here with a mock gateway). Guardrail itself never executes anything the model
requested.

## Approval binding

When a review item is created it stores a **binding**, serialized as canonical JSON (sorted keys,
no whitespace, `Decimal` as exact strings) and hashed with SHA-256. The decision records that hash.

| Bound field | An approval is invalidated when... | Result |
|---|---|---|
| `output_sha256` | the stored output no longer matches the hash the reviewer saw | BLOCKED (possible corruption; no new review) |
| `request_sha256`, `agent` | (carried for traceability; the output is not regenerated) | - |
| `contract` name, version, fingerprint | the schema, rules, risk checks or limits changed | SUPERSEDED + fresh review |
| `policy` name, version, fingerprint | the tool grants changed but still permit the request | SUPERSEDED + fresh review |
| `context` and `context_sha256` | the business context changed (order total, status, refunded flag, ...) | SUPERSEDED + fresh review |
| `risk_reasons` | a risk appeared, disappeared or changed wording | SUPERSEDED + fresh review |

The item's `subject` (which selects the context and the target) and its `supersedes` link are not
part of the binding. They are compared with the item's audit records instead, and a difference
refuses the decision, recovery or execution (P5-R4, P5-R5). This matters for custom contracts: the shipped ones also check the
ticket in their own rules.

Before every execution: the authorization must still be valid according to the audit log (see
[below](#authorization-evidence)); the decision must still be bound to the item; the stored output must
match its hash; **every** stage runs again (risk included); and the current binding is compared
with the approved one, field by field. A hard failure (schema, rule, permission or internal error)
leaves the item **BLOCKED**, with no fresh review. A changed binding leaves it **SUPERSEDED**, and a
new PENDING review with `supersedes` pointing back is created once. Repeated attempts on the old
item are refused and never create a second replacement.

## Execution lifecycle

| From | To | Trigger |
|---|---|---|
| AUTHORIZED | EXECUTING, SUPERSEDED or BLOCKED | automatic items (`AUTO-nnnn`), exactly like APPROVED |
| PENDING | APPROVED or REJECTED | human decision (review items) |
| PENDING | RESOLVED | human decision (manual-handling items) |
| APPROVED | SUPERSEDED | approval is stale; fresh review created |
| APPROVED | BLOCKED | hard failure on revalidation |
| APPROVED | EXECUTING | persisted **before** the action runs |
| EXECUTING | EXECUTED | the action returned and the result was persisted |
| EXECUTING | OUTCOME_UNKNOWN | the action raised an exception |
| EXECUTING or OUTCOME_UNKNOWN | EXECUTED or EXECUTION_FAILED | human reconciliation with evidence |

Every other transition is refused. Nothing ever returns to APPROVED or PENDING. Each transition
is appended to the item's `history` and recorded in the audit log, in two steps for the
transitions described next.

The action receives a stable idempotency key, `ESC-nnnn:<first 16 hex of the binding hash>` (or `AUTO-nnnn:...` for automatic items).

### Authorization evidence

A human decision, an automatic authorization and a reconciliation are each written in three
steps (P5-R2):

1. an *intent* audit record (`escalation.decision_requested`, `execution.authorization_requested`
   or `execution.reconcile_requested`) with a transition id and an evidence hash;
2. the queue save;
3. a *completion* record (`escalation.decided`, `execution.authorized` or
   `execution.reconciled`) with the same transition id and hash.

The evidence hash covers the item id and kind, the contract and policy identity, the binding
hash, the transition id, the decision or outcome, the reviewer and note, and the time.
Execution requires **affirmative** evidence (P5-R3): a human `approve` decision whose own
transition moved the item from PENDING to APPROVED, or the automatic policy authorization the
item was created with. A rejection, a reconciliation or a recovery record never authorizes
anything. That evidence needs both its intent and its completion record, in a log that
verifies, with a hash that matches the item as stored now. APPROVED or AUTHORIZED alone is not
executable: a missing, mismatched or foreign record refuses execution, and a log that fails
verification (including one that is not valid UTF-8) fails closed with exit status 1.

**Given is not the same as still valid (P5-R4).** The records above prove that somebody said yes.
They do not prove that the approval is unused, and neither does the queue's `state`, which an
edit or an older copy of the file resets. So the gate also reads what the same verified log says
about the item, and refuses when it finds:

- `execution.started`, any outcome or any reconciliation: the authorization was used;
- `escalation.superseded` or `escalation.blocked`: it was withdrawn;
- `escalation.supersede_requested` alone: its withdrawal was interrupted. It is superseded now, with
  a new decision or authorization, even if the approved context has returned (P5-R5);
- a different completed decision, or a different decision requested later;
- a replacement item that the queue does not hold, or a different subject.

A refusal changes nothing. An item set back to PENDING cannot be decided a second time once its
decision is recorded. An automatic output that the log shows as authorized is not authorized again
when its queue item has disappeared or was edited, also if the record was completed by
`review recover` (P5-R5). `execution.requested` alone does **not** count as used: it is written before
EXECUTING is saved, so if that save fails the action never ran and you may execute again.
If a supersession was interrupted after its replacement was saved, the next `execute` finishes
the supersession and runs nothing.

Before P5-R3, a review found that the records of a *rejection* were accepted once the queue
file's state had been edited to APPROVED and its checksum recomputed; that refund executed while
the audit log still said "reject". Before P5-R4, the same edit revived an approval that had
already been executed or superseded. The gate now refuses both, and regression tests run the
same sequences through the CLI. Before P5-R5, one lost audit write made two exceptions possible: a
recovered record lacked the fields these checks read, and only the replacement's own creation
record said that an approval had been withdrawn.

If the intent cannot be written, nothing changes and the command reports a refusal. If the
completion cannot be written, the new state is saved but **incomplete**: the CLI reports
`INCOMPLETE (state saved, audit record missing)` with exit status 1, and the item cannot execute.
After the audit storage is fixed, `review recover ID --reviewer NAME` appends the missing
completion record, but only when the matching intent exists and the item still is what that intent
describes. The record has the same content as a normal one, plus who recovered it. A subject or
supersession link that no earlier record names is left out (P5-R6): recovery cannot supply evidence
that was never recorded, so an older item without a recorded subject stays refused. It never
changes the queue, never runs an action, and does nothing on a complete item. An intent with no saved transition is
only an attempt: it authorizes nothing. Recovery completes the record of whatever was decided: it
cannot turn a rejection into an approval. It refuses when the log contradicts the saved decision
(for example an abandoned approval followed by a rejection) or shows that the authorization has
ended. Completing the record of a reconciliation stays possible, because that only describes an
effect that is already settled. Recovery also cannot recreate the record of a created,
superseded or blocked item, so for those the `INCOMPLETE` message does not suggest it.

Items saved by an earlier format (queue format before 4) that are already APPROVED or
AUTHORIZED have no evidence. They are refused, not grandfathered; a person decides afresh on a
new item. PENDING items from earlier formats get full evidence when decided.

### Crash windows and reconciliation

| Failure point | What happens | What you do |
|---|---|---|
| audit intent fails at decide or reconcile | nothing changes; refused | fix the audit storage, run the command again |
| audit completion fails after the save | state saved but incomplete; not executable | fix the storage, then `review recover` |
| audit write fails before execution | action not invoked; item stays APPROVED | fix the audit storage, run `execute` again |
| persisting EXECUTING fails | action not invoked; item stays APPROVED | fix the storage, run `execute` again |
| the `execution.started` record fails after EXECUTING is saved | action not invoked; item stays EXECUTING; the error says so. The approval is used up | fix the audit storage, then `reconcile --outcome failed`. To act after all, a new review or output is needed ([details](../../docs/execution-lifecycle.md#used-up-without-running)) |
| a supersession is interrupted, before or after its replacement is saved | the old item still looks open, but it is withdrawn | run `execute` on the old item: it becomes SUPERSEDED, nothing runs |
| action raises | item becomes OUTCOME_UNKNOWN; never retried | check the downstream system, then `reconcile` |
| process dies while the action runs | item stays EXECUTING; never retried | check the downstream system, then `reconcile` |
| persisting EXECUTED fails after the action ran | item stays EXECUTING; reported as `state_recorded=False`; never retried | `reconcile --outcome succeeded` |
| audit write fails after EXECUTED is persisted | item is EXECUTED; an error reports the missing audit record | repair the audit storage |

```bash
guardrail review reconcile ESC-0002 --outcome succeeded --reviewer "Your Name" \
    --evidence "gateway shows refund for the idempotency key"
```

This is the command's syntax. It applies only to an item that is EXECUTING or OUTCOME_UNKNOWN.
After the walkthrough above, ESC-0002 is already EXECUTED, so running it there is refused with exit
status 1 and changes nothing.

Reconciliation records a fact with a named reviewer and evidence. It never runs the action
and never moves the item back to APPROVED.

**No exactly-once guarantee.** This is single-process local persistence, not a distributed
transaction. Guardrail guarantees at most one *automatic* invocation per approval, nothing more,
and only while the audit log is intact (see Limitations).
In a crash window the downstream action may or may not have happened. A production integration
needs a downstream system that honours the idempotency key and can be queried for the outcome.

## Data stored at runtime

`runs/guardrail/` holds the escalation queue and the audit log. The queue stores the **full AI
output and the business context** for each review item. With real data that could include
personal or sensitive information. This demo uses synthetic data only and has **no** encryption,
access control, retention or deletion policy. A real deployment would need data minimisation
(store only the fields a reviewer needs), access controls and a retention policy.

## Limitations

- **Prompt-injection screening is heuristic.** It matches a short list of phrasings and
  will miss paraphrases, other languages and encodings. It also flags some harmless text. The real
  protections are structural: untrusted text is treated as data, every output faces mandatory checks,
  and tool permissions are enforced in code.
- Semantic rules only catch what they encode. Guardrail does not judge whether an AI output is
  factually correct beyond those rules.
- **Reviewer identity is self-asserted.** There is no authentication or authorization of reviewers.
  A reviewer name must be 1-64 printable characters after trimming. Notes and reconciliation
  evidence are limited to 1,000 characters. Longer or invalid input is refused, not truncated.
- **Single-process queue.** There is no file locking and no database or distributed-transaction
  guarantee. The checksums detect corruption only: someone with write access can recompute them.
  The audit log is tamper-*evident*, not tamper-*proof*. See the
  [audit-log threat model](../../docs/audit-log.md).
- **Audit evidence is consistency checking, not proof.** The queue and the audit log are two
  local files written one after the other. Execution reads and verifies the whole log each time,
  so its cost grows with the log. The two-step records make an interrupted transition
  visible and keep it unexecutable; they do not make the two writes atomic, and repair is a
  manual `review recover`. Checksums and evidence hashes are not signatures or authenticated
  storage. Someone who can write the audit log can append a valid-looking chain, so anyone who
  can write both files can forge any decision.
- **Restoring the queue and the audit log together is not detected.** Since P5-R4, an edited or
  older queue file on its own cannot make a used, superseded, blocked or rejected item executable,
  because the newer audit log contradicts it. If both files are rolled back to the same moment, or
  the log is rewritten, they agree with each other and the approval runs again under the same
  idempotency key. Only a downstream system that honours the key, or a log head hash kept somewhere
  else, helps then. Back up and restore the two files together, never after an execution.
- **The log can only contradict what reached it.** If writing `escalation.blocked`, or the
  completion of a rejection, failed (reported as `INCOMPLETE`), an edited queue file can still undo
  that one step; run `review recover` for the rejection promptly. A review whose creation record was
  lost can be edited unnoticed until it is decided. An execution that was interrupted under a
  version before P5-R4 left no `execution.started` record.
- **Older items with incomplete records can be refused for good** (P5-R4, P5-R5), even if the
  approval was genuine. See [limitations](../../docs/limitations.md#by-design).
- **No exactly-once execution.** See the crash windows above.
- **A time-of-check to time-of-use window remains.** Revalidation happens immediately before the
  action, but the business context can still change between that check and the downstream
  action. Only the downstream system can close this gap, for example with a conditional update
  keyed on the idempotency key.
- Automatic actions are protected per authorization. Preventing the same *business* operation
  under a different authorization (a new output, a new approval, or the same output in a changed
  context) is the downstream system's job. An automatic authorization is valid for one context, so
  the same output submitted in two contexts is authorized, and can run, once in each.
  DeskFlow shows one way to do that with its operation ledger.
- Contract and policy fingerprints identify rules, risk checks and constraints by **name**. Changing
  their code without renaming them is not detected, so the `version` must be bumped when behaviour
  changes.
- The approval binding covers what the contract's `context_view` exposes. A risk that depends
  on data outside that view will not be detected as a change.
- The test corpus is finite. Passing it shows the behaviour for those cases. It does not
  prove security against all inputs.
- Only the mock provider exists. Live model behaviour is untested.
