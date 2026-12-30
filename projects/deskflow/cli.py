"""``deskflow`` command line (MOCK only: no LLM, no network, no real payments, email or CRM).

    deskflow demo [--reset]            run the 14-ticket batch, scripted reviews, safety checks
    deskflow review list | show ID | execute ID
    deskflow review decide ID --decision approve|reject|resolve --reviewer NAME [--note TEXT]
    deskflow review reconcile ID --outcome succeeded|failed --reviewer NAME --evidence TEXT
    deskflow operations                business-level operation ledger and mock side effects
    deskflow audit verify

Global options: ``--workdir DIR`` (default ``runs/deskflow``, git-ignored) and ``--fixed-clock``.

An ordinary re-run of ``demo`` keeps all history: tickets that already have a queue item are
reported ALREADY HANDLED and nothing is executed twice. ``--reset`` deletes only DeskFlow's own
four state files in the work directory, and only when asked.
"""

from __future__ import annotations

import argparse
import json
import sys
import textwrap
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from guardrail.engine import GuardrailInfrastructureError
from guardrail.escalation import RECONCILABLE, QueueError, State
from guardrail.review import ActionRefused
from portfolio_core.audit import AuditError, verify_log
from portfolio_core.config import ConfigError, load_settings
from portfolio_core.console import incomplete_cause, safe_console

from deskflow.pipeline import (
    STATE_FILES,
    BatchStop,
    Desk,
    PartialReconciliationError,
    TicketOutcome,
    run_batch,
)
from deskflow.storage import SharedStorageError

BANNER = ("MODE: MOCK - scripted fixture responses; no LLM, no network; payments, email and "
          "CRM are simulated")
FIXED_TIME = datetime(2026, 1, 1, tzinfo=UTC)
REVIEWER = "Demo Reviewer (scripted stand-in for a human)"
WIDTH = 100
DEMO_ALIAS_KEY = "demo-safety-check:T-2004"  # the one ledger key that no queue item owns

Out = Callable[[str], None]


def _row(o: TicketOutcome) -> str:
    """One ticket, at most ``WIDTH`` columns per line; long details wrap onto indented lines."""
    head = f"{o.ticket_id:7} {o.workflow:10} {o.verdict:8} {o.status:20} {o.item_id or '-':9} "
    lines = textwrap.wrap(o.detail, WIDTH - len(head)) or [""]
    return "\n".join([head + lines[0], *(" " * len(head) + rest for rest in lines[1:])])


def _wrapped(text: str, indent: str = "  ") -> str:
    """A reviewer-step line wrapped at ``WIDTH``; never cut off, so no outcome is hidden."""
    return "\n".join(textwrap.wrap(text, WIDTH, initial_indent=indent,
                                   subsequent_indent=indent + "    "))


def _item_for(desk: Desk, ticket_id: str, state: State | None = None):
    items = [i for i in desk.queue.list() if i.subject == ticket_id]
    if state is not None:
        items = [i for i in items if i.state is state]
    return items[-1] if items else None


# ---------------------------------------------------------------- demo
def run_demo(desk: Desk, out: Out = print) -> int:
    out(BANNER)
    out(f"Contracts: {', '.join(desk.registry.names())} + {desk.triage.contract.name}")
    out(f"\n{'ticket':7} {'workflow':10} {'verdict':8} {'status':20} {'item':9} detail")
    out("-" * WIDTH)
    report = run_batch(desk, on_ticket=lambda o: out(_row(o)))
    for o in report.outcomes:
        if o.status == "NOT PROCESSED":
            out(_row(o))
    if report.stopped:
        out(f"\nBATCH STOPPED: {report.stopped}")
        out("Remaining tickets were NOT PROCESSED. Fix the shared problem, then re-run.")
        return report.exit_code

    out("\nScripted human review (a stand-in for a person using `deskflow review ...`):")
    if not _scripted_reviews(desk, out):
        out("  nothing left for the scripted reviewer (already done in an earlier run)")

    out("\nSafety checks:")
    before = len(desk.ledger.effects())
    rerun = run_batch(desk)
    handled = sum(1 for o in rerun.outcomes if o.status == "ALREADY HANDLED")
    added = len(desk.ledger.effects()) - before
    out(f"  re-run of the whole batch: {handled} ticket(s) already handled, "
        f"{added} new side effect(s)")
    refund_case = desk.store.case("T-2004")
    auto_item = _item_for(desk, "T-2004", State.EXECUTED)
    if refund_case is not None and auto_item is not None and auto_item.execution_key:
        order = desk.store.order(refund_case.order_id)
        # Calls the mock gateway directly, as a second system retrying would. The ledger keeps
        # this key as an alias of the existing operation: no new operation, no new effect.
        try:
            result = desk.services.refund(DEMO_ALIAS_KEY, order.order_id, order.customer_id,
                                          str(order.total), order.currency)
            out(_wrapped(f"same refund of {order.order_id} sent to the business layer under a "
                         f"NEW key ({DEMO_ALIAS_KEY}): {result.split(':')[0]}"))
        except ActionRefused as exc:
            out(f"  same refund under a new key refused: {exc}")
        try:
            desk.services.refund(auto_item.execution_key, order.order_id, order.customer_id,
                                 "1.00", order.currency)
            out("  UNEXPECTED: a conflicting payload on a known key was accepted")
        except ActionRefused as exc:
            out(f"  {auto_item.id}'s own key, different amount: refused ({type(exc).__name__})")

    _summary(desk, out)
    audit = verify_log(desk.audit.path)
    out(f"\nAudit log {'VALID' if audit.ok else 'INVALID'}: {audit.records} records, "
        f"head {audit.head_hash[:16]}...  (verify: deskflow audit verify)")
    if rerun.stopped:
        out(f"Re-run stopped: {rerun.stopped}")
        return rerun.exit_code
    return 0 if audit.ok else 1


