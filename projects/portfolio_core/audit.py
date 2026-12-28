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
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

GENESIS_HASH = "0" * 64
_HASH_PATTERN = r"^[0-9a-f]{64}$"


class AuditError(Exception):
    """The log cannot be written safely."""


class AuditIntegrityError(AuditError):
    """The existing log failed verification, so appending to it was refused."""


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

    with path.open("r", encoding="utf-8", newline="") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.endswith("\n"):
                errors.append(f"line {line_no}: incomplete final line (no newline)")
            stripped = line.strip()
            if not stripped:
                errors.append(f"line {line_no}: blank line")
                continue
            try:
                record = AuditRecord.model_validate(json.loads(stripped))
            except (json.JSONDecodeError, ValidationError) as exc:
                errors.append(f"line {line_no}: unreadable record ({type(exc).__name__})")
                break
            if record.seq != count:
                errors.append(f"line {line_no}: seq {record.seq} where {count} was expected")
            if record.prev_hash != prev:
                errors.append(f"line {line_no}: prev_hash does not match the previous record")
            if compute_hash(record.model_dump()) != record.hash:
                errors.append(f"line {line_no}: hash does not match record contents")
            prev = record.hash
            seen_hashes.add(record.hash)
            count += 1

    if expected_head is not None and expected_head not in seen_hashes:
        errors.append("expected head hash (anchor) is not present in the chain")

    return VerificationResult(not errors, count, prev, errors)


class AuditLog:
    """Append-only writer. Refuses to extend a log that fails verification."""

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

    @property
    def head_hash(self) -> str:
        return self._head

    @property
    def record_count(self) -> int:
        return self._seq

    def append(self, event: str, actor: str, data: dict[str, Any] | None = None) -> AuditRecord:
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
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(_canonical(record.model_dump()).decode("utf-8") + "\n")
            handle.flush()
            os.fsync(handle.fileno())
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
