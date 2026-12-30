# Known limitations

Kept current at every milestone.

## Supported installations

**The first public release supports fresh demonstration installations only.** Start with an empty
`runs/` directory, or use `--reset`.

- Migration from unpublished development versions is **not supported**. Do not carry over their
  state files: the queue, the audit log, and DeskFlow's store and ledger.
- That includes state on which `review recover` has already been run. A development version could
  write a recovered record that looks complete but names a subject no original record supports. The
  current code cannot tell such a record from a genuine one, so a valid log is no guarantee that old
  state is safe to use.
- Notes on this page and elsewhere about older versions, older file formats and upgrading describe
  development history. They are not a supported upgrade path. Labels such as "P5-R4" name
  development rounds, none of which was published.

## Not implemented

- Live AI provider adapters (Anthropic, OpenAI). Configuration rejects these modes.
- AgentFlow is deferred (see [roadmap](roadmap.md)).
- DeskFlow has no real helpdesk, payment, email or CRM integration, and no customer
  authentication. Its ticket form fields are *treated as* coming from an authenticated form.

## Not yet verified

- The GitHub Actions workflow (`.github/workflows/ci.yml`) has **not yet run on GitHub**.
- Python 3.11, 3.12 and 3.13 compatibility is **unverified** until CI runs. Local testing used Python 3.14.
- gitleaks 8.30.1 has been run locally on the files and the full Git history (0 findings), during
  the AI-assisted reviews. It has not been run by an independent reviewer or in CI.
- No independent source-code QA has been done yet.
- The Mermaid diagrams have not been rendered, locally or on GitHub. They were checked against
  the code, and `scripts/check_links.py` checks their basic structure only.

## What is not claimed

Nothing in this repository claims:

- **Sole or independent authorship.** The code, tests and documentation were produced by Claude
  Code under Michael's direction, with ChatGPT-assisted guidance. Michael does not claim to have
  written or manually reviewed every line. See [ai-collaboration.md](ai-collaboration.md).
- **Mastery of every component,** or **professional software-engineering employment**.
- **Production deployment** or production readiness.
- **Real customer transactions.** All data is synthetic, and every action is simulated.
- **Live AI integration.** Only the scripted mock provider exists.
- **Independent QA**, or a **security certification** of any kind.
- **Remote CI results.** CI has not run yet.
- **Compatibility with untested Python versions.** Only 3.14 has been tested.
- **Exactly-once external execution.**

## By design

- The audit log is tamper-evident only under the conditions in [audit-log.md](audit-log.md).
- Guardrail's prompt-injection screening is a heuristic, not comprehensive protection.
- The Guardrail escalation queue and DeskFlow's business store and operation ledger are
  single-process, with no file locking. Reviewer names are self-asserted, with no authentication.
  A reviewer name must be 1-64 printable characters after trimming. Notes and reconciliation
  evidence are limited to 1,000 characters. Longer or invalid input is refused, not truncated.
- All DeskFlow data is synthetic, the AI is a scripted mock, and every action is simulated.
- The queue's SHA-256 checksums detect corruption only. Anyone who can write the file can
  recompute them, so they are not protection against deliberate tampering. Checksums, evidence
  hashes and the audit chain are consistency mechanisms, not authenticated or tamper-proof
  storage.
- **Rollback.** An edited or older queue file, on its own, is refused when the audit log
  contradicts it: a rejected (P5-R3), used, superseded or blocked (P5-R4) authorization does not
  execute again. Since P5-R5 this also holds for a superseded authorization when a record about
  its replacement was lost, and for a record completed with `review recover`. It is a comparison
  with the log, not general rollback resistance. The known exceptions are:
  - Restoring the queue **and** the audit log to the same earlier moment, or rewriting the log,
    is not detected. Guardrail alone then invokes the action again, under the same idempotency
    key. DeskFlow's ledger and business checks still block a duplicate, but not after a
    coordinated rollback of all four files (queue, ledger, store and audit log).
  - A step whose own audit record could not be written leaves nothing to compare with. If
    writing `escalation.blocked` failed, a later edit of the queue file can make the item ready
    again; it is then revalidated like any other. If writing the completion of a rejection failed,
    an edit back to PENDING lets a person decide the item again. A review whose
    `escalation.created` record was lost is first described in the log when it is decided, so an
    edit before that is not recognised.
  - An execution interrupted under a version before P5-R4 has no `execution.started` record, so
    an edit of its queue state is not recognised.
  - Reconciliation does not compare the item with its logged outcome. If a finished item's queue
    state is edited back to EXECUTING, Guardrail alone lets a person record a second,
    contradicting outcome. Nothing runs, and the audit log keeps both records.
- An item's subject (P5-R4) and the item it replaces (P5-R5) are checked against its audit
  records. They are not included in the approval binding or its evidence hash.
- **Older items with incomplete records are refused, not guessed at.**
  - An item approved under a version before P5-R4 whose `escalation.created` record was lost is
    refused for good: "the audit log does not record its subject". If its decision record was lost
    too, `review recover` can complete that record, but it leaves the subject out and the item
    stays refused (P5-R6); otherwise recovery finds nothing to do. This turns away a genuine
    approval. The way on is a new review of a new request.
  - An item approved under a version before P5-R5 is refused while the log cannot show whether
    another item for the same subject and output replaced it. If that other item is still PENDING,
    deciding it settles the question.
  - A fresh installation has neither case.
