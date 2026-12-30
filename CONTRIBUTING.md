# Contributing

This is a personal portfolio, but the workflow is documented so reviewers can
reproduce every check.

## Setup

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
```

## Checks (all must pass)

```bash
ruff check .
pytest
python scripts/check_links.py
python scripts/demo_output.py --check
python scripts/scan_sensitive.py --history
```

## Ground rules

1. **Mock first.** Every feature must work in deterministic mock mode with no network.
   The test suite blocks sockets to enforce this.
2. **Fail closed.** Missing fixtures, invalid configuration and broken audit chains raise
   errors. They are never silently defaulted.
3. **Synthetic data only.** Never commit real names, emails, credentials or local paths.
4. **Honest documentation.** Describe only what is implemented and tested. Label
   planned work as planned and untested paths as untested.
5. **Human approval.** Each milestone is reviewed and explicitly approved before it is committed.
