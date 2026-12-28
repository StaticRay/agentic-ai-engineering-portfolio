# Roadmap

| Milestone | Scope | Status |
|---|---|---|
| P0 | Requirements, planning, security boundaries | Done |
| P1 | Repository foundation: provider interface, mock provider, config, audit log, scanner, CI | Implemented. Awaiting review. |
| P2 | **Project B: Guardrail**. AI output validation and safety framework: schemas, fail-closed verdicts, bounded retries, human escalation, tool permissions | Planned |
| P3 | **Project A: AgentFlow**. Human-directed multi-agent development workflow (planner, implementer, independent QA, approval gates), built on Guardrail | Planned |
| P4 | **Project C: DeskFlow**. Synthetic customer-support automation: classify, extract, route, draft, human review, mock APIs | Planned |
| P5 | Case studies and recruiter-facing documentation | Planned |
| P6 | Independent QA, security and publication-readiness review | Planned |
| P7 | Publication, only with explicit authorization | Planned |

The validation framework comes before the orchestrator so that every agent
output in later projects passes through it from the start.
