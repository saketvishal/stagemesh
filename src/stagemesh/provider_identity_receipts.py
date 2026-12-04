"""Private identity evidence for a single owned provider handshake."""

from __future__ import annotations

import hmac
import json
from contextlib import nullcontext
from dataclasses import asdict, dataclass

from . import provider_operations as operations
from .domain import ExecutionStatus, ProcessIdentity
from .persistence import Store

READINESS_EVENT = "provider.command_readiness"
QUALIFICATION_EVENT = "provider.canonical_qualification"
_OWNED_LAUNCH_EVENT = "provider.identity_launch_owned"


@dataclass(frozen=True)
class CanonicalIdentity:
    """Opaque references minted by the trusted identity producer."""

    actor: str
    account: str
    provider: str
    backend: str
    model: str
    publisher: str

    def validate(self) -> None:
        if not all(operations._hex(value) for value in asdict(self).values()):
            raise operations.OperationRefusal("provider_qualification_canonical_invalid")


def private_identity_reference(key: bytes, namespace: str, value: str) -> str:
    """Use one protected key and stable namespaces across provider aliases."""
    if len(key) < 32 or not operations._text(namespace) or not operations._text(value):
        raise operations.OperationRefusal("provider_qualification_canonical_invalid")
    return hmac.digest(key, (namespace + "\0" + value).encode(), "sha256").hex()


def _current_intent(
    store: Store, intent: operations.DispatchIntent,
) -> tuple[operations.JsonObject, list[operations.JsonObject]]:
    history = operations._history(store)
    reserved = operations._intent(history, intent)
    related = [row for row in history if row.get("intent_digest") == intent.intent_digest]
    if any(row["event"] == "terminal" for row in related):
        raise operations.OperationRefusal("provider_qualification_intent_invalid")
    inputs = operations._input(reserved["inputs"])
    if inputs.role not in {"IMPLEMENT", "REVIEW_NORMAL", "REVIEW_ADVERSE"}:
        raise operations.OperationRefusal("provider_qualification_intent_invalid")
    if inputs.role in {"REVIEW_NORMAL", "REVIEW_ADVERSE"}:
        latest = store.latest_candidate(inputs.task_id)
        if latest is None or latest["sha"] != inputs.candidate_sha:
            raise operations.OperationRefusal("provider_qualification_review_candidate_changed")
    operations._validate_claim(store, reserved["claim_id"], inputs.task_id, active=True)
    operations._require_selected_actor_approval(store, inputs, reserved["command"])
    return reserved, related


def _receipt(store: Store, event: str, intent_digest: str) -> operations.JsonObject | None:
    receipts = []
    for row in store.conn.execute(
        "SELECT payload FROM audit_events WHERE event_type=? ORDER BY rowid", (event,),
    ):
        try:
            payload = json.loads(row["payload"], object_pairs_hook=operations._unique)
            if not isinstance(payload, dict) or not operations._hex(payload.get("intent_digest")):
                raise ValueError("invalid identity receipt")
            if payload["intent_digest"] == intent_digest:
                receipt = payload.pop("receipt_digest", None)
                if receipt != operations._digest(payload):
                    raise ValueError("identity receipt digest")
                receipts.append({**payload, "receipt_digest": receipt})
        except (ValueError, TypeError) as exc:
            raise operations.OperationRefusal("provider_qualification_receipt_invalid") from exc
    if len(receipts) > 1:
        raise operations.OperationRefusal("provider_qualification_receipt_conflict")
    return receipts[0] if receipts else None


def _persist(store: Store, event: str, payload: operations.JsonObject) -> operations.JsonObject:
    receipt = {**payload, "receipt_digest": operations._digest(payload)}
    store.add_audit_event(event, receipt)
    return receipt


