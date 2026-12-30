"""P5-R3 (NF-5): an audit log holding invalid UTF-8 is INVALID, never a traceback.

Verification reports the position only (never the bytes), every reader fails closed through it, and
the log is left exactly as found: it is not repaired, truncated or deleted.
"""

from __future__ import annotations

import pytest
from deskflow import cli as deskflow_cli
from guardrail import cli as guardrail_cli
from portfolio_core import audit as audit_module
from portfolio_core.audit import AuditIntegrityError, AuditLog, verified_records, verify_log

MARKER = "SYNTHETIC_" + "audit-marker-7731"


def damaged_log(path):
    log = AuditLog(path)
    log.append("demo.event", "tester", {"note": MARKER})
    log.append("demo.event", "tester", {"note": "second"})
    data = path.read_bytes()
    # Replace the first byte of the marker in record 2's neighbourhood with an invalid sequence.
    index = data.index(b"second")
    damaged = data[:index] + b"\xff\xfe" + data[index + 2:]
    path.write_bytes(damaged)
    return damaged


def test_verify_reports_invalid_utf8_by_position_only(tmp_path):
    path = tmp_path / "audit.jsonl"
    damaged = damaged_log(path)
    result = verify_log(path)
    assert not result.ok and result.records == 0
    assert len(result.errors) == 1 and result.errors[0].startswith("line 2: not valid UTF-8")
    assert MARKER not in result.errors[0] and "second" not in result.errors[0]
    assert path.read_bytes() == damaged  # never repaired or truncated


def test_every_reader_fails_closed(tmp_path):
    path = tmp_path / "audit.jsonl"
    damaged = damaged_log(path)
    with pytest.raises(AuditIntegrityError, match="not valid UTF-8"):
        AuditLog(path)
    with pytest.raises(AuditIntegrityError, match="not valid UTF-8"):
        verified_records(path)
    assert path.read_bytes() == damaged


@pytest.mark.parametrize("main", [guardrail_cli.main, deskflow_cli.main],
                         ids=["guardrail", "deskflow"])
def test_cli_verify_and_execute_report_invalid_with_nonzero_exit(tmp_path, capsys, main):
    base = ["--workdir", str(tmp_path), "--fixed-clock"]
    assert main([*base, "demo"], out=lambda _line: None) == 0
    path = tmp_path / "audit.jsonl"
    data = path.read_bytes()
    damaged = data[:-40] + b"\xc3\x28" + data[-38:]  # an invalid two-byte sequence
    path.write_bytes(damaged)
    lines: list[str] = []
    capsys.readouterr()
    assert main([*base, "audit", "verify"], out=lines.append) == 1
    assert lines[0].startswith("INVALID: 0 record(s)") and "not valid UTF-8" in lines[1]
    code = main([*base, "review", "list"], out=lines.append)
    err = capsys.readouterr().err
    assert code == 1 and err.startswith("Refused (failing closed)")
    assert "Traceback" not in err and "not valid UTF-8" in err
    assert path.read_bytes() == damaged


def test_audit_module_cli_verify(tmp_path, capsys):
    path = tmp_path / "audit.jsonl"
    damaged_log(path)
    assert audit_module.main(["verify", str(path)]) == 1
    out = capsys.readouterr().out
    assert "not valid UTF-8" in out and MARKER not in out
