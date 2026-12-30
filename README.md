# Agentic AI Engineering Portfolio

**Michael Weckle** · [github.com/StaticRay](https://github.com/StaticRay)

Two Python applications that show how AI output can be made safe to act on in a business
workflow. The output is validated, permission-checked and sent to a person when it is risky, and
a business-level duplicate check stops the same refund from being issued twice. The repository
also documents how I direct AI tools to build and verify software.

> Everything runs **offline in mock mode with synthetic data**. No AI model, payment, email or
> CRM system is contacted. See [what this is not](#what-this-is-not).

## The business problem

An AI assistant that answers customers or issues refunds is only useful if its output can be
trusted. A model can return malformed data, invent order details, request tools it should not
use, or follow instructions planted in a customer's message. Even a correct action becomes a
problem when a retry, a restart or a second approval runs it again.

## The two applications

| | Purpose |
|---|---|
| [**Guardrail**](projects/guardrail/README.md) | Checks every AI output before anything acts on it: strict parsing, schema and business rules, and tool permissions denied unless granted. Every output gets an explicit verdict: **PROCEED**, **ESCALATE** (a person decides) or **REJECT**. An approval only counts for what the reviewer saw, and every action is tracked from start to outcome. |
| [**DeskFlow**](projects/deskflow/README.md) | A simulated customer-support desk built on Guardrail, with three workflows: order status, refunds and account escalation. Low-risk actions run automatically; the rest wait for a person. A business-level record stops the same refund from being repeated, even after a new AI answer or a new approval. |

DeskFlow uses Guardrail for every AI step:

```mermaid
flowchart LR
    T[Support ticket] --> A[AI agent<br/>scripted mock]
    A --> G{Guardrail}
    G -- REJECT --> X[nothing happens]
    G -- ESCALATE --> H[a person reviews]
    G -- PROCEED --> E[re-check against<br/>current data, then act]
    H -- approve --> E
    E --> M[mock payment, email, CRM<br/>+ business duplicate check]
```

## Run the demos

```bash
git clone https://github.com/StaticRay/agentic-ai-engineering-portfolio.git
cd agentic-ai-engineering-portfolio
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"

guardrail --fixed-clock demo --scripted-reviews --reset   # 7 refund scenarios and a human review
deskflow --fixed-clock demo --reset                       # 14 support tickets across 3 workflows
pytest                                                    # the full test suite, offline
```

No API key or paid service is needed. Compare your output with the
[actual demo output](docs/demo-output.md), or follow the [walkthrough](docs/walkthrough.md).

## Verification completed so far

- **713 automated tests pass locally**, on Python 3.14 only.
- **67 adversarial and negative test cases** (bad, risky or manipulated AI output) produced **0 PROCEED** verdicts.
- **Safeguard-removal experiments (local, not reproducible from this repository):** safeguards were removed one at a time and the test suite was run. At P5-R2 the tests caught all 78 distinct removals (90 experiments in overlapping sets). P5-R3 added 10 removals of its own fixes and repeated 38 earlier ones; all 48 were caught. P5-R4 added 33 and repeated 76, all caught, and tested three redundant checks separately: one of those three can still be removed without a test failing, because another check refuses the same input. P5-R5 added 23 and repeated 28 on the changed code; all 51 are caught, four of them only after tests were added. P5-R6 added 3 and repeated 15 on the changed code, all caught. Earlier gaps and their fixes are listed in the verification page. The removal scripts are not distributed. See [verification](docs/verification.md#safeguard-removal-experiments).
- **Deterministic, offline demos.** The documented output is checked byte for byte, and installs from a fresh clone have been checked.
- **Not done yet:**
  - remote CI (GitHub Actions);
  - Python 3.11–3.13;
  - independent QA (the secret scan with gitleaks 8.30.1, files and full history, found 0
    leaks, but it was run during the AI-assisted reviews, not by an independent reviewer).

Details: [verification evidence](docs/verification.md).

## How this was built

> I direct AI tools through a written, milestone-based process. I set the objectives, evaluate
> proposed approaches, authorize each milestone and require evidence before I accept completed
> work. ChatGPT helps me formulate architecture recommendations, requirements and review
> questions. Claude Code implements the software, runs the verification and reports defects. I do
> not claim to have written or manually reviewed every line of code.

The [engineering case study](case-studies/human-directed-ai-development.md) describes three
defects this process caught before they were committed. How the work was split is described in
[human and AI responsibilities](docs/ai-collaboration.md).

## Read more

| Topic | Page |
|---|---|
| Quick start and what to look for | [docs/walkthrough.md](docs/walkthrough.md) |
| Architecture and diagrams | [docs/architecture.md](docs/architecture.md) |
| Actual demo output | [docs/demo-output.md](docs/demo-output.md) |
| Engineering case study | [case-studies/human-directed-ai-development.md](case-studies/human-directed-ai-development.md) |
| Verification evidence | [docs/verification.md](docs/verification.md) |
| Limitations | [docs/limitations.md](docs/limitations.md) |
| From AI output to action | [docs/execution-lifecycle.md](docs/execution-lifecycle.md) |
| Security policy | [SECURITY.md](SECURITY.md) |

## What this is not

- **Not production software, and not deployed.** It has handled no real customers, orders or
  money. All data is synthetic, and every payment, email and CRM action is simulated.
- **No live AI integration.** The AI is a scripted mock provider, and selecting a live provider
  fails with a configuration error.
- **No exactly-once guarantee.** At most one *automatic* attempt is made per authorization while
  the local audit log is intact, and uncertain outcomes go to a person. See [limitations](docs/limitations.md).
- **Not independently verified.** There has been no independent QA or security certification,
  remote CI has not run yet, and Python 3.11–3.13 is untested.
- **Not a claim of sole authorship or professional experience.** The code was written by AI under
  my direction, as described above. This repository is not evidence of professional
  software-engineering employment.

## Repository layout

```
projects/portfolio_core/   shared foundation: AI interface + mock provider, settings, audit log
projects/guardrail/        AI output validation and safety framework
projects/deskflow/         business workflow automation built on Guardrail
scripts/                   sensitive-information scanner, link checker, demo-output generator
tests/                     pytest suite (network access is blocked)
docs/                      architecture, walkthrough, demo output, verification, limitations, ...
case-studies/              engineering case study
```

## License

[MIT](LICENSE)
