# Security Policy

## Scope

This is a demonstration portfolio. It runs on synthetic data in a deterministic
mock mode and does not handle real customer data, credentials or payments.

## Reporting a problem

If you find a security issue, for example a credential committed by mistake,
please open a GitHub issue **without including the sensitive value itself**, or
contact the maintainer through the GitHub profile
[github.com/StaticRay](https://github.com/StaticRay).

## Repository rules

- No secrets in the repository. `.env` files are git-ignored. `.env.example` documents variable names only.
- Demo code uses synthetic, clearly fictional data only.
- `scripts/scan_sensitive.py` scans the working tree and git history for credentials,
  home-directory paths, personal email addresses and private terms. It runs in CI
  and must pass before publication.
- The scanner is pattern-based and can miss things. Before publication, a dedicated tool such as
  gitleaks should also be run.
- The audit log is tamper-evident under conditions documented in
  [docs/audit-log.md](docs/audit-log.md). It is not a security boundary.

## Design boundaries in the demos

- AI output is untrusted until Guardrail validates it. It never decides ownership, eligibility,
  tool permissions, approval thresholds or which contract applies.
- Ticket text is untrusted. Keyword screening is a heuristic, not prompt-injection protection.
  The real controls are structural: delimited data, mandatory validation and code-enforced
  permissions.
- Every action, automatic or human-approved, is revalidated against current trusted data
  immediately before it runs. A residual time-of-check to time-of-use window remains; see
  [docs/limitations.md](docs/limitations.md).
- Reviewers are not authenticated, and there is no exactly-once execution guarantee.
