"""Console output that cannot fail on characters the terminal's encoding lacks (P5-R2, FR-02).

On Windows, redirected or piped output often uses a legacy code page. Printing a valid name such
as ``山田`` then raises ``UnicodeEncodeError`` *after* the command has already done its work, so a
completed operation looked failed. ``safe_console`` keeps each stream's encoding and replaces only
the characters it cannot represent with backslash escapes, for presentation. Stored records keep
the exact text.
"""

from __future__ import annotations

import contextlib
import sys


def safe_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(OSError, ValueError):  # a closed or unusual stream
                reconfigure(errors="backslashreplace")


def incomplete_cause(exc: BaseException) -> BaseException | None:
    """The ``AuditIncompleteError`` in an exception's cause chain, if any."""
    from guardrail.escalation import AuditIncompleteError  # local import: no package cycle

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, AuditIncompleteError):
            return current
        seen.add(id(current))
        current = current.__cause__
    return None
