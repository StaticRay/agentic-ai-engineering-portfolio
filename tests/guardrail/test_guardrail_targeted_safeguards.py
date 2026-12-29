"""P5-R1 (QA-07): a direct test for the queue's per-item stored-output hash check.

Other layers (the approval binding) also catch a changed stored output at execution time, so
removing this load-time check used to go unnoticed by the suite. This test isolates it: the item
text is changed and the file-level envelope hash recomputed, but the item's own ``raw_sha256``
is left alone. Loading the queue must refuse the file.
"""

from __future__ import annotations

import json

import pytest
from guardrail.escalation import EscalationQueue, QueueCorruptedError, _items_hash
from guardrail_helpers import escalate
from portfolio_core.audit import AuditLog


def test_changed_stored_output_with_stale_item_hash_is_refused_on_load(guard, queue, audit):
    item_id = escalate(guard)
    envelope = json.loads(queue.path.read_text(encoding="utf-8"))
    item = envelope["items"][0]
    assert item["id"] == item_id
    item["raw_output"] = item["raw_output"].replace("249.99", "199.99")
    envelope["items_sha256"] = _items_hash(envelope["items"])  # the envelope is consistent
    queue.path.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(QueueCorruptedError, match=f"{item_id}: stored output does not match"):
        EscalationQueue(queue.path, AuditLog(audit.path))


def test_unchanged_queue_file_still_loads(guard, queue, audit):
    item_id = escalate(guard)
    assert EscalationQueue(queue.path, AuditLog(audit.path)).get(item_id).raw_output