def _scripted_reviews(desk: Desk, out: Out) -> int:
    """Each step acts only if its item is in the expected state, so a re-run repeats nothing.

    Returns the number of steps taken.
    """
    steps = 0

    def approve_execute(ticket: str, note: str) -> int:
        item = _item_for(desk, ticket, State.PENDING)
        if item is None or item.kind != "review_decision":
            return 0
        desk.queue.decide(item.id, "approve", REVIEWER, note)
        res = desk.execute_item(item.id)
        out(_wrapped(f"{item.id} ({ticket}) approved -> revalidated -> {res.state}: "
                     f"{res.detail}"))
        return 1

    steps += approve_execute("T-2005", "Return received at the warehouse.")

    item = _item_for(desk, "T-2006", State.PENDING)
    if item is not None:
        desk.queue.decide(item.id, "reject", REVIEWER, "Change of mind is outside the policy.")
        out(f"  {item.id} (T-2006) rejected -> nothing executed")
        steps += 1

    item = _item_for(desk, "T-2007", State.PENDING)
    if item is not None and item.supersedes is None:
        desk.queue.decide(item.id, "approve", REVIEWER, "Looks fine.")
        case = desk.store.case("T-2007")
        desk.store.set_fraud_flag(case.order_id)  # trusted data changes after the approval
        out(f"  {item.id} (T-2007) approved; then the fraud team flags {case.order_id}")
        res = desk.execute_item(item.id)
        out(f"    execute -> {res.state}; fresh review {res.replacement_id} (nothing executed)")
        steps += 1

    item = _item_for(desk, "T-2008", State.OUTCOME_UNKNOWN)
    if item is not None:
        out(f"  {item.id} (T-2008) is OUTCOME_UNKNOWN after a gateway timeout; never retried")
        state = desk.reconcile(item.id, "succeeded", REVIEWER,
                               "mock gateway report shows the refund was applied")
        out(f"    reconciled from the gateway report -> {state} (ledger settled; nothing re-run)")
        steps += 1

    steps += approve_execute("T-2011", "Confirmed with the customer by phone.")
    return steps


def _summary(desk: Desk, out: Out) -> None:
    items = desk.queue.list()
    count = {s: sum(1 for i in items if i.state is s) for s in State}
    auto = [i for i in items if i.kind == "auto_execution"]
    out("\nSummary")
    out(f"  automatic actions executed: "
        f"{sum(1 for i in auto if i.state is State.EXECUTED)} of {len(auto)} authorized")
    out(f"  human-approved actions executed: "
        f"{sum(1 for i in items if i.kind == 'review_decision' and i.state is State.EXECUTED)}")
    out(f"  awaiting a person: {count[State.PENDING]} (review list: deskflow review list)")
    reconciled = sum(1 for i in items if i.outcome_note.startswith("reconciled by"))
    out(f"  rejected by a reviewer: {count[State.REJECTED]}  superseded: "
        f"{count[State.SUPERSEDED]}")
    out(f"  outcome unknown (unresolved): {count[State.OUTCOME_UNKNOWN]}  reconciled by a "
        f"person: {reconciled}")
    ops = desk.ledger.read()["operations"]
    out(f"  business operations: {len(ops)}; simulated side effects: "
        f"{len(desk.ledger.effects())} (deskflow operations)")


# ---------------------------------------------------------------- other commands
def cmd_review(desk: Desk, args, out: Out) -> int:
    if args.action == "list":
        for item in desk.queue.list():
            link = f" (replaces {item.supersedes})" if item.supersedes else ""
            note = item.reasons[0] if item.reasons else "automatic: no human review needed"
            out(f"{item.id:9} {item.state:16} {item.kind:16} {item.subject}  "
                f"{note[:44]}{link}"[:WIDTH])
        return 0
    if args.action == "show":
        out(json.dumps(desk.queue.get(args.id).model_dump(mode="json"), indent=2))
        return 0
    if args.action == "decide":
        state = desk.queue.decide(args.id, args.decision, args.reviewer, args.note)
        out(f"{args.id} -> {state} (recorded for reviewer {args.reviewer!r})")
        return 0
    if args.action == "execute":
        res = desk.execute_item(args.id)
        out(f"{res.state}: {res.detail}")
        if res.replacement_id:
            out(f"fresh item created: {res.replacement_id}")
        return 0 if res.executed and res.state_recorded else 1
    if args.action == "reconcile":
        state = desk.reconcile(args.id, args.outcome, args.reviewer, args.evidence)
        out(f"{args.id} -> {state} (reconciled by {args.reviewer!r}; nothing was re-run)")
        return 0
    if args.action == "recover":
        written = desk.queue.recover(args.id, args.reviewer)
        if written:
            out(f"{args.id}: audit record completed ({', '.join(written)}); recovered by "
                f"{args.reviewer!r}. Nothing else changed.")
        else:
            out(_nothing_to_recover(desk.queue.get(args.id)))
        return 0
    raise AssertionError(args.action)  # pragma: no cover


