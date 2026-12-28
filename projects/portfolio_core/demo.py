"""Foundation demo: two mock agents, an audit trail and chain verification.

Run with ``portfolio-demo`` or ``python -m portfolio_core.demo``.

This demo shows the shared plumbing only: the provider interface, the
deterministic mock and the audit log. It does not validate the agents' output.
That is Project B (guardrail), which is planned for milestone P2.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

from portfolio_core.audit import AuditError, AuditLog, verify_log
from portfolio_core.config import ConfigError, load_settings
from portfolio_core.llm import LLMRequest, MockLLMClient, ProviderError

SYNTHETIC_TICKET = (
    "Hello, my order A-1001 arrived today but the lid of the storage box is cracked. "
    "Could you send a replacement? Thanks, Sam (fictional customer)"
)

FIXED_TIME = datetime(2026, 1, 1, tzinfo=UTC)


def default_fixture() -> Path:
    return Path(str(resources.files("portfolio_core") / "fixtures" / "foundation-demo.json"))


def run_demo(
    audit_path: Path,
    fixture_path: Path | None = None,
    clock: Callable[[], datetime] | None = None,
    out: Callable[[str], None] = print,
) -> int:
    client = MockLLMClient.from_file(fixture_path or default_fixture())
    log = AuditLog(audit_path, clock=clock) if clock else AuditLog(audit_path)

    out("MODE: MOCK (scripted fixture responses; no LLM is called and no network is used)")
    out(f"Scenario: {client.scenario}")
    log.append("run_started", "demo", {"mode": client.mode, "scenario": client.scenario})

    steps = [
        ("summarizer", f"Summarise this support message as JSON:\n{SYNTHETIC_TICKET}"),
        ("reviewer", "Check that the summary is faithful to the message."),
    ]
    for agent, prompt in steps:
        request = LLMRequest(agent=agent, prompt=prompt)
        response = client.complete(request)
        log.append(
            "llm_call",
            agent,
            {
                "mode": response.mode,
                "model": response.model,
                "call_index": response.call_index,
                "prompt_sha256": response.prompt_sha256,
                "response_chars": len(response.text),
            },
        )
        out(f"[{agent}] {response.text}")

    log.append("run_finished", "demo", {"llm_calls": len(client.calls)})

    result = verify_log(audit_path)
    out(f"Audit log: {audit_path} ({result.records} records)")
    out(f"Chain verification: {'VALID' if result.ok else 'INVALID'}; head {result.head_hash}")
    return 0 if result.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="portfolio-demo", description=__doc__.splitlines()[0])
    parser.add_argument("--fixture", type=Path, help="fixture JSON (defaults to the bundled demo)")
    parser.add_argument("--audit-file", type=Path, help="audit log path (default: <audit dir>/...)")
    parser.add_argument(
        "--fixed-clock",
        action="store_true",
        help="stamp records with a fixed time so the output is byte-for-byte reproducible",
    )
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    audit_path = args.audit_file or settings.audit_dir / "foundation-demo-audit.jsonl"
    clock = (lambda: FIXED_TIME) if args.fixed_clock else None
    try:
        return run_demo(audit_path, args.fixture, clock)
    except (ProviderError, AuditError) as exc:
        print(f"Error (failing closed): {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
