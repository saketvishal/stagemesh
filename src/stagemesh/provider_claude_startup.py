"""Validate identity evidence from an owned Claude CLI telemetry stream."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import threading
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Self
from uuid import UUID, uuid4

if TYPE_CHECKING:
    from .execution import ProviderExchange, ProviderOwnerBoundary


PINNED_CLAUDE_AGENT_SDK = "0.2.87"
CLAUDE_OWNED_REVIEW_ARGS = ("--input-format", "stream-json", "--output-format", "stream-json")
_MAX_SDK_FRAME = 512 * 1024
_MAX_REVIEW_PACKAGE = 120_000
_PROTECTED_ATTRIBUTES = frozenset({
    "session.id", "user.account_uuid", "user.account_id", "event.name", "request_id", "model",
    "prompt.id", "message.uuid", "tool_use_id", "event.sequence",
})


class ClaudeIdentityUnavailable(RuntimeError):
    """The current CLI launch could not produce usable identity evidence."""


def claude_candidate_diff(checkout: Path, baseline: str, candidate: str) -> str:
    """Read a complete text diff while preserving its original line endings."""
    command = ["git", "-c", "core.longpaths=true", "diff", "--no-ext-diff", "--no-textconv",
               "--no-color", "--no-renames", "--submodule=short"]

    def capture(option: str) -> str:
        result = subprocess.run(
            [*command, option, baseline, candidate, "--"], cwd=checkout, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=15, check=True,
        )
        if len(result.stdout) > _MAX_REVIEW_PACKAGE:
            raise ClaudeIdentityUnavailable("claude_turn_package_oversized")
        return result.stdout.decode("utf-8", errors="strict")

    try:
        paths = capture("--numstat")
        if not paths or any(row.startswith("-\t") for row in paths.splitlines()):
            raise ClaudeIdentityUnavailable("claude_turn_patch_unavailable")
        patch = capture("--full-index")
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise ClaudeIdentityUnavailable("claude_turn_patch_unavailable") from exc
    if not patch.strip() or any(line.startswith(("+Subproject commit ", "-Subproject commit ")) for line in patch.splitlines()):
        raise ClaudeIdentityUnavailable("claude_turn_patch_unavailable")
    return patch


@dataclass(frozen=True, repr=False)
class ClaudeStartup:
    home: Path
    config_sha256: str
    account_reference: str
    model: str
    worker_sid_sha256: str

    @classmethod
    def from_readiness(cls, data: object, *, project: Path) -> ClaudeStartup:
        if os.name != "nt" or not isinstance(data, dict):
            raise ClaudeIdentityUnavailable("claude_startup_host_unqualified")
        required = {"home", "config_sha256", "account_reference", "model", "worker_sid_sha256",
                    "sdk_version", "isolation", "subscription"}
        if (data.keys() != required or any(not isinstance(value, str) or not value or value.strip() != value
                                           for value in data.values())
                or data["sdk_version"] != PINNED_CLAUDE_AGENT_SDK
                or data["isolation"] != "dedicated_windows_worker"
                or data["subscription"] != "claude.ai:firstParty"):
            raise ClaudeIdentityUnavailable("claude_startup_host_unqualified")
        for name in ("config_sha256", "account_reference", "worker_sid_sha256"):
            if len(data[name]) != 64 or any(part not in "0123456789abcdef" for part in data[name]):
                raise ClaudeIdentityUnavailable("claude_startup_host_unqualified")
        require_claude_agent_sdk()
        home = Path(data["home"])
        startup = cls(home, data["config_sha256"], data["account_reference"], data["model"], data["worker_sid_sha256"])
        try:
            if (not home.is_absolute() or home.resolve(strict=True) != home or not home.is_dir()
                    or home.is_relative_to(project.resolve()) or project.resolve().is_relative_to(home)
                    or home == Path.home().joinpath(".claude").resolve()):
                raise ClaudeIdentityUnavailable("claude_startup_home_unqualified")
            whoami = Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"
            identity = subprocess.check_output([str(whoami), "/user", "/fo", "csv", "/nh"], timeout=4)
            current_sid = identity.strip().rsplit(b",", 1)[-1].strip(b'"').decode("ascii")
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            if isinstance(exc, ClaudeIdentityUnavailable):
                raise
            raise ClaudeIdentityUnavailable("claude_startup_host_unqualified") from None
        if not current_sid.startswith("S-1-") or hashlib.sha256(current_sid.encode("ascii")).hexdigest() != startup.worker_sid_sha256:
            raise ClaudeIdentityUnavailable("claude_startup_worker_changed")
        startup.check_config()
        return startup

    def check_config(self) -> None:
        path = self.home / "settings.json"
        try:
            if path.resolve(strict=True) != path:
                raise ClaudeIdentityUnavailable("claude_startup_config_changed")
            with path.open("rb") as stream:
                data = stream.read(16 * 1024 + 1)
            if len(data) > 16 * 1024 or hashlib.sha256(data).hexdigest() != self.config_sha256:
                raise ClaudeIdentityUnavailable("claude_startup_config_changed")
            settings = json.loads(data, object_pairs_hook=_unique_otlp_fields)
            if not isinstance(settings, dict) or settings.keys() != {"disableAllHooks"} or settings["disableAllHooks"] is not True:
                raise ClaudeIdentityUnavailable("claude_startup_config_unapproved")
        except (OSError, ValueError):
            raise ClaudeIdentityUnavailable("claude_startup_config_changed") from None

    def command(self, executable: Path, launch: ClaudeLaunchTelemetry) -> list[str]:
        return [str(executable), *CLAUDE_OWNED_REVIEW_ARGS, "--print", "--verbose", "--model", self.model,
                "--session-id", launch.session_id, "--tools", "", "--system-prompt", "", "--setting-sources", "",
                "--safe-mode", "--no-chrome", "--no-session-persistence", "--disable-slash-commands",
                "--strict-mcp-config", "--settings", '{"disableAllHooks":true}']

    def environment(self, launch: ClaudeLaunchTelemetry) -> dict[str, str]:
        allowed = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP",
                   "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "HOMEDRIVE", "HOMEPATH"}
        values = {key: value for key, value in os.environ.items() if key.upper() in allowed}
        return {**values, **launch.environment(), "CLAUDE_CONFIG_DIR": str(self.home),
                "CLAUDE_CODE_ENTRYPOINT": "sdk-py"}


def _attributes(*groups: object) -> dict[str, str]:
    fields: dict[str, str] = {}
    for group in groups:
        if not isinstance(group, list):
            raise ClaudeIdentityUnavailable("claude_identity_invalid_attributes")
        for attribute in group:
            if not isinstance(attribute, dict):
                raise ClaudeIdentityUnavailable("claude_identity_invalid_attributes")
            name, wrapped = attribute.get("key"), attribute.get("value")
            if not isinstance(name, str) or not isinstance(wrapped, dict):
                raise ClaudeIdentityUnavailable("claude_identity_invalid_attributes")
            if name not in _PROTECTED_ATTRIBUTES:
                continue
            value = wrapped.get("stringValue")
            if name == "event.sequence" and set(wrapped) == {"intValue"}:
                number = wrapped["intValue"]
                value = str(number) if type(number) in (str, int) else None
            elif set(wrapped) != {"stringValue"}:
                value = None
            if not isinstance(value, str):
                raise ClaudeIdentityUnavailable("claude_identity_invalid_attributes")
            if name in fields:
                raise ClaudeIdentityUnavailable("claude_identity_conflicting_attributes")
            fields[name] = value
    return fields


def _members(container: object, key: str) -> list[dict[str, object]]:
    if not isinstance(container, dict):
        raise ClaudeIdentityUnavailable("claude_identity_invalid_batch")
    values = container.get(key, [])
    if not isinstance(values, list) or any(not isinstance(item, dict) for item in values):
        raise ClaudeIdentityUnavailable("claude_identity_invalid_batch")
    return values


def _resource_attributes(item: dict[str, object]) -> object:
    resource = item.get("resource", {})
    if not isinstance(resource, dict):
        raise ClaudeIdentityUnavailable("claude_identity_invalid_batch")
    return resource.get("attributes", [])


@dataclass(frozen=True, repr=False)
class ClaudeStartupIdentity:
    session_id: str
    account_field: str
    account_id: str

    @classmethod
    def from_metric(cls, session_id: str, metric_name: str, resource: object, datapoint: object) -> ClaudeStartupIdentity:
        if metric_name != "claude_code.session.count":
            raise ClaudeIdentityUnavailable("claude_identity_startup_metric_required")
        fields = _attributes(resource, datapoint)
        if not session_id or fields.get("session.id") != session_id:
            raise ClaudeIdentityUnavailable("claude_identity_session_mismatch")
        for account_field in ("user.account_uuid", "user.account_id"):
            account = fields.get(account_field)
            if account and account.isascii() and 0 < len(account) <= 512 and not any(c.isspace() for c in account):
                return cls(session_id, account_field, account)
        raise ClaudeIdentityUnavailable("claude_identity_account_missing")

    def verify_terminal_event(self, model: str, resource: object, event: object) -> None:
        fields = _attributes(resource, event)
        if fields.get("event.name") != "api_request" or not fields.get("request_id"):
            raise ClaudeIdentityUnavailable("claude_identity_terminal_missing")
        if fields.get("session.id") != self.session_id or fields.get(self.account_field) != self.account_id:
            raise ClaudeIdentityUnavailable("claude_identity_terminal_mismatch")
        if not model or fields.get("model") != model:
            raise ClaudeIdentityUnavailable("claude_identity_model_mismatch")


class ClaudeLaunchTelemetry:
    """Bound an authenticated OTLP receiver to one owned CLI launch."""

    _MAX_BODY = 1024 * 1024
    _MAX_EVENTS = 128

    def __init__(self) -> None:
        self.session_id = str(uuid4())
        self._token = secrets.token_urlsafe(32)
        self._condition = threading.Condition()
        self._startup: ClaudeStartupIdentity | None = None
        self._startup_taken = False
        self._accepting_turn = False
        self._failure: str | None = None
        self._events: list[tuple[object, object]] = []
        self._closed = False
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> Self:
        launch = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self) -> None:
                super().setup()
                self.connection.settimeout(2)

            def log_message(self, _format: str, *_args: object) -> None:
                pass

            def do_POST(self) -> None:
                status, response = 400, b""
                try:
                    authenticate_launch(self.headers.get_all("Authorization") or (), launch._token)
                except ClaudeIdentityUnavailable:
                    status = 403
                else:
                    try:
                        lengths = self.headers.get_all("Content-Length") or ()
                        length = int(lengths[0]) if len(lengths) == 1 else 0
                        if (self.path not in {"/v1/logs", "/v1/metrics"} or not 0 < length <= launch._MAX_BODY
                                or self.headers.get("Transfer-Encoding") or self.headers.get("Content-Encoding")
                                or self.headers.get_content_type() != "application/json"):
                            raise ValueError
                        body = self.rfile.read(length)
                        if len(body) != length:
                            raise ValueError
                        launch.receive(self.path, json.loads(body, object_pairs_hook=_unique_otlp_fields))
                        status, response = 200, b"{}"
                    except (AttributeError, ClaudeIdentityUnavailable, OSError, RecursionError, TypeError, ValueError):
                        with launch._condition:
                            launch._failure = "claude_identity_invalid_batch"
                            launch._condition.notify_all()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="claude-launch-telemetry", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        with self._condition:
            self._closed = True
            self._token = ""
            self._condition.notify_all()
        if self._server is not None and self._thread is not None:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join()

    def environment(self) -> dict[str, str]:
        if self._server is None or self._closed:
            raise ClaudeIdentityUnavailable("claude_identity_collector_inactive")
        origin = f"http://127.0.0.1:{self._server.server_port}"
        return {
            "CLAUDE_CODE_ENABLE_TELEMETRY": "1", "CLAUDE_CODE_MAX_RETRIES": "0",
            "OTEL_LOGS_EXPORTER": "otlp", "OTEL_METRICS_EXPORTER": "otlp", "OTEL_TRACES_EXPORTER": "none",
            "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json", "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer%20{self._token}",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": f"{origin}/v1/logs",
            "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": f"{origin}/v1/metrics",
            "OTEL_LOGS_EXPORT_INTERVAL": "1000", "OTEL_METRIC_EXPORT_INTERVAL": "1000",
            "OTEL_LOG_USER_PROMPTS": "0", "OTEL_LOG_ASSISTANT_RESPONSES": "0",
            "OTEL_LOG_TOOL_DETAILS": "0", "OTEL_LOG_RAW_API_BODIES": "0",
        }

    def receive(self, endpoint: str, payload: object) -> None:
        with self._condition:
            if self._closed or not isinstance(payload, dict):
                raise ClaudeIdentityUnavailable("claude_identity_invalid_batch")
            if endpoint == "/v1/metrics":
                self._receive_metrics(payload)
            elif endpoint == "/v1/logs" and self._accepting_turn:
                self._receive_logs(payload)
            self._condition.notify_all()

    def _receive_metrics(self, payload: dict[str, object]) -> None:
        for resource in _members(payload, "resourceMetrics"):
            attributes = _resource_attributes(resource)
            for scope in _members(resource, "scopeMetrics"):
                for metric in _members(scope, "metrics"):
                    if metric.get("name") == "claude_code.session.count":
                        for point in _members(metric.get("sum", {}), "dataPoints"):
                            self._record_startup(attributes, point.get("attributes", []))

    def _receive_logs(self, payload: dict[str, object]) -> None:
        for resource in _members(payload, "resourceLogs"):
            attributes = _resource_attributes(resource)
            for scope in _members(resource, "scopeLogs"):
                for event in _members(scope, "logRecords"):
                    fields = event.get("attributes", [])
                    binding = _attributes(attributes, fields)
                    if (binding.get("session.id") == self.session_id
                            and binding.get("event.name") in {"user_prompt", "assistant_response", "api_request"}):
                        if len(self._events) == self._MAX_EVENTS:
                            self._failure = "claude_turn_telemetry_limit"
                            return
                        self._events.append((attributes, fields))

    def _record_startup(self, resource: object, datapoint: object) -> None:
        if _attributes(resource, datapoint).get("session.id") != self.session_id:
            return
        identity = ClaudeStartupIdentity.from_metric(self.session_id, "claude_code.session.count", resource, datapoint)
        if self._startup is not None:
            if identity != self._startup:
                self._failure = "claude_identity_startup_ambiguous"
            return
        self._startup = identity

    def take_startup(self, timeout: float) -> ClaudeStartupIdentity:
        with self._condition:
            self._condition.wait_for(lambda: self._startup is not None or self._failure or self._closed, timeout)
            if self._failure or self._closed or self._startup is None or self._startup_taken:
                raise ClaudeIdentityUnavailable(self._failure or "claude_identity_startup_unverified")
            self._startup_taken = True
            return self._startup

    def begin_turn(self) -> None:
        with self._condition:
            if self._closed or self._failure or not self._startup_taken or self._accepting_turn:
                raise ClaudeIdentityUnavailable(self._failure or "claude_turn_not_authorized")
            self._accepting_turn = True

    def finish_events(self, timeout: float) -> tuple[tuple[object, object], ...]:
        """Allow bounded exporter delivery after the SDK result before freezing the evidence."""
        with self._condition:
            if not self._accepting_turn:
                raise ClaudeIdentityUnavailable("claude_turn_not_authorized")
            self._condition.wait_for(lambda: self._failure or self._closed, timeout)
            if self._failure or self._closed:
                raise ClaudeIdentityUnavailable(self._failure or "claude_identity_collector_inactive")
            self._accepting_turn = False
            self._closed = True
            self._token = ""
            return tuple(self._events)


def _unique_otlp_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("duplicate telemetry field")
        fields[key] = value
    return fields


def authenticate_launch(headers: Iterable[str], expected_bearer: str) -> None:
    values = tuple(headers)
    if len(values) != 1 or not expected_bearer or not values[0].isascii() or not expected_bearer.isascii():
        raise ClaudeIdentityUnavailable("claude_identity_unauthenticated_event")
    if not hmac.compare_digest(values[0], f"Bearer {expected_bearer}"):
        raise ClaudeIdentityUnavailable("claude_identity_unauthenticated_event")


def _uuid(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _sequence(event: dict[str, str]) -> int:
    value = event.get("event.sequence", "")
    if len(value) > 19 or not value.isascii() or not value.isdecimal():
        raise ClaudeIdentityUnavailable("claude_turn_sequence_missing")
    sequence = int(value)
    if sequence > 2**63 - 1:
        raise ClaudeIdentityUnavailable("claude_turn_sequence_missing")
    return sequence


def _one_event(events: list[dict[str, str]], name: str, field: str, key: str) -> dict[str, str]:
    matches = [event for event in events if event.get("event.name") == name and event.get(field) == key]
    if len(matches) != 1:
        raise ClaudeIdentityUnavailable("claude_turn_ambiguous_or_missing_event")
    return matches[0]


def exact_review_result_digest(result: str) -> str:
    return hashlib.sha256(result.encode("utf-8")).hexdigest()


@dataclass(frozen=True, repr=False)
class ClaudeVerifiedReview:
    intent_digest: str
    package_digest: str
    account_id: str
    result_digest: str
    proof_digest: str


@dataclass(frozen=True, repr=False)
class ClaudeReviewTurn:
    """The one permitted tool-free review, bound before writing to the child."""

    identity: ClaudeStartupIdentity
    user_uuid: str
    approved_model: str
    package_digest: str
    intent_digest: str

    def verify_result(
        self, authenticated_events: Iterable[tuple[object, object]],
        *, assistant: dict[str, object], result: dict[str, object],
    ) -> ClaudeVerifiedReview:
        """Return only an opaque proof for an exact, uniquely correlated turn."""
        assistant_uuid = self._verify_sdk_result(assistant, result)
        events = [_attributes(resource, attributes) for resource, attributes in authenticated_events]
        prompt = _one_event(events, "user_prompt", "message.uuid", self.user_uuid)
        response = _one_event(events, "assistant_response", "message.uuid", assistant_uuid)
        request_id = response.get("request_id")
        if not request_id:
            raise ClaudeIdentityUnavailable("claude_turn_request_mismatch")
        request = _one_event(events, "api_request", "request_id", request_id)
        self._verify_prompt_events(prompt, request, response, assistant_uuid)
        evidence = [self.package_digest, self.intent_digest, self.user_uuid, assistant_uuid,
                    self.identity.session_id, request["request_id"], self.approved_model, result["result"]]
        proof = hashlib.sha256(json.dumps(evidence, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
        return ClaudeVerifiedReview(self.intent_digest, self.package_digest, self.identity.account_id,
                                    exact_review_result_digest(str(result["result"])), proof)

    def _verify_sdk_result(self, assistant: dict[str, object], result: dict[str, object]) -> str:
        message = assistant.get("message")
        assistant_uuid = assistant.get("uuid")
        if (not _uuid(self.user_uuid) or not _uuid(assistant_uuid) or not isinstance(assistant_uuid, str)
                or assistant.get("type") != "assistant" or assistant.get("parent_tool_use_id") is not None
                or assistant.get("error") or assistant.get("aborted") or not isinstance(message, dict)
                or assistant.get("session_id") != self.identity.session_id):
            raise ClaudeIdentityUnavailable("claude_turn_assistant_unverified")
        if (result.get("type") != "result" or result.get("subtype") != "success" or result.get("is_error") is not False
                or type(result.get("num_turns")) is not int or result["num_turns"] != 1
                or result.get("session_id") != self.identity.session_id):
            raise ClaudeIdentityUnavailable("claude_turn_result_unverified")
        content = message.get("content")
        returned = result.get("result")
        if (not isinstance(returned, str) or not returned.strip() or message.get("model") != self.approved_model
                or content != [{"type": "text", "text": returned}]):
            raise ClaudeIdentityUnavailable("claude_turn_result_mismatch")
        return assistant_uuid

    def _verify_prompt_events(
        self, prompt: dict[str, str], request: dict[str, str], response: dict[str, str], assistant_uuid: str,
    ) -> None:
        for event in (prompt, request, response):
            if (event.get("session.id") != self.identity.session_id
                    or event.get(self.identity.account_field) != self.identity.account_id):
                raise ClaudeIdentityUnavailable("claude_turn_actor_mismatch")
        prompt_id = prompt.get("prompt.id")
        if (not _uuid(prompt_id) or prompt.get("message.uuid") != self.user_uuid
                or request.get("prompt.id") != prompt_id or response.get("prompt.id") != prompt_id):
            raise ClaudeIdentityUnavailable("claude_turn_input_mismatch")
        submitted, requested, returned = map(_sequence, (prompt, request, response))
        if min(requested, returned) <= submitted or requested == returned:
            raise ClaudeIdentityUnavailable("claude_turn_event_before_input")
        if (not request.get("request_id") or response.get("request_id") != request["request_id"]
                or response.get("message.uuid") != assistant_uuid or response.get("tool_use_id")
                or request.get("model") != self.approved_model or response.get("model") != self.approved_model):
            raise ClaudeIdentityUnavailable("claude_turn_request_mismatch")


def require_claude_agent_sdk() -> None:
    try:
        installed = version("claude-agent-sdk")
    except PackageNotFoundError:
        raise ClaudeIdentityUnavailable("claude_startup_sdk_unavailable") from None
    if installed != PINNED_CLAUDE_AGENT_SDK:
        raise ClaudeIdentityUnavailable("claude_startup_sdk_unqualified")


class _ClaudeSdkTransport:
    """The pinned SDK's transport interface over an already-bound child."""

    def __init__(self, proc: subprocess.Popen[str], owner: ProviderOwnerBoundary, session: str, package: str) -> None:
        self.proc = proc
        self.owner = owner
        self.session = session
        self.package = package
        self.input_uuid = str(uuid4())
        self.assistant: dict[str, object] | None = None
        self.result: dict[str, object] | None = None
        self._initialized = False
        self.released = False
        self._submitted = False

    async def connect(self) -> None:
        if self.proc.poll() is not None:
            raise ClaudeIdentityUnavailable("claude_startup_child_unavailable")

    def is_ready(self) -> bool:
        return self.proc.poll() is None and self.proc.stdin is not None and not self.proc.stdin.closed

    async def write(self, data: str) -> None:
        frame = json.loads(data, object_pairs_hook=_unique_otlp_fields)
        kind, request = frame.get("type"), frame.get("request")
        if (not self._initialized and kind == "control_request" and isinstance(request, dict)
                and request.get("subtype") == "initialize"):
            self._initialized = True
        elif (self.released and not self._submitted and kind == "user" and frame.get("uuid") == self.input_uuid
                and frame.get("session_id") == self.session
                and frame.get("message") == {"role": "user", "content": self.package}):
            self._submitted = True
        else:
            raise ClaudeIdentityUnavailable("claude_turn_unexpected_input")
        self.owner.require_turn_writable()
        assert self.proc.stdin is not None
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    async def read_messages(self) -> AsyncIterator[dict[str, object]]:
        assert self.proc.stdout is not None
        while line := await asyncio.to_thread(self.proc.stdout.readline, _MAX_SDK_FRAME + 1):
            if len(line) > _MAX_SDK_FRAME:
                raise ClaudeIdentityUnavailable("claude_turn_oversized_reply")
            frame = json.loads(line, object_pairs_hook=_unique_otlp_fields)
            if not isinstance(frame, dict):
                raise ClaudeIdentityUnavailable("claude_turn_unexpected_reply")
            kind = frame.get("type")
            if kind == "assistant" and self._submitted and self.assistant is None:
                self.assistant = frame
            elif kind == "result" and self._submitted and self.assistant is not None and self.result is None:
                self.result = frame
            elif kind == "system" and self._submitted and frame.get("subtype") == "init":
                if any(frame.get(key) for key in ("tools", "mcp_servers", "plugins", "agents")):
                    raise ClaudeIdentityUnavailable("claude_turn_tool_exposure")
            elif kind != "control_response":
                raise ClaudeIdentityUnavailable("claude_turn_unexpected_reply")
            yield frame

    async def end_input(self) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.close()

    async def close(self) -> None:
        await self.end_input()
        await asyncio.to_thread(self.proc.wait)

    async def input_message(self) -> AsyncIterator[dict[str, object]]:
        yield {"type": "user", "uuid": self.input_uuid, "session_id": self.session,
               "message": {"role": "user", "content": self.package}, "parent_tool_use_id": None}


