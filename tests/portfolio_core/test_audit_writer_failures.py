"""P5-R2: audit writer failure handling (FR-04) and the isolated sequence-number check (FR-05).

The writer advances its sequence number and head hash only after a confirmed write. After a
failure that may have left bytes in the file it refuses further appends: the caller must reopen,
which verifies the file. No write is retried.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from portfolio_core.audit import (
    GENESIS_HASH,
    AuditIntegrityError,
    AuditLog,
    AuditWriterUnusableError,
    _canonical,
    compute_hash,
    verify_log,
)


def clock():
    return datetime(2026, 1, 1, tzinfo=UTC)


def three(path):
    log = AuditLog(path, clock)
    for n in range(3):
        log.append("demo.event", "tester", {"n": n})
    return log


class _PartialHandle:
    """Writes the first half of the line, then fails: a record torn in the middle."""

    def __init__(self, real):
        self._real = real

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._real.close()
        return False

    def write(self, text):
        self._real.write(text[: len(text) // 2])
        self._real.flush()
        raise OSError("injected failure during the write")


def patch_open(monkeypatch, target, factory):
    original = Path.open

    def opener(self, *args, **kwargs):
        if self == target and args and args[0] == "a":
            return factory(original(self, *args, **kwargs))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", opener)


# ------------------------------------------------------------------ failure before any bytes
def test_failure_before_any_bytes_leaves_the_writer_usable(tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    log = three(path)
    before = path.read_bytes()

    def refuse(real):
        real.close()
        raise PermissionError("injected open failure")

    patch_open(monkeypatch, path, refuse)
    with pytest.raises(PermissionError):
        log.append("demo.event", "tester", {"n": 3})
    monkeypatch.undo()
    assert path.read_bytes() == before and log.usable and log.record_count == 3
    record = log.append("demo.event", "tester", {"n": 3})
    assert record.seq == 3 and verify_log(path).ok


# ------------------------------------------------------------------ failure during the write
def test_failure_during_the_write_makes_the_writer_unusable(tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    log = three(path)
    head, count = log.head_hash, log.record_count
    patch_open(monkeypatch, path, _PartialHandle)
    with pytest.raises(OSError, match="during the write"):
        log.append("demo.event", "tester", {"n": 3})
    monkeypatch.undo()
    assert not log.usable
    assert (log.head_hash, log.record_count) == (head, count)  # state never guessed
    size = path.stat().st_size
    with pytest.raises(AuditWriterUnusableError, match="reopen"):
        log.append("demo.event", "tester", {"n": 4})  # reuse of the object is refused
    assert path.stat().st_size == size  # and writes nothing

    result = verify_log(path)  # the partial record is detected
    assert not result.ok and any("line 4" in e for e in result.errors)
    with pytest.raises(AuditIntegrityError):
        AuditLog(path, clock)


def test_supported_recovery_after_a_torn_record(tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    three(path)
    good = path.read_bytes()
    log = AuditLog(path, clock)
    patch_open(monkeypatch, path, _PartialHandle)
    with pytest.raises(OSError):
        log.append("demo.event", "tester", {"n": 3})
    monkeypatch.undo()
    # Manual repair, as documented: remove the incomplete final line, then reopen.
    raw = path.read_bytes()
    assert raw.startswith(good) and raw != good
    path.write_bytes(raw[: raw.rfind(b"\n") + 1])
    reopened = AuditLog(path, clock)
    assert reopened.record_count == 3
    assert reopened.append("demo.event", "tester", {"n": 3}).seq == 3
    assert verify_log(path).ok


# ------------------------------------------------------------------ failure after the bytes
def test_failure_after_the_record_may_be_written_never_reuses_seq(tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    log = three(path)

    def fsync(fd):
        raise OSError("injected fsync failure")

    monkeypatch.setattr(os, "fsync", fsync)
    with pytest.raises(OSError, match="fsync"):
        log.append("demo.event", "tester", {"n": 3})
    monkeypatch.undo()
    assert not log.usable and log.record_count == 3
    with pytest.raises(AuditWriterUnusableError):
        log.append("demo.event", "tester", {"n": 4})

    reopened = AuditLog(path, clock)  # reopen and verify: the record did reach the file
    assert reopened.record_count == 4
    record = reopened.append("demo.event", "tester", {"n": 4})
    assert record.seq == 4
    lines = path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["seq"] for line in lines] == [0, 1, 2, 3, 4]
    assert verify_log(path).ok


def test_corrupted_record_is_detected_on_reopen(tmp_path):
    path = tmp_path / "audit.jsonl"
    three(path)
    path.write_bytes(path.read_bytes().replace(b'"n":1', b'"n":7', 1))
    result = verify_log(path)
    assert not result.ok and result.errors == ["line 2: hash does not match record contents"]
    with pytest.raises(AuditIntegrityError):
        AuditLog(path, clock)


# ------------------------------------------------------------------ FR-05: seq alone
def _chain(seqs):
    """Records whose hashes and prev_hash links are all valid: only the seq values vary."""
    prev, lines = GENESIS_HASH, []
    for n, seq in enumerate(seqs):
        body = {"seq": seq, "ts": "2026-01-01T00:00:00+00:00", "event": "demo.event",
                "actor": "tester", "data": {"n": n}, "prev_hash": prev}
        body["hash"] = compute_hash(body)
        lines.append(_canonical(body).decode("utf-8") + "\n")
        prev = body["hash"]
    return "".join(lines)


@pytest.mark.parametrize(("seqs", "error"), [
    ([0, 1, 3], "line 3: seq 3 where 2 was expected"),
    ([0, 1, 1], "line 3: seq 1 where 2 was expected"),
    ([1, 2, 3], None),
])
def test_valid_hashes_and_links_with_a_bad_seq_fail_verification(tmp_path, seqs, error):
    path = tmp_path / "audit.jsonl"
    path.write_text(_chain(seqs), encoding="utf-8", newline="\n")
    result = verify_log(path)
    assert not result.ok
    if error is not None:
        assert result.errors == [error]  # the seq check is the only one that fires
    else:
        assert result.errors == [f"line {n}: seq {n} where {n - 1} was expected"
                                 for n in (1, 2, 3)]
    with pytest.raises(AuditIntegrityError, match="seq"):
        AuditLog(path, clock)


def test_the_same_chain_with_correct_seq_verifies(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text(_chain([0, 1, 2]), encoding="utf-8", newline="\n")
    result = verify_log(path)
    assert result.ok and result.records == 3 and result.errors == []
    assert AuditLog(path, clock).append("demo.event", "tester").seq == 3
