# Roadmap

| Milestone | Scope | Status |
|---|---|---|
| P0 | Requirements, planning, security boundaries | Complete |
| P1 | Repository foundation: provider interface, mock provider, config, audit log, scanner, CI | Complete |
| P2 | **Guardrail**: AI output validation and safety framework | Complete |
| P3 | **DeskFlow**: synthetic customer-support automation built on Guardrail (classify, extract, route, draft, human review, mock APIs), plus the Guardrail interfaces it needs (automatic execution lifecycle, contract registry, context resolver, failure kinds) | Complete |
| P4 | Recruiter-facing documentation and a case study on human-directed AI development | Complete |
| P5 | Independent QA, security and publication-readiness review | In progress: AI-assisted QA and three remediation rounds (P5-R1, P5-R2, P5-R3) implemented; separate-session verification of P5-R3 pending, not independent |
| P6 | Private GitHub staging and the first remote CI run, only with explicit authorization | Planned |
| P7 | Public portfolio release, only with explicit authorization | Planned |

**Deferred until after the initial release** (each needs separate authorization): the AgentFlow
multi-agent orchestrator, additional case studies, and live AI provider integrations.
