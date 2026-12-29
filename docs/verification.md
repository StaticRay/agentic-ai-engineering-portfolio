# Verification evidence

What has been checked, how to reproduce it, and what has **not** been checked yet.

All evidence below is **local**. It comes from runs on the developer's machine on Python 3.14,
and from fresh local clones. **No remote CI has run yet**, and nothing here is an independent
audit or a certification.

## Completed (local)

| Evidence | Result | Reproduce |
|---|---|---|
| Automated test suite | **485 passed**, network access blocked | `pytest` |
| Lint | clean | `ruff check .` |
| Guardrail adversarial corpus | **47 cases**: 43 REJECT, 4 ESCALATE, **0 PROCEED** | `pytest tests/guardrail/test_guardrail_negative_corpus.py` |
| DeskFlow negative fixtures | **20 cases**: 18 REJECT, 2 ESCALATE, **0 PROCEED**, 0 side effects | `pytest tests/deskflow/test_deskflow_negatives.py` |
| P3 acceptance criteria A1–A18 | 18 of 18 passed at P3 closure | the DeskFlow and Guardrail test files named in each criterion |
| Safeguard-removal experiments (local) | every removal detected: 20 historical, then 23 more in P5 and P5-R1 (see below) | **not reproducible from this repository**: the removal scripts are not distributed. The tests that detect each removal are in the suite. |
| Deterministic demos | stdout and all state files byte-identical across clean directories | run `deskflow --fixed-clock demo --reset` twice in two directories and compare |
| Documented demo output | [demo-output.md](demo-output.md) matches a fresh run byte for byte | `python scripts/demo_output.py --check`; also in `pytest` |
| Offline operation | the demos run with network functions disabled | `pytest` blocks sockets for every test |
| Documented commands | 29 commands give the expected exit status. Two exit with 1 by design: the DeskFlow reconcile that the README documents as refused, and the Guardrail reconcile syntax example, which is refused when run after the walkthrough because that item has already executed. | the commands in the READMEs and the [walkthrough](walkthrough.md) |
| Documentation links | 0 broken local links or anchors | `python scripts/check_links.py` |
| Checkout line endings | `.gitattributes` makes every checkout use LF. A checkout with `core.autocrlf=true` (the Git for Windows default) keeps the demo output page LF, so the exact check still passes. | `pytest tests/test_repo_portability.py` |
| Fresh-clone install | at the P3 commit: a non-editable install from a fresh clone passed the full suite, lint and every documented command | `git clone`, `pip install .`, `pytest` |
| Sensitive-information scans | 0 findings in the files and the full Git history, including a private term list supplied by file | `python scripts/scan_sensitive.py --history` |

### Safeguard-removal experiments

Each experiment removes one safeguard from a copy of the code, runs the tests and records which
tests fail. The experiments were run locally with development scripts that are **not
distributed**, so they cannot be reproduced from this repository. The results below are reported
from those local runs. What a reader can run is the test suite itself.

The 20 historical removals:

- **Guardrail, M1–M7:**
  - exception containment;
  - huge-integer handling;
  - the JSON depth limit;
  - approval-binding comparison;
  - the output-hash check;
  - persisting EXECUTING before an action;
  - re-checking risk after approval.
- **DeskFlow and Guardrail P3 interfaces, P1–P13:**
  - automatic EXECUTING persistence;
  - the refund tool permission;
  - stopping the batch on shared failures;
  - recognising a completed operation;
  - trusted routing;
  - failing closed on a ledger write;
  - the ownership rule;
  - blocking unresolved operations;
  - detecting a reused key;
  - reconciliation input validation;
  - three reconciliation consistency checks.

P5 and P5-R1 added 23 more removals: 16 during the P5 quality-assurance pass and 7 for the P5-R1
fixes. In P5, three of the 16 were not detected (the action-level refund re-check, the queue's
per-item output hash check and the audit `prev_hash` link check). Two more were detected only by
the exact demo-output page (the status record-consistency rule and refund-reason screening).
P5-R1 added a targeted test for each of these five. The 7 P5-R1 removals cover invalid-Unicode
rejection (raw and JSON-escaped), the total output hash, and the reviewer, note and evidence
checks. At P5-R1 all 43 removals were run again, and every one was detected.

The P5 pass was AI-assisted and ran in the same development environment as the implementation.
It is not an independent review.

The removal scripts are development tooling and are not part of the repository. The
[case study](../case-studies/human-directed-ai-development.md) explains why these checks were required.

## Outstanding (not verified)

| Item | Status |
|---|---|
| Python 3.11, 3.12, 3.13 | **untested.** Packaging allows 3.11+, but only 3.14 has run. |
| GitHub Actions CI | **has not run.** `.github/workflows/ci.yml` (Python 3.11–3.13, tests, lint, scan) exists but has never executed on GitHub. |
| Independent secret scan (gitleaks) | **not run** |
| Independent source-code QA | **not done** |
| Mermaid diagrams on GitHub | **not verified.** The diagrams were checked against the code, and the link checker confirms their basic structure, but they have not been rendered locally or on GitHub. Rendering is to be checked on GitHub before public release. |
| Candidate competency exercises | **not complete.** Michael's hands-on exercises for each milestone have not been completed yet. |
| Live AI behaviour | **not tested**, because no live provider is implemented |

Until these are done, nothing in this repository should be read as evidence of CI success,
cross-version compatibility or independent review.
