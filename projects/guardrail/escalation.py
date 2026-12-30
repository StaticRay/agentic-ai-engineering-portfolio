"""File-based human escalation queue with an explicit execution lifecycle.

There are two kinds of escalation:

* ``review_decision``: the AI output passed every hard check, but a risk check asked for a
  human. The item stores the output and a **binding** (see below). The reviewer may approve
  or reject it. Approval does not execute anything; ``guardrail.review.execute_approved`` does that.
* ``manual_handling``: suspicious input. No AI output is approvable. The reviewer can only mark it
  RESOLVED, meaning it was handled outside the AI workflow.

* ``auto_execution`` (P3, G1): an output that PROCEEDed and that application policy allows to act
  on automatically. No human is involved. The item exists so that automatic actions get the same
  protection as approved ones: a binding, EXECUTING persisted first, a stable idempotency key and
  reconciliation of uncertain outcomes. IDs are ``AUTO-nnnn``; review items stay ``ESC-nnnn``.

Invalid AI outputs (REJECT) are never queued, because there is nothing a human may approve.

State transitions (anything not listed is refused with ``DecisionError``):

    review_decision
      PENDING         -> APPROVED | REJECTED          (human decision)
      APPROVED        -> EXECUTING                    (persisted BEFORE the action runs)
      APPROVED        -> SUPERSEDED                   (binding changed; new review created)
      APPROVED        -> BLOCKED                      (hard validation/permission failure)
      EXECUTING       -> EXECUTED                     (action returned; outcome persisted)
      EXECUTING       -> OUTCOME_UNKNOWN              (action raised; result uncertain)
      EXECUTING       -> EXECUTED | EXECUTION_FAILED  (reconciliation after interruption)
      OUTCOME_UNKNOWN -> EXECUTED | EXECUTION_FAILED  (human reconciliation)
    manual_handling
      PENDING         -> RESOLVED
    auto_execution
      AUTHORIZED      -> EXECUTING | SUPERSEDED | BLOCKED
      EXECUTING, OUTCOME_UNKNOWN: as for review_decision

EXECUTING -> EXECUTION_FAILED directly means the action reported a *definitive* refusal
(``ActionRefused``): nothing happened downstream.

Only APPROVED items can start execution. An item left in EXECUTING after a crash, or in
OUTCOME_UNKNOWN, is never retried automatically. A person must reconcile it using
evidence from the downstream system. Reconciliation records a fact; it never runs the action.

**Approval binding.** Each review item stores a ``binding`` and its SHA-256: the agent, request
hash, output hash, contract identity, policy identity, business-context view and risk
reasons shown to the reviewer. A decision records the binding hash it approved.

**Authorization evidence (P5-R2, FR-01).** A decision, an automatic authorization and a
reconciliation are each recorded in three steps:

1. an *intent* audit record (``escalation.decision_requested``,
   ``execution.authorization_requested``, ``execution.reconcile_requested``) carrying the
   transition id and the SHA-256 of the transition's **evidence**: item id, kind, transition id,
   decision type, reviewer or ``automatic``, timestamp, binding hash (which covers the reviewed
   output's hash), and the contract and policy identity from the binding. If this write fails,
   nothing is changed;
2. the queue file is saved with the new state;
3. a *completion* audit record (``escalation.decided``, ``execution.authorized``,
   ``execution.reconciled``) carrying the same transition id and evidence hash. If this write
   fails, the state is saved but the transition is **incomplete**: ``AuditIncompleteError`` says
   so, and it is never reported as refused or as successful.

An intent alone never authorizes anything. An APPROVED or AUTHORIZED item may execute only if
its stored evidence is affirmative (a human ``approve`` decision bound to its own PENDING ->
APPROVED transition, or the automatic policy authorization; P5-R3, NF-1) and the verified audit
log holds that evidence's intent and completion records, whose evidence hash equals the hash
recomputed from the item as it is stored now (``require_authorization_evidence``). A rejection's
records never authorize execution, whatever the stored state says. A missing, mismatched or
foreign record, or a log that fails verification, refuses execution. ``recover`` lets a named
person complete an incomplete transition, and only when the matching intent record exists.

**Validity (P5-R4, NF-7).** Evidence that a *yes* was given does not show that it still holds, and
the queue's ``state`` cannot show it either: an edit or an older copy of the file resets it. So
``require_current_authorization`` also reads what the same log says about the item: a record that
its action started or finished, that it was superseded or blocked, a different decision, a
replacement the queue does not hold, or a different subject all refuse execution. This works only
for what reached the log. Someone who can also roll back or rewrite the log is not detected.

**Complete evidence (P5-R5, NF-16 / NF-17).** Creation, decision and authorization records all name
the item's subject, output, binding and the item it replaces, and ``recover`` writes the same
completion record as the normal path (``completion_data``), except for a subject or link that no
earlier record names: that stays unknown (P5-R6, NF-22). A supersession first records
``escalation.supersede_requested`` for the old item. From then on that item can only be superseded
or blocked, so a lost record of the replacement cannot bring it back. Where an older record lacks
these fields, the gate refuses if it cannot rule out a replacement or an earlier use.

Items written before format 4 carry no transition id; their pending items can be decided
normally, but an APPROVED or AUTHORIZED legacy item is refused, never grandfathered.

**Persistence.**
* The queue is one JSON file, written via a temp file, fsync and ``os.replace``.
* The file stores a SHA-256 over its items, and each item's output and binding are hashed too.
  These hashes detect **corruption** (a truncated, edited or damaged file). They do **not** protect
  against a malicious writer, who can simply recompute them.
* Any mismatch raises ``QueueCorruptedError``, and every operation fails closed.
* Not provided: reviewer authentication, file locking or multi-process safety, distributed
  transactions, exactly-once execution, encryption or retention management. The file holds
  the full AI output and business context, which in real use could include personal data.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Set
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from portfolio_core.audit import AuditError, AuditLog, AuditRecord, verified_records
from pydantic import BaseModel, ConfigDict, Field

from guardrail.fingerprint import plain, sha256_of

FORMAT_VERSION = 4
# Format 2 (P2) and 3 (P3) files load unchanged: format 3 added a kind, a state and optional
# fields; format 4 (P5-R2) adds optional transition ids. Files written by this version cannot be
# read by earlier code (one-way upgrade).
READABLE_FORMATS = frozenset({2, 3, 4})
MAX_AUTO_SUPERSESSIONS = 3


class QueueError(Exception):
    pass


class QueueCorruptedError(QueueError):
    pass


class DecisionError(QueueError):
    """The operation is not allowed in the item's current state or kind."""


