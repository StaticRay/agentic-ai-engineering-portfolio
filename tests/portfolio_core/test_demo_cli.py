from __future__ import annotations

from portfolio_core import demo
from portfolio_core.audit import verify_log


def run(tmp_path, name):
    lines: list[str] = []
    audit = tmp_path / name
    code = demo.run_demo(audit, clock=lambda: demo.FIXED_TIME, out=lines.append)
    return code, lines, audit


def test_demo_runs_offline_and_labels_mock_mode(tmp_path):
    code, lines, audit = run(tmp_path, "audit.jsonl")
    assert code == 0
    assert lines[0].startswith("MODE: MOCK")
    assert verify_log(audit).records == 4  # start, two LLM calls, finish


def test_demo_output_is_deterministic_with_fixed_clock(tmp_path):
    _, lines_a, audit_a = run(tmp_path, "a.jsonl")
    _, lines_b, audit_b = run(tmp_path, "b.jsonl")
    assert audit_a.read_bytes() == audit_b.read_bytes()
    assert lines_a[:-2] == lines_b[:-2]  # the last two lines name different files/hashes
    assert lines_a[-1] == lines_b[-1]  # same head hash


def test_main_fails_closed_on_live_mode(monkeypatch, capsys):
    monkeypatch.setenv("PORTFOLIO_LLM_MODE", "anthropic")
    assert demo.main([]) == 2
    assert "not implemented" in capsys.readouterr().err


def test_main_fails_closed_on_tampered_log(tmp_path, capsys):
    audit = tmp_path / "audit.jsonl"
    assert demo.main(["--audit-file", str(audit), "--fixed-clock"]) == 0
    audit.write_text(audit.read_text(encoding="utf-8").replace("demo", "dem0", 1), encoding="utf-8")
    assert demo.main(["--audit-file", str(audit), "--fixed-clock"]) == 1
    assert "refusing to append" in capsys.readouterr().err
