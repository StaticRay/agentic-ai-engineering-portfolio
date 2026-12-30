# Roadmap

| Milestone | Scope | Status |
|---|---|---|
| P0 | Requirements, planning, security boundaries | Complete |
| P1 | Repository foundation: provider interface, mock provider, config, audit log, scanner, CI | Complete |
| P2 | **Guardrail**: AI output validation and safety framework | Complete |
| P3 | **DeskFlow**: synthetic customer-support automation built on Guardrail (classify, extract, route, draft, human review, mock APIs), plus the Guardrail interfaces it needs (automatic execution lifecycle, contract registry, context resolver, failure kinds) | Complete |
| P4 | Recruiter-facing documentation and a case study on human-directed AI development | Complete |
| P5 | AI-assisted QA, security and publication-readiness review | Complete: six remediation rounds (P5-R1 to P5-R6), each reviewed in a separate AI session; no finding left open, accepted limitations documented. Not an independent audit |
| P6 | Private GitHub staging and the first remote CI runs | Staged privately; CI passes on Linux and Windows with Python 3.11 to 3.13 |
| P7 | Public portfolio release, only with explicit authorization | Planned |

**Deferred until after the initial release** (each needs separate authorization): the AgentFlow
multi-agent orchestrator, additional case studies, and live AI provider integrations.
