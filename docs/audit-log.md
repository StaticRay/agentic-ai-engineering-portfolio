# Audit log: design and threat model

`portfolio_core.audit` writes one JSON record per line. Each record contains:

| Field | Meaning |
|---|---|
| `seq` | 0-based position in the log |
| `ts` | UTC timestamp from an injectable clock |
| `event`, `actor` | what happened and which component did it |
| `data` | JSON details. Prompts are referenced by SHA-256, not stored. |
| `prev_hash` | `hash` of the previous record (`000…0` for the first) |
| `hash` | SHA-256 over the canonical JSON of every other field |

`portfolio-audit verify <file>` recomputes the chain.

## What it detects

| Change to the file | Detected? |
|---|---|
| A field edited in any record | Yes |
| A record deleted, inserted or reordered (anywhere except the end) | Yes |
| A malformed or partially written line | Yes |
| The newest records removed (tail truncation) | **Only with an anchor.** Pass `--expected-head <hash>` recorded earlier. |
| The whole file rewritten with recomputed hashes | **Only with an anchor** |
| The file deleted | No |

## What it does not protect against

The chain uses no secret key and no digital signature. Anyone who can write the
file can construct a new, internally valid chain. The log is therefore
**tamper-evident** for accidental corruption and casual edits, and for deliberate
edits only when a head hash is stored somewhere the writer cannot change. It is
**not tamper-proof**, and it should not be described as such.

Stronger designs would add an HMAC key held by a separate service, signatures,
or write-once storage. They are out of scope for this portfolio.

## Other limitations

- Single writer only. There is no file locking.
- DeskFlow writes all four of its Guardrails, its queue and its execution records into **one**
  shared log. Its business store and operation ledger are separate JSON files protected by a
  corruption checksum, not by the hash chain.
- The writer refuses to append to a log that fails verification. It fails closed rather than extending a broken chain.
- Timestamps come from the local clock and are not independently trusted.
- Records hold IDs, hashes, stages, reasons, reviewer names and notes. With real data these could
  include personal information. No encryption, access control or retention policy is implemented.

## Events

| Event | Written when |
|---|---|
| `guardrail.input_flagged` | screening flagged untrusted input; the model is not called |
| `guardrail.attempt` | one model response was validated (stage, verdict, output hash, errors) |
| `guardrail.provider_error` | the provider failed (error type and whether it is shared) |
| `guardrail.verdict` | the final verdict of a run, including the failure kind |
| `escalation.created`, `escalation.decided` | a review item was created or decided |
| `escalation.superseded`, `escalation.blocked` | an approval or authorization was replaced or blocked |
| `execution.authorized` | an automatic authorization (`AUTO-nnnn`) was recorded |
| `execution.requested` | written before EXECUTING is persisted and the action runs |
| `execution.executed`, `execution.outcome_unknown`, `execution.execution_failed` | the action's final state |
| `execution.reconciled` | a person recorded the real outcome of an uncertain execution |

## When the log cannot be written

Guardrail treats an audit failure as a reason not to act. If the record that must come before an
action cannot be written, the action is not invoked. If a write fails after an action has already
run, Guardrail reports the missing record as an error. It never claims a record was written when
it was not.
