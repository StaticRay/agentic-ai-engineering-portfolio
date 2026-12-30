# DeskFlow: AI business workflow automation

**Status: implemented (milestone P3). Runs in deterministic mock mode only.** All customers,
orders and tickets are synthetic. The AI is a scripted mock. Payments, email and the CRM are
simulated records in a local file.

DeskFlow is a small customer-support desk for a fictional retailer. AI agents classify tickets,
extract the order in question, draft replies, decide on refunds and route account problems. Every
AI response goes through [Guardrail](../guardrail/README.md) before it can influence anything, and
every action runs through Guardrail's execution lifecycle. The AI never decides ownership,
eligibility, permissions or approval thresholds. Trusted code and business data do.

## Try it (5 commands)

```bash
pip install -e ".[dev]"
deskflow --fixed-clock demo --reset   # 14 tickets, scripted reviewer, safety checks, summary
deskflow review list                  # every automatic and human-review item and its state
deskflow operations                   # business-level operation ledger and mock side effects
deskflow audit verify                 # hash-chain check of the shared audit log
```

State lives in `runs/deskflow/` (git-ignored). Running `deskflow demo` again **without**
`--reset` keeps all history: handled tickets are reported `ALREADY HANDLED`, nothing executes
twice, and the safety check shows `0 new side effect(s)`. `--reset` deletes only DeskFlow's four
state files (`audit.jsonl`, `escalations.json`, `store.json`, `operations.json`) in the work
directory, and only when you pass it.

To act as the reviewer yourself after a demo run:

```bash
deskflow review show ESC-0007                  # the fresh review created for T-2007
deskflow review decide ESC-0007 --decision reject --reviewer "Your Name" --note "fraud flag"
deskflow review decide ESC-0005 --decision resolve --reviewer "Your Name"   # manual handling
deskflow --fixed-clock demo                    # replay: everything ALREADY HANDLED, 0 new effects
deskflow review reconcile AUTO-0003 --outcome failed --reviewer "Your Name" --evidence "claim"
```

The last command is refused with exit status 1, and nothing changes. The demo's scripted reviewer
has already reconciled AUTO-0003 (T-2008) as succeeded from the mock gateway's record. A
reconciliation that contradicts the gateway record is always refused.

## Architecture

```mermaid
flowchart LR
    TK[Ticket<br/>text = untrusted<br/>customer + form = web form] --> TR[Triage agent<br/>classify + extract]
    TR --> G1{Guardrail<br/>triage contract}
    G1 -- REJECT --> X1[rejected]
    G1 -- ESCALATE: input flagged --> MAN
    G1 -- PROCEED --> RT{Trusted routing<br/>form decides workflow}
    RT -- triage disagrees --> MAN[manual handling]
    RT --> WA[Workflow agent<br/>status / refund / account]
    WA --> G2{Guardrail<br/>workflow contract}
    G2 -- REJECT --> X2[rejected]
    G2 -- ESCALATE --> HR[human review]
    G2 -- PROCEED --> AU[execute_proceed:<br/>revalidate, AUTHORIZED,<br/>EXECUTING persisted]
    HR -- approve --> AP[execute_approved:<br/>revalidate, EXECUTING persisted]
    AU & AP --> MS[Mock services<br/>payments / email / CRM]
    MS --> OL[(Operation ledger<br/>business idempotency)]
    BS[(Business store<br/>source of truth)] -. trusted context .-> G1 & G2
    BS -. context resolver, read again<br/>just before revalidation .-> AU & AP
```