class AuthorizationEvidenceError(DecisionError):
    """The item's decision or authorization lacks matching, verified audit evidence."""


class AuditIncompleteError(AuditError):
    """The state change WAS saved, but its completion audit record could not be written."""


class State(StrEnum):
    PENDING = "PENDING"
    AUTHORIZED = "AUTHORIZED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    RESOLVED = "RESOLVED"
    SUPERSEDED = "SUPERSEDED"
    BLOCKED = "BLOCKED"
    EXECUTING = "EXECUTING"
    EXECUTED = "EXECUTED"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
    EXECUTION_FAILED = "EXECUTION_FAILED"


Kind = Literal["review_decision", "manual_handling", "auto_execution"]
Decision = Literal["approve", "reject", "resolve"]

TRANSITIONS: dict[str, dict[State, frozenset[State]]] = {
    "review_decision": {
        State.PENDING: frozenset({State.APPROVED, State.REJECTED}),
        State.APPROVED: frozenset({State.EXECUTING, State.SUPERSEDED, State.BLOCKED}),
        State.EXECUTING: frozenset({State.EXECUTED, State.OUTCOME_UNKNOWN,
                                    State.EXECUTION_FAILED}),
        State.OUTCOME_UNKNOWN: frozenset({State.EXECUTED, State.EXECUTION_FAILED}),
    },
    "manual_handling": {State.PENDING: frozenset({State.RESOLVED})},
    "auto_execution": {
        State.AUTHORIZED: frozenset({State.EXECUTING, State.SUPERSEDED, State.BLOCKED}),
        State.EXECUTING: frozenset({State.EXECUTED, State.OUTCOME_UNKNOWN,
                                    State.EXECUTION_FAILED}),
        State.OUTCOME_UNKNOWN: frozenset({State.EXECUTED, State.EXECUTION_FAILED}),
    },
}
_ID_PREFIX = {"review_decision": "ESC", "manual_handling": "ESC", "auto_execution": "AUTO"}
_DECISION_STATE = {"approve": State.APPROVED, "reject": State.REJECTED,
                   "resolve": State.RESOLVED}
RECONCILABLE = frozenset({State.EXECUTING, State.OUTCOME_UNKNOWN})

# Human input limits (P5-R1, QA-05 / QA-11). Checked before any state change, so invalid input is
# refused with DecisionError and never truncated. "human:" + 64 characters fits the audit actor.
MAX_REVIEWER_CHARS = 64
MAX_NOTE_CHARS = 1000
MAX_EVIDENCE_CHARS = 1000


def _valid_unicode(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def checked_reviewer(reviewer: Any) -> str:
    """The trimmed reviewer name, or DecisionError. Names are self-asserted, not authenticated."""
    name = reviewer.strip() if isinstance(reviewer, str) else ""
    if (not name or len(name) > MAX_REVIEWER_CHARS or not name.isprintable()
            or not _valid_unicode(name)):
        raise DecisionError(
            f"reviewer must be 1-{MAX_REVIEWER_CHARS} printable characters after trimming")
    return name


def checked_text(value: Any, label: str, limit: int, *, required: bool) -> str:
    """Validate free text from a person (note, evidence). Refused, never truncated."""
    if not isinstance(value, str) or not _valid_unicode(value):
        raise DecisionError(f"{label} must be valid text")
    if required and not value.strip():
        raise DecisionError(f"{label} is required")
    if len(value) > limit:
        raise DecisionError(f"{label} is longer than {limit} characters; it was not recorded")
    return value


def checked_reconciliation(reviewer: Any, evidence: Any) -> tuple[str, str]:
    """Validate a reconciliation's reviewer and evidence before anything changes."""
    if not (isinstance(reviewer, str) and reviewer.strip()
            and isinstance(evidence, str) and evidence.strip()):
        raise DecisionError("reconciliation requires a reviewer and evidence")
    return (checked_reviewer(reviewer),
            checked_text(evidence, "evidence", MAX_EVIDENCE_CHARS, required=True))


class HumanDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: Decision
    reviewer: str = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=1000)
    ts: str
    binding_sha256: str | None = None  # what exactly was approved or rejected
    transition_id: str | None = None  # format 4; None on items decided before P5-R2