def _nothing_to_recover(item) -> str:
    """P5-R3, NF-2: say what ``recover`` checked, and what it never settles."""
    text = (f"{item.id}: nothing to recover; every saved transition has its audit records. "
            f"The item is {item.state}.")
    if item.state in RECONCILABLE:
        text += (" recover never settles an execution: compare 'operations' with the queue, "
                 f"then 'review reconcile {item.id}'")
    return text


def cmd_operations(desk: Desk, out: Out) -> int:
    data = desk.ledger.read()
    out(f"{'operation':16} {'state':10} keys  result")
    for op_id, op in sorted(data["operations"].items()):
        out(f"{op_id:16} {op['state']:10} {len(op['keys']):<5} {op['result'] or '-'}"[:WIDTH])
    out(f"\nSimulated side effects: {len(data['effects'])}")
    for effect in data["effects"]:
        out(f"  {effect['seq']:>2}. {effect['effect']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deskflow", description="DeskFlow mock support desk")
    parser.add_argument("--workdir", type=Path, help="state directory (default runs/deskflow)")
    parser.add_argument("--fixed-clock", action="store_true",
                        help="use a fixed timestamp so output is reproducible")
    sub = parser.add_subparsers(dest="command", required=True)
    demo = sub.add_parser("demo", help="run the synthetic ticket batch")
    demo.add_argument("--reset", action="store_true",
                      help="first delete DeskFlow's four state files in the work directory")
    review = sub.add_parser("review", help="human review queue")
    rsub = review.add_subparsers(dest="action", required=True)
    rsub.add_parser("list")
    rsub.add_parser("show").add_argument("id")
    decide = rsub.add_parser("decide")
    decide.add_argument("id")
    decide.add_argument("--decision", required=True, choices=["approve", "reject", "resolve"])
    decide.add_argument("--reviewer", required=True)
    decide.add_argument("--note", default="")
    rsub.add_parser("execute", help="revalidate, then mock-execute").add_argument("id")
    reconcile = rsub.add_parser("reconcile", help="record the real outcome; never re-runs")
    reconcile.add_argument("id")
    reconcile.add_argument("--outcome", required=True, choices=["succeeded", "failed"])
    reconcile.add_argument("--reviewer", required=True)
    reconcile.add_argument("--evidence", required=True)
    recover = rsub.add_parser("recover", help="complete the audit record of an interrupted "
                              "decision, authorization or reconciliation (never re-runs anything)")
    recover.add_argument("id")
    recover.add_argument("--reviewer", required=True)
    sub.add_parser("operations", help="business operation ledger and side effects")
    sub.add_parser("audit", help="audit log tools").add_argument("action", choices=["verify"])
    return parser


def main(argv: list[str] | None = None, out: Out = print) -> int:
    safe_console()
    args = build_parser().parse_args(argv)
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    workdir = args.workdir or settings.audit_dir / "deskflow"

    if args.command == "audit":
        result = verify_log(workdir / "audit.jsonl")
        out(f"{'VALID' if result.ok else 'INVALID'}: {result.records} record(s), "
            f"head {result.head_hash}")
        for err in result.errors:
            out(f"  - {err}")
        return 0 if result.ok else 1
    if args.command == "demo" and args.reset:
        for name in STATE_FILES:  # only DeskFlow's own files, never the directory
            (workdir / name).unlink(missing_ok=True)

    clock = (lambda: FIXED_TIME) if args.fixed_clock else (lambda: datetime.now(UTC))
    try:
        desk = Desk(workdir, clock, max_retries=settings.max_retries)
        if args.command == "demo":
            return run_demo(desk, out)
        if args.command == "operations":
            return cmd_operations(desk, out)
        return cmd_review(desk, args, out)
    except BatchStop as exc:
        print(f"STOPPED (shared failure): {exc.reason}", file=sys.stderr)
        return 3
    except (QueueError, AuditError, GuardrailInfrastructureError, SharedStorageError,
            OSError) as exc:
        if isinstance(exc, PartialReconciliationError):
            print(f"INCOMPLETE (ledger settled, queue not saved): {exc}", file=sys.stderr)
            return 1
        incomplete = incomplete_cause(exc)
        if incomplete is not None:
            print(f"INCOMPLETE (state saved, audit record missing): {incomplete}",
                  file=sys.stderr)
            return 1
        print(f"Refused (failing closed): {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
