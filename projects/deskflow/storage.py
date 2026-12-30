"""Small persistent JSON files with corruption detection, shared by DeskFlow's mock systems.

Writes go through a temp file, fsync and ``os.replace``. Each file carries a SHA-256 over its
content. As with Guardrail's queue, the checksum detects corruption; it does not stop someone
who can edit the file and recompute it. Any read or write problem raises
``SharedStorageError``: these files are shared by every ticket, so callers must stop.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any


class SharedStorageError(Exception):
    """A shared DeskFlow data file could not be read or written reliably. Stop processing."""


def _digest(data: Any) -> str:
    blob = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def load_checked(path: Path, label: str, version: int) -> dict[str, Any]:
    try:
        envelope = json.loads(path.read_text(encoding="utf-8"))
        if envelope.get("format") != version:
            raise SharedStorageError(f"{label}: unknown format")
        data = envelope["data"]
        if _digest(data) != envelope["sha256"]:
            raise SharedStorageError(f"{label}: checksum mismatch (file modified or damaged)")
    except SharedStorageError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise SharedStorageError(f"{label}: unreadable ({type(exc).__name__})") from exc
    if not isinstance(data, dict):
        raise SharedStorageError(f"{label}: unexpected content")
    return data


def save_checked(path: Path, label: str, version: int, data: dict[str, Any]) -> None:
    envelope = {"format": version, "data": data, "sha256": _digest(data)}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(envelope, handle, indent=2, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        raise SharedStorageError(f"{label}: write failed ({type(exc).__name__})") from exc