class Authorization(BaseModel):
    """Automatic authorization: application policy, not a person, allowed this action."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    policy: Literal["automatic"] = "automatic"
    ts: str
    binding_sha256: str  # exactly what was authorized
    transition_id: str | None = None  # format 4; None on items authorized before P5-R2


class Transition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    from_state: State
    to_state: State
    ts: str
    actor: str
    note: str = ""
    transition_id: str | None = None  # set for decisions and reconciliations (format 4)


class EscalationItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^(ESC|AUTO)-\d{4,}$")
    kind: Kind
    state: State
    contract: str
    agent: str
    subject: str
    reasons: list[str]
    raw_output: str | None
    raw_sha256: str | None
    binding: dict[str, Any] | None = None
    binding_sha256: str | None = None
    created_ts: str
    decision: HumanDecision | None = None
    authorization: Authorization | None = None
    supersedes: str | None = None
    superseded_by: str | None = None
    execution_key: str | None = None
    outcome_note: str = ""
    history: list[Transition] = Field(default_factory=list)


def _items_hash(items: list[dict[str, Any]]) -> str:
    blob = json.dumps(items, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def execution_key(item: EscalationItem) -> str:
    """Stable idempotency key for an item's action: ``<id>:<first 16 hex of its binding hash>``.

    The same item always yields the same key, across reloads. Distinct authorizations have
    distinct IDs, so their keys differ even for an identical binding.
    """
    if item.binding_sha256 is None:
        raise QueueError(f"{item.id} has no binding, so it has no execution key")
    return f"{item.id}:{item.binding_sha256[:16]}"


# ------------------------------------------------------------------ evidence (P5-R2, FR-01)
# evidence type -> (intent event, completion event)
EVIDENCE_EVENTS = {
    "decision": ("escalation.decision_requested", "escalation.decided"),
    "authorization": ("execution.authorization_requested", "execution.authorized"),
    "reconciliation": ("execution.reconcile_requested", "execution.reconciled"),
}
# The only completion records ``recover`` can write.
RECOVERABLE_EVENTS = frozenset(complete for _intent, complete in EVIDENCE_EVENTS.values())


# Records that end an authorization: its action was started, or it was replaced or blocked. Each is
# written only after the execution gate has accepted the item once (P5-R4, NF-7).
# ``execution.requested`` is deliberately absent: it precedes the save of EXECUTING, so when that
# save fails the action was not invoked and the same authorization may be tried again.
ENDING_EVENTS = frozenset({
    "execution.started", "execution.executed", "execution.outcome_unknown",
    "execution.execution_failed", "execution.reconcile_requested", "execution.reconciled",
    "escalation.superseded", "escalation.blocked",
})


# Records that say which item, if any, their item replaces (``supersedes``).
LINK_EVENTS = frozenset({
    "escalation.created", "escalation.decision_requested", "escalation.decided",
    "execution.authorization_requested", "execution.authorized",
})
SUPERSEDE_REQUESTED = "escalation.supersede_requested"


def _identity(item: EscalationItem) -> dict[str, Any]:
    binding = item.binding or {}
    # The reviewed output is bound through ``binding_sha256`` (the binding holds its hash). The
    # stored text itself is checked separately against the binding before execution.
    return {"id": item.id, "kind": item.kind, "contract": binding.get("contract"),
            "policy": binding.get("policy")}


def _reconciliation_entry(item: EscalationItem) -> Transition | None:
    return next((t for t in reversed(item.history) if t.transition_id is not None
                 and t.from_state in RECONCILABLE and t.actor.startswith("human:")), None)


def transition_evidence(item: EscalationItem, evidence_type: str) -> dict[str, Any] | None:
    """The evidence a transition's audit records are bound to, from the item as stored.

    ``None`` when the item has no such transition, or recorded it before format 4.
    """
    if evidence_type == "decision":
        d = item.decision
        if d is None or d.transition_id is None:
            return None
        return {**_identity(item), "evidence": "decision", "transition_id": d.transition_id,
                "decision": d.decision, "reviewer": d.reviewer, "note": d.note, "ts": d.ts,
                "binding_sha256": d.binding_sha256}
    if evidence_type == "authorization":
        a = item.authorization
        if a is None or a.transition_id is None:
            return None
        return {**_identity(item), "evidence": "authorization", "transition_id": a.transition_id,
                "decision": a.policy, "ts": a.ts, "binding_sha256": a.binding_sha256}
    if evidence_type == "reconciliation":
        t = _reconciliation_entry(item)
        if t is None:
            return None
        return {**_identity(item), "evidence": "reconciliation", "transition_id": t.transition_id,
                "actor": t.actor, "ts": t.ts, "from_state": str(t.from_state),
                "to_state": str(t.to_state), "note": t.note}
    raise ValueError(f"unknown evidence type {evidence_type!r}")


def _not_affirmative(item: EscalationItem) -> str | None:
    """Why the item's stored evidence does not authorize execution, or None if it does.

    Only two kinds of evidence say *yes*: a person's ``approve`` decision whose own transition
    moved the item from PENDING to APPROVED, and the automatic policy authorization created with
    an automatic item. A rejection, a reconciliation or a recovery is never authorization.
    """
    if item.kind == "review_decision":
        d = item.decision
        if d is None or d.decision != "approve":
            found = "no decision" if d is None else f"decision {d.decision!r}"
            return f"its recorded evidence is {found}, not a human approval"
        entry = next((t for t in item.history if t.transition_id == d.transition_id), None)
        if (entry is None or entry.from_state is not State.PENDING
                or entry.to_state is not State.APPROVED or entry.actor != f"human:{d.reviewer}"):
            return "its approval does not match a recorded PENDING -> APPROVED human transition"
        return None
    if item.kind == "auto_execution":
        a = item.authorization
        if (a is None or a.policy != "automatic"
                or a.transition_id != f"{item.id}:authorization:1"):
            return "it has no automatic policy authorization of its own"
        return None
    return f"a {item.kind} item has no authorization to execute"


def _transition_conflict(item: EscalationItem, evidence_type: str,
                         records: list[AuditRecord]) -> str | None:
    """Why the log contradicts the item's stored transition, or None (P5-R4, NF-7 / NF-8).

    An item is decided (or authorized, or reconciled) once, so a *different* completed transition
    of the same type, or a different one requested after this one, means the stored item is not
    the latest state. An earlier request that was never completed is a harmless failed attempt.
    """
    digest = evidence_sha256(item, evidence_type)
    intent, complete = EVIDENCE_EVENTS[evidence_type]
    own = [r for r in records if r.data.get("id") == item.id]
    if any(r.event == complete and r.data.get("evidence_sha256") != digest for r in own):
        return f"the audit log records a different completed {evidence_type} for it"
    requests = [r for r in own if r.event == intent]
    if requests and requests[-1].data.get("evidence_sha256") != digest:
        return f"the audit log records a later, different {evidence_type} request for it"
    return None


def _ended(item: EscalationItem, records: list[AuditRecord]) -> str | None:
    """The record showing that the item's authorization was used, replaced or blocked."""
    ending = next((r for r in records
                   if r.event in ENDING_EVENTS and r.data.get("id") == item.id), None)
    if ending is None:
        return None
    return f"the audit log already holds {ending.event} for it (record {ending.seq})"


def recorded_identity(item: EscalationItem) -> dict[str, Any]:
    """What an item is about: written to the log with its creation, decision and authorization."""
    return {"subject": item.subject, "raw_sha256": item.raw_sha256,
            "binding_sha256": item.binding_sha256, "supersedes": item.supersedes}


