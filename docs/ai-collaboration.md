# How this portfolio was built: human and AI responsibilities

This repository is developed by directing an AI coding agent (Claude Code). The
division of work is stated plainly so readers can judge it accurately.

## My responsibilities (human)

- Define the goals, scope and security boundaries for each milestone.
- Make the design decisions. Examples include the milestone order (validation framework before
  orchestrator), the license, the Python version floor, the $0 live-API budget, and
  keeping private projects out of scope.
- Set acceptance criteria and verification requirements.
- Review each milestone's implementation report, diff and test evidence.
- Approve or reject every commit and any publication. No commit is made without
  my explicit approval.
- For DeskFlow (P3), for example, I chose the three workflows, one shared audit log and queue,
  batch isolation rules, business-level duplicate protection and the acceptance criteria. The
  implementation was AI-assisted.

## AI agent responsibilities

- Draft plans and implementation code, tests and documentation against my requirements.
- Run the tests, lint and the sensitive-information scan, and report the actual results.
- Flag limitations, untested paths and claims that need my verification.

## Verification

Agent output is not accepted on trust. Each milestone records the exact commands
run and their real results, and must pass automated tests, lint and the
sensitive-information scan before I review it.
