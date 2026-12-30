# Architecture

Three packages, each built on the one before it. Everything runs offline in mock mode.

```mermaid
flowchart TB
    subgraph core[portfolio_core]
        LLM[LLM interface +<br/>deterministic mock provider]
        CFG[validated settings]
        AUD[hash-chained audit log]
    end
    subgraph guard[guardrail]
        ENG[Guardrail engine<br/>size, parse, schema, semantic,<br/>permission, risk]
        Q[escalation queue +<br/>execution state machine]
        REV[review / execution:<br/>execute_proceed, execute_approved,<br/>registry, context resolver]
    end
    subgraph desk[deskflow]
        PIPE[pipeline: triage, routing,<br/>workflow agents, batch]
        STORE[(business store)]
        LEDGER[(operation ledger)]
        MOCK[mock payments,<br/>email, CRM]
    end
    PIPE --> ENG --> LLM
    ENG --> AUD
    ENG --> Q --> AUD
    PIPE --> REV --> Q
    REV -. resolver .-> STORE
    REV --> MOCK --> LEDGER
    MOCK --> STORE
```

| Package | Responsibility | Details |
|---|---|---|
| `portfolio_core` | the AI interface and mock provider, settings, the audit log | [audit-log.md](audit-log.md) |
| `guardrail` | one explicit verdict per AI output; human review; the execution lifecycle | [Guardrail README](../projects/guardrail/README.md) |
| `deskflow` | three business workflows, mock integrations, business-level idempotency, batch processing | [DeskFlow README](../projects/deskflow/README.md) |

## Guardrail validation pipeline

Every AI output goes through the same stages in order: input screening, size, parse, schema,
semantic rules, tool permissions and risk. The diagram, with the retry and escalation rules, is in
the [Guardrail README](../projects/guardrail/README.md).

## Automatic and human-approved execution paths

Both paths end in the same execution core (`_execute_core` in `projects/guardrail/review.py`), so
an automatic action gets exactly the same protection as an approved one.

```mermaid
flowchart TB
    P[PROCEED result] --> EP[execute_proceed:<br/>result fields checked,<br/>output hash verified]
    EP --> R1[current context read now<br/>+ full re-evaluation]
    R1 -- REJECT --> NA[not authorized,<br/>nothing recorded]
    R1 -- ESCALATE --> HRV
    R1 -- PROCEED --> AUTH[AUTO-nnnn item<br/>AUTHORIZED]
    E[ESCALATE result] --> HRV[ESC-nnnn review item<br/>PENDING]
    HRV -- reviewer approves --> APP[APPROVED]
    HRV -- reviewer rejects --> REJ[REJECTED, nothing runs]
    AUTH --> CORE
    APP --> CORE
    subgraph CORE[shared execution core]
        C1[contract chosen from the<br/>trusted registry] --> C0{authorization given,<br/>and still valid in<br/>the audit log?}
        C0 -- yes --> C2[stored output hash checked]
        C2 --> C3[current context read again<br/>+ every stage re-run]
        C3 --> C4{binding unchanged?}
        C4 -- yes --> C5[execution.requested audited,<br/>EXECUTING persisted,<br/>execution.started audited]
        C5 --> C6[action runs once<br/>with a stable key]
    end
    C0 -- no --> RF[refused,<br/>nothing changes]
    C2 -- mismatch --> BL[BLOCKED]
    C3 -- hard failure --> BL
    C4 -- changed --> SUP[SUPERSEDED +<br/>one fresh review or authorization]
```

The states that follow, including reconciliation, are in
[execution-lifecycle.md](execution-lifecycle.md).

## Trust boundaries

```mermaid
flowchart LR
    subgraph UN[untrusted]
        TXT[ticket text]
        OUT[AI output]
    end
    subgraph TR[trusted]
        FORM[ticket form + customer<br/>treated as an authenticated form]
        STORE[(business store)]
        POL[contracts, policies,<br/>thresholds, registry]
    end
    HUM[human decision<br/>self-asserted name]
    SIM[(simulated execution:<br/>ledger + mock services)]
    TXT -- screened, delimited --> OUT
    OUT -- validated against --> POL
    STORE -- facts for every check --> POL
    FORM -- chooses the workflow --> POL
    POL -- PROCEED --> SIM
    POL -- ESCALATE --> HUM -- approve, then re-check --> SIM
```

| Layer | Trust | Examples |
|---|---|---|
| untrusted customer input | none; screened, then passed to the model as delimited data | ticket text |
| untrusted AI output | none until validated; even then only within its contract | triage category, refund decision, reply text |
| trusted business data | facts | customers, orders, totals, refunded and fraud flags |
| application policy | rules, thresholds, tool grants, routing | contracts, `AUTO_REFUND_LIMIT`, `WORKFLOWS` |
| human authorization | a recorded decision on a validated, flagged output | `review decide` |
| simulated execution | records simulated side effects | `MockServices`, `operations.json` |

The AI never decides ownership, eligibility, permissions, thresholds, which workflow runs or
which contract applies. Those come from trusted data and application policy. Human approval
cannot waive a hard check either: execution revalidates everything against current data.

## Two layers of duplicate protection

```mermaid
flowchart TB
    A1[authorization AUTO-0002<br/>key AUTO-0002:binding] --> G{Guardrail:<br/>is this item still ready?}
    A2[new AI output or new approval<br/>new item, new key] --> G
    G -- no: already executing or done --> R0[refused]
    G -- yes --> L{DeskFlow ledger:<br/>operation refund:A-2004}
    L -- COMPLETED, same payload --> R1[original result returned,<br/>no new side effect]
    L -- different payload --> R2[IdempotencyConflict,<br/>no side effect]
    L -- STARTED, no outcome --> R3[OperationUnresolved,<br/>waits for reconciliation]
    L -- new, or FAILED earlier --> R4[STARTED, then side effect,<br/>then COMPLETED]
```

Guardrail's layer knows *authorizations*. DeskFlow's ledger knows *business operations*, keyed by
trusted data and never by AI output. The details are in
[execution-lifecycle.md](execution-lifecycle.md#two-layers-of-idempotency).

## Shared state

One DeskFlow work directory holds four files: `audit.jsonl` (every Guardrail, queue and execution
event), `escalations.json` (the single queue for automatic and human-review items),
`store.json` (business data) and `operations.json` (business operations and side effects).
All of them are single-process local files. A failure to read or write any of them is a
**shared** failure that stops the batch; see the
[DeskFlow batch semantics](../projects/deskflow/README.md#batch-semantics).

## Further reading

- [Execution lifecycle](execution-lifecycle.md): what happens between a verdict and an action.
- [Limitations](limitations.md): everything this design does not do.
