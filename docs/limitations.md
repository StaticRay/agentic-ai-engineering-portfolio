# Known limitations

Kept current at every milestone.

## Not implemented

- Live AI provider adapters (Anthropic, OpenAI). Configuration rejects these modes.
- DeskFlow (planned P3). AgentFlow is deferred (see [roadmap](roadmap.md)).

## Not yet verified

- The GitHub Actions workflow (`.github/workflows/ci.yml`) has **not yet run on GitHub**.
- Python 3.11, 3.12 and 3.13 compatibility is **unverified** until CI runs. Local testing used Python 3.14.
- No independent secret scanner (for example gitleaks) has been run yet.

## By design

- The audit log is tamper-evident only under the conditions in [audit-log.md](audit-log.md).
- Guardrail's prompt-injection screening is a heuristic, not comprehensive protection.
- The Guardrail escalation queue is single-process, with no file locking. Reviewer names are
  self-asserted, with no authentication.
- The queue's SHA-256 checksums detect corruption only. Anyone who can write the file can
  recompute them, so they are not protection against deliberate tampering.
- Guardrail does **not** provide exactly-once execution. EXECUTING is persisted before an
  approved action runs, so it is never invoked twice automatically. After a crash or an action
  error the real outcome is unknown and must be reconciled by a person, using evidence from the
  downstream system. Production use needs a downstream system that honours idempotency keys.
- A time-of-check to time-of-use window remains between Guardrail's final revalidation and the
  downstream action. Only the downstream system can close it.
- Approval binding depends on correct versioning: contract and policy fingerprints identify rules
  and constraints by name, so their `version` must be bumped whenever their behaviour changes.
  Arbitrary code changes are not detected automatically.
- Guardrail's JSON limits are a contract setting: 8,000 characters and 16 levels of nesting by
  default. Integers longer than Python's 4,300-digit limit are rejected.
- Runtime state under `runs/` (the escalation queue and audit log) stores full AI outputs and
  business context. Here it is synthetic. Real data would need minimisation, access controls and
  a retention policy, none of which are implemented.
- Guardrail's adversarial test corpus is finite. Passing it does not prove universal security.
- The sensitive-information scanner is pattern-based. It can miss secrets in unusual formats and
  skips binary files.
- The mock provider replays scripts. It demonstrates control flow and failure handling,
  not model quality.
