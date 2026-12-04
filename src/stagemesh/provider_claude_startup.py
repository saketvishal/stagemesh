"""Private evidence for one owned, tool-free Claude review.

The caller must prove process isolation and ownership, installed SDK and CLI identity,
subscription settings, and current operation authority. Loopback authentication alone
cannot establish any of those prerequisites.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import socket
import subprocess
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Lock, Thread
from uuid import UUID, uuid4

from . import provider_operations as operations
from .contracts import BoundChangeContract
from .persistence import Store

_MAX_BODY_BYTES = 128 * 1024
_MAX_REVIEW_PACKAGE_BYTES = 96 * 1024
_METRICS = "/v1/metrics"
_LOGS = "/v1/logs"
_REVIEW_ROLES = {"REVIEW_NORMAL", "REVIEW_ADVERSE"}
_TURN_EVENTS = ("user_prompt", "api_request", "assistant_response")
_STRING_ATTRIBUTES = {
    "app.entrypoint",
    "client_request_id",
    "command_name",
    "event.name",
    "event.timestamp",
    "message.uuid",
    "model",
    "prompt.id",
    "request_id",
    "session.id",
    "start_type",
    "tool_use_id",
    "user.account_uuid",
}
_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SDK_FIELD_MISSING = object()


class ClaudeEvidenceRefused(ValueError):
    """The owned Claude session has no trustworthy proof for this action."""


@dataclass(frozen=True)
class ClaudeReviewPackage:
    intent_id: str
    role: str
    candidate_sha: str
    authority_digest: str
    digest: str
    text: str = field(repr=False)


def assemble_claude_review_package(
    store: Store, project: Path, intent: operations.DispatchIntent, review_instructions: str,
) -> ClaudeReviewPackage:
    """Freeze the exact text a tool-free reviewer can inspect, or refuse the route."""
    from .browser_evidence import browser_review_requirement
    from .contracts import bound_contract_from_record, invariant_gates
    from .domain import EvidenceStatus
    from .provider_identity_receipts import _current_intent
    from .validation import contract_with_current_profile_gates, current_validation_status

    reserved, _ = _current_intent(store, intent)
    inputs = operations._input(reserved["inputs"])
    candidate = inputs.candidate_sha
    if inputs.role not in _REVIEW_ROLES or candidate is None:
        raise ClaudeEvidenceRefused("Claude tool-free review requires an exact review intent")
    current = operations.current_review_inputs(store, project, inputs.task_id, candidate, inputs.role)
    if current is None or operations._raw_inputs(current) != operations._raw_inputs(inputs):
        raise ClaudeEvidenceRefused("Claude review authority changed")
    record = store.contract_binding(inputs.task_id, candidate)
    if record is None:
        raise ClaudeEvidenceRefused("Claude review has no exact candidate contract")
    bound = bound_contract_from_record(dict(record))
    if (bound.digest != inputs.contract_digest or bound.candidate_sha != candidate
            or bound.baseline_sha != inputs.baseline_sha):
        raise ClaudeEvidenceRefused("Claude review candidate contract changed")
    if browser_review_requirement(store, project, inputs.task_id, candidate) is not None:
        raise ClaudeEvidenceRefused("Claude tool-free review cannot inspect required browser captures")
    if current_validation_status(store, project, inputs.task_id, candidate, bound) != EvidenceStatus.PASSED:
        raise ClaudeEvidenceRefused("Claude review has no current exact validation result")
    effective_contract, policy = contract_with_current_profile_gates(store, project, inputs.task_id, bound)
    required_gates = {gate.name for gate in (*effective_contract.gates, *invariant_gates(effective_contract))}
    receipt = _validation_package(store, inputs.task_id, candidate, bound, policy, required_gates)
    patch = _text_candidate_diff(project, bound.baseline_sha, candidate)
    payload = {
        "instructions": review_instructions,
        "authority_digest": intent.operation_digest,
        "intent_digest": intent.intent_digest,
        "role": inputs.role,
        "baseline_sha": bound.baseline_sha,
        "candidate_sha": candidate,
        "objective": bound.contract.objective,
        "contract": json.loads(bound.canonical_json),
        "validation": receipt,
        "diff": patch,
    }
    packed = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    encoded = packed.encode("utf-8")
    if not review_instructions.strip() or len(encoded) > _MAX_REVIEW_PACKAGE_BYTES:
        raise ClaudeEvidenceRefused("Claude tool-free review package is empty or oversized")
    return ClaudeReviewPackage(
        intent.intent_digest, inputs.role, candidate, intent.operation_digest, hashlib.sha256(encoded).hexdigest(), packed,
    )


def _validation_package(
    store: Store, task: str, candidate: str, bound: BoundChangeContract,
    policy: dict[str, object] | None, required_gates: set[str],
) -> dict[str, object]:
    rows = store.conn.execute(
        "SELECT id, status, payload FROM evidence WHERE task_id=? AND candidate_sha=? AND kind='VALIDATION' "
        "ORDER BY created_at DESC, rowid DESC", (task, candidate),
    )
    for row in rows:
        try:
            payload = json.loads(row["payload"], object_pairs_hook=_unique_json_keys)
        except (TypeError, ValueError) as exc:
            raise ClaudeEvidenceRefused("Claude review validation evidence is malformed") from exc
        if not isinstance(payload, dict) or payload.get("contract_hash") != bound.digest:
            continue
        recorded = payload.get("current_profile_validation")
        if policy is not None and (not isinstance(recorded, dict) or recorded.get("digest") != policy["digest"]):
            continue
        if row["status"] != "PASSED" or any(payload.get(key) != value for key, value in bound.evidence_payload().items()):
            break
        return {
            "evidence_id": row["id"],
            "evidence_digest": operations._digest(payload),
            "contract_digest": bound.digest,
            "status": row["status"],
            "executed": _executed_package_gates(payload, required_gates),
        }
    raise ClaudeEvidenceRefused("Claude review package lacks complete validation evidence")


def _executed_package_gates(payload: dict[str, object], required_gates: set[str]) -> list[str]:
    checks = payload.get("validation_checks")
    executed = checks.get("executed") if isinstance(checks, dict) and checks.get("missing") == [] else None
    if not isinstance(executed, list) or not all(isinstance(gate, str) and gate for gate in executed):
        raise ClaudeEvidenceRefused("Claude review package lacks a complete validation plan")
    outcomes = payload.get("gates")
    if not isinstance(outcomes, list) or not required_gates.issubset(executed):
        raise ClaudeEvidenceRefused("Claude review package lacks required gate evidence")
    passed = {
        gate["name"] for gate in outcomes if isinstance(gate, dict) and isinstance(gate.get("name"), str)
        and gate.get("status") == "PASSED" and type(gate.get("returncode")) is int and gate["returncode"] == 0
    }
    if not required_gates.issubset(passed):
        raise ClaudeEvidenceRefused("Claude review package lacks required gate evidence")
    return executed


def _text_candidate_diff(project: Path, baseline: str, candidate: str) -> str:
    if not all(operations._hex(sha, (40, 64)) for sha in (baseline, candidate)):
        raise ClaudeEvidenceRefused("Claude review package has invalid Git identities")
    command = ["git", "-c", "core.longpaths=true", "diff", "--no-ext-diff", "--no-textconv",
               "--no-color", "--no-renames", "--submodule=short"]

    def capture(option: str) -> str:
        result = subprocess.run(
            [*command, option, baseline, candidate, "--"], cwd=project, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=20, check=True,
        )
        if len(result.stdout) > _MAX_REVIEW_PACKAGE_BYTES:
            raise ClaudeEvidenceRefused("Claude tool-free review package is oversized")
        return result.stdout.decode("utf-8", errors="strict")

    try:
        paths = capture("--numstat")
        if not paths or any(row.startswith("-\t") for row in paths.splitlines()):
            raise ClaudeEvidenceRefused("Claude tool-free review requires a complete text diff")
        patch = capture("--full-index")
        if any(row.startswith(("+Subproject commit ", "-Subproject commit ")) for row in patch.splitlines()):
            raise ClaudeEvidenceRefused("Claude tool-free review cannot inspect a submodule change")
        return patch
    except (subprocess.SubprocessError, OSError, UnicodeError):
        raise ClaudeEvidenceRefused("Claude review candidate diff is unavailable") from None


@dataclass(frozen=True)
class ClaudeReviewBinding:
    intent_id: str
    role: str
    authority_digest: str
    child_receipt_digest: str
    candidate_sha: str
    package_digest: str

    def validate(self) -> None:
        digests = (self.authority_digest, self.child_receipt_digest, self.package_digest)
        if (
            not self.intent_id
            or self.role not in _REVIEW_ROLES
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", self.candidate_sha)
            or not all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in digests)
        ):
            raise ClaudeEvidenceRefused("incomplete Claude review binding")

    def matches_package(self, package: ClaudeReviewPackage) -> bool:
        encoded = package.text.encode("utf-8")
        return (
            self.intent_id == package.intent_id and self.role == package.role
            and self.candidate_sha == package.candidate_sha and self.authority_digest == package.authority_digest
            and self.package_digest == package.digest == hashlib.sha256(encoded).hexdigest()
            and 0 < len(encoded) <= _MAX_REVIEW_PACKAGE_BYTES
        )


@dataclass(frozen=True, repr=False)
class ClaudeSdkReviewResult:
    """Projection of the owned SDK's sole top-level assistant and successful result.

    Both text digests derive independently from the owned messages before classification.
    """

    session_uuid: str
    assistant_message_uuid: str
    model: str
    assistant_text_digest: str
    result_text_digest: str


@dataclass(frozen=True)
class ClaudeSdkMessageTypes:
    """Exact message classes from the caller's verified installed Agent SDK."""

    assistant: type[object]
    result: type[object]
    text: type[object]


