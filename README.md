# Agentic AI Engineering Portfolio

**Michael Weckle** · [github.com/StaticRay](https://github.com/StaticRay)

I build software by directing AI coding agents through a specification-driven,
human-approved workflow, and I verify their output with automated tests,
independent review and fail-closed checks. This repository demonstrates that
workflow on small, self-contained projects that anyone can run offline.

> **Status: in development (milestone P3).** The foundation, the Guardrail validation
> framework and the DeskFlow business workflows are implemented and tested in mock mode.
> This README only describes capabilities that exist.

## What is here today

| Component | Status | What it does |
|---|---|---|
| `portfolio_core.llm` | Implemented | A provider-agnostic AI interface, plus a **deterministic mock provider** that replays scripted responses and fails closed when a script is missing or exhausted |
| `portfolio_core.config` | Implemented | Environment-based settings, validated up front. Unknown values are rejected, not defaulted. |
| `portfolio_core.audit` | Implemented | An append-only JSONL audit log with SHA-256 hash chaining and a verifier. It is tamper-*evident* within a documented [threat model](docs/audit-log.md). It is not tamper-proof. |
| `scripts/scan_sensitive.py` | Implemented | A secret and private-information scanner for files and git history, with tests that use synthetic secrets |
| [Guardrail](projects/guardrail/README.md) | Implemented (mock mode) | AI output validation and safety: strict parsing, schema and business rules, deny-by-default tool permissions, bounded retries, contained internal failures, a human escalation queue with approvals bound to what the reviewer saw, an execution state machine with reconciliation, and an explicit PROCEED / ESCALATE / REJECT verdict for every output |
| [DeskFlow](projects/deskflow/README.md) | Implemented (mock mode) | A synthetic customer-support desk built on Guardrail: three AI workflows (order status, refunds, account escalation), trusted routing, automatic low-risk actions, human review for the rest, mock payments, email and CRM, business-level duplicate protection, and a batch that isolates ticket-local failures and stops on shared ones |

## Quick start

Requires Python 3.11 or newer. No API key, network access or paid service is needed.

```bash
git clone https://github.com/StaticRay/agentic-ai-engineering-portfolio.git
cd agentic-ai-engineering-portfolio
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"

pytest                                   # run the test suite (network is blocked during tests)
portfolio-demo --fixed-clock             # two mock agents + audit log + chain verification
portfolio-audit verify runs/foundation-demo-audit.jsonl
python scripts/scan_sensitive.py         # scan the working tree for secrets

guardrail --fixed-clock demo --scripted-reviews --reset   # 7 refund scenarios, verdicts, human review
guardrail review list                                     # the escalation queue
guardrail audit verify                                    # hash-chain check

deskflow --fixed-clock demo --reset      # 14 support tickets across 3 workflows + safety checks
deskflow operations                      # business operations and simulated side effects
```

See [docs/architecture.md](docs/architecture.md) for how the pieces fit together and
[docs/execution-lifecycle.md](docs/execution-lifecycle.md) for what happens between an AI output
and an action.

## Mock versus live execution

| Mode | Status | Behaviour |
|---|---|---|
| `mock` (default) | Implemented | Scripted responses from a fixture file. Deterministic, offline and free. Every demo prints `MODE: MOCK`. |
| `anthropic`, `openai` | **Not implemented** | Selecting them fails with a configuration error. Live adapters may be added later and will be labelled as untested until they are run. |

## How the work is divided

Requirements, design decisions, acceptance criteria, review and approval are mine.
Implementation is largely performed by AI coding agents under that direction.
See [docs/ai-collaboration.md](docs/ai-collaboration.md) for the details.

## Repository layout

```
projects/portfolio_core/   shared foundation (implemented)
projects/guardrail/        AI output validation & safety framework (implemented)
projects/deskflow/         business workflow automation (implemented)
projects/agentflow/        multi-agent orchestrator (deferred)
scripts/                   repository tooling (sensitive-information scanner)
tests/                     pytest suite
docs/                      architecture, execution lifecycle, roadmap, audit-log threat model,
                           AI-collaboration disclosure, limitations
case-studies/              engineering case studies (planned, P4)
examples/                  runnable examples
```

## License

[MIT](LICENSE)
