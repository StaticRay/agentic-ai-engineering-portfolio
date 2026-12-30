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
- Opening a writer verifies the log, and a writer refuses to open a log that fails verification:
  it fails closed rather than extending a broken chain. An open writer does not re-verify the
  file before each append; it relies on being the only writer.
- **Failed writes (P5-R2).** The writer advances its sequence number and head hash only after
  the record is written, flushed and `fsync`ed. If the file cannot even be opened, nothing was
  written and the writer stays usable. If a failure happens after that, the record may or may
  not be in the file, so the writer marks itself unusable and refuses every further append; the
  write is never retried. Reopening verifies the file: a complete record is continued from, and
  a torn final line fails verification and has to be removed by hand before the log is used
  again. No durability is claimed beyond what `fsync` on the local file system provides.
- Records hold IDs, hashes, stages, reasons, reviewer names and notes. For the shipped
  contracts, Guardrail's stored validation errors use trusted schema field names and fixed
  categories, never key names the model chose; rule messages can quote values that passed schema
  validation. A custom contract does not necessarily inherit this: in a field typed as a union of
  models, the location after the union branch is shown unchecked, so an unknown key inside it
  can appear in the error text. Accepted AI output is stored in the escalation queue, not in the
  log.
- A log that is not valid UTF-8 fails verification (`line N: not valid UTF-8 (byte offset K)`),
  reported by position only, and every reader fails closed (P5-R3). The file is never repaired,
  truncated or deleted. The same holds for a line that Python cannot process: an integer of more
  than 4,300 digits, an unpaired surrogate or extreme nesting (P5-R4).
- Timestamps come from the local clock and are not independently trusted.
- With real data these records could include personal information. No encryption, access control or retention policy is implemented.

## Events

| Event | Written when |
|---|---|
| `guardrail.input_flagged` | screening flagged untrusted input; the model is not called |
| `guardrail.attempt` | one model response was validated (stage, verdict, output hash, errors) |
| `guardrail.provider_error` | the provider failed (error type and whether it is shared) |
| `guardrail.verdict` | the final verdict of a run, including the failure kind |
| `escalation.created` | a review item was created (its subject, output hash, binding hash and the item it replaces) |
| `escalation.decision_requested`, `escalation.decided` | intent and completion of a human decision (same transition id and evidence hash) |
| `escalation.supersede_requested` | an approval or authorization is being withdrawn; written before its replacement is saved (P5-R5) |
| `escalation.superseded`, `escalation.blocked` | an approval or authorization was replaced or blocked |
| `execution.authorization_requested`, `execution.authorized` | intent and completion of an automatic authorization (`AUTO-nnnn`) |
| `execution.requested` | written before EXECUTING is persisted; the action has not run, and may still be tried again |
| `execution.started` | written after EXECUTING is persisted and before the action is invoked; the authorization is used (P5-R4) |
| `execution.executed`, `execution.outcome_unknown`, `execution.execution_failed` | the action's final state |
| `execution.reconcile_requested`, `execution.reconciled` | intent and completion of a person recording the real outcome of an uncertain execution |

## When the log cannot be written

Guardrail treats an audit failure as a reason not to act. If the record that must come before an
action cannot be written, the action is not invoked. If a write fails after an action has already
run, Guardrail reports the missing record as an error. It never claims a record was written when
it was not.

For a decision, an automatic authorization or a reconciliation, a failed *intent* record means
nothing changed. A failed *completion* record means the state was saved but is incomplete and
not executable; the CLI says so with exit status 1. `review recover` later appends the missing
completion record, with actor `recovery:<reviewer>` and `recovered: true` in its data, and only
when the matching intent is in the log. Its other fields are those of a normal completion record
(P5-R5), with one exception: a subject or a supersession link that no earlier record of the item
names is left out (P5-R6), because the queue file alone cannot show it. The decision's record is
then complete, but an item whose subject is not on record still does not execute.
Execution looks up the completion record in the verified log and refuses an authorization without matching evidence, or one that a record in the
same log shows as used, superseded, blocked or contradicted. That is a comparison of two local
files, not tamper resistance: it catches a queue file that disagrees with the log, not a
consistent rewrite of both. See
[Guardrail's authorization evidence](../projects/guardrail/README.md#authorization-evidence).
