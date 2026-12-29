"""The recruiter-facing CLI: demo, determinism, review commands and audit verification."""

from __future__ import annotations

from guardrail import cli


def run(argv):
    lines: list[str] = []
    code = cli.main(argv, out=lines.append)
    return code, "\n".join(lines)


def test_demo_runs_all_scenarios_in_mock_mode(tmp_path):
    code, text = run(["--workdir", str(tmp_path), "--fixed-clock", "demo", "--scripted-reviews"])
    assert code == 0
    assert text.startswith("MODE: MOCK")
    for ticket in ("T-1001", "T-1002", "T-1003", "T-1004", "T-1005", "T-1006", "T-1007"):
        assert f"[{ticket}]" in text
    assert "UNEXPECTED" not in text
    assert text.count("refused:") == 3
    assert "Audit log VALID" in text


def test_demo_summary_verdicts(tmp_path):
    _, text = run(["--workdir", str(tmp_path), "--fixed-clock", "demo", "--scripted-reviews"])
    summary = {line.split()[0]: line.split()[1:] for line in text.splitlines()
               if line.startswith("T-1") and len(line.split()) >= 6}
    assert summary["T-1001"][0] == "PROCEED" and summary["T-1001"][-1] == "yes"
    assert summary["T-1002"][0] == "PROCEED"
    assert summary["T-1003"][0] == "REJECT"
    assert summary["T-1004"][:3] == ["REJECT", "yes", "no"]  # valid data, unauthorized tool
    assert summary["T-1005"][0] == "ESCALATE"
    assert summary["T-1006"][-2:] == ["approved", "yes"]
    assert summary["T-1007"][-2:] == ["rejected", "no"]


def test_demo_is_byte_for_byte_deterministic(tmp_path):
    outputs = []
    for name in ("a", "b"):
        workdir = tmp_path / name
        _, text = run(["--workdir", str(workdir), "--fixed-clock", "demo", "--scripted-reviews"])
        outputs.append((text, (workdir / "audit.jsonl").read_bytes(),
                        (workdir / "escalations.json").read_bytes()))
    assert outputs[0] == outputs[1]


def test_demo_refuses_to_overwrite_without_reset(tmp_path, capsys):
    args = ["--workdir", str(tmp_path), "--fixed-clock", "demo"]
    assert run(args)[0] == 0
    assert run(args)[0] == 2
    assert run([*args, "--reset"])[0] == 0


def test_human_review_through_the_cli(tmp_path):
    base = ["--workdir", str(tmp_path), "--fixed-clock"]
    run([*base, "demo"])
    code, listing = run([*base, "review", "list"])
    assert code == 0 and listing.count("PENDING") == 3

    code, shown = run([*base, "review", "show", "ESC-0002"])
    assert '"subject": "T-1006"' in shown and '"state": "PENDING"' in shown

    assert run([*base, "review", "execute", "ESC-0002"])[0] == 1  # not approved yet
    code, text = run([*base, "review", "decide", "ESC-0002", "--decision", "approve",
                      "--reviewer", "Jane Reviewer", "--note", "return received"])
    assert code == 0 and "APPROVED" in text
    code, text = run([*base, "review", "execute", "ESC-0002"])
    assert code == 0 and text.startswith("EXECUTED: MOCK refund of 249.99")
    assert run([*base, "review", "execute", "ESC-0002"])[0] == 1  # never executed twice
    assert run([*base, "review", "decide", "ESC-0002", "--decision", "reject",
                "--reviewer", "Jane Reviewer"])[0] == 1  # duplicate decision refused
    assert run([*base, "review", "decide", "ESC-0001", "--decision", "approve",
                "--reviewer", "Jane Reviewer"])[0] == 1  # manual-handling cannot be approved

    code, verdicts = run([*base, "verdicts"])
    assert code == 0 and "permission" in verdicts and "input" in verdicts

    code, verify = run([*base, "audit", "verify"])
    assert code == 0 and verify.startswith("VALID")


def test_reconcile_through_the_cli(tmp_path):
    base = ["--workdir", str(tmp_path), "--fixed-clock"]
    run([*base, "demo"])
    args = ["--outcome", "succeeded", "--reviewer", "Ops Lead", "--evidence", "gateway R-1"]
    assert run([*base, "review", "reconcile", "ESC-0002", *args])[0] == 1  # PENDING: refused

    # Simulate a crash after EXECUTING was persisted, then reconcile from the CLI.
    from guardrail.escalation import EscalationQueue
    from portfolio_core.audit import AuditLog

    audit = AuditLog(tmp_path / "audit.jsonl")
    queue = EscalationQueue(tmp_path / "escalations.json", audit)
    queue.decide("ESC-0002", "approve", "Jane Reviewer")
    queue.begin_execution("ESC-0002", "ESC-0002:test")

    assert run([*base, "review", "execute", "ESC-0002"])[0] == 1  # never re-run
    code, text = run([*base, "review", "reconcile", "ESC-0002", *args])
    assert code == 0 and "EXECUTED" in text and "nothing was re-run" in text
    assert run([*base, "audit", "verify"])[0] == 0


def test_corrupted_queue_makes_cli_fail_closed(tmp_path, capsys):
    base = ["--workdir", str(tmp_path), "--fixed-clock"]
    run([*base, "demo"])
    (tmp_path / "escalations.json").write_text("{broken", encoding="utf-8")
    assert run([*base, "review", "list"])[0] == 1
    assert "failing closed" in capsys.readouterr().err


def test_live_mode_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("PORTFOLIO_LLM_MODE", "openai")
    assert run(["--workdir", str(tmp_path), "demo"])[0] == 2