def _binding(
    reserved: operations.JsonObject, command_fingerprint: str, startup_digest: str, readiness_digest: str,
) -> operations.JsonObject:
    if not all(operations._hex(v) for v in (command_fingerprint, startup_digest, readiness_digest)):
        raise operations.OperationRefusal("provider_qualification_command_changed")
    return {
        "version": 1,
        "task_id": reserved["task_id"],
        "intent_digest": reserved["digest"],
        "execution_id": reserved["execution_id"],
        "operation_digest": reserved["operation_digest"],
        "role": reserved["inputs"]["role"],
        "candidate_sha": reserved["inputs"]["candidate_sha"],
        "command_digest": reserved["command"]["command_digest"],
        "command_fingerprint": command_fingerprint,
        "startup_digest": startup_digest,
        "readiness_digest": readiness_digest,
    }


def record_command_readiness(
    store: Store, intent: operations.DispatchIntent, *,
    command_fingerprint: str, startup_digest: str, readiness_digest: str,
) -> operations.JsonObject:
    """Record pre-start authority for identity exchange, with no process or actor proof."""
    with store.conn.atomic():
        reserved, related = _current_intent(store, intent)
        if related or _receipt(store, READINESS_EVENT, intent.intent_digest) is not None:
            raise operations.OperationRefusal("provider_qualification_intent_invalid")
        return _persist(
            store, READINESS_EVENT, _binding(reserved, command_fingerprint, startup_digest, readiness_digest),
        )


def claim_identity_launch(store: Store, intent: operations.DispatchIntent) -> operations.JsonObject:
    """Acquire the only opportunity to launch this intent. An interrupted claim stays unresolved."""
    with store.conn.atomic():
        history = operations._history(store)
        reserved = operations._intent(history, intent)
        if (any(row.get("intent_digest") == intent.intent_digest for row in history)
                or _receipt(store, _OWNED_LAUNCH_EVENT, intent.intent_digest) is not None):
            raise operations.OperationRefusal("operation_unknown")
        ready = _receipt(store, READINESS_EVENT, intent.intent_digest)
        if ready is None:
            raise operations.OperationRefusal("provider_qualification_launch_unverified")
        _persist(store, _OWNED_LAUNCH_EVENT, {
            "version": 1,
            "task_id": reserved["task_id"],
            "intent_digest": intent.intent_digest,
            "readiness_receipt": ready["receipt_digest"],
        })
        return ready


def _owned_process(
    store: Store, reserved: operations.JsonObject, related: list[operations.JsonObject], child: ProcessIdentity,
) -> operations.JsonObject:
    execution = store.conn.execute("SELECT status FROM executions WHERE id=?", (reserved["execution_id"],)).fetchone()
    if execution is None or execution["status"] != ExecutionStatus.RUNNING or len(related) != 1:
        raise operations.OperationRefusal("provider_qualification_process_invalid")
    process = related[0]
    actual = (child.pid, child.create_time, child.boot_id, child.executable)
    recorded = tuple(process.get(key) for key in ("pid", "process_create_time", "boot_id", "executable"))
    if process["event"] != "process" or actual != recorded:
        raise operations.OperationRefusal("provider_qualification_process_invalid")
    if store.execution_process_identity(reserved["execution_id"]) != child:
        raise operations.OperationRefusal("provider_qualification_process_invalid")
    return process


def _qualification(
    store: Store, intent: operations.DispatchIntent, child: ProcessIdentity,
    expected: CanonicalIdentity, observed: CanonicalIdentity, *,
    command_fingerprint: str, startup_digest: str, readiness_digest: str,
) -> operations.JsonObject:
    expected.validate()
    observed.validate()
    if expected != observed:
        raise operations.OperationRefusal("provider_qualification_identity_changed")
    reserved, related = _current_intent(store, intent)
    binding = _binding(reserved, command_fingerprint, startup_digest, readiness_digest)
    readiness = _receipt(store, READINESS_EVENT, intent.intent_digest)
    if readiness != {**binding, "receipt_digest": operations._digest(binding)}:
        raise operations.OperationRefusal("provider_qualification_readiness_changed")
    process = _owned_process(store, reserved, related, child)
    if binding["role"] in {"REVIEW_NORMAL", "REVIEW_ADVERSE"}:
        _require_reviewer_independence(store, reserved, observed, child.executable)
    return {
        **binding,
        "readiness_receipt": readiness["receipt_digest"],
        "process_receipt": process["digest"],
        "identity": asdict(observed),
    }


