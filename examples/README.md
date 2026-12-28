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

Examples for Projects A, B and C will be added in milestones P2–P4.
