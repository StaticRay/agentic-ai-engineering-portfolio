"""Append-only JSONL audit log with SHA-256 hash chaining.

Each record stores the hash of the previous record, and its own hash covers all
of its fields. ``verify_log`` recomputes the chain to detect accidental
corruption and casual edits.

Threat model (see docs/audit-log.md):

* DETECTED: a modified field, a deleted or reordered or inserted record in the
  middle of the log, a malformed line, and a broken sequence number.
* DETECTED ONLY WITH AN ANCHOR: truncation of the newest records, or a complete
  rewrite with recomputed hashes. Pass ``expected_head`` (a head hash recorded
  somewhere the log writer cannot modify) to catch these.
* NOT DETECTED: anyone with write access can delete the file or rebuild a
  valid-looking chain. There is no secret key and no signature. The log is
  tamper-EVIDENT under the conditions above. It is NOT tamper-proof.

The log assumes a single writer process. It does not lock the file.

Failed writes (P5-R2, FR-04): the writer's sequence number and head hash advance only after a
record has been written and flushed to the file system. If opening the file fails, nothing was
written and the writer stays usable. If a failure happens after the file was opened (while
writing, flushing or syncing), it is uncertain whether the record reached the file, so the writer
becomes **unusable** and refuses further appends. Recovery is to open a new ``AuditLog`` on the
path, which verifies the chain again: a complete last record is kept and the chain continues; a
partial last line fails verification and needs manual repair. Durability beyond ``fsync`` (for
example of the directory entry, or of storage hardware caches) is not claimed.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

GENESIS_HASH = "0" * 64
_HASH_PATTERN = r"^[0-9a-f]{64}$"


class AuditError(Exception):
    """The log cannot be written safely."""


class AuditIntegrityError(AuditError):
    """The existing log failed verification, so appending to it was refused."""


class AuditWriterUnusableError(AuditError):
    """An earlier write may have been partial; reopen the log to verify it before writing."""


class AuditRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int = Field(ge=0)
    ts: str
    event: str = Field(min_length=1, max_length=100)
    actor: str = Field(min_length=1, max_length=100)
    data: dict[str, Any]
    prev_hash: str = Field(pattern=_HASH_PATTERN)
    hash: str = Field(pattern=_HASH_PATTERN)


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def compute_hash(body: dict[str, Any]) -> str:
    """SHA-256 over the canonical JSON of every field except ``hash``."""
    return hashlib.sha256(_canonical({k: v for k, v in body.items() if k != "hash"})).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class VerificationResult:
    ok: bool
    records: int
    head_hash: str
    errors: list[str] = field(default_factory=list)


def verify_log(path: str | Path, expected_head: str | None = None) -> VerificationResult:
    """Recompute the hash chain of ``path``.

    ``expected_head`` is an externally recorded hash. It must appear in the
    chain. That catches truncation past the anchor and rewrites before it.
    """
    path = Path(path)
    errors: list[str] = []
    prev = GENESIS_HASH
    seen_hashes: set[str] = set()
    count = 0

    if not path.exists():
        return VerificationResult(False, 0, GENESIS_HASH, [f"log not found: {path.name}"])

    # Decode the whole log first (P5-R3, NF-5): invalid UTF-8 is a verification failure, reported
    # by position only, never a traceback and never the offending bytes. The log is not changed.
    data = path.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        line_no = data.count(b"\n", 0, exc.start) + 1
        return VerificationResult(False, 0, GENESIS_HASH, [
            f"line {line_no}: not valid UTF-8 (byte offset {exc.start}); the log is unreadable"])

    with io.StringIO(text, newline="") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.endswith("\n"):
                errors.append(f"line {line_no}: incomplete final line (no newline)")
            stripped = line.strip()
            if not stripped:
                errors.append(f"line {line_no}: blank line")
                continue
            try:
                record = AuditRecord.model_validate(json.loads(stripped))
                digest = compute_hash(record.model_dump())
            except (ValueError, RecursionError) as exc:
                # P5-R4, NF-9. ValueError covers JSON and schema errors, an integer beyond
                # Python's digit limit and an unpaired surrogate; RecursionError is extreme
                # nesting. Reported by type and position only, never by content.
                errors.append(f"line {line_no}: unreadable record ({type(exc).__name__})")
                break
            if record.seq != count:
                errors.append(f"line {line_no}: seq {record.seq} where {count} was expected")
            if record.prev_hash != prev:
                errors.append(f"line {line_no}: prev_hash does not match the previous record")
            if digest != record.hash:
                errors.append(f"line {line_no}: hash does not match record contents")
            prev = record.hash
            seen_hashes.add(record.hash)
            count += 1

    if expected_head is not None and expected_head not in seen_hashes:
        errors.append("expected head hash (anchor) is not present in the chain")

    return VerificationResult(not errors, count, prev, errors)


def verified_records(path: str | Path) -> list[AuditRecord]:
    """Every record of a log that verifies; raise ``AuditIntegrityError`` if it does not.

    A missing log has no records. Used to look up the audit evidence that must exist before an
    authorization may execute (P5-R2, FR-01).
    """
    path = Path(path)
    if not path.exists():
        return []
    result = verify_log(path)
    if not result.ok:
        raise AuditIntegrityError(f"{path.name} fails verification: " + "; ".join(result.errors))
    with path.open("r", encoding="utf-8", newline="") as handle:
        return [AuditRecord.model_validate(json.loads(line)) for line in handle if line.strip()]


class AuditLog:
    """Append-only writer. Refuses to open a log that fails verification, and refuses further
    appends after a write whose outcome is uncertain (see the module docstring)."""

    def __init__(self, path: str | Path, clock: Callable[[], datetime] = _utc_now) -> None:
        self.path = Path(path)
        self._clock = clock
        if self.path.exists():
            result = verify_log(self.path)
            if not result.ok:
                raise AuditIntegrityError(
                    f"refusing to append to {self.path.name}: " + "; ".join(result.errors)
                )
            self._seq = result.records
            self._head = result.head_hash
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._seq = 0
            self._head = GENESIS_HASH
        self._unusable: str | None = None

    @property
    def head_hash(self) -> str:
        return self._head

    @property
    def record_count(self) -> int:
        return self._seq

    @property
    def usable(self) -> bool:
        return self._unusable is None

    def append(self, event: str, actor: str, data: dict[str, Any] | None = None) -> AuditRecord:
        if self._unusable is not None:
            raise AuditWriterUnusableError(
                f"audit writer unusable after a failed write ({self._unusable}); reopen "
                f"{self.path.name} to verify it")
        try:
            # Round-trip so stored data is exactly what verification will hash.
            clean = json.loads(json.dumps(data or {}, ensure_ascii=False, allow_nan=False))
        except (TypeError, ValueError) as exc:
            raise AuditError(f"audit data is not JSON-serialisable: {exc}") from exc
        ts = self._clock()
        if ts.tzinfo is None:
            raise AuditError("audit clock must return timezone-aware datetimes")
        body = {
            "seq": self._seq,
            "ts": ts.astimezone(UTC).isoformat(),
            "event": event,
            "actor": actor,
            "data": clean,
            "prev_hash": self._head,
        }
        body["hash"] = compute_hash(body)
        record = AuditRecord.model_validate(body)
        line = _canonical(record.model_dump()).decode("utf-8") + "\n"
        handle = self.path.open("a", encoding="utf-8", newline="\n")  # fails: nothing written
        try:
            with handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException as exc:
            # The record may or may not be in the file. Never continue from a guessed state.
            self._unusable = type(exc).__name__
            raise
        self._seq += 1
        self._head = record.hash
        return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="portfolio-audit", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    verify = sub.add_parser("verify", help="verify a log's hash chain")
    verify.add_argument("path")
    verify.add_argument("--expected-head", help="externally recorded head hash (anchor)")
    args = parser.parse_args(argv)

    result = verify_log(args.path, expected_head=args.expected_head)
    status = "VALID" if result.ok else "INVALID"
    print(f"{status}: {result.records} record(s), head {result.head_hash}")
    for error in result.errors:
        print(f"  - {error}")
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