async def _run_review_sdk(
    proc: subprocess.Popen[str], owner: ProviderOwnerBoundary, package: str, launch: ClaudeLaunchTelemetry, model: str,
    authorize: Callable[[ClaudeStartupIdentity], None], check_turn: Callable[[], None],
) -> tuple[_ClaudeSdkTransport, ClaudeStartupIdentity]:
    sdk = import_module("claude_agent_sdk")
    transport = _ClaudeSdkTransport(proc, owner, launch.session_id, package)
    client = sdk.ClaudeSDKClient(sdk.ClaudeAgentOptions(tools=[], model=model, strict_mcp_config=True), transport=transport)
    try:
        await client.connect()
        server = await client.get_server_info()
        if not isinstance(server, dict) or any(server.get(key) for key in ("tools", "mcpServers", "plugins", "agents")):
            raise ClaudeIdentityUnavailable("claude_startup_settings_unverified")
        identity = launch.take_startup(5)
        transport.owner.on_owner_thread(lambda: authorize(identity))
        transport.owner.on_owner_thread(check_turn)
        launch.begin_turn()
        transport.released = True
        await client.query(transport.input_message(), session_id=launch.session_id)
        async for _message in client.receive_response():
            if transport.result is not None:
                break
        return transport, identity
    finally:
        await client.disconnect()


