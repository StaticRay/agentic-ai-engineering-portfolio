# How this portfolio was built: human and AI responsibilities

This repository is built with AI-assisted development, used deliberately as an engineering
method. The division of work is stated plainly so readers can judge it accurately.

> Michael has reviewed and confirmed the statements below about Michael's own role.

## Michael: project owner and AI-directed development

> I am developing this portfolio using a structured, AI-assisted engineering workflow. I define
> the project objectives, evaluate proposed approaches, authorize implementation milestones and
> require verification before accepting completed work.
>
> I use ChatGPT to help formulate architectural recommendations, engineering requirements, review
> questions and development prompts. I use Claude Code to inspect the repository, implement the
> software, run automated verification and report defects.
>
> My role is to direct the development process, evaluate the reported evidence and make
> decisions about whether work should proceed, stop or undergo remediation.
>
> I do not claim to have independently written or manually reviewed every line of source code.

## ChatGPT: architecture and engineering guidance

ChatGPT assisted with portfolio strategy, architectural recommendations, milestone prompts,
acceptance criteria, safety requirements and review of Claude Code's submitted evidence.
Specific examples include approval binding, persistent execution states, business-level duplicate
prevention and the requirement to investigate the refund reconciliation inconsistency.

**ChatGPT did not inspect the source code, run the tests or verify the repository.** Its reviews
were based on Claude Code's submitted reports and design explanations.

The specific contributions, taken from the development conversations, are:

| Area | ChatGPT assisted with |
|---|---|
| Portfolio strategy | a standalone public repository instead of exposing existing private projects; Guardrail, DeskFlow and AgentFlow as complementary demonstrations; Guardrail and DeskFlow before AgentFlow (AgentFlow is deferred); an accelerated, employment-focused release roadmap |
| Engineering governance | drafting milestone-specific Claude Code prompts; defining implementation scope and acceptance criteria; bounded commit authorizations; focused closure reviews and evidence gates; reviewing Claude Code's implementation and verification reports; recommending that material defects block commits |
| Guardrail architecture and remediation | strict structured-output validation; separating hard validation failures from reviewable risks; binding approvals to the relevant decision context; invalidating stale approvals; persisting EXECUTING before actions; reconciling uncertain outcomes instead of retrying automatically; disclosing that exactly-once execution is not guaranteed |
| DeskFlow architecture | reviewing the proposed Guardrail integration changes; equivalent execution protection for automatic and human-approved actions; identifying that authorization-level idempotency alone cannot prevent repeated business operations; requiring a business-level duplicate protection mechanism with trusted operation identifiers; unresolved operations blocking new attempts; separate measurement of action invocations and business side effects |
| Refund reconciliation investigation | identifying the reported inconsistency between a failed reconciliation and the refunded order flag as potentially material; requiring investigation before committing; instructing Claude Code not to simply clear the flag; recommending trusted gateway records as authoritative evidence. Claude Code then reproduced the defect, implemented the correction and verified the result. |
| Verification and publication | regression tests, adversarial fixtures and safeguard-removal checks; exact staged-snapshot and fresh-clone verification; sensitive-information scans and private-repository isolation; independent QA and private GitHub staging before public release; accurate disclosure of unverified compatibility and CI results |
| Career preparation | recruiter-oriented documentation; proposed résumé descriptions; practical learning exercises and interview preparation |

## Claude Code: implementation and repository-level verification

Claude Code produced implementation plans, source code, tests and documentation within the
approved development boundaries. It conducted repository-level reviews, reproduced defects,
implemented corrections and ran the reported automated verification.

## Automated verification: local evidence

Automated tests, adversarial fixtures, linting, deterministic demonstrations,
sensitive-information scans and fresh-clone checks provide local evidence that a reader can
rerun. Safeguard-removal experiments were also run locally, with scripts that are not
distributed, so they cannot be reproduced from the repository. **These checks do not constitute independent certification or proof of production
readiness.** What has and has not been verified is listed in [verification](verification.md).

## How a milestone runs

1. A milestone is planned, and the open design decisions are written down.
2. Michael approves the decisions and authorizes a bounded scope, often with an explicit "no
   commit".
3. Claude Code implements the milestone and reports the actual results of the tests, lint and scans.
4. A focused closure review runs. A material defect stops the commit and leads to remediation.
5. A commit is made only with Michael's explicit approval. Nothing is pushed or published without
   separate approval.

The [engineering case study](../case-studies/human-directed-ai-development.md) shows three times
step 4 changed the outcome.
