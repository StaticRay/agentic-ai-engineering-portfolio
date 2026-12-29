# Case study: directing AI to build software that is safe to act on

> This case study is written in my voice from the project's milestone reports and commits. I
> have reviewed and confirmed the statements about my own role.

## How I work

I build this portfolio with a written, milestone-based process, using AI tools for most of the
technical work. The four sources of work are kept separate:

| Who or what | Contribution in this case study |
|---|---|
| **Michael (me)** | Project direction: objectives, approving or rejecting proposed approaches, authorizing each milestone and each commit, and deciding whether work proceeds, stops or is remediated. |
| **ChatGPT** | Architecture and engineering guidance: recommendations, requirements, milestone prompts, acceptance criteria and review questions. Its reviews were based on Claude Code's submitted reports and design explanations. **ChatGPT did not inspect the source code, run the tests or verify the repository.** |
| **Claude Code** | Implementation and repository-level work: plans, source code, tests and documentation within each approved boundary; repository reviews; reproducing defects; corrections; running the automated verification and reporting the actual results. |
| **Automated verification** | Local evidence. Tests, adversarial fixtures, lint, deterministic demos, scans and fresh-clone checks can be rerun from the repository. Safeguard-removal experiments were run locally with scripts that are not distributed. None of this is independent certification. |

A milestone does not close on a passing test count alone. Each one ends with a focused closure
review and a set of evidence gates, and a material defect blocks the commit. The three
cases below are the times that rule mattered.

---

## Case A: Guardrail closure defects

**Context.** Guardrail gives every AI output a verdict: PROCEED, ESCALATE (a person decides) or
REJECT. When its implementation was first submitted, **213 tests passed**.

**Why 213 passing tests were not enough.** The tests checked the behaviour they were written
for. They did not show what happens with hostile inputs, with code that raises unexpectedly, or
when business data changes after a person has approved something.

**The closure review.** The commit authorization required a focused engineering review first, and
said to stop without committing if a material defect was found. That requirement was drafted with
ChatGPT's help and authorized by me. Claude Code's review
found and reproduced, with probe scripts:

1. **Unhandled validation exceptions.** A model output containing a 5,000-digit integer, or a
   business rule that raised an error, crashed the pipeline. Nothing proceeded, but no verdict and
   no audit record were produced either. In a batch, one hostile output would have stopped
   everything.
2. **Stale human approvals.** An approval waived the whole risk stage at execution. That
   included risks which only appeared after the approval. In the reproduction, an order flagged
   for fraud after approval was still refunded.
3. **Duplicate execution after a failure.** This was first recorded as a documentation gap: a
   crash window, with no exactly-once guarantee. During remediation, Claude Code found it was
   worse. If the action failed, the item stayed APPROVED, so it could be executed a second time.

**The decision to stop.** No commit was made. I accepted the stop and authorized a remediation
milestone instead.

**Remediation.** The requirements were formulated with ChatGPT's help from Claude Code's report:

- strict containment of exceptions;
- approvals bound to the decision context;
- stale approvals invalidated;
- EXECUTING persisted before any action;
- uncertain outcomes reconciled by a person instead of retried;
- an explicit statement that exactly-once execution is not guaranteed.

I authorized them, and Claude Code implemented them:

- **Exception containment:** any unexpected failure becomes an audited REJECT, flagged for
  investigation.
- **Approval binding:** an approval is bound to a fingerprint of the output, request, contract,
  policy, business context and risk reasons. At execution, every check runs again. If anything
  changed, the approval is **superseded** and one fresh review is created.
- **Persistent execution states:** EXECUTING is written to disk *before* the action runs, and the
  action receives a stable idempotency key. An error or a crash leaves the item OUTCOME_UNKNOWN
  or EXECUTING, and it is never retried automatically. A person reconciles it.

**Result.** **249 tests passed**. In local experiments, each of **seven safeguards** was then
removed in turn, and the tests detected every removal. Only then was Guardrail committed.

---

## Case B: business-level idempotency in DeskFlow

**Context.** DeskFlow is a simulated support desk on Guardrail. Some actions, such as a small
refund, run automatically; others need a person.

**The problem.** Guardrail already stopped one *authorization* from running twice. But a refund
can be authorized more than once:

