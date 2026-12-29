"""``docs/demo-output.md`` must be the real, current output of the documented demos (P4, D5)."""

from __future__ import annotations

import re

from demo_output import PAGE, render


def _blocks(text: str) -> dict[str, str]:
    return dict(re.findall(r"```text\n\$ (\S+)[^\n]*\n(.*?)\n```", text, re.S))


def test_demo_output_page_matches_a_fresh_run_exactly():
    # Byte-for-byte, with no normalization: regenerate with `python scripts/demo_output.py --write`.
    assert PAGE.read_bytes().decode("utf-8") == render()


def test_page_keeps_the_safety_relevant_output(tmp_path):
    blocks = _blocks(PAGE.read_bytes().decode("utf-8"))
    assert set(blocks) == {"guardrail", "deskflow"}
    for output in blocks.values():
        assert output.startswith("MODE: MOCK")
        assert "Audit log VALID" in output
        assert "UNEXPECTED" not in output
    desk = blocks["deskflow"]
    for fragment in ("AUTO OUTCOME_UNKNOWN", "reconciled from the gateway report",
                     "SUPERSEDED; fresh review", "0 new side effect(s)",
                     "refused (IdempotencyConflict)", "outcome unknown (unresolved): 0"):
        assert fragment in desk
    guard = blocks["guardrail"]
    assert "REJECT" in guard and "ESCALATE" in guard and "PROCEED" in guard


def test_generation_uses_fresh_directories_and_leaves_history_alone(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "runs").mkdir()
    marker = tmp_path / "runs" / "history.txt"
    marker.write_text("existing execution history", encoding="utf-8")
    render()
    assert sorted(p.name for p in tmp_path.rglob("*")) == ["history.txt", "runs"]
    assert marker.read_text(encoding="utf-8") == "existing execution history"
