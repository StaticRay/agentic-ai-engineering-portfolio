"""``guardrail`` command line: demo, verdict inspection, human review, audit verification.

    guardrail demo [--scripted-reviews] [--fixed-clock] [--reset]
    guardrail verdicts
    guardrail review list | show ID | execute ID
    guardrail review decide ID --decision D --reviewer NAME [--note TEXT]
    guardrail review reconcile ID --outcome succeeded|failed --reviewer NAME --evidence TEXT
    guardrail audit verify

All state lives in ``--workdir`` (default ``runs/guardrail``), which is git-ignored.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from portfolio_core.audit import AuditError, AuditLog, verify_log
from portfolio_core.config import ConfigError, load_settings
from portfolio_core.console import incomplete_cause, safe_console
from portfolio_core.llm import LLMRequest, MockLLMClient

from guardrail.engine import Guardrail, GuardrailInfrastructureError, Verdict
from guardrail.escalation import EscalationQueue, QueueError, State
from guardrail.refund_demo import (
    AGENT,
    ORDERS,
    REFUND_CONTRACT,
    REFUND_POLICY,
    SCENARIOS,
    MockRefundGateway,
    RefundContext,
    build_prompt,
)
from guardrail.review import (
    ContextKey,
    execute_approved,
    execute_authorized,
    execute_proceed,
)

BANNER = "MODE: MOCK (scripted fixture responses; no LLM, no network, no real payments)"
FIXED_TIME = datetime(2026, 1, 1, tzinfo=UTC)
AUDIT_FILE = "audit.jsonl"
QUEUE_FILE = "escalations.json"
SCRIPTED_REVIEWER = "Demo Reviewer (scripted stand-in for a human)"

Out = Callable[[str], None]


class Workspace:
    def __init__(self, workdir: Path, fixed_clock: bool, max_retries: int) -> None:
        clock = (lambda: FIXED_TIME) if fixed_clock else (lambda: datetime.now(UTC))
        self.workdir = workdir
        self.audit = AuditLog(workdir / AUDIT_FILE, clock=clock)
        self.queue = EscalationQueue(workdir / QUEUE_FILE, self.audit, clock=clock)
        self.guardrail = Guardrail(REFUND_CONTRACT, REFUND_POLICY, self.audit,
                                   max_retries=max_retries, escalate=self.queue.create)
        self.gateway = MockRefundGateway(self.audit)


def _context_for(subject: str) -> RefundContext:
    scenario = next(s for s in SCENARIOS if s.ticket_id == subject)
    return RefundContext(scenario.ticket_id, ORDERS[scenario.order_id])


def _resolve_context(key: ContextKey) -> RefundContext:
    """G3: current context from the (static, synthetic) source of truth, read at execution."""
    return _context_for(key.subject)


def _yn(flag: bool) -> str:
    return "yes" if flag else "no"


# ---------------------------------------------------------------- demo
def run_demo(ws: Workspace, scripted_reviews: bool, out: Out = print) -> int:
    out(BANNER)
    out(f"Contract {REFUND_CONTRACT.name}; retries allowed: {ws.guardrail.max_retries}\n")
    rows = []
    for sc in SCENARIOS:
        client = MockLLMClient.from_file(sc.fixture)
        result = ws.guardrail.run(client, LLMRequest(agent=AGENT, prompt=build_prompt(sc)),
                                  sc.context(), untrusted_input=sc.ticket_text,
                                  subject=sc.ticket_id)
        outcome = result.outcome
        executed = ""
        if result.verdict is Verdict.PROCEED and outcome and outcome.value is not None:
            # G1: automatic actions get the same lifecycle protection as approved ones.
            res = execute_proceed(ws.queue, ws.guardrail, result, ws.gateway.issue,
                                  subject=sc.ticket_id, context_resolver=_resolve_context)
            executed = f"{res.item_id} {res.state}: {res.detail}" if res.executed else ""
        stage = outcome.stage if outcome else ("input" if result.input_flags else "provider")
        rows.append((sc, result, stage, executed))
        out(f"[{sc.ticket_id}] {sc.title}")
        out(f"    verdict {result.verdict}  stage {stage}  attempts {result.attempts}  "
            f"model called: {_yn(result.model_called)}")
        for line in _reasons(result):
            out(f"    - {line}")
        if result.retries_exhausted:
            out("    retries exhausted: rejected, not queued for approval")
        if result.needs_investigation:
            out(f"    flagged for investigation: {result.infrastructure_error or 'internal error'}")
        if result.escalation_id:
            out(f"    escalation {result.escalation_id} created")
        if executed:
            out(f"    {executed}")

    decisions: dict[str, str] = {}
    if scripted_reviews:
        out("\nScripted human review (stand-in for a person using `guardrail review decide`):")
        decisions = _scripted_reviews(ws, rows, out)

    out("\nSummary")
    header = f"{'ticket':7} {'verdict':9} {'valid data':10} {'authorized':10} {'human':9} executed"
    out(header)
    out("-" * len(header))
    for sc, result, _stage, executed in rows:
        validated = bool(result.outcome and result.outcome.data_valid)
        authorized = bool(result.outcome and result.outcome.authorized)
        human = decisions.get(result.escalation_id or "", "pending" if result.escalation_id
                              else "-")
        did_execute = bool(executed) or human == "approved"
        out(f"{sc.ticket_id:7} {result.verdict:9} {_yn(validated):10} {_yn(authorized):10} "
            f"{human:9} {_yn(did_execute)}")

    pending = ws.queue.list(State.PENDING)
    if pending:
        out(f"\nPending escalations: {', '.join(i.id for i in pending)}")
        out("Next: guardrail review show <ID>; then guardrail review decide <ID> --decision "
            "approve|reject|resolve --reviewer \"Your Name\"")
    result = verify_log(ws.audit.path)
    out(f"\nAudit log {'VALID' if result.ok else 'INVALID'}: {result.records} records, "
        f"head {result.head_hash[:16]}...")
    return 0 if result.ok else 1


def _reasons(result) -> list[str]:
    if result.input_flags:
        return [f"input flagged: {', '.join(result.input_flags)}"]
    if result.outcome is None:
        return []
    return list(result.outcome.errors[:3]) + list(result.outcome.risk_reasons)


def _scripted_reviews(ws: Workspace, rows, out: Out) -> dict[str, str]:
    decisions: dict[str, str] = {}
    by_ticket = {sc.ticket_id: r for sc, r, _s, _e in rows}
    approve_id = by_ticket["T-1006"].escalation_id
    reject_id = by_ticket["T-1007"].escalation_id
    manual_id = by_ticket["T-1005"].escalation_id

    ws.queue.decide(approve_id, "approve", SCRIPTED_REVIEWER, "Return confirmed by warehouse.")
    res = execute_approved(ws.queue, ws.guardrail, approve_id, action=ws.gateway.issue,
                           context_resolver=_resolve_context)
    out(f"    {approve_id} (T-1006): approved -> full revalidation -> {res.state}: {res.detail}")
    decisions[approve_id] = "approved" if res.executed else str(res.state).lower()

    ws.queue.decide(reject_id, "reject", SCRIPTED_REVIEWER, "Outside the 30-day return window.")
    out(f"    {reject_id} (T-1007): rejected -> nothing executed")
    decisions[reject_id] = "rejected"

    out("  Safety checks:")
    for label, call in (
        (f"approve {manual_id} (manual-handling item, no valid AI output)",
         lambda: ws.queue.decide(manual_id, "approve", SCRIPTED_REVIEWER)),
        (f"decide {reject_id} a second time",
         lambda: ws.queue.decide(reject_id, "approve", SCRIPTED_REVIEWER)),
        (f"execute {approve_id} a second time",
         lambda: execute_approved(ws.queue, ws.guardrail, approve_id, action=ws.gateway.issue,
                                  context_resolver=_resolve_context)),
    ):
        try:
            call()
            out(f"    UNEXPECTED: {label} was allowed")
        except QueueError as exc:
            out(f"    refused: {label}: {exc}")
    return decisions


# ---------------------------------------------------------------- other commands
def cmd_verdicts(ws: Workspace, out: Out) -> int:
    out(f"{'ticket':7} {'attempt':7} {'stage':10} verdict   detail")
    with ws.audit.path.open(encoding="utf-8") as handle:
        for line in handle:
            rec = json.loads(line)
            if rec["event"] == "guardrail.attempt":
                d = rec["data"]
                detail = (d["errors"] or d["risk"] or [""])[0][:70]
                out(f"{d['subject']:7} {d['attempt']:<7} {d['stage']:10} {d['verdict']:9} {detail}")
            elif rec["event"] == "guardrail.input_flagged":
                d = rec["data"]
                out(f"{d['subject']:7} {'-':7} {'input':10} {'ESCALATE':9} {', '.join(d['flags'])}")
    return 0


def cmd_review(ws: Workspace, args, out: Out) -> int:
    if args.action == "list":
        for item in ws.queue.list():
            link = f" (replaces {item.supersedes})" if item.supersedes else ""
            note = item.reasons[0] if item.reasons else "automatic: no human review needed"
            out(f"{item.id:9} {item.state:16} {item.kind:16} {item.subject}  "
                f"{note[:50]}{link}")
        return 0
    if args.action == "show":
        item = ws.queue.get(args.id)
        out(json.dumps(item.model_dump(mode="json"), indent=2))
        return 0
    if args.action == "decide":
        state = ws.queue.decide(args.id, args.decision, args.reviewer, args.note)
        out(f"{args.id} -> {state} (recorded for reviewer {args.reviewer!r})")
        return 0
    if args.action == "execute":
        item = ws.queue.get(args.id)
        run = execute_authorized if item.kind == "auto_execution" else execute_approved
        res = run(ws.queue, ws.guardrail, args.id, action=ws.gateway.issue,
                  context_resolver=_resolve_context)
        out(f"{res.state}: {res.detail}")
        if res.replacement_id:
            out(f"fresh review created: {res.replacement_id}")
        return 0 if res.executed and res.state_recorded else 1
    if args.action == "reconcile":
        state = ws.queue.reconcile(args.id, args.outcome, args.reviewer, args.evidence)
        out(f"{args.id} -> {state} (reconciled by {args.reviewer!r}; nothing was re-run)")
        return 0
    if args.action == "recover":
        return _recover(ws.queue, args, out)
    raise AssertionError(args.action)  # pragma: no cover


def _recover(queue: EscalationQueue, args, out: Out) -> int:
    written = queue.recover(args.id, args.reviewer)
    if written:
        out(f"{args.id}: audit record completed ({', '.join(written)}); recovered by "
            f"{args.reviewer!r}. Nothing else changed.")
    else:
        out(f"{args.id}: nothing to recover; every saved transition has its audit records. "
            f"The item is {queue.get(args.id).state}.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="guardrail", description="Guardrail demo and review CLI")
    parser.add_argument("--workdir", type=Path, help="state directory (default runs/guardrail)")
    parser.add_argument("--fixed-clock", action="store_true",
                        help="use a fixed timestamp so output is reproducible")
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="run the seven refund scenarios")
    demo.add_argument("--scripted-reviews", action="store_true",
                      help="also play a scripted reviewer: approve T-1006, reject T-1007")
    demo.add_argument("--reset", action="store_true", help="delete previous demo state first")

    sub.add_parser("verdicts", help="show every validation attempt from the audit log")

    review = sub.add_parser("review", help="human escalation review")
    rsub = review.add_subparsers(dest="action", required=True)
    rsub.add_parser("list")
    show = rsub.add_parser("show")
    show.add_argument("id")
    decide = rsub.add_parser("decide")
    decide.add_argument("id")
    decide.add_argument("--decision", required=True, choices=["approve", "reject", "resolve"])
    decide.add_argument("--reviewer", required=True)
    decide.add_argument("--note", default="")
    execute = rsub.add_parser("execute", help="revalidate an APPROVED item, then mock-execute it")
    execute.add_argument("id")
    reconcile = rsub.add_parser("reconcile", help="record the real outcome of an interrupted "
                                "or uncertain execution (never re-runs it)")
    reconcile.add_argument("id")
    reconcile.add_argument("--outcome", required=True, choices=["succeeded", "failed"])
    reconcile.add_argument("--reviewer", required=True)
    reconcile.add_argument("--evidence", required=True)
    recover = rsub.add_parser("recover", help="complete the audit record of an interrupted "
                              "decision, authorization or reconciliation (never re-runs anything)")
    recover.add_argument("id")
    recover.add_argument("--reviewer", required=True)

    audit = sub.add_parser("audit", help="audit log tools")
    audit.add_argument("action", choices=["verify"])
    return parser


def main(argv: list[str] | None = None, out: Out = print) -> int:
    safe_console()
    args = build_parser().parse_args(argv)
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    workdir = args.workdir or settings.audit_dir / "guardrail"

    if args.command == "demo":
        existing = [workdir / f for f in (AUDIT_FILE, QUEUE_FILE) if (workdir / f).exists()]
        if existing and not args.reset:
            print(f"{workdir} already holds demo state; pass --reset to start over",
                  file=sys.stderr)
            return 2
        for path in existing:
            path.unlink()
    elif args.command == "audit":
        result = verify_log(workdir / AUDIT_FILE)
        out(f"{'VALID' if result.ok else 'INVALID'}: {result.records} record(s), "
            f"head {result.head_hash}")
        for err in result.errors:
            out(f"  - {err}")
        return 0 if result.ok else 1

    try:
        ws = Workspace(workdir, args.fixed_clock, settings.max_retries)
        if args.command == "demo":
            return run_demo(ws, args.scripted_reviews, out)
        if args.command == "verdicts":
            return cmd_verdicts(ws, out)
        return cmd_review(ws, args, out)
    except (QueueError, AuditError, GuardrailInfrastructureError, OSError) as exc:
        incomplete = incomplete_cause(exc)
        if incomplete is not None:
            print(f"INCOMPLETE (state saved, audit record missing): {incomplete}",
                  file=sys.stderr)
            return 1
        print(f"Refused (failing closed): {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