def project_claude_sdk_review(
    messages: Sequence[object],
    *,
    sdk_types: ClaudeSdkMessageTypes,
    expected_session_uuid: str,
    expected_model: str,
) -> ClaudeSdkReviewResult:
    """Project a complete post-input capture from the owned, pinned SDK session.

    Inspect the full private stream through its observed end. The SDK's
    receive_response() can stop at the first ResultMessage and cannot prove this.
    """
    if len(messages) != 2 or len({sdk_types.assistant, sdk_types.result, sdk_types.text}) != 3:
        raise ClaudeEvidenceRefused("Claude SDK review requires exactly two owned records")
    assistant, result = messages
    if type(assistant) is not sdk_types.assistant or type(result) is not sdk_types.result:
        raise ClaudeEvidenceRefused("Claude SDK review records are out of order or unexpected")
    try:
        session = _uuid(expected_session_uuid)
        message = _uuid(getattr(assistant, "uuid", None))
    except ValueError:
        raise ClaudeEvidenceRefused("Claude SDK review identity is invalid") from None
    if (
        not expected_model
        or getattr(assistant, "session_id", None) != session
        or getattr(result, "session_id", None) != session
        or getattr(assistant, "model", None) != expected_model
    ):
        raise ClaudeEvidenceRefused("Claude SDK review session or model changed")
    assistant_text = _sdk_assistant_text(assistant, sdk_types.text)
    result_text = _sdk_result_text(result, expected_model)
    if assistant_text != result_text:
        raise ClaudeEvidenceRefused("Claude SDK result does not match the exact assistant text")
    try:
        assistant_digest = hashlib.sha256(assistant_text.encode("utf-8")).hexdigest()
        result_digest = hashlib.sha256(result_text.encode("utf-8")).hexdigest()
    except UnicodeError:
        raise ClaudeEvidenceRefused("Claude SDK result text is not valid UTF-8") from None
    return ClaudeSdkReviewResult(session, message, expected_model, assistant_digest, result_digest)