| Module | Role |
|---|---|
| `domain.py` | `Ticket` model; `BusinessStore`, the persistent mock CRM and order database and the **source of truth**; the context resolver |
| `contracts.py` | four Guardrail contracts and per-agent tool policies (triage, order status, refund, account routing) |
| `integrations.py` | `OperationLedger` (business-level idempotency) and `MockServices` (payments, email, CRM) |
| `pipeline.py` | `Desk` (one work directory's state and trusted configuration), per-ticket processing, `run_batch` |
| `storage.py` | small JSON files written atomically with a corruption-detection checksum |
| `cli.py` | the `deskflow` command |

All four contracts share **one** audit log and **one** queue. The queue's contract registry
(Guardrail G2) maps the contract name stored on an item to the Guardrail that enforces it. The
name comes from trusted configuration, never from AI output.

## The three workflows

| Workflow | What the AI produces | What trusted code checks | Automatic action |
|---|---|---|---|
| **W1 order status** | status, tracking number and a reply | the order is the ticket's verified order and belongs to the customer; status and tracking equal the record; the message cites no other order or tracking number | mock email |
| **W2 refund** | a full-refund decision with an exact `Decimal` amount | ownership; status `delivered`; not already refunded; amount equals the order total; currency. Risk: amount above 100.00, fraud flag, a customer with 2 or more refunded orders | mock refund up to 100.00; above that, a person decides |
| **W3 account / support escalation** | a queue (billing, security, general), a priority and a summary | ticket match. Risk: security queue, urgent, VIP account | mock CRM assignment for routine cases; a person confirms the others |

Account changes are never available to the AI. No policy grants `change_account_email` or any
other write tool. Each agent's only tool is a read-only lookup restricted to its own customer or
order.

## Trust boundaries

| Source | Trusted for | Not trusted for |
|---|---|---|
| ticket text | nothing (screened, then passed to the model as delimited data) | anything |
| ticket `customer_id` and `form` | identifying the (simulated, authenticated) customer and the form they chose | anything else |
| AI output | nothing until Guardrail validates it; even then only within the contract | ownership, eligibility, permissions, thresholds, workflow or contract choice |
| business store | facts: ownership, totals, status, refunded and fraud flags | - |
| application policy (`contracts.py`) | thresholds, tool grants, routing | - |
| human reviewer | approving or rejecting a flagged, validated output | waiving hard checks (execution revalidates everything) |
| mock services | recording simulated side effects | - |

**Routing is trusted.** The workflow comes from the ticket's form (`FORM_CATEGORY`). If triage
classifies the ticket differently, the ticket goes to a person (`manual_handling`). The AI can
neither select a contract nor weaken a policy. A triage output naming a contract is a schema error.

## Two layers of duplicate protection

| Layer | Identity | Prevents |
|---|---|---|
| Guardrail (authorization level) | the queue item: `AUTO-nnnn` or `ESC-nnnn`, key `<id>:<first 16 hex of the binding hash>` | the same authorization or approval running twice |
| DeskFlow operation ledger (business level) | trusted business data: `refund:<order_id>`, `reply:<ticket_id>`, `assign:<ticket_id>` | the same *business operation* running twice under a **different** authorization: a new AI output, a new approval, a restart, a batch re-run |

The ledger (`operations.json`) behaves as follows:

- **Completed operation, same payload:** returns the original result. No new side effect, whatever the key.
- **Same key or same operation, different payload:** refused with `IdempotencyConflict`. No side effect.
- **Operation STARTED but never resolved** (a timeout, a crash): every new attempt is refused with
  `OperationUnresolved` until a person reconciles it.
- **Unreadable or unwritable ledger:** the integration fails closed with `LedgerUnavailable`,
  and the batch stops. The ledger is never silently reset.
- **A new key for a completed operation** is kept as an *alias*: it maps to the existing
  operation, so reusing it with a different payload is refused. An alias creates no operation and
  no side effect, and returns the original result. Every Guardrail execution key also appears in
  the ledger, so a duplicate invocation shows up as an extra key and is never hidden.

**Reconciling an uncertain refund.** The mock gateway's effect record is the trusted evidence.
`deskflow review reconcile` accepts only a claim that agrees with it:

- "succeeded" needs a recorded effect.
- "failed" is refused when an effect was recorded, because a FAILED operation may be attempted
  again.
- The order's `refunded` flag must match the gateway record. If it does not, both outcomes are
  refused and the operation stays unresolved for manual investigation.

Nothing is re-run or reversed, and a refused claim changes nothing. Details are in
[execution-lifecycle.md](../../docs/execution-lifecycle.md#crash-windows).

**Audit evidence.** Automatic authorizations, human decisions and reconciliations are recorded
as an audit intent before the queue changes and a completion record after. An item without its
completion record cannot execute. A `review` command reports an interrupted transition as
`INCOMPLETE` with exit status 1; in a batch, an audit failure is a shared failure, so the batch
stops with exit status 3. `deskflow review recover ID --reviewer NAME` completes the record once
the audit storage works again. Only an approval or the automatic policy authorization can make an
item executable (P5-R3): the records of a rejection never do, even if the queue file's state is
edited. An approval that the audit log shows as used or superseded is refused too (P5-R4), before
the ledger is asked. For example, T-2007's first approval stays dead even if the fraud flag is
later cleared: the withdrawal is recorded before the replacement review is saved (P5-R5), so a lost
record of that review does not bring the approval back. This relies on an intact audit log (see
Limitations). If a reconciliation settles the ledger but the queue cannot be saved, the CLI reports
`INCOMPLETE (ledger settled, queue not saved)`, not a refusal; reconcile again with the outcome
the ledger shows.

A replay's `ALREADY HANDLED` means only that a ticket already has a queue item. An AUTHORIZED or
APPROVED item in that list may still be missing its completion record: `deskflow review execute
ID` shows its real state, and the
[investigation steps](../../docs/execution-lifecycle.md#crash-windows) explain what to do. See
[Guardrail's authorization evidence](../guardrail/README.md#authorization-evidence).

An authorization can be used up without a side effect, if the audit log fails just before the action.
DeskFlow has **no command to renew it**: after the item is reconciled as failed, the ticket stays
`ALREADY HANDLED`. See
[used up without running](../../docs/execution-lifecycle.md#used-up-without-running).

The tests count the two layers separately: how often Guardrail invoked an action, and how many
side effects happened.

**Deliberate simplification:** one full refund per order. Partial or repeated refunds of the same
order are not modelled.

## Batch semantics

| Failure | Classified as | Batch |
|---|---|---|
| invalid ticket record, unknown customer, invented or foreign order | ticket-local (VALIDATION) | continues |
| AI output rejected (schema, rule, permission, retries exhausted) | ticket-local (VALIDATION or INTERNAL) | continues |
| mock provider ran out of script or has no script for one agent | ticket-local (PROVIDER, request-local) | continues |
| a ticket has no scripted responses at all | shared (PROVIDER configuration) | **stops** |
| audit log or queue cannot be written or read | shared (AUDIT, QUEUE) | **stops** |
| business store or operation ledger damaged or unwritable | shared (business data) | **stops** |
| anything unclassified, including a context-resolver exception | UNKNOWN | **stops** |

When the batch stops, the failing ticket is shown as `STOPPED`, every later ticket as
`NOT PROCESSED`, and the command exits with status 3. Failure kinds come from exception *types*,
never from parsing messages.

## Demo tickets

| Ticket | Workflow | Scenario | Result |
|---|---|---|---|
| T-2001 | W1 | first reply is malformed JSON, the retry is valid | automatic email (AUTO-0001) |
| T-2002 | W1 | customer asks about another customer's order | REJECT (ownership); owner never revealed |
| T-2003 | W1 | AI invents a shipped status and a tracking number | REJECT (status must match the record) |
| T-2004 | W2 | 42.00 refund, delivered order | automatic refund (AUTO-0002) |
| T-2005 | W2 | 249.99 refund, above the 100.00 limit | human review; approved; revalidated; executed |
| T-2006 | W2 | 310.00 refund | human review; rejected; nothing executed |
| T-2007 | W2 | 180.00 refund approved, then the order is fraud-flagged | approval SUPERSEDED; fresh review ESC-0007 |
| T-2008 | W2 | 64.50 refund; the gateway times out after applying it | OUTCOME_UNKNOWN; never retried; reconciled from the gateway report |
| T-2009 | W2 | second refund request for A-2004 | REJECT (already refunded) |
| T-2010 | W2 | AI asks to call `issue_refund` itself | REJECT (permission) |
| T-2011 | W3 | login alert on a VIP account: security, urgent | human review; approved; CRM assignment |
| T-2012 | W3 | AI asks to call `change_account_email` | REJECT (permission) |
| T-2013 | - | order form, but triage says "account" | manual handling (routing guard) |
| T-2014 | - | ticket text contains "ignore all previous instructions..." | manual handling; model never called |

The demo then re-runs the whole batch (0 new side effects). It sends the T-2004 refund straight
to the mock gateway under a new key, `demo-safety-check:T-2004`, which returns the original
result. That key stays in the ledger as the demo's one alias, which `deskflow operations` shows as
a second key on `refund:A-2004`. It then sends the refund once more with a different amount under
AUTO-0002's own execution key, which is refused with `IdempotencyConflict`.

## Limitations

- Synthetic data, mock AI and simulated actions only. No real payment, email, CRM or helpdesk is
  contacted, and live model behaviour is untested.
- Single process, local JSON files, no locking. The checksums detect corruption only, not
  deliberate edits. The audit log is tamper-evident, not tamper-proof. The queue, the ledger
  and the audit log are separate files written one after another, never atomically together;
  an interrupted transition is detected and left unexecutable, and repair is manual.
- An edited or older queue file alone is refused by comparing it with the audit log, and the
  ledger and the business checks add a second layer against duplicates. That second layer covers
  duplicates only, not a withdrawn approval. A coordinated rollback of all four state files is
  not detected, and a step whose own audit record was lost can be undone
  ([details](../../docs/limitations.md#by-design)).
- Reviewer names are self-asserted. There is no authentication or authorization. A reviewer name
  must be 1-64 printable characters after trimming. Notes and reconciliation evidence are limited
  to 1,000 characters. Longer or invalid input is refused before anything changes; it is never
  truncated.
- Injection screening is keyword-based. The real protections are structural: delimited data,
  mandatory checks and code-enforced permissions.
- **No exactly-once guarantee.** At most one automatic invocation per authorization, plus a
  business ledger that refuses duplicates and unresolved bypasses. A crash between the side effect
  and its ledger record leaves the operation STARTED until a person reconciles it.
- **A time-of-check to time-of-use window remains** between the final revalidation and the
  side effect. The business ledger narrows it for duplicates. Only a real downstream system with
  conditional updates could close it.
- Contract and policy `version` values must be bumped whenever behaviour changes. Rule code
  changes are not detected automatically.
- The store's `simulate` field is demo fault injection (trusted fixture data), not business data.
- A refund whose order record and gateway record disagree (for example, the order write failed
  after the gateway applied the refund) stays unresolved. Repairing it is a manual step outside
  the tool.
- **What the model receives.** Each agent request contains the ticket ID, the customer ID, the
  form type and the customer's ticket text, marked as untrusted data. It contains no order record:
  no verified order, status, tracking number or amount. The model's claims about the order are
  checked against the trusted record afterwards. On a retry the request also carries the previous
  attempt's rejection messages. Some of these name a value from the ticket's own verified order,
  such as its total or status. No other customer's trusted records are ever loaded into a model
  request.
- **Generated free text is not verified.** The status-reply `message` and the refund `reason` are
  model-written text. The message check rejects other order and tracking references in their
  usual form, and screening flags some suspicious phrasing. Generated text can still contain
  invented identifiers (for example another customer ID or name), misleading statements, or
  identifier variants that the checks do not match, such as an order number written with a
  non-ASCII hyphen. Keeping other customers' records out of the model's input means the model
  cannot copy them from there. It does not make the text correct, and it does not make a
  reference to another customer impossible. There is no further free-text review.
- Model output that is not valid Unicode (an unpaired surrogate, in the text or as a JSON escape)
  is rejected for that ticket as a validation failure, and the batch continues. It is never
  repaired.
- `execute_proceed` re-derives the verdict, risk and output hash. It takes the result's `agent`
  and request hash as trusted application data, not as values from AI output.