_IDENTITY_LABELS = {"subject": "subject", "raw_sha256": "stored output",
                    "binding_sha256": "binding", "supersedes": "supersession link"}


def _identity_problem(item: EscalationItem, records: list[AuditRecord], *,
                      fields: tuple[str, ...] = tuple(_IDENTITY_LABELS),
                      subject_required: bool = False) -> str | None:
    """The item must be about what its audit records say (NF-10, P5-R5: NF-16, NF-17).

    The subject selects the context and the target. The supersession link says whose approval
    the item withdrew. A record that lacks a field says nothing about it.
    """
    own = [r for r in records if r.data.get("id") == item.id]
    for name in fields:
        if any(name in r.data and r.data[name] != getattr(item, name) for r in own):
            return f"its {_IDENTITY_LABELS[name]} differs from the one in the audit log"
    if subject_required and not any("subject" in r.data for r in own):
        return "the audit log does not record its subject"
    return None


def _without_abandoned(records: list[AuditRecord]) -> list[AuditRecord]:
    """Drop authorization requests whose id was requested again later.

    The request precedes the save, and an id is reused only when that save failed (or the item
    was removed), so an earlier request does not describe the item that now has the id.
    """
    intent = EVIDENCE_EVENTS["authorization"][0]
    last = {r.data.get("id"): r.seq for r in records if r.event == intent}
    return [r for r in records if r.event != intent or last[r.data.get("id")] == r.seq]


def evidence_sha256(item: EscalationItem, evidence_type: str) -> str | None:
    evidence = transition_evidence(item, evidence_type)
    return None if evidence is None else sha256_of(evidence)


def completion_data(item: EscalationItem, evidence_type: str) -> dict[str, Any]:
    """The completion record of a transition, from the item as saved.

    The only constructor, used by the normal path and by ``recover`` (P5-R5, NF-16), so a
    recovered record says everything a normal one does.
    """
    evidence = transition_evidence(item, evidence_type)
    if evidence is None:
        raise ValueError(f"{item.id} has no {evidence_type} evidence")
    data = {"id": item.id, "transition_id": evidence["transition_id"],
            "evidence_sha256": sha256_of(evidence)}
    if evidence_type == "reconciliation":
        reviewer = evidence["actor"].removeprefix("human:")
        return {**data, "state": evidence["to_state"],
                "outcome": "succeeded" if evidence["to_state"] == State.EXECUTED else "failed",
                "evidence": evidence["note"].removeprefix(f"reconciled by {reviewer}: ")}
    data |= recorded_identity(item)
    if evidence_type == "authorization":
        return {**data, "state": str(State.AUTHORIZED)}
    return {**data, "decision": evidence["decision"], "note": evidence["note"],
            "state": str(_DECISION_STATE[evidence["decision"]])}


def _subject_may_be(subject: str, item_id: Any, records: list[AuditRecord]) -> bool:
    """True unless the log names only other subjects for ``item_id``."""
    named = {r.data["subject"] for r in records
             if r.data.get("id") == item_id and "subject" in r.data}
    return not named or subject in named


def _now() -> datetime:
    return datetime.now(UTC)


