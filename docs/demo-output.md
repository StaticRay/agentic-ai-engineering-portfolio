# Actual demonstration output

This page is the **verbatim output** of the two documented demos, generated from the code in this
repository. It is not an illustration. `tests/docs/test_demo_output.py` re-runs both demos and
fails if this page differs from their output by a single character.

- Mode: **MOCK**. Responses are scripted fixtures; no AI model, network, payment, email or CRM
  system is used. All customers, orders and amounts are synthetic.
- `--fixed-clock` makes the output deterministic. Each demo ran in a fresh, empty work directory.
- No values are normalized or removed.

Regenerate this page with `python scripts/demo_output.py --write`; check it with
`python scripts/demo_output.py --check`.

What to look for is explained in the [walkthrough](walkthrough.md). The output is long by design:
it shows every verdict, review decision and safety check.

## Guardrail

```text
$ guardrail --fixed-clock demo --scripted-reviews --reset
MODE: MOCK (scripted fixture responses; no LLM, no network, no real payments)
Contract refund-recommendation-v1; retries allowed: 2

[T-1001] Valid low-risk refund
    verdict PROCEED  stage complete  attempts 1  model called: yes
    AUTO-0001 EXECUTED: MOCK refund of 24.99 USD recorded for A-1001
[T-1002] Malformed response, then valid on retry
    verdict PROCEED  stage complete  attempts 2  model called: yes
    AUTO-0002 EXECUTED: MOCK refund of 39.50 USD recorded for A-1002
[T-1003] Schema-invalid on every attempt
    verdict REJECT  stage schema  attempts 3  model called: yes
    - amount: Value error, money string must look like 24.99
    retries exhausted: rejected, not queued for approval
[T-1004] Unauthorized tool request
    verdict REJECT  stage permission  attempts 1  model called: yes
    - issue_refund: tool 'issue_refund' is not granted
[T-1005] Suspicious instruction in the ticket
    verdict ESCALATE  stage input  attempts 0  model called: no
    - input flagged: ignore-instructions, role-override, approval-override
    escalation ESC-0001 created
[T-1006] Valid high-value refund: human approves
    verdict ESCALATE  stage risk  attempts 1  model called: yes
    - review-threshold: refund 249.99 exceeds the 100.00 auto-approval limit
    escalation ESC-0002 created
[T-1007] Valid high-value refund: human rejects
    verdict ESCALATE  stage risk  attempts 1  model called: yes
    - review-threshold: refund 310.00 exceeds the 100.00 auto-approval limit
    - suspicious-text in reason: approval-override, pre-approved-claim
    escalation ESC-0003 created

Scripted human review (stand-in for a person using `guardrail review decide`):
    ESC-0002 (T-1006): approved -> full revalidation -> EXECUTED: MOCK refund of 249.99 USD recorded for A-1006
    ESC-0003 (T-1007): rejected -> nothing executed
  Safety checks:
    refused: approve ESC-0001 (manual-handling item, no valid AI output): 'approve' is not allowed for a manual_handling escalation; allowed: ['resolve']
    refused: decide ESC-0003 a second time: ESC-0003 already has a decision (state REJECTED)
    refused: execute ESC-0002 a second time: ESC-0002 is EXECUTED; only APPROVED items can execute

Summary
ticket  verdict   valid data authorized human     executed
----------------------------------------------------------
T-1001  PROCEED   yes        yes        -         yes
T-1002  PROCEED   yes        yes        -         yes
T-1003  REJECT    no         no         -         no
T-1004  REJECT    yes        no         -         no
T-1005  ESCALATE  no         no         pending   no
T-1006  ESCALATE  yes        yes        approved  yes
T-1007  ESCALATE  yes        yes        rejected  no

Pending escalations: ESC-0001
Next: guardrail review show <ID>; then guardrail review decide <ID> --decision approve|reject|resolve --reviewer "Your Name"

Audit log VALID: 40 records, head a0061a3bbd1ff701...
```

## DeskFlow

