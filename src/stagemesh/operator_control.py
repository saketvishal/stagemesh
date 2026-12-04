"""Bounded loopback operator actions with signed, current-state-bound intents.

This module does not expose transport or remote-hosting policy.  The existing
activity projections remain read-only; an explicitly enabled local server may
use this contract to plan and confirm the small allowlist below.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any

from .audit import record_audit
from .config import AdverseReviewPolicy
from .config_edit import config_file_identity, config_replacement_witness
from .domain import TaskStatus
from .objective_roots import objective_root_reason
from .operator import execution_runtime_row
from .operator_actions import OperatorActionError, release_unknown_execution
from .persistence import Store
from .provider_model_pin import PinPublication, PinPublicationRefused, update_model_pin
from .queue_control import QUEUE_CONTROL_EVENT, latest_queue_control
from .recovery import resume_task
from .scheduling import _source_refusal_reason

CONTROL_CONTRACT = "stagemesh.operator-control/1"
CONTROL_RECEIPT_EVENT = "operator.control.receipt"
_PIN_PUBLICATION_EVENT = "operator.control.model_pin_publication"
_PIN_ACTION = "provider_pin_model"
CONTROL_TTL_SECONDS = 120
MAX_CONTROL_BODY_BYTES = 8 * 1024
ALLOWED_ACTIONS = frozenset(
    {"task_retry", "queue_pause", "queue_resume", "release_unknown_execution"}
)

_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,100}")
_TASK_ID = re.compile(r"[^\x00-\x1f\x7f]{1,200}")


class OperatorControlError(ValueError):
    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


class _ControlPublicationError(OperatorControlError, PinPublicationRefused):
    """Preserve operator refusal codes across the common config publisher."""


@dataclass(frozen=True)
class OperatorIntent:
    token: str
    action: str
    task_id: str | None
    execution_id: str | None
    reason: str | None
    idempotency_key: str
    issued_at: int
    expires_at: int
    state_digest: str
    target: str
    preconditions: tuple[str, ...]
    model_pin: dict[str, object] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract": CONTROL_CONTRACT,
            "intent": self.token,
            "action": self.action,
            "task_id": self.task_id,
            "execution_id": self.execution_id,
            "reason": self.reason,
            "idempotency_key": self.idempotency_key,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "state_digest": self.state_digest,
            "target": self.target,
            "preconditions": list(self.preconditions),
            **({"model_pin": self.model_pin} if self.model_pin is not None else {}),
        }


class OperatorControl:
    """Plan and confirm only typed actions against one project store."""

    def __init__(
        self,
        project_id: str,
        secret: str,
        *,
        now: Callable[[], float] = time.time,
        ttl_seconds: int = CONTROL_TTL_SECONDS,
        adverse_policy: AdverseReviewPolicy | None = None,
        project: Path | None = None,
    ):
        if not isinstance(project_id, str) or not _IDENTIFIER.fullmatch(project_id):
            raise ValueError("operator control project_id must be a bounded identifier")
        if not isinstance(secret, str) or len(secret) < 16:
            raise ValueError("operator control secret must contain at least 16 characters")
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 300:
            raise ValueError("operator control ttl_seconds must be between 1 and 300")
        self.project_id = project_id
        self._secret = secret.encode("utf-8")
        self._now = now
        self.ttl_seconds = ttl_seconds
        self.adverse_policy = adverse_policy
        self.project = project.resolve() if project is not None else None
        self._confirm_lock = Lock()

    @property
    def _actions(self) -> frozenset[str]:
        return ALLOWED_ACTIONS if self.project is None else ALLOWED_ACTIONS | {_PIN_ACTION}

    @property
    def csrf_token(self) -> str:
        return hmac.new(self._secret, b"stagemesh-control-csrf/v1", hashlib.sha256).hexdigest()

    def capabilities(self) -> dict[str, Any]:
        return {
            "contract": CONTROL_CONTRACT,
            "enabled": True,
            "project_id": self.project_id,
            "actions": sorted(self._actions),
            "ttl_seconds": self.ttl_seconds,
            "csrf_token": self.csrf_token,
        }

    def plan(self, store: Store, request: object) -> OperatorIntent:
        payload = _request(
            request,
            fields={"action", "task_id", "execution_id", "reason", "idempotency_key", "stage", "model"},
        )
        action = payload.get("action")
        if not isinstance(action, str) or action not in self._actions:
            raise OperatorControlError("action_not_allowed", "operator action is not allowed")
        if action != _PIN_ACTION and {"stage", "model"} & payload.keys():
            raise OperatorControlError("invalid_request", "operator control request fields are invalid")
        idempotency_key = payload.get("idempotency_key")
        if not isinstance(idempotency_key, str) or not _IDENTIFIER.fullmatch(idempotency_key):
            raise OperatorControlError(
                "invalid_idempotency_key", "idempotency_key must be a bounded identifier"
            )
        task_id = payload.get("task_id")
        execution_id = payload.get("execution_id")
        reason = payload.get("reason")
        model_pin = None
        if action == _PIN_ACTION:
            if {"task_id", "execution_id", "reason"} & payload.keys():
                raise OperatorControlError("invalid_request", "a model pin requires only its stage and proposed model")
            state_digest, model_pin = self._pin_preview(payload.get("stage"), payload.get("model"))
        elif action == "task_retry":
            if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
                raise OperatorControlError("invalid_task_id", "task_retry requires a bounded task_id")
            if execution_id is not None or reason is not None:
                raise OperatorControlError(
                    "unexpected_execution", "task_retry does not accept execution_id or reason"
                )
            _require_retry_eligible(store, task_id)
        elif action == "release_unknown_execution":
            if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
                raise OperatorControlError(
                    "invalid_task_id", "release_unknown_execution requires a bounded task_id"
                )
            if not isinstance(execution_id, str) or not _IDENTIFIER.fullmatch(execution_id):
                raise OperatorControlError(
                    "invalid_execution_id",
                    "release_unknown_execution requires a bounded execution_id",
                )
            reason = _reason(reason)
            _require_unknown_release_eligible(store, task_id, execution_id)
        elif task_id is not None or execution_id is not None or reason is not None:
            raise OperatorControlError(
                "unexpected_target", "queue actions do not accept task_id, execution_id, or reason"
            )
        issued = int(self._now())
        if model_pin is None:
            _require_queue_transition(store, action)
            state_digest = _state_digest(store, action, task_id, execution_id)
        signed = {
            "version": 1,
            "project_id": self.project_id,
            "action": action,
            "task_id": task_id,
            "execution_id": execution_id,
            "reason": reason,
            "idempotency_key": idempotency_key,
            "issued_at": issued,
            "expires_at": issued + self.ttl_seconds,
            "state_digest": state_digest,
            "nonce": secrets.token_hex(16),
            **({"model_pin": model_pin} if model_pin is not None else {}),
        }
        token = self._sign(signed)
        return OperatorIntent(
            token=token,
            action=str(action),
            task_id=task_id if isinstance(task_id, str) else None,
            execution_id=execution_id if isinstance(execution_id, str) else None,
            reason=reason if isinstance(reason, str) else None,
            idempotency_key=idempotency_key,
            issued_at=issued,
            expires_at=issued + self.ttl_seconds,
            state_digest=state_digest,
            target=(
                f"provider:codex:{model_pin['stage']}"
                if model_pin is not None
                else f"execution:{execution_id}"
                if execution_id is not None
                else f"task:{task_id}"
                if task_id is not None
                else f"queue:{self.project_id}"
            ),
            preconditions=_preconditions(action),
            model_pin=model_pin,
        )

    def confirm(self, store: Store, token: object) -> dict[str, Any]:
        payload = self._verify(token)
        with self._confirm_lock:
            if payload["action"] == _PIN_ACTION:
                return self._confirm_pin(store, token, payload)
            # Store-only actions commit their mutation and receipt together.
            with store.conn.atomic():
                self._require_unexpired(payload["expires_at"])
                return self._confirm_verified(store, token, payload)

    def _confirm_verified(
        self,
        store: Store,
        token: object,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        idempotency_key = str(payload["idempotency_key"])
        fingerprint = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        prior = _receipt(store, idempotency_key)
        if prior is not None:
            return _replay_receipt(prior, fingerprint)
        if _pin_publication(store, idempotency_key) is not None:
            raise _idempotency_conflict()
        action = str(payload["action"])
        task_id = payload.get("task_id")
        execution_id = payload.get("execution_id")
        reason = payload.get("reason")
        if _state_digest(store, action, task_id, execution_id) != payload["state_digest"]:
            raise OperatorControlError(
                "stale_intent", "recorded project state changed after the plan", status=409
            )
        result = _execute(
            store,
            action,
            task_id,
            execution_id,
            reason,
            self.adverse_policy,
        )
        receipt = self._receipt_payload(payload, fingerprint, result)
        record_audit(store, CONTROL_RECEIPT_EVENT, receipt)
        return receipt

    def _receipt_payload(
        self, payload: dict[str, Any], fingerprint: str, result: dict[str, object],
    ) -> dict[str, Any]:
        return {
            "contract": CONTROL_CONTRACT,
            "status": "ACCEPTED",
            "project_id": self.project_id,
            "action": payload["action"],
            "task_id": payload["task_id"],
            "execution_id": payload["execution_id"],
            "reason": payload["reason"],
            "idempotency_key": payload["idempotency_key"],
            "intent_fingerprint": fingerprint,
            "result": result,
            "recorded_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "replayed": False,
        }

    def _pin_preview(self, stage: object, model: object) -> tuple[str, dict[str, object]]:
        if self.project is None or not isinstance(stage, str) or not isinstance(model, str):
            raise OperatorControlError("invalid_model_pin", "a model pin requires a valid stage and proposed model")
        code, preview = update_model_pin(self.project, "codex", stage, model, None)
        if code:
            raise OperatorControlError("model_pin_refused", "the proposed Codex stage pin is unavailable", status=409)
        revision = preview.pop("revision")
        preview.pop("status")
        return str(revision), preview

    def _confirm_pin(self, store: Store, token: object, payload: dict[str, Any]) -> dict[str, Any]:
        assert self.project is not None
        key = payload["idempotency_key"]
        expires = payload["expires_at"]
        fingerprint = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        self._require_unexpired(expires)
        prior = _receipt(store, key)
        if prior is not None:
            return _replay_receipt(prior, fingerprint)
        pending = _pin_publication(store, key)
        if pending is not None:
            return _replay_receipt(self._recover_pin(pending, key), fingerprint)
        pin = payload["model_pin"]
        result = {**pin, "revision": payload["state_digest"], "status": "SAVED"}
        receipt = self._receipt_payload(payload, fingerprint, result)
        marker = _PinPublicationGuard(store, key, receipt, lambda: self._require_unexpired(expires))
        code, saved = update_model_pin(
            self.project, "codex", pin["stage"], pin["new_model_id"], payload["state_digest"],
            publication=PinPublication(
                marker.prepare, marker.check_staged, marker.check_staged_identity,
                marker.verify_witness, marker.require_unexpired,
            ),
        )
        if code:
            raise OperatorControlError("stale_intent", "the exact Codex stage pin changed after preview", status=409)
        if saved != result:
            # The same pin is a read-only no-op. It has no staged replacement to witness.
            if saved != {**result, "status": "UNCHANGED"}:
                raise _unverifiable_pin()
            self._require_unexpired(expires)
            receipt = {**receipt, "result": saved}
        with store.conn.atomic():
            prior = _receipt(store, key)
            if prior is not None:
                return _replay_receipt(prior, fingerprint)
            if marker.record is None and _pin_publication(store, key) is not None:
                raise _idempotency_conflict()
            record_audit(store, CONTROL_RECEIPT_EVENT, receipt)
        return receipt

    def _recover_pin(self, pending: dict[str, Any], key: str) -> dict[str, Any]:
        if self.project is None:
            raise _unverifiable_pin()
        try:
            witness = config_replacement_witness(self.project / ".stagemesh" / "config.json")
        except (OSError, ValueError):
            raise _unverifiable_pin() from None
        receipt = pending.get("receipt")
        if witness is None or pending.get("witness") != list(witness) or not isinstance(receipt, dict):
            raise _unverifiable_pin()
        if receipt.get("project_id") != self.project_id or receipt.get("idempotency_key") != key or receipt.get("action") != _PIN_ACTION:
            raise _unverifiable_pin()
        return receipt

    def receipt(self, store: Store, idempotency_key: object) -> dict[str, Any] | None:
        if not isinstance(idempotency_key, str) or not _IDENTIFIER.fullmatch(idempotency_key):
            raise OperatorControlError(
                "invalid_idempotency_key", "idempotency_key must be a bounded identifier"
            )
        prior = _receipt(store, idempotency_key)
        if prior is not None or self.project is None:
            return prior
        publication = _pin_publication(store, idempotency_key)
        if publication is None:
            return None
        try:
            return self._recover_pin(publication, idempotency_key)
        except OperatorControlError:
            return None

    def _sign(self, payload: dict[str, Any]) -> str:
        body = _b64(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        signature = _b64(hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest())
        return body + "." + signature

    def _verify(self, token: object) -> dict[str, Any]:
        if not isinstance(token, str) or len(token) > 4096 or token.count(".") != 1:
            raise OperatorControlError("invalid_intent", "operator intent is malformed")
        body, signature = token.split(".", 1)
        expected = _b64(hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            raise OperatorControlError("invalid_intent", "operator intent signature is invalid")
        try:
            payload = json.loads(_unb64(body))
        except (ValueError, UnicodeError) as exc:
            raise OperatorControlError("invalid_intent", "operator intent payload is invalid") from exc
        expected_fields = {
            "version",
            "project_id",
            "action",
            "task_id",
            "execution_id",
            "reason",
            "idempotency_key",
            "issued_at",
            "expires_at",
            "state_digest",
            "nonce",
        }
        if not isinstance(payload, dict):
            raise OperatorControlError("invalid_intent", "operator intent fields are invalid")
        if payload.get("action") == _PIN_ACTION:
            expected_fields.add("model_pin")
        if set(payload) != expected_fields:
            raise OperatorControlError("invalid_intent", "operator intent fields are invalid")
        if payload.get("version") != 1 or payload.get("project_id") != self.project_id:
            raise OperatorControlError("invalid_intent", "operator intent identity does not match")
        action = payload.get("action")
        if not isinstance(action, str) or action not in self._actions:
            raise OperatorControlError("invalid_intent", "operator intent action is invalid")
        if not isinstance(payload.get("idempotency_key"), str) or not _IDENTIFIER.fullmatch(
            payload["idempotency_key"]
        ):
            raise OperatorControlError("invalid_intent", "operator intent idempotency is invalid")
        if not isinstance(payload.get("state_digest"), str) or not re.fullmatch(
            r"[0-9a-f]{64}", payload["state_digest"]
        ):
            raise OperatorControlError("invalid_intent", "operator intent state identity is invalid")
        expires_at = payload.get("expires_at")
        issued_at = payload.get("issued_at")
        if type(issued_at) is not int or type(expires_at) is not int or expires_at <= issued_at:
            raise OperatorControlError("invalid_intent", "operator intent time bounds are invalid")
        self._require_unexpired(expires_at)
        return payload

    def _require_unexpired(self, expires_at: int) -> None:
        if self._now() > expires_at:
            raise _ControlPublicationError("expired_intent", "operator intent has expired", status=409)


def _request(value: object, *, fields: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) - fields:
        raise OperatorControlError("invalid_request", "operator control request fields are invalid")
    return value


def _preconditions(action: str) -> tuple[str, ...]:
    if action == _PIN_ACTION:
        return (
            "Codex and its explicit stage command are still authorized",
            "the exact configuration and executable identities still match the preview",
            "the confirmation is still active at publication",
        )
    if action == "task_retry":
        return (
            "task is BLOCKED",
            "task has no active claim or running execution",
            "task is not an objective root",
            "recorded source remains eligible",
            "recorded task state still matches this plan",
        )
    if action == "release_unknown_execution":
        return (
            "operator verified the recorded process is dead",
            "execution still belongs to the exact task",
            "execution is still RUNNING with UNKNOWN process identity",
            "no live matching process is observed",
            "recorded task and execution state still match this plan",
        )
    expected = "not already paused" if action == "queue_pause" else "currently paused or stopped"
    return (f"queue is {expected}", "recorded queue state still matches this plan")


def _require_retry_eligible(store: Store, task_id: str) -> None:
    task = store.get_task(task_id)
    if task is None:
        raise OperatorControlError("task_not_found", "task was not found", status=404)
    if task["status"] != TaskStatus.BLOCKED:
        raise OperatorControlError("task_not_blocked", "task is not blocked", status=409)
    if store.has_active_claim(task_id) or any(
        row["task_id"] == task_id for row in store.running_executions()
    ):
        raise OperatorControlError("task_owned", "task has active execution ownership", status=409)
    root_reason = objective_root_reason(store, task)
    if root_reason:
        raise OperatorControlError("objective_root", "objective roots require child planning", status=409)
    refusal = _source_refusal_reason(store, task)
    if refusal:
        raise OperatorControlError("source_ineligible", "recorded source eligibility refuses retry", status=409)


def _require_queue_transition(store: Store, action: str) -> None:
    if action in {"task_retry", "release_unknown_execution"}:
        return
    latest = latest_queue_control(store)
    state = str(latest.get("state")) if latest else "running"
    if action == "queue_pause" and state == "paused":
        raise OperatorControlError("queue_already_paused", "queue admission is already paused", status=409)
    if action == "queue_resume" and state not in {"paused", "stopped"}:
        raise OperatorControlError("queue_not_paused", "queue admission is not paused", status=409)


def _state_digest(
    store: Store,
    action: str,
    task_id: object,
    execution_id: object = None,
) -> str:
    if action == "task_retry" and isinstance(task_id, str):
        task = store.get_task(task_id)
        candidate = store.latest_candidate(task_id)
        state: dict[str, Any] = {
            "task_id": task_id,
            "task": None
            if task is None
            else {
                "stage": str(task["stage"]),
                "status": str(task["status"]),
                "updated_at": task["updated_at"],
            },
            "candidate_sha": None if candidate is None else str(candidate["sha"]),
            "active_claim": store.has_active_claim(task_id),
            "running_executions": sum(
                1 for row in store.running_executions() if row["task_id"] == task_id
            ),
        }
    elif (
        action == "release_unknown_execution"
        and isinstance(task_id, str)
        and isinstance(execution_id, str)
    ):
        execution = _require_unknown_release_eligible(store, task_id, execution_id)
        task = store.get_task(task_id)
        state = {
            "task_id": task_id,
            "task": None
            if task is None
            else {
                "stage": str(task["stage"]),
                "status": str(task["status"]),
                "updated_at": task["updated_at"],
            },
            "execution": {
                "id": execution_id,
                "task_id": str(execution["task_id"]),
                "kind": str(execution["kind"]),
                "status": str(execution["status"]),
                "claim_id": execution["claim_id"],
                "updated_at": execution["updated_at"],
                "process_state": "UNKNOWN",
            },
        }
    else:
        latest = latest_queue_control(store)
        state = {
            "queue_state": "running" if latest is None else str(latest.get("state")),
            "queue_rowid": None if latest is None else int(latest["rowid"]),
        }
    canonical = json.dumps(state, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _execute(
    store: Store,
    action: str,
    task_id: object,
    execution_id: object,
    reason: object,
    adverse_policy: AdverseReviewPolicy | None,
) -> dict[str, Any]:
    if action == "task_retry" and isinstance(task_id, str):
        _require_retry_eligible(store, task_id)
        result = resume_task(store, task_id, adverse_policy=adverse_policy)
        task = store.get_task(task_id)
        candidate = store.latest_candidate(task_id)
        audit: dict[str, object] = {"task_id": task_id, "stage": str(task["stage"])}
        if candidate is not None:
            audit["candidate_sha"] = str(candidate["sha"])
        record_audit(store, "task.operator_retry_requested", audit)
        return {"task_id": task_id, "status": str(task["status"]), **result}
    if (
        action == "release_unknown_execution"
        and isinstance(task_id, str)
        and isinstance(execution_id, str)
        and isinstance(reason, str)
    ):
        try:
            result = release_unknown_execution(store, task_id, execution_id, reason)
        except OperatorActionError as exc:
            raise OperatorControlError(
                "action_refused",
                "execution changed or is no longer eligible for release",
                status=409,
            ) from exc
        if result.action != "RELEASED_BY_OPERATOR":
            raise OperatorControlError(
                "action_refused",
                "execution changed before it could be released",
                status=409,
            )
        return {
            "task_id": task_id,
            "execution_id": execution_id,
            "execution_kind": result.kind,
            "process_state": result.process_state,
            "outcome": result.action,
        }
    state = "paused" if action == "queue_pause" else "resumed"
    record_audit(
        store,
        QUEUE_CONTROL_EVENT,
        {
            "state": state,
            "reason": "operator control confirmation",
            "source": "operator-control",
            "terminate_running": False,
            "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
        },
    )
    return {"queue_state": state}


def _reason(value: object) -> str:
    if not isinstance(value, str):
        raise OperatorControlError(
            "invalid_reason", "release_unknown_execution requires a non-empty reason"
        )
    reason = value.strip()
    if not reason or len(reason) > 500 or any(ord(char) < 0x20 or ord(char) == 0x7F for char in reason):
        raise OperatorControlError(
            "invalid_reason", "reason must be 1 to 500 characters without control characters"
        )
    return reason


def _require_unknown_release_eligible(
    store: Store,
    task_id: str,
    execution_id: str,
) -> Any:
    task = store.get_task(task_id)
    if task is None:
        raise OperatorControlError("task_not_found", "task was not found", status=404)
    execution = store.conn.execute(
        "SELECT * FROM executions WHERE id=?",
        (execution_id,),
    ).fetchone()
    if execution is None:
        raise OperatorControlError("execution_not_found", "execution was not found", status=404)
    if str(execution["task_id"]) != task_id:
        raise OperatorControlError(
            "execution_task_mismatch", "execution does not belong to the exact task", status=409
        )
    if str(execution["status"]) != "RUNNING":
        raise OperatorControlError(
            "execution_not_running", "execution is no longer running", status=409
        )
    process_state = str(execution_runtime_row(store, execution)["process_state"])
    if process_state == "LIVE":
        raise OperatorControlError(
            "execution_live", "a live matching process is observed and cannot be released", status=409
        )
    if process_state == "DEAD":
        raise OperatorControlError(
            "execution_dead",
            "execution is provably dead and must use ordinary stale recovery",
            status=409,
        )
    if process_state != "UNKNOWN":
        raise OperatorControlError(
            "execution_not_unknown", "execution identity is not currently unknown", status=409
        )
    return execution


def _receipt(store: Store, idempotency_key: str) -> dict[str, Any] | None:
    for row in _control_records(store, CONTROL_RECEIPT_EVENT, idempotency_key):
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("idempotency_key") == idempotency_key:
            return payload
    return None


def _control_records(store: Store, event: str, idempotency_key: str) -> list[sqlite3.Row]:
    return store.conn.execute(
        "SELECT payload FROM audit_events WHERE event_type=? "
        "AND CASE WHEN json_valid(payload) THEN json_extract(payload, '$.idempotency_key') END=? "
        "ORDER BY created_at DESC,rowid DESC LIMIT 2",
        (event, idempotency_key),
    ).fetchall()


def _pin_publication(store: Store, key: str) -> dict[str, Any] | None:
    rows = _control_records(store, _PIN_PUBLICATION_EVENT, key)
    if not rows:
        return None
    if len(rows) != 1:
        raise _unverifiable_pin()
    record = json.loads(rows[0]["payload"])
    if not isinstance(record, dict) or record.keys() != {"idempotency_key", "witness", "receipt", "digest"}:
        raise _unverifiable_pin()
    payload = {field: record[field] for field in ("idempotency_key", "witness", "receipt")}
    if record["digest"] != _pin_marker_digest(payload):
        raise _unverifiable_pin()
    return record


def _pin_marker_digest(marker: dict[str, Any]) -> str:
    encoded = json.dumps(marker, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _unverifiable_pin() -> OperatorControlError:
    return _ControlPublicationError("publication_unverifiable", "the model pin publication could not be verified", status=409)


def _idempotency_conflict() -> OperatorControlError:
    return _ControlPublicationError(
        "idempotency_conflict", "idempotency_key is already bound to a different intent", status=409,
    )


def _replay_receipt(receipt: dict[str, Any], fingerprint: str) -> dict[str, Any]:
    if receipt.get("intent_fingerprint") != fingerprint:
        raise _idempotency_conflict()
    return {**receipt, "replayed": True}


@dataclass
class _PinPublicationGuard:
    store: Store
    key: str
    receipt: dict[str, Any]
    require_unexpired: Callable[[], None]
    record: dict[str, Any] | None = None
    staged: Path | None = None
    staged_identity: tuple[int, ...] = ()

    def prepare(self, staged: Path, expected_digest: str) -> None:
        identity = config_file_identity(staged)
        witness = config_replacement_witness(staged)
        if witness is None or witness != (list(identity[:-1]), expected_digest):
            raise _unverifiable_pin()
        record = {"idempotency_key": self.key, "witness": list(witness), "receipt": self.receipt}
        record["digest"] = _pin_marker_digest(record)
        try:
            with self.store.conn.atomic():
                self.require_unexpired()
                if _receipt(self.store, self.key) is not None or _pin_publication(self.store, self.key) is not None:
                    raise _idempotency_conflict()
                record_audit(self.store, _PIN_PUBLICATION_EVENT, record)
        except sqlite3.Error as exc:
            raise _unverifiable_pin() from exc
        self.record, self.staged, self.staged_identity = record, staged, identity

    def check_staged(self) -> None:
        if self.staged is None:
            raise _unverifiable_pin()
        self.verify_witness(self.staged)

    def check_staged_identity(self) -> None:
        try:
            identity = config_file_identity(self.staged) if self.staged is not None else ()
        except (OSError, ValueError) as exc:
            raise _unverifiable_pin() from exc
        if not identity or identity != self.staged_identity:
            raise _unverifiable_pin()

    def verify_witness(self, path: Path) -> None:
        try:
            if self.record is None or _pin_publication(self.store, self.key) != self.record:
                raise _unverifiable_pin()
            witness = config_replacement_witness(path)
            if witness is None or list(witness) != self.record["witness"]:
                raise _unverifiable_pin()
        except PinPublicationRefused:
            raise
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise _unverifiable_pin() from exc


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