class EscalationQueue:
    def __init__(
        self, path: str | Path, audit: AuditLog, clock: Callable[[], datetime] = _now
    ) -> None:
        self.path = Path(path)
        self.audit = audit
        self._clock = clock
        self._items: dict[str, EscalationItem] = {}
        if self.path.exists():
            self._items = self._load()

    # ------------------------------------------------------------------ persistence
    def _load(self) -> dict[str, EscalationItem]:
        try:
            envelope = json.loads(self.path.read_text(encoding="utf-8"))
            if envelope.get("format") not in READABLE_FORMATS:
                raise QueueCorruptedError("unknown queue format")
            raw_items = envelope["items"]
            if _items_hash(raw_items) != envelope["items_sha256"]:
                raise QueueCorruptedError("items hash mismatch: the file was modified or damaged")
            items = [EscalationItem.model_validate(i) for i in raw_items]
            bindings = [None if i.binding is None else sha256_of(i.binding) for i in items]
        except QueueCorruptedError:
            raise
        except (KeyError, TypeError, AttributeError, ValueError, RecursionError) as exc:
            # ValueError covers JSON, UTF-8 and schema errors, an integer beyond Python's digit
            # limit, an unpaired surrogate and NaN in a binding; RecursionError is extreme
            # nesting (P5-R4, NF-9). Reported by type only, never by content.
            raise QueueCorruptedError(f"queue file is unreadable ({type(exc).__name__})") from exc
        result: dict[str, EscalationItem] = {}
        for item, binding_sha in zip(items, bindings, strict=True):
            if item.id in result:
                raise QueueCorruptedError(f"duplicate escalation id {item.id}")
            if item.raw_output is not None and _text_hash(item.raw_output) != item.raw_sha256:
                raise QueueCorruptedError(f"{item.id}: stored output does not match its hash")
            if item.binding is not None and binding_sha != item.binding_sha256:
                raise QueueCorruptedError(f"{item.id}: stored binding does not match its hash")
            if (item.decision is not None and item.kind == "review_decision"
                    and item.decision.binding_sha256 != item.binding_sha256):
                raise QueueCorruptedError(f"{item.id}: decision is not bound to this item")
            if not item.id.startswith(_ID_PREFIX[item.kind] + "-"):
                raise QueueCorruptedError(f"{item.id}: id does not match kind {item.kind}")
            if item.kind == "auto_execution":
                if (item.authorization is None or item.decision is not None
                        or item.raw_output is None or item.binding is None
                        or item.authorization.binding_sha256 != item.binding_sha256):
                    raise QueueCorruptedError(f"{item.id}: automatic authorization is not bound")
            elif item.authorization is not None:
                raise QueueCorruptedError(f"{item.id}: unexpected automatic authorization")
            result[item.id] = item
        return result

    def _save(self) -> None:
        items = [i.model_dump(mode="json") for i in self._items.values()]
        envelope = {"format": FORMAT_VERSION, "items": items, "items_sha256": _items_hash(items)}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(envelope, handle, indent=2, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)

    def _append(self, event: str, actor: str, data: dict[str, Any]) -> None:
        """Audit write; an OSError from the log is reported as an audit failure, by type."""
        try:
            self.audit.append(event, actor, data)
        except OSError as exc:
            raise AuditError(f"audit write failed ({type(exc).__name__})") from exc

    def _append_after_save(self, event: str, actor: str, data: dict[str, Any],
                           saved: str) -> None:
        """The audit record that follows a saved state change. Its failure is not a refusal."""
        try:
            self._append(event, actor, data)
        except AuditError as exc:
            cause = exc.__cause__ if exc.__cause__ is not None else exc
            if event in RECOVERABLE_EVENTS:
                advice = f"Restore audit storage, then run 'review recover {data.get('id')}'"
            else:  # P5-R3, NF-2: recovery cannot recreate this record; do not suggest it
                advice = ("'review recover' cannot recreate this record. Restore audit storage; "
                          "the gap stays visible when the queue is compared with the log")
            raise AuditIncompleteError(
                f"{saved} was SAVED, but its audit record ({event}) could not be written "
                f"({type(cause).__name__}); the transition is incomplete. {advice}") from exc

    def _evidence_records(self, item: EscalationItem, evidence_type: str
                          ) -> tuple[str | None, bool, bool]:
        """(evidence hash, intent recorded, completion recorded) in the verified audit log."""
        digest = evidence_sha256(item, evidence_type)
        if digest is None:
            return None, False, False
        intent, complete = EVIDENCE_EVENTS[evidence_type]
        found = {r.event for r in verified_records(self.audit.path)
                 if r.event in (intent, complete) and r.data.get("id") == item.id
                 and r.data.get("evidence_sha256") == digest}
        return digest, intent in found, complete in found

    def require_authorization_evidence(self, item_id: str) -> None:
        """Refuse unless the item holds an affirmative authorization with complete records.

        The stored evidence must say *yes*: a human ``approve`` decision bound to its own
        PENDING -> APPROVED transition, or the automatic policy authorization (P5-R3, NF-1: a
        rejection's records used to count once the queue state was edited). Its intent and
        completion records must be in a log that verifies, name this item, and carry the
        evidence hash recomputed from the item as stored now, so evidence for another item,
        another decision or an edited decision does not count.
        """
        item = self.get(item_id)
        evidence_type = "authorization" if item.kind == "auto_execution" else "decision"
        event = EVIDENCE_EVENTS[evidence_type][1]
        digest, intent, complete = self._evidence_records(item, evidence_type)
        if digest is None:
            raise AuthorizationEvidenceError(
                f"{item_id} was recorded without transition evidence (queue format before 4); "
                "it is not executable and cannot be recovered")
        problem = _not_affirmative(item)
        if problem is not None:
            raise AuthorizationEvidenceError(
                f"{item_id} is {item.state}, but {problem}; not executed")
        if complete and not intent:
            raise AuthorizationEvidenceError(
                f"{item_id} is {item.state}, but the audit log has no matching "
                f"{EVIDENCE_EVENTS[evidence_type][0]} record for its {event} record; not "
                "executed")
        if not complete:
            raise AuthorizationEvidenceError(
                f"{item_id} is {item.state}, but the audit log has no matching {event} record; "
                f"not executed. Run 'review recover {item_id}' if the decision was really made")

    def require_current_authorization(self, item_id: str) -> str | None:
        """Refuse unless the authorization is still valid: not used, replaced or contradicted.

        ``require_authorization_evidence`` shows that a *yes* was given; this shows that nothing
        in the same verified log ended it since (P5-R4, NF-7). The queue's ``state`` is not
        trusted for that, because an older copy or an edit of the queue file resets it.

        Returns the id of a replacement whose supersession was interrupted, if there is one. The
        caller must then finish the supersession and must not execute the item.
        """
        item = self.get(item_id)
        records = _without_abandoned(verified_records(self.audit.path))
        evidence_type = "authorization" if item.kind == "auto_execution" else "decision"
        replacement = self.replacement_for(item_id)
        # The output and binding are left to the evidence hash and to revalidation (BLOCKED).
        problem = (_ended(item, records)
                   or _transition_conflict(item, evidence_type, records)
                   or _identity_problem(item, records, fields=("subject", "supersedes"),
                                        subject_required=True))
        if problem is None and replacement is None:
            problem = self._replaced_in_log(item, evidence_type, records)
        if problem is not None:
            raise AuthorizationEvidenceError(
                f"{item_id} is {item.state}, but {problem}; its authorization cannot be "
                "shown to be valid, so it was not executed")
        return None if replacement is None else replacement.id

    def supersession_requested(self, item_id: str) -> bool:
        """True once the log says that the item is being withdrawn (P5-R5, NF-17).

        Such an item may only be superseded or blocked, even if the replacement was never saved
        and the context is again what was approved.
        """
        return any(r.event == SUPERSEDE_REQUESTED and r.data.get("id") == item_id
                   for r in verified_records(self.audit.path))

    def _replaced_in_log(self, item: EscalationItem, evidence_type: str,
                         records: list[AuditRecord]) -> str | None:
        """Why the log shows, or cannot rule out, a replacement that the queue does not link."""
        requested = EVIDENCE_EVENTS["authorization"][0]
        links = [r for r in records if r.event in LINK_EVENTS and "supersedes" in r.data
                 # a request whose item was never saved replaced nothing
                 and (r.event != requested or r.data.get("id") in self._items)]
        if any(r.data["supersedes"] == item.id for r in links):
            return "the audit log records a replacement for it that the queue does not hold"
        # Approved by P5-R5 or later: withdrawing it would have left SUPERSEDE_REQUESTED.
        digest = evidence_sha256(item, evidence_type)
        if any("supersedes" in r.data for r in records if r.data.get("evidence_sha256") == digest
               and r.event == EVIDENCE_EVENTS[evidence_type][0]):
            return None
        # Records written before P5-R5 can lack the link: a recovered authorization, or a review
        # whose creation record was lost. Unknown is not the same as "replaced nothing".
        since = min((r.seq for r in records if r.data.get("evidence_sha256") == digest), default=0)
        settled = {r.data.get("id") for r in links} | {
            r.data.get("id") for r in records if r.seq < since} | {item.id, item.supersedes}
        for other in self._items.values():
            if (other.id not in settled and other.subject == item.subject
                    and other.raw_sha256 == item.raw_sha256):
                hint = f"; decide {other.id} first" if other.state is State.PENDING else ""
                return f"the audit log does not record whether {other.id} replaced it{hint}"
        for r in records:
            other_id = r.data.get("id")
            if (r.event in LINK_EVENTS and r.event != requested and other_id not in settled
                    and other_id not in self._items
                    and _subject_may_be(item.subject, other_id, records)):
                return f"the audit log does not record whether {other_id} replaced it"
        return None

    def recover(self, item_id: str, reviewer: str) -> list[str]:
        """Complete an incomplete transition's audit record. Never changes queue state.

        Only possible when the intent record with the same evidence hash exists: it proves the
        transition was requested exactly as saved. Refused when the log contradicts the saved
        transition, or when it would complete an authorization that has already ended (P5-R4,
        NF-8), or when the item is no longer about what was requested (P5-R5, NF-16). The record
        is the one the normal path writes, plus who recovered it, but without a subject or link
        that no earlier record names (P5-R6, NF-22). A reconciliation only records an effect that is
        already settled, so a used authorization does not stop its recovery. Returns the
        completion events written (empty when nothing was missing). Repeating it is harmless.
        """
        reviewer = checked_reviewer(reviewer)
        item = self.get(item_id)
        missing: list[str] = []
        applicable = 0
        for evidence_type in EVIDENCE_EVENTS:
            digest, intent, complete = self._evidence_records(item, evidence_type)
            if digest is None:
                continue
            applicable += 1
            if complete:
                continue
            if not intent:
                raise DecisionError(
                    f"{item_id}: no {EVIDENCE_EVENTS[evidence_type][0]} record matches the saved "
                    f"{evidence_type}; it cannot be completed and stays non-executable")
            records = _without_abandoned(verified_records(self.audit.path))
            problem = _transition_conflict(item, evidence_type, records)
            if problem is None and evidence_type != "reconciliation":
                problem = _ended(item, records) or _identity_problem(item, records)
                if problem is None and self.replacement_for(item_id) is None:
                    problem = self._replaced_in_log(item, evidence_type, records)
                if problem is None and item.raw_sha256 != (item.binding or {}).get(
                        "output_sha256", item.raw_sha256):
                    problem = "its stored output is not the one its binding names"
            if problem is not None:
                raise DecisionError(f"{item_id}: {problem}; the saved {evidence_type} cannot be "
                                    "completed")
            missing.append(evidence_type)
        if applicable == 0:
            raise DecisionError(f"{item_id} has no transition evidence to recover (queue format "
                                "before 4, or nothing was decided)")
        # The evidence hash covers neither field, so a value that no record names is only what the
        # queue file says now. Leave it out: recovery must not become the evidence for it (NF-22).
        own = [r for r in verified_records(self.audit.path) if r.data.get("id") == item_id]
        unrecorded = {name for name in ("subject", "supersedes")
                      if not any(name in r.data for r in own)}
        written = []
        for evidence_type in missing:
            event = EVIDENCE_EVENTS[evidence_type][1]
            data = {k: v for k, v in completion_data(item, evidence_type).items()
                    if k not in unrecorded}
            self._append(event, f"recovery:{reviewer}",
                         {**data, "recovered": True, "recovered_by": reviewer})
            written.append(event)
        return written

    def _reload(self) -> None:
        """Re-read from disk before every operation, so corruption is caught before it spreads."""
        if self.path.exists():
            self._items = self._load()

    def _commit(self, item: EscalationItem, snapshot: EscalationItem | None) -> None:
        """Persist; on failure restore the in-memory item so memory never runs ahead of disk."""
        try:
            self._save()
        except BaseException:
            if snapshot is None:
                self._items.pop(item.id, None)
            else:
                self._items[item.id] = snapshot
            raise

    # ------------------------------------------------------------------ reads
    def get(self, item_id: str) -> EscalationItem:
        self._reload()
        try:
            return self._items[item_id]
        except KeyError:
            raise QueueError(f"no escalation {item_id}") from None

    def list(self, state: State | None = None) -> list[EscalationItem]:
        self._reload()
        return [i for i in self._items.values() if state is None or i.state is state]

    def replacement_for(self, item_id: str) -> EscalationItem | None:
        self._reload()
        return next((i for i in self._items.values() if i.supersedes == item_id), None)

    def supersession_depth(self, item_id: str) -> int:
        """How many earlier items this one replaces, following ``supersedes`` links."""
        self._reload()
        depth, seen, current = 0, set(), self._items.get(item_id)
        while current is not None and current.supersedes and current.id not in seen:
            seen.add(current.id)
            depth += 1
            current = self._items.get(current.supersedes)
        return depth

    def _next_id(self, kind: str) -> str:
        prefix = _ID_PREFIX[kind]
        count = sum(1 for i in self._items if i.startswith(prefix + "-"))
        item_id = f"{prefix}-{count + 1:04d}"
        if item_id in self._items:  # pragma: no cover - guarded by _load's duplicate check
            raise QueueCorruptedError(f"id collision {item_id}")
        return item_id

    # ------------------------------------------------------------------ creation
    def create(
        self, *, kind: Kind, agent: str, subject: str, raw_output: str | None,
        reasons: list[str], contract: str, binding: dict[str, Any] | None = None,
        supersedes: str | None = None, dedupe: bool = False,
    ) -> str:
        """Create a PENDING escalation.

        ``dedupe=True`` returns an existing review item for the same subject, output and binding
        instead of creating another (used by automatic execution, which may be re-attempted).
        """
        self._reload()
        if kind == "auto_execution":
            raise QueueError("automatic items are created with authorize()")
        if kind == "review_decision" and (raw_output is None or binding is None):
            raise QueueError("a review_decision escalation must store the output and its binding")
        if supersedes is not None:
            existing = next((i for i in self._items.values() if i.supersedes == supersedes), None)
            if existing is not None:  # never create a second replacement for the same approval
                return existing.id
        if dedupe and binding is not None:
            match = self._find(kind, subject, raw_output, sha256_of(plain(binding)))
            if match is not None:
                return match.id
        item_id = self._next_id(kind)
        stored_binding = plain(binding) if binding is not None else None
        item = EscalationItem(
            id=item_id, kind=kind, state=State.PENDING, contract=contract, agent=agent,
            subject=subject, reasons=reasons, raw_output=raw_output,
            raw_sha256=None if raw_output is None else _text_hash(raw_output),
            binding=stored_binding,
            binding_sha256=None if stored_binding is None else sha256_of(stored_binding),
            created_ts=self._clock().isoformat(), supersedes=supersedes,
        )
        self._items[item_id] = item
        self._commit(item, None)
        self._append_after_save("escalation.created", agent, {
            "id": item_id, "kind": kind, "reasons": reasons, **recorded_identity(item),
        }, f"{item_id} (PENDING, not executable)")
        return item_id

    def _find(self, kind: str, subject: str, raw_output: str | None,
              binding_sha256: str, ignore: Set[Any] = frozenset()) -> EscalationItem | None:
        raw_sha = None if raw_output is None else _text_hash(raw_output)
        return next((i for i in self._items.values()
                     if i.kind == kind and i.subject == subject and i.raw_sha256 == raw_sha
                     and i.id not in ignore and i.binding_sha256 == binding_sha256), None)

    def authorize(
        self, *, agent: str, subject: str, raw_output: str, contract: str,
        binding: dict[str, Any], supersedes: str | None = None,
    ) -> str:
        """Record an automatic authorization (state AUTHORIZED) and return its ``AUTO-`` id.

        Idempotent: the same subject, output and binding (or the same superseded item) returns
        the existing item, whatever its state, so a re-run never authorizes the same thing twice.
        That includes a replacement (P5-R5, NF-21): if the output was already authorized for the
        current context, that item, used or not, is the replacement. Only an item that the log
        shows as withdrawn, and which therefore never ran, does not count.
        The caller (``guardrail.review.execute_proceed``) must have re-validated the output.
        """
        self._reload()
        stored_binding = plain(binding)
        binding_sha = sha256_of(stored_binding)
        if supersedes is not None:
            existing = next((i for i in self._items.values() if i.supersedes == supersedes), None)
            if existing is not None:
                return existing.id
            withdrawn = {r.data.get("id") for r in verified_records(self.audit.path)
                         if r.event in (SUPERSEDE_REQUESTED, "escalation.superseded")}
        else:
            withdrawn = set()
        existing = self._find("auto_execution", subject, raw_output, binding_sha, withdrawn)
        if existing is not None:
            return existing.id
        self._refuse_logged_authorization(subject, _text_hash(raw_output), binding_sha, withdrawn)
        item_id = self._next_id("auto_execution")
        ts = self._clock().isoformat()
        item = EscalationItem(
            id=item_id, kind="auto_execution", state=State.AUTHORIZED, contract=contract,
            agent=agent, subject=subject, reasons=[], raw_output=raw_output,
            raw_sha256=_text_hash(raw_output), binding=stored_binding,
            binding_sha256=binding_sha, created_ts=ts, supersedes=supersedes,
            authorization=Authorization(ts=ts, binding_sha256=binding_sha,
                                        transition_id=f"{item_id}:authorization:1"),
        )
        digest = evidence_sha256(item, "authorization")
        evidence = {"id": item_id, "transition_id": item.authorization.transition_id,
                    "evidence_sha256": digest}
        # 1. intent: if it fails, nothing is saved. It carries the identity too, so that losing
        # the completion record loses no evidence.
        self._append("execution.authorization_requested", "guardrail:auto",
                     {**evidence, **recorded_identity(item)})
        # 2. state, 3. completion.
        self._items[item_id] = item
        self._commit(item, None)
        self._append_after_save("execution.authorized", "guardrail:auto",
                                completion_data(item, "authorization"),
                                f"{item_id} (AUTHORIZED)")
        return item_id

    def _refuse_logged_authorization(self, subject: str, raw_sha256: str, binding_sha256: str,
                                     ignore: Set[Any]) -> None:
        """P5-R4, NF-6: the queue lost or changed an automatic item that the log still records.

        ``execution.authorized`` is written only after the item is saved, so a matching record
        without a matching item means the queue file was edited, deleted or replaced. The same
        holds for a request whose id the queue has: its completion record may still be missing.
        """
        requested, authorized = EVIDENCE_EVENTS["authorization"]
        wanted = {"subject": subject, "raw_sha256": raw_sha256, "binding_sha256": binding_sha256}
        records = _without_abandoned(verified_records(self.audit.path))
        for r in records:
            if r.event != authorized and (r.event != requested
                                          or r.data.get("id") not in self._items):
                continue
            if r.data.get("id") in ignore:
                continue
            held = self._items.get(r.data.get("id"))
            if wanted.keys() <= r.data.keys():
                same = all(r.data[k] == v for k, v in wanted.items())
            elif (held is not None and held.authorization is not None
                  and evidence_sha256(held, "authorization") == r.data.get("evidence_sha256")):
                # Written before P5-R5 without these fields; the evidence hash covers the binding.
                same = (held.binding_sha256 == binding_sha256
                        and _subject_may_be(subject, held.id, records))
            else:  # incomplete, and nothing left to complete it from: assume it may be the same
                same = _subject_may_be(subject, r.data.get("id"), records)
            if same:
                raise AuthorizationEvidenceError(
                    f"the audit log already holds an automatic authorization of this output "
                    f"({r.data.get('id')}) that the queue does not; not authorized again")

    # ------------------------------------------------------------------ transitions
    def _transition(self, item_id: str, to: State, actor: str, note: str = "", *,
                    transition_id: str | None = None, _entry: Transition | None = None,
                    **updates: Any) -> EscalationItem:
        item = self.get(item_id)
        allowed = TRANSITIONS[item.kind].get(item.state, frozenset())
        if to not in allowed:
            raise DecisionError(f"{item_id} cannot move from {item.state} to {to}")
        snapshot = item.model_copy(deep=True)
        if _entry is None:
            _entry = Transition(from_state=item.state, to_state=to, ts=self._clock().isoformat(),
                                actor=actor, note=note, transition_id=transition_id)
        elif _entry.from_state is not item.state or _entry.to_state is not to:
            raise DecisionError(f"{item_id} changed state while its transition was prepared")
        item.history.append(_entry)
        item.state = to
        for key, value in updates.items():
            setattr(item, key, value)
        self._commit(item, snapshot)
        return item

    def decide(self, item_id: str, decision: Decision, reviewer: str, note: str = "") -> State:
        item = self.get(item_id)
        if item.state is not State.PENDING:
            raise DecisionError(f"{item_id} already has a decision (state {item.state})")
        target = _DECISION_STATE.get(decision)
        if target is None:
            raise DecisionError(f"unknown decision {decision!r}")
        reviewer = checked_reviewer(reviewer)
        note = checked_text(note, "note", MAX_NOTE_CHARS, required=False)
        if target not in TRANSITIONS[item.kind][State.PENDING]:
            allowed = sorted(k for k, v in _DECISION_STATE.items()
                             if v in TRANSITIONS[item.kind][State.PENDING])
            raise DecisionError(
                f"{decision!r} is not allowed for a {item.kind} escalation; allowed: {allowed}"
            )
        records = verified_records(self.audit.path)
        problem = _identity_problem(item, records)
        if any(r.event == "escalation.decided" and r.data.get("id") == item_id for r in records):
            problem = "the audit log already holds a completed decision for it"
        if problem is not None:  # P5-R4: the queue file is older than the log, or was edited
            raise DecisionError(f"{item_id} is PENDING, but {problem}; nothing was recorded")
        transition_id = f"{item_id}:decision:{len(item.history) + 1}"
        recorded = HumanDecision(decision=decision, reviewer=reviewer, note=note,
                                 ts=self._clock().isoformat(), binding_sha256=item.binding_sha256,
                                 transition_id=transition_id)
        actor = f"human:{recorded.reviewer}"
        digest = evidence_sha256(item.model_copy(update={"decision": recorded}), "decision")
        evidence = {"id": item_id, "transition_id": transition_id, "evidence_sha256": digest}
        # 1. intent: if it fails, nothing is saved and the decision was not made.
        self._append("escalation.decision_requested", actor, {
            **evidence, **recorded_identity(item), "decision": decision})
        # 2. state, 3. completion.
        saved = self._transition(item_id, target, actor, note, decision=recorded,
                                 transition_id=transition_id)
        self._append_after_save("escalation.decided", actor, completion_data(saved, "decision"),
                                f"{item_id} {target}")
        return target

    def request_supersession(self, item_id: str, reason: str) -> None:
        """Record that the item is being withdrawn, before its replacement is saved (NF-17).

        From here on the item never executes, whatever happens to the replacement's own records.
        If this write fails, nothing has changed.
        """
        self._append(SUPERSEDE_REQUESTED, "guardrail", {"id": item_id, "reason": reason})

    def supersede(self, item_id: str, replacement_id: str, reason: str) -> None:
        self._transition(item_id, State.SUPERSEDED, "guardrail", reason,
                         superseded_by=replacement_id)
        self._append_after_save("escalation.superseded", "guardrail", {
            "id": item_id, "replacement": replacement_id, "reason": reason},
            f"{item_id} SUPERSEDED (not executable)")

    def block(self, item_id: str, reason: str) -> None:
        self._transition(item_id, State.BLOCKED, "guardrail", reason, outcome_note=reason)
        self._append_after_save("escalation.blocked", "guardrail",
                                {"id": item_id, "reason": reason},
                                f"{item_id} BLOCKED (not executable)")

    def begin_execution(self, item_id: str, execution_key: str) -> None:
        """Persist EXECUTING. Must succeed before the action may run."""
        self._transition(item_id, State.EXECUTING, "guardrail", "action about to run",
                         execution_key=execution_key)

    def finish_execution(self, item_id: str, state: State, note: str) -> None:
        if state not in (State.EXECUTED, State.OUTCOME_UNKNOWN, State.EXECUTION_FAILED):
            raise DecisionError(f"finish_execution cannot set {state}")
        self._transition(item_id, state, "guardrail", note, outcome_note=note)

    def reconcile(self, item_id: str, outcome: Literal["succeeded", "failed"], reviewer: str,
                  evidence: str, *, before_state_change: Callable[[], Any] | None = None
                  ) -> State:
        """Record what a person established about an uncertain execution. Never re-runs it.

        ``before_state_change`` runs after the intent record and before the queue changes; an
        application uses it to settle its own records (DeskFlow's ledger), so an unavailable
        audit log is detected before *either* layer changes.
        """
        item = self.get(item_id)
        if item.state not in RECONCILABLE:
            raise DecisionError(f"{item_id} is {item.state}; only EXECUTING or OUTCOME_UNKNOWN "
                                "items can be reconciled")
        if outcome not in ("succeeded", "failed"):
            raise DecisionError(f"unknown reconciliation outcome {outcome!r}")
        reviewer, evidence = checked_reconciliation(reviewer, evidence)
        target = State.EXECUTED if outcome == "succeeded" else State.EXECUTION_FAILED
        note = f"reconciled by {reviewer}: {evidence.strip()}"
        actor = f"human:{reviewer}"
        transition_id = f"{item_id}:reconciliation:{len(item.history) + 1}"
        entry = Transition(from_state=item.state, to_state=target, ts=self._clock().isoformat(),
                           actor=actor, note=note, transition_id=transition_id)
        digest = evidence_sha256(item.model_copy(update={"history": [*item.history, entry]}),
                                 "reconciliation")
        record = {"id": item_id, "transition_id": transition_id, "evidence_sha256": digest}
        # 1. intent: if it fails, neither this queue nor the caller's records change.
        self._append("execution.reconcile_requested", actor, {**record, "outcome": outcome})
        if before_state_change is not None:
            before_state_change()
        # 2. state, 3. completion.
        saved = self._transition(item_id, target, actor, note, outcome_note=note, _entry=entry)
        self._append_after_save("execution.reconciled", actor,
                                completion_data(saved, "reconciliation"), f"{item_id} {target}")
        return target