def _require_reviewer_independence(
    store: Store, reserved: operations.JsonObject, reviewer: CanonicalIdentity, executable: str | None,
) -> None:
    from .review_identity import require_independent_implementation_lineage

    task = reserved["task_id"]
    candidate = reserved["inputs"]["candidate_sha"]
    lineage = require_independent_implementation_lineage(
        store, task, candidate, reserved["command"], executable=executable, require_executable=True,
    )
    history = operations._history(store)
    implementations = {row["execution_id"]: row for row in history if row["event"] == "intent"}
    processes = {row["intent_digest"]: row for row in history if row["event"] == "process"}
    origins = lineage["lineage_origins"]
    if not origins:
        raise operations.OperationRefusal("operation_review_identity_unverified")
    for origin in origins:
        implementation = implementations.get(origin["execution_id"])
        if implementation is None:
            raise operations.OperationRefusal("operation_review_identity_unverified")
        process = processes.get(implementation["digest"])
        contributor = _contributor_identity(store, implementation, process)
        if (reviewer.actor == contributor.actor or reviewer.account == contributor.account
                or reviewer.provider == contributor.provider or reviewer.publisher == contributor.publisher):
            raise operations.OperationRefusal("operation_review_not_independent")


def _contributor_identity(
    store: Store, implementation: operations.JsonObject, process: operations.JsonObject | None,
) -> CanonicalIdentity:
    intent_digest = implementation["digest"]
    qualification = _receipt(store, QUALIFICATION_EVENT, intent_digest)
    readiness = _receipt(store, READINESS_EVENT, intent_digest)
    if process is None or qualification is None or readiness is None:
        raise operations.OperationRefusal("operation_review_identity_unverified")
    try:
        binding = _binding(
            implementation, readiness["command_fingerprint"], readiness["startup_digest"], readiness["readiness_digest"],
        )
        references = CanonicalIdentity(**qualification["identity"])
        references.validate()
    except (KeyError, TypeError, operations.OperationRefusal) as exc:
        raise operations.OperationRefusal("operation_review_identity_unverified") from exc
    expected = {
        **binding, "readiness_receipt": readiness["receipt_digest"],
        "process_receipt": process["digest"], "identity": asdict(references),
    }
    if (binding["role"] != "IMPLEMENT" or readiness != {**binding, "receipt_digest": operations._digest(binding)}
            or qualification != {**expected, "receipt_digest": operations._digest(expected)}):
        raise operations.OperationRefusal("operation_review_identity_unverified")
    return references


def qualify_owned_child(
    store: Store, intent: operations.DispatchIntent, child: ProcessIdentity,
    expected: CanonicalIdentity, observed: CanonicalIdentity, *,
    command_fingerprint: str, startup_digest: str, readiness_digest: str,
) -> operations.JsonObject:
    with store.conn.atomic():
        if _receipt(store, QUALIFICATION_EVENT, intent.intent_digest) is not None:
            raise operations.OperationRefusal("provider_qualification_receipt_conflict")
        payload = _qualification(
            store, intent, child, expected, observed, command_fingerprint=command_fingerprint,
            startup_digest=startup_digest, readiness_digest=readiness_digest,
        )
        return _persist(store, QUALIFICATION_EVENT, payload)


def require_qualified_child(
    store: Store, intent: operations.DispatchIntent, child: ProcessIdentity,
    expected: CanonicalIdentity, observed: CanonicalIdentity, *,
    command_fingerprint: str, startup_digest: str, readiness_digest: str,
) -> operations.JsonObject:
    """Verify the same owned child and current authority immediately before a task boundary."""
    # Review result publication already owns the ledger transaction.
    with nullcontext() if store.conn._atomic else store.conn.atomic():
        payload = _qualification(
            store, intent, child, expected, observed, command_fingerprint=command_fingerprint,
            startup_digest=startup_digest, readiness_digest=readiness_digest,
        )
        current = {**payload, "receipt_digest": operations._digest(payload)}
        if _receipt(store, QUALIFICATION_EVENT, intent.intent_digest) != current:
            raise operations.OperationRefusal("provider_qualification_receipt_missing")
        return current
