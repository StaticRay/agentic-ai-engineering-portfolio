# Known limitations

Kept current at every milestone.

## Not implemented

- Live AI provider adapters (Anthropic, OpenAI). Configuration rejects these modes.
- Projects A, B and C (see [roadmap](roadmap.md)).

## Not yet verified

- The GitHub Actions workflow (`.github/workflows/ci.yml`) has **not yet run on GitHub**.
  It has been checked locally only. Python 3.11–3.13 compatibility is therefore unverified
  until CI runs; local development uses a newer Python.

## By design

- The audit log is tamper-evident only under the conditions in [audit-log.md](audit-log.md).
- The sensitive-information scanner is pattern-based. It can miss secrets in unusual formats and
  skips binary files.
- The mock provider replays scripts. It demonstrates control flow and failure handling,
  not model quality.
