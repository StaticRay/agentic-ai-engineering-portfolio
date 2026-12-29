# Walkthrough: run it and know what you are looking at

About five minutes. No API key, network access or paid service is needed. The packaging requires
Python 3.11 or newer, but only Python 3.14 has been tested so far (see
[verification](verification.md)).

## 1. Install

```bash
git clone https://github.com/StaticRay/agentic-ai-engineering-portfolio.git
cd agentic-ai-engineering-portfolio
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
```

## 2. Guardrail: one verdict per AI output

```bash
guardrail --fixed-clock demo --scripted-reviews --reset
```

Seven refund requests, each answered by a scripted mock model. Look for the following:

| Ticket | What happens | Why it matters |
|---|---|---|
| T-1001, T-1002 | PROCEED. T-1002's first answer is malformed JSON, and the retry is valid. | Bad output is retried within a limit and never acted on. |
| T-1003 | REJECT after retries run out | Invalid output is never queued for a human to approve by mistake. |
| T-1004 | REJECT at the permission stage | The model asked for a tool it was not granted. |
| T-1005 | ESCALATE, and the model is never called | The ticket text contained planted instructions. |
| T-1006 | ESCALATE, then approved and executed | Above the 100.00 limit, so a person decides. Execution re-checks everything first. |
| T-1007 | ESCALATE, then rejected | The reviewer's "no" means nothing runs. |

The scripted reviewer then tries three unsafe things, and each one is refused. The demo ends
with `Audit log VALID`: every step was written to a hash-chained log, which
`guardrail audit verify` checks.

To act as the reviewer yourself, see the [Guardrail README](../projects/guardrail/README.md).

## 3. DeskFlow: a support desk on top of Guardrail

```bash
deskflow --fixed-clock demo --reset
```

Fourteen synthetic tickets across three workflows. Look for the following:

- **`AUTO EXECUTED`:** a low-risk action, such as a status email or a 42.00 refund, ran
  automatically after Guardrail re-checked it against current data.
- **`REJECTED`:** for example, a customer asking about someone else's order (T-2002), the AI
  inventing a shipped status (T-2003), or the AI asking for a refund tool it may not use (T-2010).
- **`AWAITING REVIEW`** and the scripted review below the table. A refund above 100.00 is
  approved and executed. One is rejected. A third is approved, and then the order is flagged
  for fraud, so the approval is **superseded** instead of executed.
- **`AUTO OUTCOME_UNKNOWN`** (T-2008): the mock payment gateway times out *after* applying the
  refund. Nothing retries. A person reconciles it from the gateway's own record.
- **Safety checks:**
  - re-running the whole batch causes **0 new side effects**;
  - the same refund under a new key returns the original result;
  - a different amount under a known key is refused.
- **Summary:** how many actions ran automatically or with approval, what is still waiting for a
  person, and how many side effects were simulated.

Then look at the business record and the queue:

```bash
deskflow operations      # each business operation once, and the simulated side effects
deskflow review list     # every automatic and human-review item and its state
deskflow audit verify    # hash-chain check of the shared audit log
```

The [DeskFlow README](../projects/deskflow/README.md) has the full ticket table and the reviewer
commands.

## 4. The tests

```bash
pytest              # the whole suite; network access is blocked during tests
ruff check .        # lint
python scripts/demo_output.py --check   # the documented demo output is still exact
python scripts/check_links.py           # local documentation links and anchors
```

Your output should match the [actual demo output](demo-output.md) exactly.