def owned_claude_review_exchange(
    launch: ClaudeLaunchTelemetry, *, model: str, intent_digest: str, package_digest: str,
    authorize: Callable[[ClaudeStartupIdentity], None], check_turn: Callable[[], None],
    accept: Callable[[ClaudeVerifiedReview], None],
) -> ProviderExchange:
    """Drive the pinned SDK over the already-owned tool-free review child."""
    from .execution import ProviderProtocolRefusal
    from .provider_operations import OperationRefusal

    def exchange(proc: subprocess.Popen[str], package: str, owner: ProviderOwnerBoundary) -> tuple[str, str]:
        try:
            if (proc.stdin is None or proc.stdout is None or proc.stderr is not None
                    or not 0 < len(package.encode("utf-8")) <= _MAX_REVIEW_PACKAGE
                    or exact_review_result_digest(package) != package_digest):
                raise ClaudeIdentityUnavailable("claude_turn_package_unverified")
            require_claude_agent_sdk()
            transport, identity = asyncio.run(_run_review_sdk(proc, owner, package, launch, model, authorize, check_turn))
            assistant, result = transport.assistant, transport.result
            if assistant is None or result is None:
                raise ClaudeIdentityUnavailable("claude_turn_result_unverified")
            turn = ClaudeReviewTurn(identity, transport.input_uuid, model, package_digest, intent_digest)
            proof = turn.verify_result(launch.finish_events(3), assistant=assistant, result=result)
            owner.on_owner_thread(check_turn)
            owner.on_owner_thread(lambda: accept(proof))
            return str(result["result"]), ""
        except OperationRefusal as exc:
            raise ProviderProtocolRefusal(exc.code) from None
        except ClaudeIdentityUnavailable as exc:
            raise ProviderProtocolRefusal(str(exc)) from None
        finally:
            if proc.stdin is not None:
                proc.stdin.close()
            proc.wait()
            if proc.stdout is not None:
                proc.stdout.close()

    return exchange