def _sdk_assistant_text(assistant: object, text_type: type[object]) -> str:
    if (
        getattr(assistant, "parent_tool_use_id", _SDK_FIELD_MISSING) is not None
        or getattr(assistant, "error", _SDK_FIELD_MISSING) is not None
        or getattr(assistant, "stop_reason", _SDK_FIELD_MISSING) not in (None, "end_turn")
    ):
        raise ClaudeEvidenceRefused("Claude SDK assistant output is nested or incomplete")
    blocks = getattr(assistant, "content", None)
    if not isinstance(blocks, list) or not blocks:
        raise ClaudeEvidenceRefused("Claude SDK assistant has no review text")
    text_parts = []
    for block in blocks:
        text = getattr(block, "text", None)
        if type(block) is not text_type or not isinstance(text, str):
            raise ClaudeEvidenceRefused("Claude SDK review output must be text-only")
        text_parts.append(text)
    return "".join(text_parts)


def _sdk_result_text(result: object, expected_model: str) -> str:
    turns = getattr(result, "num_turns", None)
    if (
        getattr(result, "subtype", None) != "success"
        or getattr(result, "is_error", None) is not False
        or type(turns) is not int
        or turns != 1
        or getattr(result, "stop_reason", None) != "end_turn"
        or getattr(result, "terminal_reason", None) != "completed"
        or getattr(result, "origin", _SDK_FIELD_MISSING) not in (None, {"kind": "human"})
    ):
        raise ClaudeEvidenceRefused("Claude SDK result is not one successful completed review turn")
    forbidden_values = ("api_error_status", "deferred_tool_use", "structured_output")
    if any(getattr(result, name, _SDK_FIELD_MISSING) is not None for name in forbidden_values):
        raise ClaudeEvidenceRefused("Claude SDK result carries an error or an unsupported output")
    if any(
        getattr(result, name, _SDK_FIELD_MISSING) not in (None, [])
        for name in ("permission_denials", "errors")
    ):
        raise ClaudeEvidenceRefused("Claude SDK result carries errors or tool activity")
    model_usage = getattr(result, "model_usage", None)
    if model_usage is not None and (
        not isinstance(model_usage, dict) or set(model_usage) - {expected_model}
    ):
        raise ClaudeEvidenceRefused("Claude SDK result reports another model")
    text = getattr(result, "result", None)
    if not isinstance(text, str) or not text.strip():
        raise ClaudeEvidenceRefused("Claude SDK result has no review text")
    return text


