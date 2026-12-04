"""Bind canonical provider evidence to a durable governed process reservation."""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import provider_operations as operations
from .contracts import ContractError, bound_contract_from_record, invariant_gates
from .domain import EvidenceKind, EvidenceStatus
from .provider_claude_startup import ClaudeVerifiedReview
from .provider_readiness_time import valid_acceptance_time
from .review_identity import _same_executable, require_independent_implementation_lineage

if TYPE_CHECKING:
    from .persistence import Store


COMMAND_READINESS = "provider.command_readiness"
CANONICAL_QUALIFICATION = "provider.canonical_qualification"
BOUND_REVIEW_PACKAGE = "provider.bound_review_package"
BOUND_REVIEW_RESULT = "provider.bound_review_result"


def _private_reference(namespace: str, identity: str) -> str:
    if not identity or len(identity) > 512 or not identity.isascii() or not identity.isprintable():
        raise operations.OperationRefusal("provider_canonical_identity_unavailable")
    value = json.dumps([namespace, identity], separators=(",", ":")).encode("ascii")
    return hashlib.sha256(value).hexdigest()


@contextmanager
def pin_windows_provider_image(executable: Path) -> Iterator[tuple[Path, str]]:
    """Keep a resolved native image open against writes and replacement during launch.

    Use only with an operator-owned installation whose parent directories are
    protected from governed worker changes. Launch the returned absolute path
    directly and keep the pin until the actual child has been bound.
    """
    if os.name != "nt" or not executable.is_absolute():
        raise operations.OperationRefusal("provider_canonical_image_pin_unavailable")

    import ctypes
    import msvcrt
    from ctypes import wintypes

    resolved = executable.resolve(strict=True)
    if resolved.suffix.casefold() != ".exe" or not resolved.is_file():
        raise operations.OperationRefusal("provider_canonical_image_pin_unavailable")
    load_library = getattr(ctypes, "WinDLL", None)
    open_os_handle = getattr(msvcrt, "open_osfhandle", None)
    if load_library is None or open_os_handle is None:
        raise operations.OperationRefusal("provider_canonical_image_pin_unavailable")
    kernel = load_library("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    generic_read, share_read, open_existing = 0x80000000, 1, 3
    handle = open_file(str(resolved), generic_read, share_read, None, open_existing, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise operations.OperationRefusal("provider_canonical_image_pin_unavailable")
    try:
        fd = open_os_handle(handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except OSError:
        kernel.CloseHandle(handle)
        raise
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(os.fstat(stream.fileno()), resolved.stat()):
            raise operations.OperationRefusal("provider_canonical_image_pin_unavailable")
        yield resolved, hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass(frozen=True)
class CanonicalProviderIdentity:
    actor_reference: str
    account_reference: str
    publisher: str

    @classmethod
    def from_verified_channel(cls, publisher: str, actor: str, account: str) -> CanonicalProviderIdentity:
        """Project raw provider identity only after the caller verifies its channel."""
        if publisher not in {"openai", "anthropic"}:
            raise operations.OperationRefusal("provider_canonical_identity_unavailable")
        return cls(_private_reference(f"{publisher}:actor", actor),
                   _private_reference(f"{publisher}:account", account), publisher)


def _intent_records(store: Store, event: str, intent_id: str) -> list[operations.JsonObject]:
    matches = []
    for row in store.conn.execute("SELECT payload FROM audit_events WHERE event_type=?", (event,)):
        try:
            value = json.loads(row["payload"], object_pairs_hook=operations._unique)
        except ValueError as exc:
            raise operations.OperationRefusal("provider_canonical_evidence_invalid") from exc
        if not isinstance(value, dict):
            raise operations.OperationRefusal("provider_canonical_evidence_invalid")
        if value.get("intent_digest") == intent_id:
            matches.append(value)
    return matches


def require_no_prior_dispatch_qualification(store: Store, intent_id: str) -> None:
    events = (COMMAND_READINESS, CANONICAL_QUALIFICATION, "provider.dispatch_qualification")
    if any(_intent_records(store, event, intent_id) for event in events):
        raise operations.OperationRefusal("provider_qualification_intent_invalid")


def _require_current_readiness(payload: operations.JsonObject, now: float) -> None:
    checked_at = valid_acceptance_time(payload.get("checked_at"), now)
    qualified_at = valid_acceptance_time(payload.get("qualified_at"), now)
    ttl = payload.get("ttl_seconds")
    try:
        valid_ttl = not isinstance(ttl, bool) and isinstance(ttl, (int, float)) and math.isfinite(ttl) and ttl > 0
    except OverflowError:
        valid_ttl = False
    if (checked_at is None or qualified_at is None or checked_at > qualified_at
            or not valid_ttl or not isinstance(ttl, (int, float)) or now - checked_at > ttl):
        raise operations.OperationRefusal("provider_canonical_evidence_stale")


def _require_owned_executable(
    process: operations.JsonObject, readiness: operations.JsonObject, image_sha256: str,
) -> None:
    from .providers import _setup_executable_digest

    actual, expected = process.get("executable"), readiness.get("executable")
    if not isinstance(actual, str) or not isinstance(expected, str) or not _same_executable(actual, expected):
        raise operations.OperationRefusal("provider_canonical_process_unverified")
    expected_hash = readiness.get("executable_sha256")
    path = Path(actual)
    if (not operations._hex(expected_hash, (64,)) or image_sha256 != expected_hash
            or readiness.get("linux_script_interpreter") is not None
            or path.suffix.casefold() in {".cmd", ".bat", ".ps1"}):
        raise operations.OperationRefusal("provider_canonical_process_unverified")
    try:
        observed = _setup_executable_digest(path).hex()
    except (OSError, ValueError) as exc:
        raise operations.OperationRefusal("provider_canonical_process_unverified") from exc
    if observed != expected_hash:
        raise operations.OperationRefusal("provider_canonical_process_unverified")


def _require_verified_references(reserved: operations.JsonObject, identity: CanonicalProviderIdentity) -> None:
    command = reserved.get("command")
    provider = command.get("provider") if isinstance(command, dict) else None
    publishers = {"codex": "openai", "claude": "anthropic"}
    if (not isinstance(provider, str) or publishers.get(provider.casefold()) != identity.publisher
            or not operations._hex(identity.actor_reference, (64,))
            or not operations._hex(identity.account_reference, (64,))):
        raise operations.OperationRefusal("provider_canonical_identity_unavailable")


def _require_bound_readiness(
    store: Store, reserved: operations.JsonObject, qualified_at: float,
) -> operations.JsonObject:
    intent_id = str(reserved["digest"])
    readiness = _intent_records(store, COMMAND_READINESS, intent_id)
    if len(readiness) != 1 or _intent_records(store, "provider.dispatch_qualification", intent_id):
        raise operations.OperationRefusal("provider_canonical_evidence_invalid")
    receipt = readiness[0]
    payload = {key: value for key, value in receipt.items() if key != "receipt_digest"}
    for key in ("command", "inputs", "execution_id", "operation_digest"):
        if payload.get(key) != reserved[key]:
            raise operations.OperationRefusal("provider_canonical_evidence_invalid")
    if payload.get("status") != "PASS" or receipt.get("receipt_digest") != operations._digest(payload):
        raise operations.OperationRefusal("provider_canonical_evidence_invalid")
    _require_current_readiness(payload, qualified_at)
    return receipt


def _verified_origin_identity(
    store: Store, history: list[operations.JsonObject], execution_id: str,
) -> CanonicalProviderIdentity:
    intents = [row for row in history if row["event"] == "intent" and row.get("execution_id") == execution_id]
    if len(intents) != 1:
        raise operations.OperationRefusal("operation_review_identity_unverified")
    intent = intents[0]
    intent_id = str(intent["digest"])
    process = [row for row in history if row["event"] == "process" and row.get("intent_digest") == intent_id]
    qualification = _intent_records(store, CANONICAL_QUALIFICATION, intent_id)
    if len(process) != 1 or len(qualification) != 1:
        raise operations.OperationRefusal("operation_review_identity_unverified")
    receipt = qualification[0]
    qualified_at = valid_acceptance_time(receipt.get("qualified_at"), time.time())
    if qualified_at is None:
        raise operations.OperationRefusal("operation_review_identity_unverified")
    readiness = _require_bound_readiness(store, intent, qualified_at)
    checksum = operations._digest({key: value for key, value in receipt.items() if key != "receipt_digest"})
    if (receipt.get("execution_id"), receipt.get("process_digest"), receipt.get("readiness_digest"),
        receipt.get("receipt_digest"), receipt.get("image_sha256")) != (
            execution_id, process[0]["digest"], readiness["receipt_digest"], checksum, readiness.get("executable_sha256"),
        ):
        raise operations.OperationRefusal("operation_review_identity_unverified")
    actor, account, publisher = (receipt.get(key) for key in ("actor_reference", "account_reference", "publisher"))
    identity = CanonicalProviderIdentity(str(actor), str(account), str(publisher))
    _require_verified_references(intent, identity)
    return identity


def _require_canonical_review_independence(
    store: Store, history: list[operations.JsonObject], reservation: operations.JsonObject,
    identity: CanonicalProviderIdentity,
) -> None:
    inputs, command = reservation.get("inputs"), reservation.get("command")
    if not isinstance(inputs, dict) or not isinstance(command, dict):
        raise operations.OperationRefusal("operation_review_identity_unverified")
    if inputs.get("role") not in {"REVIEW_NORMAL", "REVIEW_ADVERSE"}:
        return
    candidate = inputs.get("candidate_sha")
    if not isinstance(candidate, str):
        raise operations.OperationRefusal("operation_review_identity_unverified")
    lineage = require_independent_implementation_lineage(store, str(reservation["task_id"]), candidate, command)
    for origin in lineage["lineage_origins"]:
        prior = _verified_origin_identity(store, history, origin["execution_id"])
        if (identity.actor_reference == prior.actor_reference or identity.account_reference == prior.account_reference
                or identity.publisher == prior.publisher):
            raise operations.OperationRefusal("operation_review_not_independent")


def record_canonical_qualification(
    store: Store, intent: operations.DispatchIntent, identity: CanonicalProviderIdentity,
    *, image_sha256: str,
) -> operations.JsonObject:
    """Record qualification using an image digest proved by the trusted launcher."""
    with store.conn.atomic():
        history = operations._history(store)
        reserved = operations._intent(history, intent)
        _require_verified_references(reserved, identity)
        scoped = [item for item in history if item.get("intent_digest") == intent.intent_digest]
        if len(scoped) != 1 or scoped[0]["event"] != "process":
            raise operations.OperationRefusal("provider_canonical_process_unverified")
        if _intent_records(store, CANONICAL_QUALIFICATION, intent.intent_digest):
            raise operations.OperationRefusal("provider_canonical_evidence_invalid")
        qualified_at = time.time()
        command = _require_bound_readiness(store, reserved, qualified_at)
        _require_owned_executable(scoped[0], command, image_sha256)
        _require_canonical_review_independence(store, history, reserved, identity)
        receipt: operations.JsonObject = {
            "intent_digest": intent.intent_digest,
            "execution_id": intent.execution_id,
            "process_digest": scoped[0]["digest"],
            "readiness_digest": command["receipt_digest"],
            "actor_reference": identity.actor_reference,
            "account_reference": identity.account_reference,
            "publisher": identity.publisher,
            "image_sha256": image_sha256,
            "qualified_at": qualified_at,
        }
        receipt["receipt_digest"] = operations._digest(receipt)
        store.add_audit_event(CANONICAL_QUALIFICATION, receipt)
        return receipt


def require_current_canonical_qualification(
    store: Store, intent: operations.DispatchIntent, current_inputs: operations.OperationInputs | None,
) -> None:
    """Fence an owned turn against revoked evidence, authority drift, and stale readiness."""
    with store.conn.atomic():
        history = operations._history(store)
        reserved = operations._intent(history, intent)
        frozen = operations._input(reserved["inputs"])
        if current_inputs is None or operations._raw_inputs(frozen) != operations._raw_inputs(current_inputs):
            raise operations.OperationRefusal("provider_canonical_authority_changed")
        scoped = [row for row in history if row.get("intent_digest") == intent.intent_digest]
        if len(scoped) != 1 or scoped[0]["event"] != "process":
            raise operations.OperationRefusal("provider_canonical_process_unverified")
        _require_bound_readiness(store, reserved, time.time())
        identity = _verified_origin_identity(store, history, intent.execution_id)
        _require_canonical_review_independence(store, history, reserved, identity)


@dataclass(frozen=True)
class ClaudeValidationSnapshot:
    digest: str
    executed_checks: tuple[str, ...]


def claude_validation_snapshot(store: Store, project: Path, inputs: operations.OperationInputs) -> ClaudeValidationSnapshot:
    """Bind tool-free review to the latest exact validation under the current policy."""
    from .browser_evidence import browser_review_requirement
    from .validation import contract_with_current_profile_gates

    task, candidate = inputs.task_id, inputs.candidate_sha
    failure = "claude_turn_evidence_changed"
    record = store.contract_binding(task, candidate) if candidate is not None else None
    if record is None or candidate is None:
        raise operations.OperationRefusal(failure)
    try:
        bound = bound_contract_from_record(dict(record))
    except (ContractError, KeyError, TypeError) as exc:
        raise operations.OperationRefusal(failure) from exc
    if (bound.digest != inputs.contract_digest or bound.baseline_sha != inputs.baseline_sha
            or bound.candidate_sha != candidate or browser_review_requirement(store, project, task, candidate) is not None):
        raise operations.OperationRefusal(failure)
    effective, policy = contract_with_current_profile_gates(store, project, task, bound)
    required = {gate.name for gate in (*effective.gates, *invariant_gates(effective))}
    rows = store.conn.execute(
        "SELECT id, status, payload FROM evidence WHERE task_id=? AND candidate_sha=? AND kind=? "
        "ORDER BY created_at DESC, rowid DESC", (task, candidate, EvidenceKind.VALIDATION),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"], object_pairs_hook=operations._unique)
        except (TypeError, ValueError) as exc:
            raise operations.OperationRefusal(failure) from exc
        if not isinstance(payload, dict) or payload.get("contract_hash") != bound.digest:
            continue
        recorded_policy = payload.get("current_profile_validation")
        if policy is not None and (not isinstance(recorded_policy, dict) or recorded_policy.get("digest") != policy["digest"]):
            continue
        if (row["status"] != EvidenceStatus.PASSED
                or any(payload.get(key) != value for key, value in bound.evidence_payload().items())):
            break
        executed = _claude_executed_checks(payload, required)
        if executed is None:
            break
        digest = str(operations._digest({"id": row["id"], "payload": payload}))
        return ClaudeValidationSnapshot(digest, executed)
    raise operations.OperationRefusal(failure)


def _claude_executed_checks(payload: operations.JsonObject, required: set[str]) -> tuple[str, ...] | None:
    checks = payload.get("validation_checks")
    executed = checks.get("executed") if isinstance(checks, dict) and checks.get("missing") == [] else None
    gates = payload.get("gates")
    if (not isinstance(executed, list) or not all(isinstance(name, str) and name for name in executed)
            or not isinstance(gates, list)):
        return None
    passed = {gate["name"] for gate in gates if isinstance(gate, dict) and isinstance(gate.get("name"), str)
              and gate.get("status") == EvidenceStatus.PASSED and type(gate.get("returncode")) is int
              and gate["returncode"] == 0}
    return tuple(executed) if required.issubset(executed) and required.issubset(passed) else None


def _claude_review_binding(store: Store, intent: operations.DispatchIntent) -> operations.JsonObject:
    history = operations._history(store)
    reserved = operations._intent(history, intent)
    inputs = reserved.get("inputs")
    qualification = _intent_records(store, CANONICAL_QUALIFICATION, intent.intent_digest)
    if (not isinstance(inputs, dict) or inputs.get("role") not in {"REVIEW_NORMAL", "REVIEW_ADVERSE"}
            or not operations._hex(inputs.get("candidate_sha"), (40, 64)) or len(qualification) != 1):
        raise operations.OperationRefusal("provider_review_terminal_unverified")
    identity = _verified_origin_identity(store, history, intent.execution_id)
    if identity.publisher != "anthropic":
        raise operations.OperationRefusal("provider_review_terminal_unverified")
    return {"intent_digest": intent.intent_digest, "execution_id": intent.execution_id,
            "operation_digest": intent.operation_digest, "candidate_sha": inputs["candidate_sha"],
            "role": inputs["role"], "qualification_digest": qualification[0]["receipt_digest"]}


def record_bound_claude_review_package(
    store: Store, intent: operations.DispatchIntent, package_digest: str, validation_digest: str,
) -> None:
    if not operations._hex(package_digest, (64,)) or not operations._hex(validation_digest, (64,)):
        raise operations.OperationRefusal("provider_review_package_unverified")
    with store.conn.atomic():
        history = operations._history(store)
        if (any(item.get("intent_digest") == intent.intent_digest and item["event"] == "terminal" for item in history)
                or _intent_records(store, BOUND_REVIEW_PACKAGE, intent.intent_digest)):
            raise operations.OperationRefusal("provider_review_package_unverified")
        package = {**_claude_review_binding(store, intent), "package_digest": package_digest,
                   "validation_digest": validation_digest}
        package["receipt_digest"] = operations._digest(package)
        store.add_audit_event(BOUND_REVIEW_PACKAGE, package)


def _require_bound_review_package(
    store: Store, intent: operations.DispatchIntent, package_digest: str,
) -> operations.JsonObject:
    packages = _intent_records(store, BOUND_REVIEW_PACKAGE, intent.intent_digest)
    if len(packages) != 1 or not operations._hex(packages[0].get("validation_digest"), (64,)):
        raise operations.OperationRefusal("provider_review_package_unverified")
    expected = {**_claude_review_binding(store, intent), "package_digest": package_digest,
                "validation_digest": packages[0]["validation_digest"]}
    expected["receipt_digest"] = operations._digest(expected)
    if packages != [expected]:
        raise operations.OperationRefusal("provider_review_package_unverified")
    return expected


def record_bound_claude_review_result(
    store: Store, intent: operations.DispatchIntent, proof: ClaudeVerifiedReview,
) -> None:
    """Persist opaque proof from the trusted transport after exact turn verification."""
    if proof.intent_digest != intent.intent_digest or not all(operations._hex(value, (64,)) for value in (
        proof.package_digest, proof.proof_digest, proof.result_digest,
    )):
        raise operations.OperationRefusal("provider_review_terminal_unverified")
    with store.conn.atomic():
        history = operations._history(store)
        if any(item.get("intent_digest") == intent.intent_digest and item["event"] == "terminal" for item in history):
            raise operations.OperationRefusal("provider_review_terminal_unverified")
        if _intent_records(store, BOUND_REVIEW_RESULT, intent.intent_digest):
            raise operations.OperationRefusal("provider_review_terminal_unverified")
        verified = _verified_origin_identity(store, history, intent.execution_id)
        if verified.account_reference != _private_reference("anthropic:account", proof.account_id):
            raise operations.OperationRefusal("provider_review_terminal_account_mismatch")
        package = _require_bound_review_package(store, intent, proof.package_digest)
        receipt = {**_claude_review_binding(store, intent), "package_digest": proof.package_digest, "proof_digest": proof.proof_digest,
                   "result_digest": proof.result_digest,
                   "package_receipt_digest": package["receipt_digest"]}
        receipt["receipt_digest"] = operations._digest(receipt)
        store.add_audit_event(BOUND_REVIEW_RESULT, receipt)


def require_bound_approval_result(
    store: Store, intent: operations.DispatchIntent, *, project: Path, result_digest: str | None,
    handshake_required: bool = False,
) -> None:
    readiness = _intent_records(store, COMMAND_READINESS, intent.intent_digest)
    if not readiness:
        if handshake_required:
            raise operations.OperationRefusal("provider_review_terminal_unverified")
        return
    records = _intent_records(store, BOUND_REVIEW_RESULT, intent.intent_digest)
    if len(readiness) != 1 or len(records) != 1:
        raise operations.OperationRefusal("provider_review_terminal_unverified")
    expected = _claude_review_binding(store, intent)
    reserved = operations._intent(operations._history(store), intent)
    frozen = operations._input(reserved["inputs"])
    current = operations.current_review_inputs(store, project, frozen.task_id, str(expected["candidate_sha"]), frozen.role)
    if current is None or operations._raw_inputs(current) != operations._raw_inputs(frozen):
        raise operations.OperationRefusal("provider_review_terminal_authority_changed")
    record = records[0]
    package_digest, proof_digest = record.get("package_digest"), record.get("proof_digest")
    if (not isinstance(package_digest, str) or not operations._hex(package_digest, (64,))
            or not operations._hex(proof_digest, (64,)) or not operations._hex(result_digest, (64,))
            or record.get("result_digest") != result_digest):
        raise operations.OperationRefusal("provider_review_terminal_unverified")
    package = _require_bound_review_package(store, intent, package_digest)
    if claude_validation_snapshot(store, project, frozen).digest != package["validation_digest"]:
        raise operations.OperationRefusal("claude_turn_evidence_changed")
    expected.update(package_digest=package_digest, proof_digest=proof_digest, result_digest=result_digest,
                    package_receipt_digest=package["receipt_digest"])
    expected["receipt_digest"] = operations._digest(expected)
    if record != expected:
        raise operations.OperationRefusal("provider_review_terminal_unverified")
