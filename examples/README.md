# Examples

## Foundation demo (available now)

```bash
portfolio-demo --fixed-clock
portfolio-audit verify runs/foundation-demo-audit.jsonl
```

Two mock agents (a summarizer and a reviewer) process a fictional support message.
Each step is written to a hash-chained audit log, and the chain is then verified.
With `--fixed-clock`, every record gets the same timestamp, so a fresh log is byte-for-byte reproducible.
Running the demo again appends to the existing log, which continues the chain.

The scripted responses live in
[`projects/portfolio_core/fixtures/foundation-demo.json`](../projects/portfolio_core/fixtures/foundation-demo.json).

## Guardrail demo (available now)

```bash
guardrail --fixed-clock demo --scripted-reviews --reset
```

Seven fictional refund tickets run through the full validation pipeline. A scripted
reviewer approves one high-value refund and rejects another. See
[projects/guardrail/README.md](../projects/guardrail/README.md) for how to review the
escalations yourself.

## DeskFlow demo (available now)

```bash
deskflow --fixed-clock demo --reset
```

Fourteen synthetic support tickets across three workflows: order status, refunds and account
escalation. Low-risk actions run automatically after a fresh check. A scripted reviewer handles
the rest, and the safety checks show that a re-run causes no new side effects. See
[projects/deskflow/README.md](../projects/deskflow/README.md).

The exact output of both demos is in [docs/demo-output.md](../docs/demo-output.md).
