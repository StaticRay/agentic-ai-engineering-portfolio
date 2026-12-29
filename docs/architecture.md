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

## Trust boundaries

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