- the AI answers again with slightly different wording;
- a person approves a fresh review;
- the batch is re-run after a restart.

Each of these creates a different authorization with a different identifier. To Guardrail they
are separate actions. To the business, they are the same refund.

**The requirement.** Claude Code's design proposal had two parts. Automatic actions would get the
same protected lifecycle as human-approved ones. The mock integrations would refuse a repeated
*idempotency key*. ChatGPT reviewed the proposal and recommended the lifecycle equivalence. It
also identified the gap in the second part: a new authorization brings a new key, so refusing
repeated keys cannot catch a repeated business operation. It required a second, business-level
mechanism keyed by trusted business identifiers, with unresolved operations blocking new attempts
and action invocations measured separately from business side effects. I made that mechanism a
mandatory part of the DeskFlow authorization.

**The design.** Claude Code designed and implemented it. A persistent **operation ledger** keys
each operation by trusted data, such as `refund:A-2004`, never by AI output:

- A completed operation requested again returns the **original result**. There is no new side
  effect, whatever the authorization.
- The same key or operation with a **different payload** (for example, another amount) is refused.
- An operation that **started but has no recorded outcome** blocks every new attempt until a
  person reconciles it.
- The ledger survives restarts. If it cannot be read or written, the integration fails closed and
  the batch stops.

**Verification.** The tests count two things separately: how often Guardrail **invoked** an action,
and how many **business side effects** happened. In one test, two different AI outputs lead to
two authorizations, which make 2 action invocations but only **1 refund**. Re-running the batch
or restarting causes **0** new side effects. The demo shows the same check in its output.

---

## Case C: the refund reconciliation defect

**Context.** In the demo, the mock payment gateway **times out after it has already applied a
refund**. Guardrail records the outcome as unknown and never retries. A person then reconciles it
by recording whether it succeeded or failed.

**The report.** When P3 was submitted, Claude Code listed this as a *minor* limitation: marking
such a refund as "failed" did not undo the order's `refunded` flag.

**The decision to investigate.** In the closure review, ChatGPT identified the inconsistency
between a "failed" reconciliation and the refunded flag as potentially material. It required an
investigation before any commit, and explicitly said not to simply clear the flag so the records
would agree. I authorized the closure on that basis.

**What Claude Code found.** It reproduced the behaviour with a script. The "failed" claim was
accepted even though the gateway's own record showed the refund had been applied. A failed
operation may be attempted again, so **the business ledger would then have allowed a second
refund** of the same order. The only remaining barrier was a separate policy rule that rejects
refunds of already-refunded orders. Clearing the flag, the "obvious" fix, would have removed that
barrier too.

**The correction.** The gateway's own record is now the authoritative evidence. This was
recommended with ChatGPT's help and implemented by Claude Code.

- "Failed" is refused when the gateway recorded the refund.
- "Succeeded" is refused when it did not.
- For a refund, the order's flag must agree with the gateway record. If the two disagree, the
  operation stays unresolved and keeps blocking new attempts.
- Every check runs before anything is written. Nothing is ever reversed.
- A reconciliation interrupted halfway can only be finished with the same outcome.

**Verification.**
- **18 new regression tests**, one per requirement.
- An existing test had asserted the wrong behaviour. It was replaced by a test of the correct
  behaviour, and the legitimate case it was meant to cover is still tested.
- Three new local safeguard-removal experiments confirmed that the tests detect each part of the
  fix. That brought the total to **20 of 20 detected** in those local runs.

**Severity, stated plainly.** Everything here is simulated, and no real money was involved. The
defect defeated one of two independent protections. It was caught before the code was committed.

---

## What these cases show, and what they do not

**They show:**
- a passing test suite was treated as necessary, not sufficient;
- reviews were required before commits, and a material defect stopped one;
- reported symptoms were investigated to their cause;
- each fix was proven with tests that fail when the fix is removed.

**They do not show:**
- production use, live AI models, scale or real customers;
- independent QA or a security certification;
- remote CI, which has not run yet;
- that I wrote or manually reviewed every line of code.

The evidence is listed in [verification](../docs/verification.md), and the remaining gaps in
[limitations](../docs/limitations.md).
