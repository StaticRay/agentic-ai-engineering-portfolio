# Verification evidence

What has been checked, how to reproduce it, and what has **not** been checked yet.

Evidence comes from two places: [GitHub Actions](#github-actions-ci), and [local runs](#completed-local)
on the developer's machine on Python 3.14, including fresh clones. Nothing here is an independent
audit or a certification.

## GitHub Actions CI

The [workflow](../.github/workflows/ci.yml) runs on every push to `main`. The table shows its first run,
[52681534032](https://github.com/StaticRay/agentic-ai-engineering-portfolio/actions/runs/52681534032) on commit `edd04c3`, 2026-12-29. The badge in the [README](../README.md) shows the
latest result.

| Job | Linux | Windows |
|---|---|---|
| Python 3.11 | 713 passed | 713 passed |
| Python 3.12 | 713 passed | 713 passed |
| Python 3.13 | 713 passed | 713 passed |

Each of these six jobs also installs the package cleanly (non-editable), confirms that the installed
files match the repository, and runs lint, the documentation link check, the exact demo-output check
and a comparison of two demo runs, whose output and state files must be identical.

A seventh job found **0** problems with the repository scanner and gitleaks 8.30.1 (files and full
history), and **0 known vulnerabilities** with pip-audit 2.10.1 in the installed runtime and
development packages. The private term list is not available to CI; that scan is local.

## Completed (local)

| Evidence | Result | Reproduce |
|---|---|---|
| Automated test suite | **713 passed**, network access blocked | `pytest` |
| Lint | clean | `ruff check .` |
| Guardrail adversarial corpus | **47 cases**: 43 REJECT, 4 ESCALATE, **0 PROCEED** | `pytest tests/guardrail/test_guardrail_negative_corpus.py` |
| DeskFlow negative fixtures | **20 cases**: 18 REJECT, 2 ESCALATE, **0 PROCEED**, 0 side effects | `pytest tests/deskflow/test_deskflow_negatives.py` |
| P3 acceptance criteria A1–A18 | 18 of 18 passed at P3 closure | the DeskFlow and Guardrail test files named in each criterion |
| Safeguard-removal experiments (local) | 88 distinct removals up to P5-R3, all detected; P5-R4 added 33 (all detected) and repeated 76 of the 88 (all detected). Of three further redundant checks, one removal is **not** detected (see below). P5-R5 added 23 and repeated 28 earlier ones on the changed code; all 51 are detected, 4 of them only after tests were added. P5-R6 added 3 and repeated 15, all detected. At P5-R2, 78 were run as 90 experiments in overlapping sets (20 historical, 23 from P5 and P5-R1, 22 from a separate-session review and 25 for the P5-R2 fixes); P5-R3 added 10 for its own fixes and repeated 38 earlier ones (see below) | **not reproducible from this repository**: the removal scripts are not distributed. The tests that detect each removal are in the suite. |
| Deterministic demos | stdout and all state files byte-identical across clean directories | run `deskflow --fixed-clock demo --reset` twice in two directories and compare |
| Documented demo output | [demo-output.md](demo-output.md) matches a fresh run byte for byte | `python scripts/demo_output.py --check`; also in `pytest` |
| Offline operation | the demos run with network functions disabled | `pytest` blocks sockets for every test |
| Documented commands | 27 commands (besides installation, `pytest` and the scanners) give the expected exit status. Two exit with 1 by design: the DeskFlow reconcile that the README documents as refused, and the Guardrail reconcile syntax example, which is refused when run after the walkthrough because that item has already executed. | the commands in the READMEs and the [walkthrough](walkthrough.md) |
| Documentation links | 0 broken local links or anchors | `python scripts/check_links.py` |
| Mermaid diagrams | all 8 render on GitHub, checked by eye by Michael on 2026-12-29 at commit `edd04c3`; they also render locally with Mermaid 11.17.2 | open the pages on GitHub |
| Dependency audit | 0 known vulnerabilities in the 12 pinned runtime and development packages (pip-audit 2.10.1, PyPI and OSV data, 2026-12-29) | `pip-audit` (not part of the repository); also in CI |
| Checkout line endings | `.gitattributes` makes every checkout use LF. A checkout with `core.autocrlf=true` (the Git for Windows default) keeps the demo output page LF, so the exact check still passes. | `pytest tests/test_repo_portability.py` |
| Fresh-clone install | at the final P5 commit: a non-editable install from a fresh clone passed the full suite, lint and every documented command, and the installed files were identical to the commit | `git clone`, `pip install .`, `pytest` |
| Sensitive-information scans | 0 findings in the files and the full Git history, including a private term list supplied by file | `python scripts/scan_sensitive.py --history` |
| Secret scan with gitleaks 8.30.1 (checksum-verified binary) | 0 leaks in the files and the full Git history; run during the AI-assisted reviews, not independently | `gitleaks dir .` and `gitleaks git .` (gitleaks is not part of the repository) |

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

A later review ran in a **separate Claude Code session**: the same model family, on the same
machine, with access to the same persistent project memory. It is therefore not independent
either. It found that a saved decision or authorization could execute with no audit record of
it, plus four smaller defects (console encoding, model-chosen key names in diagnostics, audit
writer state after a failed write, and an untested sequence-number check). P5-R2 fixed these.
Its 22 removal experiments were run again after the fixes, and all 22 were detected. Ten of
them repeat an earlier removal exactly or with the same effect, so they add 12 distinct ones; three
needed adjustments that are described in the private P5-R2 report (a result-parsing fix, an
anchor that became ambiguous, and adding the new sequence-number test file to the run). P5-R2
added 25 removals of its own fixes, all detected, and all 43 earlier removals (41 distinct)
were run again and detected. In total that is 78 distinct removals. Two of the 43 needed attention: one anchor became ambiguous and was narrowed to
the same code, and one removal (DeskFlow's own reconciliation input check) was masked by the
queue's check, which now runs first, until a test was added that covers DeskFlow's check as a
separate layer.

A second separate-session review, of P5-R2, had the same limits (same model family, machine and
memory; not independent). It found that the execution gate accepted the complete audit records
of a **rejection** once the queue file's state was edited to APPROVED and its checksum
recomputed, so a refund a person had rejected could execute. It also found five Low issues:
misleading messages after a partial reconciliation and from `review recover`, a traceback on an
audit log that is not valid UTF-8, and three limitations that were not documented (historical
reconciliation outcomes, diagnostics of custom union contracts, and restoring an older queue
file). P5-R3 made the gate require affirmative evidence, corrected the messages, made invalid
UTF-8 a verification failure and documented the rest in [limitations](limitations.md). It added
10 removals of its own fixes, all detected; with the gate's new check removed, the
rejected-refund reproduction executes again and its regression tests fail. The 25 P5-R2
removals and 13 earlier removals covering audit and queue integrity, duplicate prevention and
reconciliation were run again, and all were detected. That makes 88 distinct removals.

A third separate-session review, of P5-R3, had the same limits (not independent). It confirmed
that fix and found that the gate checked only that an approval had been *given*: after an edit of
the queue file's state, or with an older copy of the file, an approval that had already been
executed ran a second time in Guardrail, and in DeskFlow a superseded approval paid a refund whose
replacement a person had rejected. It also found four smaller issues: recovery of an abandoned
approval after a rejection, tracebacks on some malformed state files, an item subject that was not
checked, and three redundant checks without a test of their own. P5-R4 makes the gate compare the
item with everything the verified log says about it. While reproducing the findings, P5-R4 found
four more cases of the same kind and fixed them. Three need an edited queue file: a crash in the
middle of an action, a used item set back to PENDING, and a used automatic item removed from the
queue. The fourth needs no edit: if a supersession was interrupted after its replacement was
saved, and the business data then returned to what had been approved, the old approval executed.
The first case needed a new audit record, `execution.started`.

P5-R4 added 33 removals of its own fixes, all detected, and repeated 76 of the earlier 88 (the
other 12, from a separate-session review, were not repeated). All 76 were detected. Three of them needed
their anchors narrowed, and one of those was masked by the new second check until a test was
added that covers each check alone. The reviewer's three redundant checks were also tested: two
(the approval transition's from-state and to-state) were missing a test, which now exists. The
third, an early check that a decision is bound to a stored output, is still not detected, because
loading the queue and the evidence gate both refuse the same input. It is kept as a second layer.
A randomized check of short operation sequences (660 with injected write failures, 780 with edited or
restored queue files) found no duplicate invocation and no valid authorization refused; on the
P5-R3 code the same edited sequences produced duplicates. Like the removals, that script is not
distributed.

A fourth separate-session review, of P5-R4, had the same limits (not independent). It confirmed
most of P5-R4 and found two gaps that needed one failed audit write and an edited queue file.
A record completed by `review recover` lacked the fields the new checks read, so a used automatic
output could run again. And if the creation record of a replacement review was lost, the approval it
replaced could pay a refund although a person had rejected the replacement. It also found that the
earlier randomized check had skipped recovered records, and that three public statements were too
strong. P5-R5 fixed the gaps and corrected the statements. While testing, P5-R5 found two more
defects and fixed them. If a stale automatic item was resumed after the same output had already run
in the new context, the output ran a second time; that needed one failed save, or a crash, but no
edit. And an id that was reused after a failed save could make a valid authorization unusable.

P5-R5 added 23 removals of its own fixes and repeated 28 earlier ones whose code had changed or
that share the same gate. Three of the 23 and one of the 28 were not detected at first; a
test was added for each, and all 51 are now detected. The redundant check named above is still not
detected. The other earlier removals were not repeated. The randomized check was rebuilt: it now
compares against what really happened, not against the log, includes recovered records and edited
supersession links, and starts half of its runs with an interrupted supersession. It is also not
distributed. It covers Guardrail only, not DeskFlow's ledger, and it is a finite sample, not a proof.

A fifth separate-session review, of P5-R5, had the same limits. It confirmed the P5-R5 fixes and
found one regression in them. For an item approved before P5-R4 whose creation and decision records
were both lost, `review recover` copied the subject from the queue file into the log, and execution
then accepted it as evidence. With a contract that does not check its subject, an edited subject
could be executed; DeskFlow blocked it. Two public statements were wrong for that case. P5-R6 makes
recovery leave such a field out, so the item stays refused, and corrects both statements. It added 3
removals and repeated 15 earlier ones on the recovery code and the shared gate, all detected. The
other removals and the randomized check were not repeated.

A sixth separate-session review, of P5-R6, had the same limits. It confirmed the fix and found no new
material defect: 1,144 combinations of older and current state, lost records and queue edits gave no
unsupported execution, and five further removals on the recovery code were all detected. It also
showed that state already recovered by the P5-R5 development version can still carry an unsupported
subject. No version was published, so a fresh installation cannot reach that state, and the first
release is limited to [fresh installations](limitations.md#supported-installations). P5 was then
closed with 713 passing tests and no open finding. The limitations that were accepted, not fixed, are
listed in [limitations](limitations.md#by-design).

The removal scripts are development tooling and are not part of the repository. The
[case study](../case-studies/human-directed-ai-development.md) explains why these checks were required.

## Outstanding (not verified)

| Item | Status |
|---|---|
| macOS | **untested** |
| Independent source-code QA | **not done** |
| Candidate competency exercises | **not complete.** Michael's hands-on exercises for each milestone have not been completed yet. |
| Live AI behaviour | **not tested**, because no live provider is implemented |

Nothing in this repository should be read as evidence of independent review, certification or
production readiness.