@dataclass(frozen=True)
class ClaudeReviewProof:
    binding: ClaudeReviewBinding
    account_reference: str
    turn_reference: str
    response_digest: str


@dataclass(frozen=True, repr=False)
class _TurnEvent:
    sequence: int
    prompt_uuid: str
    message_uuid: str | None
    request_id: str | None


def _uuid(value: object) -> str:
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ClaudeEvidenceRefused("invalid Claude telemetry identifier")
    return value


def _integer(value: object) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        return int(value)
    raise ClaudeEvidenceRefused("invalid Claude telemetry integer")


def _event_timestamp_ns(value: object) -> int:
    if not isinstance(value, str):
        raise ClaudeEvidenceRefused("invalid Claude event timestamp")
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ClaudeEvidenceRefused("Claude event timestamp has no time zone")
    elapsed = timestamp - _UNIX_EPOCH
    return ((elapsed.days * 86_400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds) * 1_000


def _unique_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ClaudeEvidenceRefused("duplicate Claude telemetry keys")
    return obj


def _record(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ClaudeEvidenceRefused("invalid Claude telemetry object")
    return value


def _records(values: object) -> Iterator[dict[str, object]]:
    if not isinstance(values, list):
        raise ClaudeEvidenceRefused("invalid Claude telemetry records")
    for value in values:
        yield _record(value)


def _attributes(record: dict[str, object]) -> dict[str, object]:
    attributes: dict[str, object] = {}
    seen: set[str] = set()
    for entry in _records(record.get("attributes", [])):
        key = entry["key"]
        if not isinstance(key, str) or key in seen:
            raise ClaudeEvidenceRefused("invalid Claude telemetry attributes")
        seen.add(key)
        if key in _STRING_ATTRIBUTES:
            attributes[key] = _attribute_value(entry, "stringValue")
        elif key == "event.sequence":
            attributes[key] = _attribute_value(entry, "intValue")
    return attributes


def _attribute_value(entry: dict[str, object], type_name: str) -> object:
    value = _record(entry["value"])
    if len(value) != 1 or type_name not in value:
        raise ClaudeEvidenceRefused("unrecognized Claude telemetry attribute type")
    return value[type_name]


def _merged_attributes(resource: dict[str, object], record: dict[str, object]) -> dict[str, object]:
    attributes = _attributes(record)
    if any(attributes[key] != resource[key] for key in resource.keys() & attributes.keys()):
        raise ClaudeEvidenceRefused("conflicting Claude telemetry attributes")
    return resource | attributes


def claude_account_reference(reference_key: bytes, account_uuid: object) -> str:
    """Derive a stable private reference from an authenticated Claude account UUID."""
    return _reference(reference_key, "account", _uuid(account_uuid))


def _reference(key: bytes, purpose: str, *fields: str) -> str:
    message = json.dumps([purpose, *fields], ensure_ascii=True, separators=(",", ":"))
    return hmac.new(key, message.encode("ascii"), hashlib.sha256).hexdigest()


class ClaudeLaunchEvidence:
    """Collect a fresh authenticated startup and a single correlated review turn."""

    def __init__(
        self,
        *,
        expected_model: str,
        reference_key: bytes,
        expected_account_reference: str,
        lifetime_seconds: float,
    ) -> None:
        if (
            not expected_model
            or len(reference_key) < 32
            or not re.fullmatch(r"[0-9a-f]{64}", expected_account_reference)
            or not 0 < lifetime_seconds <= 3600
        ):
            raise ClaudeEvidenceRefused("invalid Claude launch evidence policy")
        self.session_uuid = str(uuid4())
        self._credential: str | None = "Bearer " + secrets.token_urlsafe(32)
        self._model = expected_model
        self._key = reference_key
        self._account = expected_account_reference
        self._created_ns = time.time_ns()
        self._deadline = time.monotonic() + lifetime_seconds
        self._startup = False
        self._receiver_claimed = False
        self._released_ns = 0
        self._binding: ClaudeReviewBinding | None = None
        self._input_uuid: str | None = None
        self._events: dict[str, _TurnEvent] = {}
        self._lock = Lock()

    def child_authorization(self) -> str:
        """Return the header for the owned child only."""
        with self._lock:
            self._require_open()
            assert self._credential is not None
            return self._credential

    def _require_open(self) -> None:
        if self._credential is None or time.monotonic() >= self._deadline:
            self._revoke()
            raise ClaudeEvidenceRefused("Claude launch evidence is closed")

    def _revoke(self) -> None:
        self._credential = None
        self._events.clear()
        self._input_uuid = None

    def close(self) -> None:
        with self._lock:
            self._revoke()

    def startup_account_reference(self) -> str:
        with self._lock:
            self._require_open()
            if not self._startup:
                raise ClaudeEvidenceRefused("authenticated Claude startup is missing")
            return self._account

    def release_turn(
        self, binding: ClaudeReviewBinding, input_message_uuid: str, package: ClaudeReviewPackage,
        *, revalidate: Callable[[], ClaudeReviewPackage],
    ) -> str:
        """Return the exact reviewed package for the single private SDK send."""
        with self._lock:
            self._require_open()
            if not self._startup or self._binding is not None:
                raise ClaudeEvidenceRefused("Claude input release is ineligible")
            binding.validate()
            if not binding.matches_package(package):
                raise ClaudeEvidenceRefused("Claude candidate package changed before release")
            if revalidate() != package:
                raise ClaudeEvidenceRefused("Claude candidate package is no longer current")
            self._require_open()
            self._input_uuid = _uuid(input_message_uuid)
            self._binding = binding
            self._released_ns = time.time_ns()
            return package.text

    def accept_result(
        self, current: ClaudeReviewBinding, result: ClaudeSdkReviewResult, *,
        revalidate: Callable[[], ClaudeReviewPackage],
    ) -> ClaudeReviewProof:
        with self._lock:
            self._require_open()
            try:
                if not current.matches_package(revalidate()):
                    raise ClaudeEvidenceRefused("Claude review binding changed")
                self._require_open()
                return self._result_proof(current, result)
            finally:
                self._revoke()

    def _result_proof(
        self, current: ClaudeReviewBinding, result: ClaudeSdkReviewResult
    ) -> ClaudeReviewProof:
        if self._binding is None or current != self._binding:
            raise ClaudeEvidenceRefused("Claude review binding changed")
        if self._events.keys() != set(_TURN_EVENTS):
            raise ClaudeEvidenceRefused("Claude turn correlation is incomplete")
        prompt, request, assistant = (self._events[name] for name in _TURN_EVENTS)
        if (
            not prompt.sequence < request.sequence < assistant.sequence
            or not prompt.prompt_uuid == request.prompt_uuid == assistant.prompt_uuid
            or prompt.message_uuid != self._input_uuid
            or request.request_id is None
            or request.request_id != assistant.request_id
            or assistant.message_uuid != result.assistant_message_uuid
            or result.session_uuid != self.session_uuid
            or result.model != self._model
            or not re.fullmatch(r"[0-9a-f]{64}", result.assistant_text_digest)
            or result.assistant_text_digest != result.result_text_digest
        ):
            raise ClaudeEvidenceRefused("Claude request does not bind the exact review result")
        turn = _reference(
            self._key,
            "review-turn",
            self.session_uuid,
            prompt.prompt_uuid,
            request.request_id,
            result.assistant_message_uuid,
            result.result_text_digest,
        )
        return ClaudeReviewProof(current, self._account, turn, result.result_text_digest)

    def receive(self, path: str, headers: Sequence[str], body: bytes) -> int:
        """Process one OTLP JSON envelope without retaining the original telemetry."""
        with self._lock:
            try:
                self._require_open()
            except ClaudeEvidenceRefused:
                return 403
            assert self._credential is not None
            if len(headers) != 1 or not hmac.compare_digest(
                headers[0].encode("utf-8"), self._credential.encode("ascii")
            ):
                return 403
            if path not in {_METRICS, _LOGS}:
                return 404
            try:
                if len(body) > _MAX_BODY_BYTES:
                    raise ClaudeEvidenceRefused("Claude telemetry envelope exceeds its bound")
                data = _record(json.loads(body, object_pairs_hook=_unique_json_keys))
                if path == _METRICS:
                    self._receive_metrics(data)
                else:
                    self._receive_logs(data)
            except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
                self._revoke()
                return 400
            return 200

    def _check_session(self, attributes: dict[str, object]) -> None:
        if (
            attributes["session.id"] != self.session_uuid
            or attributes["app.entrypoint"] != "sdk-py"
            or claude_account_reference(self._key, attributes["user.account_uuid"]) != self._account
        ):
            raise ClaudeEvidenceRefused("Claude telemetry session or account changed")

    def _receive_metrics(self, data: dict[str, object]) -> None:
        for group in _records(data["resourceMetrics"]):
            resource = _attributes(_record(group.get("resource", {})))
            for scope in _records(group["scopeMetrics"]):
                for metric in _records(scope["metrics"]):
                    if metric["name"] == "claude_code.session.count":
                        for point in _records(_record(metric["sum"])["dataPoints"]):
                            self._accept_startup(point, _merged_attributes(resource, point))

    def _accept_startup(self, point: dict[str, object], attributes: dict[str, object]) -> None:
        self._check_session(attributes)
        if (
            self._startup
            or self._binding is not None
            or attributes["start_type"] != "fresh"
            or not self._created_ns <= _integer(point["timeUnixNano"]) <= time.time_ns()
            or _integer(point["asInt"]) != 1
        ):
            raise ClaudeEvidenceRefused("Claude startup evidence is stale or ambiguous")
        self._startup = True

    def _receive_logs(self, data: dict[str, object]) -> None:
        for group in _records(data["resourceLogs"]):
            resource = _attributes(_record(group.get("resource", {})))
            for scope in _records(group["scopeLogs"]):
                for log in _records(scope["logRecords"]):
                    attributes = _merged_attributes(resource, log)
                    event = attributes.get("event.name")
                    if isinstance(event, str) and event in _TURN_EVENTS:
                        self._accept_turn_event(event, log, attributes)
                    elif event in {"api_error", "api_refusal", "tool_decision", "tool_result"}:
                        raise ClaudeEvidenceRefused(
                            "Claude review attempt exposed disallowed events"
                        )

    def _accept_turn_event(
        self, event: str, log: dict[str, object], attrs: dict[str, object]
    ) -> None:
        self._check_session(attrs)
        if (
            self._binding is None
            or event in self._events
            or not (
                self._released_ns
                <= _event_timestamp_ns(attrs["event.timestamp"])
                <= _integer(log["timeUnixNano"])
                <= time.time_ns()
            )
            or log.get("eventName", event) not in {event, f"claude_code.{event}"}
        ):
            raise ClaudeEvidenceRefused("Claude turn event is stale or ambiguous")
        prompt = _uuid(attrs["prompt.id"])
        sequence = _integer(attrs["event.sequence"])
        if sequence < 0:
            raise ClaudeEvidenceRefused("invalid Claude event sequence")
        if event == "user_prompt":
            if attrs.get("command_name") or _uuid(attrs["message.uuid"]) != self._input_uuid:
                raise ClaudeEvidenceRefused("Claude prompt does not bind the owned input")
            self._events[event] = _TurnEvent(sequence, prompt, self._input_uuid, None)
            return
        self._accept_response_event(event, attrs, sequence, prompt)

    def _accept_response_event(
        self, event: str, attrs: dict[str, object], sequence: int, prompt: str
    ) -> None:
        request = attrs["request_id"]
        if not isinstance(request, str) or not re.fullmatch(r"req_[A-Za-z0-9_-]{1,160}", request):
            raise ClaudeEvidenceRefused("invalid Claude request identifier")
        if attrs["model"] != self._model or attrs.get("tool_use_id"):
            raise ClaudeEvidenceRefused("Claude model or tool-free route changed")
        if event == "api_request":
            _uuid(attrs["client_request_id"])
            message = None
        else:
            message = _uuid(attrs["message.uuid"])
        self._events[event] = _TurnEvent(sequence, prompt, message, request)

    @contextmanager
    def receiver(self) -> Iterator[str]:
        """Serve one private loopback OTLP HTTP/JSON receiver until cleanup."""
        with self._lock:
            self._require_open()
            if self._receiver_claimed:
                raise ClaudeEvidenceRefused("Claude launch already has a receiver")
            self._receiver_claimed = True

        with _TelemetryServer(self) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}"
            finally:
                self.close()
                server.disconnect()
                server.shutdown()
                thread.join()


class _TelemetryHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        lengths = self.headers.get_all("Content-Length", [])
        if (
            len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,6}", lengths[0])
            or int(lengths[0]) > _MAX_BODY_BYTES
            or self.headers.get("Transfer-Encoding") is not None
            or self.headers.get_content_type() != "application/json"
            or self.headers.get("Content-Encoding") is not None
        ):
            self.send_response_only(400)
            self.end_headers()
            return
        server = self.server
        if not isinstance(server, _TelemetryServer):
            raise RuntimeError("Claude telemetry server is unavailable")
        status = server.evidence.receive(
            self.path,
            self.headers.get_all("Authorization", []),
            self.rfile.read(int(lengths[0])),
        )
        self.send_response_only(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        if status == 200:
            self.wfile.write(b"{}")

    def log_message(self, format: str, *args: object) -> None:
        # HTTP request details are private and must not appear on stderr.
        del format, args


class _TelemetryServer(HTTPServer):
    def __init__(self, evidence: ClaudeLaunchEvidence) -> None:
        super().__init__(("127.0.0.1", 0), _TelemetryHandler)
        self.evidence = evidence
        self.connection_lock = Lock()
        self.active: socket.socket | None = None
        self.closing = False

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        connection, address = super().get_request()
        connection.settimeout(0.5)
        with self.connection_lock:
            if self.closing:
                connection.close()
                raise OSError("Claude telemetry receiver is closing")
            self.active = connection
        return connection, address

    def disconnect(self) -> None:
        with self.connection_lock:
            self.closing = True
            if self.active is not None:
                try:
                    self.active.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def handle_error(self, request: object, client_address: object) -> None:
        del request, client_address
