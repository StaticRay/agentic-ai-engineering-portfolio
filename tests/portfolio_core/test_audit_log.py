from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from portfolio_core.audit import (
    GENESIS_HASH,
    AuditError,
    AuditIntegrityError,
    AuditLog,
    AuditRecord,
    compute_hash,
    main,
    verify_log,
)


def ticking_clock():
    current = datetime(2026, 1, 1, tzinfo=UTC)

    def clock():
        nonlocal current
        current += timedelta(seconds=1)
        return current

    return clock


@pytest.fixture
def log_path(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl", clock=ticking_clock())
    log.append("run_started", "test", {"mode": "mock"})
    log.append("llm_call", "planner", {"call_index": 0})
    log.append("run_finished", "test", {"ok": True})
    return tmp_path / "audit.jsonl"


def read_lines(path):
    return path.read_text(encoding="utf-8").splitlines(keepends=True)


def write_lines(path, lines):
    path.write_text("".join(lines), encoding="utf-8", newline="")


def test_untouched_log_verifies(log_path):
    result = verify_log(log_path)
    assert result.ok, result.errors
    assert result.records == 3
    assert result.head_hash != GENESIS_HASH


def test_records_chain_to_previous_hash(log_path):
    records = [json.loads(line) for line in read_lines(log_path)]
    assert records[0]["prev_hash"] == GENESIS_HASH
    assert records[1]["prev_hash"] == records[0]["hash"]
    assert [r["seq"] for r in records] == [0, 1, 2]


def test_reopening_continues_the_chain(log_path):
    head = verify_log(log_path).head_hash
    log = AuditLog(log_path, clock=ticking_clock())
    record = log.append("extra", "test")
    assert record.seq == 3 and record.prev_hash == head
    assert verify_log(log_path).ok


def test_modified_field_is_detected(log_path):
    lines = read_lines(log_path)
    lines[1] = lines[1].replace('"call_index":0', '"call_index":7')
    write_lines(log_path, lines)
    result = verify_log(log_path)
    assert not result.ok
    assert any("hash does not match" in e for e in result.errors)


def test_middle_record_rewritten_with_a_valid_own_hash_is_detected(tmp_path):
    """P5-R1 (QA-02): the link check alone catches this edit.

    The middle record is changed and its own ``hash`` recomputed, so it is internally
    consistent; only the next record's ``prev_hash`` no longer matches. This detects an edit by
    someone who can recompute one hash but does not rewrite the rest of the chain. Someone who
    rewrites every later record is not detected without an external anchor (see
    ``test_tail_truncation_needs_an_anchor`` and docs/limitations.md).
    """
    path = tmp_path / "chain.jsonl"
    log = AuditLog(path, clock=ticking_clock())
    for index in range(5):
        log.append("step", "test", {"index": index})
    assert verify_log(path).ok  # the unchanged chain passes

    lines = read_lines(path)
    middle = json.loads(lines[2])
    middle["data"]["index"] = 99
    middle["hash"] = compute_hash(AuditRecord.model_validate(middle).model_dump())
    lines[2] = json.dumps(middle, sort_keys=True, separators=(",", ":")) + "\n"
    write_lines(path, lines)

    result = verify_log(path)
    assert not result.ok
    assert result.errors == ["line 4: prev_hash does not match the previous record"]


def test_deleted_middle_record_is_detected(log_path):
    lines = read_lines(log_path)
    del lines[1]
    write_lines(log_path, lines)
    assert not verify_log(log_path).ok


def test_reordered_records_are_detected(log_path):
    lines = read_lines(log_path)
    lines[1], lines[2] = lines[2], lines[1]
    write_lines(log_path, lines)
    assert not verify_log(log_path).ok


def test_malformed_line_is_detected(log_path):
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("not json\n")
    assert not verify_log(log_path).ok


def test_tail_truncation_needs_an_anchor(log_path):
    """Documented limitation: dropping the newest record is invisible without an anchor."""
    anchor = verify_log(log_path).head_hash
    write_lines(log_path, read_lines(log_path)[:-1])

    assert verify_log(log_path).ok  # undetectable by the chain alone
    assert not verify_log(log_path, expected_head=anchor).ok


def test_appending_to_a_broken_log_is_refused(log_path):
    lines = read_lines(log_path)
    write_lines(log_path, [lines[0], lines[2]])
    with pytest.raises(AuditIntegrityError):
        AuditLog(log_path)


def test_non_serialisable_data_is_rejected(tmp_path):
    log = AuditLog(tmp_path / "a.jsonl", clock=ticking_clock())
    with pytest.raises(AuditError):
        log.append("bad", "test", {"value": object()})
    with pytest.raises(AuditError):
        log.append("bad", "test", {"value": float("nan")})
    assert log.record_count == 0


def test_naive_clock_is_rejected(tmp_path):
    log = AuditLog(tmp_path / "a.jsonl", clock=lambda: datetime(2026, 1, 1))
    with pytest.raises(AuditError):
        log.append("event", "test")


def test_verify_cli(log_path, capsys):
    assert main(["verify", str(log_path)]) == 0
    assert "VALID: 3 record(s)" in capsys.readouterr().out
    assert main(["verify", str(log_path), "--expected-head", "f" * 64]) == 1