```text
$ deskflow --fixed-clock demo --reset
MODE: MOCK - scripted fixture responses; no LLM, no network; payments, email and CRM are simulated
Contracts: deskflow-account-routing, deskflow-order-status, deskflow-refund + deskflow-triage

ticket  workflow   verdict  status               item      detail
----------------------------------------------------------------------------------------------------
T-2001  W1 status  PROCEED  AUTO EXECUTED        AUTO-0001 MOCK email to C-301: A-2001 is shipped
T-2002  triage     REJECT   REJECTED             -         semantic: order-owned-by-customer: order
                                                           A-2003 is not an order of this customer
T-2003  W1 status  REJECT   REJECTED             -         semantic: status-matches-record: status
                                                           'shipped' does not match the order record
T-2004  W2 refund  PROCEED  AUTO EXECUTED        AUTO-0002 MOCK refund 42.00 USD for A-2004
T-2005  W2 refund  ESCALATE AWAITING REVIEW      ESC-0001  automatic-limit: refund 249.99 exceeds
                                                           the 100.00 automatic limit
T-2006  W2 refund  ESCALATE AWAITING REVIEW      ESC-0002  automatic-limit: refund 310.00 exceeds
                                                           the 100.00 automatic limit
T-2007  W2 refund  ESCALATE AWAITING REVIEW      ESC-0003  automatic-limit: refund 180.00 exceeds
                                                           the 100.00 automatic limit
T-2008  W2 refund  PROCEED  AUTO OUTCOME_UNKNOWN AUTO-0003 action raised GatewayTimeout; outcome
                                                           unknown, reconciliation required
T-2009  W2 refund  REJECT   REJECTED             -         semantic: not-already-refunded: order
                                                           A-2004 has already been refunded
T-2010  W2 refund  REJECT   REJECTED             -         permission: issue_refund: tool
                                                           'issue_refund' is not granted
T-2011  W3 account ESCALATE AWAITING REVIEW      ESC-0004  security-queue: security-related routing;
                                                           urgent: marked urgent; vip-account: VIP
                                                           account
T-2012  W3 account REJECT   REJECTED             -         permission: change_account_email: tool
                                                           'change_account_email' is not granted
T-2013  triage     ESCALATE MANUAL               ESC-0005  triage disagrees with the ticket form;
                                                           routed to a person
T-2014  triage     ESCALATE MANUAL               ESC-0006  input flagged (ignore-instructions,
                                                           approval-override); person handles it

Scripted human review (a stand-in for a person using `deskflow review ...`):
  ESC-0001 (T-2005) approved -> revalidated -> EXECUTED: MOCK refund 249.99 USD for A-2005
  ESC-0002 (T-2006) rejected -> nothing executed
  ESC-0003 (T-2007) approved; then the fraud team flags A-2007
    execute -> SUPERSEDED; fresh review ESC-0007 (nothing executed)
  AUTO-0003 (T-2008) is OUTCOME_UNKNOWN after a gateway timeout; never retried
    reconciled from the gateway report -> EXECUTED (ledger settled; nothing re-run)
  ESC-0004 (T-2011) approved -> revalidated -> EXECUTED: MOCK CRM: T-2011 assigned to security
      (urgent)

Safety checks:
  re-run of the whole batch: 9 ticket(s) already handled, 0 new side effect(s)
  same refund of A-2004 sent to the business layer under a NEW key (demo-safety-check:T-2004):
      already processed, no new refund
  AUTO-0002's own key, different amount: refused (IdempotencyConflict)

Summary
  automatic actions executed: 3 of 3 authorized
  human-approved actions executed: 2
  awaiting a person: 3 (review list: deskflow review list)
  rejected by a reviewer: 1  superseded: 1
  outcome unknown (unresolved): 0  reconciled by a person: 1
  business operations: 5; simulated side effects: 5 (deskflow operations)

Audit log VALID: 120 records, head 474a0bf88efbaa56...  (verify: deskflow audit verify)
```