- **An approval can be used up without any effect (P5-R4).** It is used once `execution.started` is
  due. If writing that record fails, the action is not invoked, but the item stays EXECUTING and the
  approval is gone. [Used up without running](execution-lifecycle.md#used-up-without-running)
  lists what an operator can do. There is no renewal command.
- Guardrail does **not** provide exactly-once execution. EXECUTING is persisted before an
  approved action runs, so it is never invoked twice automatically. After a crash or an action
  error the real outcome is unknown and must be reconciled by a person, using evidence from the
  downstream system. Production use needs a downstream system that honours idempotency keys.
  DeskFlow's operation ledger is a local stand-in for that: it refuses to repeat a completed
  business operation or to bypass an unresolved one, but it cannot make a crash atomic. Its
  "one full refund per order" rule is a deliberate simplification.
- DeskFlow reconciliation accepts only claims that agree with the mock gateway's own record. It
  never reverses a refund. A refund whose order record and gateway record disagree stays
  unresolved, and repairing it is a manual step outside the tool.
  See [execution-lifecycle.md](execution-lifecycle.md#crash-windows).
- DeskFlow's operation ledger keeps every key used for a completed operation as an alias of that
  operation. The demo leaves exactly one such alias, `demo-safety-check:T-2004`.
- Guardrail queue file format 4 (P5-R2) reads formats 2 and 3, but the upgrade is **one-way**:
  after the next write, older code can no longer read the file. Downgrade is not supported.
  An item from an earlier format that is already APPROVED or AUTHORIZED has no audit evidence,
  so it is refused at execution rather than grandfathered; PENDING items are unaffected.
- An approval, automatic authorization or reconciliation is executable or settled only with its
  audit completion record ([authorization evidence](../projects/guardrail/README.md#authorization-evidence)).
  The queue and the audit log are separate local files written in sequence, not atomically. An
  interrupted transition is reported as incomplete, refused at execution and completed by hand
  with `review recover`; nothing repairs it automatically. The evidence hash is a consistency
  check, not a signature. Each decision, recovery and execution re-reads and verifies the whole
  audit log, so the cost grows with the log; acceptable for a demo, not for a large log.
- Historical reconciliation outcomes cannot always be reconstructed. DeskFlow's ledger keeps one
  state per business operation, so after an interrupted "failed" reconciliation and a later
  successful refund of the same order, the earlier attempt can only be finished as "succeeded"
  ([details](execution-lifecycle.md#crash-windows)). The number of refunds stays correct.
- A batch replay reports items as `ALREADY HANDLED` with exit status 0 even when one is missing
  its audit completion record; the record's absence shows only through `review execute`
  ([how to investigate](execution-lifecycle.md#crash-windows)).
- State files that Python cannot process (huge integers, unpaired surrogates, extreme nesting) are
  refused with a short error and exit status 1, and left as they are (P5-R4). Repair is manual.
- An audit writer that fails part-way through a write refuses all further appends until the log
  is reopened and verified. A torn final record must be removed by hand. No durability is
  claimed beyond `fsync` on the local file system.
- For the shipped contracts, Guardrail's validation errors (repair prompts, audit log, queue)
  show trusted schema field names and fixed categories, never key names the model invented, and
  are capped at 10 errors of 200 characters. Arbitrary custom contracts do not necessarily
  inherit this: inside a field typed as a union of models, a model-chosen key can appear. Business-rule messages can quote values that passed schema validation, and
  an accepted AI output is stored in full in the queue.
- Authorization-level idempotency (one invocation per queue item) and business-level
  idempotency (DeskFlow's ledger) are separate layers. Neither one alone is an exactly-once
  guarantee.
- A time-of-check to time-of-use window remains between Guardrail's final revalidation and the
  downstream action. Only the downstream system can close it.
- Approval binding depends on correct versioning: contract and policy fingerprints identify rules
  and constraints by name, so their `version` must be bumped whenever their behaviour changes.
  Arbitrary code changes are not detected automatically.
- Guardrail's JSON limits are a contract setting: 8,000 characters and 16 levels of nesting by
  default. Integers longer than Python's 4,300-digit limit are rejected. Text that is not valid
  Unicode (an unpaired surrogate, raw or as a JSON escape) is rejected and never repaired.
- DeskFlow's model requests contain the ticket's own text, customer ID and form type, but no
  order record. Its generated free text (reply messages, refund reasons) is checked only for
  other order and tracking references in their usual form and screened for some suspicious
  phrasing. It can still contain invented identifiers, misleading statements or identifier
  variants the checks do not match. See the [DeskFlow limitations](../projects/deskflow/README.md#limitations).
- Runtime state under `runs/` (the escalation queue, audit log, DeskFlow store and ledger)
  stores full AI outputs and business context. Here it is synthetic. Real data would need minimisation, access controls and
  a retention policy, none of which are implemented.
- Guardrail's adversarial test corpus is finite. Passing it does not prove universal security.
- The sensitive-information scanner is pattern-based. It can miss secrets in unusual formats and
  skips binary files.
- The mock provider replays scripts. It demonstrates control flow and failure handling,
  not model quality.
