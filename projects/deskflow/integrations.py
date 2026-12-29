"""Mock downstream systems (payments, email, CRM) with business-level duplicate protection.

Guardrail prevents one *authorization* from running twice. That is not enough: a different AI
output, a new approval or a new ticket produces a different authorization (and idempotency key)
for what may be the *same business operation*. So the mock integrations keep their own,
independent operation ledger (``operations.json``):

* **Operation identity comes from trusted application data**, never from AI output hashes or
  authorization IDs: ``refund:<order_id>`` (deliberate simplification: one full refund per
  order), ``reply:<ticket_id>`` (one status reply per ticket), ``assign:<ticket_id>``.
* A completed operation requested again with the same payload returns the **original result**
  and performs no new side effect, whatever the idempotency key.
* The same idempotency key, or the same operation, with a **different payload** is refused
  (``IdempotencyConflict``) without any side effect.
* An operation that was started but never resolved (``STARTED``) blocks every new attempt until a
  person reconciles it (``OperationUnresolved``).
* The ledger survives restarts and re-runs. If it cannot be read or written reliably the
  integration fails closed (``LedgerUnavailable``) and the batch stops.

Side effects are simulated: they are records in the ledger's ``effects`` list, plus (for a
refund) the order's ``refunded`` flag in the business store. No money, email or CRM exists.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from guardrail.review import ActionRefused

from deskflow.domain import BusinessStore
from deskflow.storage import SharedStorageError, load_checked, save_checked

LEDGER_FORMAT = 1


class IdempotencyConflict(ActionRefused):
    """Same key or same operation with a materially different payload. Nothing was done."""


class OperationUnresolved(ActionRefused):
    """A previous attempt at this operation has no recorded outcome. Nothing was done."""


class LedgerUnavailable(ActionRefused):
    """The ledger could not be read or written *before* any side effect. Nothing was done.

    This is also a shared failure: the caller must stop the batch.
    """


class GatewayTimeout(Exception):
    """Simulated: the downstream call timed out. Whether it took effect is unknown."""


def payload_hash(payload: dict[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class OperationLedger:
    LABEL = "operation ledger"

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        if not self.path.exists():
            save_checked(self.path, self.LABEL, LEDGER_FORMAT,
                         {"operations": {}, "keys": {}, "effects": []})
        self.read()

    def read(self) -> dict[str, Any]:
        return load_checked(self.path, self.LABEL, LEDGER_FORMAT)

    def _write(self, data: dict[str, Any]) -> None:
        save_checked(self.path, self.LABEL, LEDGER_FORMAT, data)

    # ---------------------------------------------------------------- operation lifecycle
    def begin(self, op_id: str, key: str, payload: dict[str, Any]) -> str | None:
        """Start an operation. Returns the original result if it already completed."""
        try:
            data = self.read()
        except SharedStorageError as exc:
            raise LedgerUnavailable(str(exc)) from exc
        digest = payload_hash(payload)
        ops, keys = data["operations"], data["keys"]
        known = keys.get(key)
        if known is not None and (known != op_id or ops[known]["payload_sha256"] != digest):
            raise IdempotencyConflict(f"idempotency key reused for a different payload ({op_id})")
        op = ops.get(op_id)
        if op is not None:
            if op["payload_sha256"] != digest:
                raise IdempotencyConflict(f"{op_id} already exists with a different payload")
            if op["state"] == "COMPLETED":
                if key not in op["keys"]:
                    op["keys"].append(key)
                    keys[key] = op_id
                    self._write_or_refuse(data)
                return op["result"]
            if op["state"] == "STARTED":
                raise OperationUnresolved(f"{op_id} has an unresolved earlier attempt")
            op["keys"].append(key)  # FAILED earlier: a new attempt is allowed
        else:
            op = ops[op_id] = {"payload": payload, "payload_sha256": digest, "keys": [key],
                               "result": None, "note": ""}
        op["state"] = "STARTED"
        keys[key] = op_id
        self._write_or_refuse(data)
        return None

    def _write_or_refuse(self, data: dict[str, Any]) -> None:
        try:
            self._write(data)
        except SharedStorageError as exc:  # nothing has happened yet
            raise LedgerUnavailable(str(exc)) from exc

    def record_effect(self, op_id: str, summary: str) -> None:
        """The simulated side effect itself. A failure here leaves the outcome uncertain."""
        data = self.read()
        data["effects"].append({"seq": len(data["effects"]) + 1, "operation": op_id,
                                "effect": summary})
        self._write(data)

    def complete(self, op_id: str, result: str) -> None:
        data = self.read()
        op = data["operations"][op_id]
        op["state"], op["result"] = "COMPLETED", result
        self._write(data)

    def reconcile(self, op_id: str, outcome: str, evidence: str) -> str:
        """A person records what really happened to a STARTED operation.

        The gateway's own record (``effects``) is the authoritative evidence. A person's claim
        must agree with it: "succeeded" needs a recorded effect, and "failed" is refused when an
        effect *was* recorded, because a FAILED operation may be attempted again and that would
        duplicate a side effect that already happened. Nothing is ever reversed here. A refused
        claim changes nothing: the operation stays STARTED and keeps blocking new attempts.
        """
        data = self.read()
        op, effects = self._reconcile_checked(data, op_id, outcome)
        op["state"] = "COMPLETED" if outcome == "succeeded" else "FAILED"
        op["result"] = effects[-1]["effect"] if outcome == "succeeded" else None
        op["note"] = f"reconciled: {evidence}"
        self._write(data)
        return op["state"]

    def check_reconcile(self, op_id: str, outcome: str) -> None:
        """Raise ``ValueError`` if ``reconcile`` would refuse this claim. Writes nothing."""
        self._reconcile_checked(self.read(), op_id, outcome)

    @staticmethod
    def _reconcile_checked(data: dict, op_id: str, outcome: str) -> tuple[dict, list]:
        if outcome not in ("succeeded", "failed"):
            raise ValueError(f"unknown outcome {outcome!r}")
        op = data["operations"].get(op_id)
        if op is None or op["state"] != "STARTED":
            raise ValueError(f"{op_id} is not awaiting reconciliation")
        effects = [e for e in data["effects"] if e["operation"] == op_id]
        if outcome == "succeeded" and not effects:
            raise ValueError(f"{op_id} has no recorded side effect; it cannot have succeeded")
        if outcome == "failed" and effects:
            raise ValueError(f"the gateway recorded the side effect of {op_id}; it cannot be "
                             "marked failed (reconcile it as succeeded)")
        return op, effects

    # ---------------------------------------------------------------- queries
    def operation_for_key(self, key: str) -> str | None:
        return self.read()["keys"].get(key)

    def operation(self, op_id: str) -> dict[str, Any] | None:
        return self.read()["operations"].get(op_id)

    def effects(self, op_id: str | None = None) -> list[dict[str, Any]]:
        return [e for e in self.read()["effects"] if op_id is None or e["operation"] == op_id]


class MockServices:
    """Simulated payments gateway, email service and CRM. Nothing real is contacted."""

    def __init__(self, ledger: OperationLedger, store: BusinessStore) -> None:
        self.ledger, self.store = ledger, store

    def refund(self, key: str, order_id: str, customer_id: str, amount: str,
               currency: str) -> str:
        op_id = f"refund:{order_id}"
        payload = {"order_id": order_id, "customer_id": customer_id, "amount": amount,
                   "currency": currency}
        original = self.ledger.begin(op_id, key, payload)
        if original is not None:
            return f"already processed, no new refund: {original}"
        result = f"MOCK refund {amount} {currency} for {order_id}"
        self.ledger.record_effect(op_id, result)
        self.store.mark_refunded(order_id)
        if self.store.simulation(order_id) == "timeout_after_effect":
            raise GatewayTimeout("simulated gateway timeout after the refund was applied")
        self.ledger.complete(op_id, result)
        return result

    def send_reply(self, key: str, ticket_id: str, customer_id: str, order_id: str,
                   status: str, tracking: str | None, message: str) -> str:
        op_id = f"reply:{ticket_id}"
        payload = {"ticket_id": ticket_id, "customer_id": customer_id, "order_id": order_id,
                   "status": status, "tracking": tracking,
                   "message_sha256": hashlib.sha256(message.encode("utf-8")).hexdigest()}
        original = self.ledger.begin(op_id, key, payload)
        if original is not None:
            return f"already sent, not repeated: {original}"
        result = f"MOCK email to {customer_id}: {order_id} is {status}"
        self.ledger.record_effect(op_id, result)
        self.ledger.complete(op_id, result)
        return result

    def assign(self, key: str, ticket_id: str, customer_id: str, queue: str,
               priority: str) -> str:
        op_id = f"assign:{ticket_id}"
        payload = {"ticket_id": ticket_id, "customer_id": customer_id, "queue": queue,
                   "priority": priority}
        original = self.ledger.begin(op_id, key, payload)
        if original is not None:
            return f"already assigned, not repeated: {original}"
        result = f"MOCK CRM: {ticket_id} assigned to {queue} ({priority})"
        self.ledger.record_effect(op_id, result)
        self.ledger.complete(op_id, result)
        return result
