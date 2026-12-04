from __future__ import annotations

import hashlib
import http.client
import json
import socket
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from stagemesh import provider_claude_startup as claude


@dataclass
class Clock:
    ns: int = 1_800_000_000_000_000_000
    elapsed: float = 0

    def tick(self, seconds: int = 1) -> None:
        self.ns += seconds * 1_000_000_000
        self.elapsed += seconds


def attrs(**values: str | int) -> list:
    return [
        {
            "key": key.replace("__", "."),
            "value": {"stringValue": value} if isinstance(value, str) else {"intValue": value},
        }
        for key, value in values.items()
    ]


def raw(payload: dict) -> bytes:
    return json.dumps(payload).encode()


@pytest.mark.parametrize("variation", [
    "exact", "evidence_changed", "missing", "wrong_candidate", "binary", "oversized",
    "wrong_validation_binding", "required_gate_missing", "invariant_gate_missing", "crlf",
])
def test_tool_free_package_uses_only_the_exact_candidate_and_current_validation(tmp_path, monkeypatch, variation):
    from contextlib import closing

    from test_run_ready import _project

    from stagemesh import provider_operations as operations
    from stagemesh.contracts import bind_contract
    from stagemesh.domain import EvidenceKind, EvidenceStatus
    from stagemesh.git import GitWorkspace
    from stagemesh.persistence import Store
    from stagemesh.review_identity import command_snapshot

    project = _project(tmp_path, ["T-1"])
    contract_path = project / ".stagemesh" / "contracts" / "T-1.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["required_tests"] = [{"name": "smoke", "command": ["python", "-V"]}]
    if variation == "invariant_gate_missing":
        contract["invariants"] = ["command: python -V"]
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    git = GitWorkspace(project)
    baseline = git.run("rev-parse", "HEAD").stdout.strip()
    path = project / "README.md"
    if variation == "crlf":
        git.run("config", "core.autocrlf", "false")
        path.write_bytes(b"exact candidate content\r\n")
    else:
        path.write_bytes(b"binary\0candidate" if variation == "binary" else b"exact candidate content\n")
    candidate = git.commit_all("synthetic candidate")
    path.write_text("worktree drift must not be read\n", encoding="utf-8")
    bound = bind_contract(project, "T-1", baseline_sha=baseline, candidate_sha=candidate)
    inputs = operations.OperationInputs(
        "T-1", "fixture/review", baseline, bound.digest, None, "REVIEW_NORMAL", candidate, None, None, None,
    )
    verified_inputs = replace(inputs, candidate_sha=baseline) if variation == "wrong_candidate" else inputs
    monkeypatch.setattr(operations, "current_review_inputs", lambda *_: verified_inputs)
    with closing(Store(tmp_path / "package.db")) as store:
        store.migrate()
        store.upsert_task("synthetic package", source="github", source_id="T-1")
        store.add_candidate("T-1", candidate, "synthetic", True)
        store.bind_contract("T-1", candidate, baseline, bound.version, bound.digest, bound.canonical_json)
        validation = {
            **bound.evidence_payload(),
            "validation_checks": {"missing": [], "executed": ["smoke"]},
            "gates": [{"name": "smoke", "returncode": 0, "status": "PASSED"}],
        }
        if variation == "wrong_validation_binding":
            validation["baseline_sha"] = "f" * 40
        if variation == "required_gate_missing":
            validation["gates"] = [{"name": "unrelated", "returncode": 0, "status": "PASSED"}]
        if variation != "missing":
            store.add_evidence("T-1", candidate, EvidenceKind.VALIDATION, EvidenceStatus.PASSED, validation)
        intent = operations.reserve_attempt(store, inputs, claim_id=None, command=command_snapshot("synthetic", ("review",)))
        prompt = "Review the exact candidate" if variation != "oversized" else "x" * (96 * 1024)
        refusal = {
            "missing": "no current exact validation result",
            "wrong_candidate": "authority changed",
            "binary": "requires a complete text diff",
            "oversized": "empty or oversized",
            "wrong_validation_binding": "lacks complete validation evidence",
            "required_gate_missing": "lacks required gate evidence",
            "invariant_gate_missing": "lacks required gate evidence",
        }.get(variation)
        if refusal is not None:
            with pytest.raises(claude.ClaudeEvidenceRefused, match=refusal):
                claude.assemble_claude_review_package(store, project, intent, prompt)
            return
        package = claude.assemble_claude_review_package(store, project, intent, prompt)
        assert package.candidate_sha == candidate
        assert package.authority_digest == intent.operation_digest
        assert package.digest == hashlib.sha256(package.text.encode("utf-8")).hexdigest()
        assert "exact candidate content" in package.text and "worktree drift" not in package.text
        assert "exact candidate content" not in repr(package)
        if variation == "crlf":
            assert "+exact candidate content\r\n" in json.loads(package.text)["diff"]
        if variation == "evidence_changed":
            store.add_evidence("T-1", candidate, EvidenceKind.VALIDATION, EvidenceStatus.PASSED, validation)
            changed = claude.assemble_claude_review_package(store, project, intent, prompt)
            assert changed.candidate_sha == package.candidate_sha and changed.digest != package.digest


class LaunchFixture:
    def __init__(self, clock: Clock):
        self.clock = clock
        self.key = b"x" * 32
        self.account = str(uuid4())
        self.input = str(uuid4())
        self.prompt = str(uuid4())
        self.assistant = str(uuid4())
        self.client_request = str(uuid4())
        self.request = "req_unit_test"
        self.text = "Synthetic exact review result"
        self.response_digest = hashlib.sha256(self.text.encode()).hexdigest()
        self.model = "claude-test-model"
        self.evidence = claude.ClaudeLaunchEvidence(
            expected_model=self.model,
            reference_key=self.key,
            expected_account_reference=claude.claude_account_reference(self.key, self.account),
            lifetime_seconds=30,
        )
        package_text = "Exact synthetic candidate package"
        self.package = claude.ClaudeReviewPackage(
            "test-intent", "REVIEW_NORMAL", "c" * 40, "a" * 64,
            hashlib.sha256(package_text.encode()).hexdigest(), package_text,
        )
        self.binding = claude.ClaudeReviewBinding(
            intent_id="test-intent",
            role="REVIEW_NORMAL",
            authority_digest="a" * 64,
            child_receipt_digest="b" * 64,
            candidate_sha="c" * 40,
            package_digest=self.package.digest,
        )
        self.result = claude.ClaudeSdkReviewResult(
            session_uuid=self.evidence.session_uuid,
            assistant_message_uuid=self.assistant,
            model=self.model,
            assistant_text_digest=self.response_digest,
            result_text_digest=self.response_digest,
        )
        self.authorization = self.evidence.child_authorization()
        self.launched_ns = self.clock.ns
        self.clock.tick()

    def resource(self) -> dict:
        return {
            "attributes": attrs(
                session__id=self.evidence.session_uuid,
                user__account_uuid=self.account,
                app__entrypoint="sdk-py",
            )
        }

    def startup(self) -> dict:
        return {
            "resourceMetrics": [
                {
                    "resource": self.resource(),
                    "scopeMetrics": [
                        {
                            "metrics": [
                                {
                                    "name": "claude_code.session.count",
                                    "sum": {
                                        "dataPoints": [
                                            {
                                                "asInt": "1",
                                                "timeUnixNano": str(self.clock.ns),
                                                "attributes": attrs(start_type="fresh"),
                                            }
                                        ]
                                    },
                                }
                            ]
                        }
                    ],
                }
            ]
        }

    def events(self) -> list:
        timestamp = datetime.fromtimestamp(self.clock.ns // 1_000_000_000, UTC).isoformat()
        event_specs = [
            ("user_prompt", {"message__uuid": self.input}),
            (
                "api_request",
                {
                    "request_id": self.request,
                    "client_request_id": self.client_request,
                    "model": self.model,
                },
            ),
            (
                "assistant_response",
                {"request_id": self.request, "message__uuid": self.assistant, "model": self.model},
            ),
        ]
        return [
            {
                "timeUnixNano": str(self.clock.ns),
                "attributes": attrs(
                    event__name=name,
                    event__timestamp=timestamp,
                    event__sequence=sequence,
                    prompt__id=self.prompt,
                    **values,
                ),
            }
            for sequence, (name, values) in enumerate(event_specs)
        ]

    def logs(self, *events: dict) -> dict:
        return {
            "resourceLogs": [
                {
                    "resource": self.resource(),
                    "scopeLogs": [{"logRecords": list(events)}],
                }
            ]
        }

    def send(self, path: str, payload: dict, *, headers: list[str] | None = None) -> int:
        authorization = [self.authorization] if headers is None else headers
        return self.evidence.receive(path, authorization, raw(payload))

    def release(self) -> None:
        assert self.send("/v1/metrics", self.startup()) == 200
        assert self.release_input() == self.package.text
        self.clock.tick()

    def release_input(self, binding=None, input_message=None):
        return self.evidence.release_turn(
            binding or self.binding, input_message or self.input, self.package, revalidate=lambda: self.package,
        )

    def accept(self, binding=None, result=None):
        return self.evidence.accept_result(
            binding or self.binding, result or self.result, revalidate=lambda: self.package,
        )


@pytest.fixture
def session(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(
        claude, "time", SimpleNamespace(time_ns=lambda: clock.ns, monotonic=lambda: clock.elapsed)
    )
    return LaunchFixture(clock)


@pytest.mark.parametrize("mode", ["missing", "wrong", "duplicate"])
def test_authentication_requires_exactly_one_launch_header(session, mode):
    extras = {
        "missing": [],
        "wrong": ["Bearer another-launch"],
        "duplicate": [session.authorization, session.authorization],
    }
    assert session.send("/v1/metrics", session.startup(), headers=extras[mode]) == 403
    with pytest.raises(claude.ClaudeEvidenceRefused, match="startup is missing"):
        session.evidence.startup_account_reference()
    session.release()


def test_receiver_binds_loopback_and_never_returns_raw_evidence(session, capsys):
    with session.evidence.receiver() as endpoint:
        url = urlsplit(endpoint)
        assert url.hostname == "127.0.0.1"
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=2)
        conn.putrequest("POST", "/v1/metrics")
        startup = raw(session.startup())
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(len(startup)))
        conn.putheader("Authorization", session.authorization)
        conn.putheader("Authorization", session.authorization)
        conn.endheaders(startup)
        with conn.getresponse() as response:
            assert response.status == 403
        headers = {"Content-Type": "application/json", "Authorization": session.authorization}
        conn.request("POST", "/v1/metrics", startup, headers)
        with conn.getresponse() as response:
            assert response.status == 200
            assert response.read() == b"{}"
        session.release_input()
        session.clock.tick()
        conn.request("POST", "/v1/logs", raw(session.logs(*session.events())), headers)
        with conn.getresponse() as response:
            assert response.status == 200
            assert response.read() == b"{}"
        conn.close()
        proof = session.accept()
        assert proof.response_digest == session.response_digest
        assert proof.account_reference == claude.claude_account_reference(
            session.key, session.account
        )
        assert proof.binding == session.binding
    printed = repr(proof) + repr(capsys.readouterr())
    for secret in (
        session.account,
        session.prompt,
        session.request,
        session.assistant,
        session.evidence.session_uuid,
        session.authorization,
        session.text,
    ):
        assert secret not in printed


def test_receiver_cleanup_disconnects_a_partial_http_request(session):
    with session.evidence.receiver() as endpoint:
        url = urlsplit(endpoint)
        sock = socket.create_connection((url.hostname, url.port), timeout=2)
        sock.sendall(b"POST /v1/metrics HTTP/1.1\r\n")
    with sock:
        try:
            assert sock.recv(1) == b""
        except ConnectionResetError:
            pass
    with pytest.raises(claude.ClaudeEvidenceRefused, match="closed"):
        session.evidence.child_authorization()


@pytest.mark.parametrize("change", ["payload", "evidence", "expired"])
def test_started_claude_cannot_release_stale_candidate_package(session, change):
    assert session.send("/v1/metrics", session.startup()) == 200
    package = session.package
    current = package
    reason = "package changed"
    if change == "payload":
        package = replace(package, text="different text")
    elif change == "evidence":
        current = replace(package, digest="e" * 64)
        reason = "no longer current"
    else:
        reason = "closed"

    def revalidate():
        if change == "expired":
            session.clock.tick(31)
        return current

    with pytest.raises(claude.ClaudeEvidenceRefused, match=reason):
        session.evidence.release_turn(session.binding, session.input, package, revalidate=revalidate)


@pytest.mark.parametrize(
    "mode",
    ["wrong_session", "wrong_account", "stale", "future", "resume", "duplicated", "conflict"],
)
def test_rejects_ambiguous_startup_and_never_releases_input(session, mode):
    metric = session.startup()
    group = metric["resourceMetrics"][0]
    points = group["scopeMetrics"][0]["metrics"][0]["sum"]["dataPoints"]
    if mode in {"wrong_session", "wrong_account"}:
        attr = "session.id" if mode == "wrong_session" else "user.account_uuid"
        for attribute in group["resource"]["attributes"]:
            if attribute["key"] == attr:
                attribute["value"]["stringValue"] = str(uuid4())
    elif mode == "stale":
        points[0]["timeUnixNano"] = str(session.launched_ns - 1)
    elif mode == "future":
        points[0]["timeUnixNano"] = str(session.clock.ns + 1)
    elif mode == "resume":
        points[0]["attributes"] = attrs(start_type="resume")
    elif mode == "duplicated":
        points.append(points[0])
    else:
        points[0]["attributes"].extend(attrs(user__account_uuid=str(uuid4())))
    with pytest.raises(claude.ClaudeEvidenceRefused, match="ineligible"):
        session.release_input()
    assert session.send("/v1/metrics", metric) == 400
    with pytest.raises(claude.ClaudeEvidenceRefused, match="closed"):
        session.release_input()


def test_replayed_startup_after_release_invalidates_turn(session):
    session.release()
    assert session.send("/v1/metrics", session.startup()) == 400
    assert session.send("/v1/logs", session.logs(*session.events())) == 403


def test_wrong_metric_type_cannot_qualify(session):
    metric = session.startup()
    metric["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["name"] = "wrong"
    assert session.send("/v1/metrics", metric) == 200
    with pytest.raises(claude.ClaudeEvidenceRefused, match="ineligible"):
        session.release_input()


def test_pre_turn_log_cannot_qualify_a_review(session):
    assert session.send("/v1/metrics", session.startup()) == 200
    assert session.send("/v1/logs", session.logs(*session.events())) == 400
    with pytest.raises(claude.ClaudeEvidenceRefused, match="closed"):
        session.release_input()


def test_expiry_keeps_terminal_evidence_ineligible(session):
    session.release()
    assert session.send("/v1/logs", session.logs(*session.events())) == 200
    session.clock.tick(30)
    with pytest.raises(claude.ClaudeEvidenceRefused, match="closed"):
        session.accept()
    assert session.send("/v1/metrics", session.startup()) == 403


def test_valid_telemetry_order_comes_from_event_sequence_not_arrival(session):
    session.release()
    for event in reversed(session.events()):
        assert session.send("/v1/logs", session.logs(event)) == 200
    assert session.accept().response_digest == (
        session.response_digest
    )
    assert session.send("/v1/logs", session.logs(*session.events())) == 403
    with pytest.raises(claude.ClaudeEvidenceRefused, match="closed"):
        session.release_input(input_message=str(uuid4()))


@pytest.mark.parametrize(
    ("index", "key", "value", "reason"),
    [
        (0, "message.uuid", str(uuid4()), "malformed"),
        (0, "event.timestamp", "2026-01-01T00:00:00Z", "malformed"),
        (1, "model", "alternate-model", "malformed"),
        (1, "client_request_id", "", "malformed"),
        (1, "request_id", "req_second_request", "correlation"),
        (1, "event.sequence", -1, "malformed"),
        (2, "event.sequence", 1, "correlation"),
        (2, "prompt.id", str(uuid4()), "correlation"),
        (2, "message.uuid", str(uuid4()), "correlation"),
    ],
)
def test_terminal_refuses_different_or_stale_evidence(session, index, key, value, reason):
    session.release()
    events = session.events()
    for attribute in events[index]["attributes"]:
        if attribute["key"] == key:
            value_key = "stringValue" if isinstance(value, str) else "intValue"
            attribute["value"] = {value_key: value}
    if reason == "malformed":
        assert session.send("/v1/logs", session.logs(*events)) == 400
        match = "closed"
    else:
        assert session.send("/v1/logs", session.logs(*events)) == 200
        match = "does not bind"
    with pytest.raises(claude.ClaudeEvidenceRefused, match=match):
        session.accept()


@pytest.mark.parametrize("count", [0, 1, 2])
def test_terminal_requires_a_complete_three_event_join(session, count):
    session.release()
    assert session.send("/v1/logs", session.logs(*session.events()[:count])) == 200
    with pytest.raises(claude.ClaudeEvidenceRefused, match="correlation is incomplete"):
        session.accept()


def test_second_in_session_request_revokes_evidence(session):
    session.release()
    events = session.events()
    assert session.send("/v1/logs", session.logs(*events)) == 200
    assert session.send("/v1/logs", session.logs(events[1])) == 400
    with pytest.raises(claude.ClaudeEvidenceRefused, match="closed"):
        session.accept()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("authority_digest", "e" * 64),
        ("child_receipt_digest", "e" * 64),
        ("candidate_sha", "e" * 40),
        ("package_digest", "e" * 64),
        ("intent_id", "another-intent"),
        ("role", "REVIEW_ADVERSE"),
    ],
)
def test_exact_authority_and_candidate_rechecked_at_publication(session, field, value):
    session.release()
    assert session.send("/v1/logs", session.logs(*session.events())) == 200
    with pytest.raises(claude.ClaudeEvidenceRefused, match="binding changed"):
        session.accept(binding=replace(session.binding, **{field: value}))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("assistant_message_uuid", str(uuid4())),
        ("session_uuid", str(uuid4())),
        ("result_text_digest", "e" * 64),
        ("assistant_text_digest", "e" * 64),
        ("model", "unapproved-model"),
    ],
)
def test_claude_reviews_require_the_exact_owned_sdk_result(session, field, value):
    session.release()
    assert session.send("/v1/logs", session.logs(*session.events())) == 200
    with pytest.raises(claude.ClaudeEvidenceRefused, match="does not bind"):
        session.accept(result=replace(session.result, **{field: value}))


@pytest.mark.parametrize("role", ["IMPLEMENT", "PLANNER", "CHALLENGER"])
def test_native_evidence_only_releases_tool_free_review_roles(session, role):
    assert session.send("/v1/metrics", session.startup()) == 200
    with pytest.raises(claude.ClaudeEvidenceRefused, match="incomplete Claude review binding"):
        session.release_input(binding=replace(session.binding, role=role))


def test_duplicate_json_keys_invalidate_authenticated_export(session):
    assert (
        session.evidence.receive(
            "/v1/metrics", [session.authorization], b'{"resourceMetrics":[],"resourceMetrics":[]}'
        )
        == 400
    )
    assert session.send("/v1/metrics", session.startup()) == 403


def test_opaque_binary_attributes_cannot_supply_authenticated_identity(session):
    data = session.startup()
    resource = data["resourceMetrics"][0]["resource"]["attributes"]
    for attribute in resource:
        if attribute["key"] == "user.account_uuid":
            attribute["value"] = {"bytesValue": session.account}
    assert session.send("/v1/metrics", data) == 400
    with pytest.raises(claude.ClaudeEvidenceRefused, match="closed"):
        session.evidence.startup_account_reference()


@dataclass(frozen=True)
class SdkTextBlock:
    text: str


@dataclass(frozen=True)
class SdkAssistantMessage:
    content: list[object]
    model: str
    session_id: str | None
    uuid: str | None
    parent_tool_use_id: str | None = None
    error: str | None = None
    stop_reason: str | None = None


@dataclass(frozen=True)
class SdkResultMessage:
    session_id: str
    result: str | None
    subtype: str = "success"
    is_error: bool = False
    num_turns: int = 1
    stop_reason: str | None = "end_turn"
    terminal_reason: str | None = "completed"
    origin: dict[str, str] | None = None
    structured_output: object = None
    permission_denials: list[object] | None = None
    deferred_tool_use: object = None
    errors: list[str] | None = None
    api_error_status: int | None = None
    model_usage: dict[str, object] | None = None


_SDK_TYPES = claude.ClaudeSdkMessageTypes(SdkAssistantMessage, SdkResultMessage, SdkTextBlock)


def sdk_messages(session, text: str | None = None) -> tuple[SdkAssistantMessage, SdkResultMessage]:
    output = session.text if text is None else text
    sdk_session = session.evidence.session_uuid
    return (
        SdkAssistantMessage([SdkTextBlock(output)], session.model, sdk_session, session.assistant),
        SdkResultMessage(sdk_session, output),
    )


def project_sdk_review(session, messages):
    return claude.project_claude_sdk_review(
        messages,
        sdk_types=_SDK_TYPES,
        expected_session_uuid=session.evidence.session_uuid,
        expected_model=session.model,
    )


def test_owned_sdk_projection_preserves_exact_text_bytes_and_joins_terminal_evidence(session):
    parts = ['{"decision":"PASS",', '"notes":"é"}\n']
    exact = "".join(parts)
    assistant, result = sdk_messages(session, exact)
    assistant = replace(assistant, content=[SdkTextBlock(part) for part in parts])
    result = replace(
        result,
        origin={"kind": "human"},
        permission_denials=[],
        model_usage={session.model: object()},
    )
    session.release()
    assert session.send("/v1/logs", session.logs(*session.events())) == 200
    projection = project_sdk_review(session, [assistant, result])
    proof = session.evidence.accept_result(
        session.binding, projection, revalidate=lambda: session.package
    )
    exact_digest = hashlib.sha256(exact.encode("utf-8")).hexdigest()
    assert projection.assistant_text_digest == projection.result_text_digest == exact_digest
    assert proof.response_digest == exact_digest
    assert exact not in repr(projection) and exact not in repr(proof)


@pytest.mark.parametrize(
    "shape",
    [
        "empty",
        "missing_assistant",
        "missing_result",
        "reversed",
        "duplicate_assistant",
        "duplicate_result",
        "extra_output",
        "foreign_result",
    ],
)
def test_sdk_projection_rejects_truncated_unordered_or_extra_stream_records(session, shape):
    assistant, result = sdk_messages(session)
    selection = {
        "empty": [],
        "missing_assistant": [result],
        "missing_result": [assistant],
        "reversed": [result, assistant],
        "duplicate_assistant": [assistant, assistant, result],
        "duplicate_result": [assistant, result, result],
        "extra_output": [assistant, result, SimpleNamespace(subtype="unexpected")],
        "foreign_result": [assistant, SimpleNamespace(**vars(result))],
    }
    with pytest.raises(claude.ClaudeEvidenceRefused, match="SDK review"):
        project_sdk_review(session, selection[shape])


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("session_id", str(uuid4())),
        ("session_id", None),
        ("uuid", None),
        ("uuid", "not-a-uuid"),
        ("model", "unexpected-model"),
        ("parent_tool_use_id", "tool_unit_test"),
        ("error", "rate_limit"),
        ("stop_reason", "tool_use"),
        ("stop_reason", "max_tokens"),
        ("content", []),
        ("content", [SimpleNamespace(text="not a typed text block")]),
        ("content", [SdkTextBlock("text"), SimpleNamespace(name="shell", input={})]),
        ("content", [SdkTextBlock(2)]),
    ],
)
def test_sdk_projection_requires_exact_top_level_tool_free_assistant(session, field, value):
    assistant, result = sdk_messages(session)
    with pytest.raises(claude.ClaudeEvidenceRefused, match="SDK"):
        project_sdk_review(session, [replace(assistant, **{field: value}), result])


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("session_id", str(uuid4())),
        ("subtype", "error_max_turns"),
        ("is_error", True),
        ("is_error", 0),
        ("num_turns", True),
        ("num_turns", 0),
        ("num_turns", 2),
        ("stop_reason", "refusal"),
        ("stop_reason", "max_tokens"),
        ("terminal_reason", "aborted_streaming"),
        ("terminal_reason", None),
        ("origin", {"kind": "task-notification"}),
        ("structured_output", {"decision": "PASS"}),
        ("permission_denials", [{"tool_name": "Bash"}]),
        ("deferred_tool_use", {"tool_name": "Bash"}),
        ("errors", ["private synthetic failure"]),
        ("api_error_status", 429),
        ("model_usage", {"unexpected-model": {}}),
        ("result", None),
        ("result", " "),
        ("result", "Synthetic exact review result\n"),
    ],
)
def test_sdk_projection_rejects_incomplete_non_tool_free_or_different_results(
    session, field, value
):
    assistant, result = sdk_messages(session)
    with pytest.raises(claude.ClaudeEvidenceRefused, match="SDK") as refused:
        project_sdk_review(session, [assistant, replace(result, **{field: value})])
    assert "private synthetic failure" not in str(refused.value)


def test_sdk_projection_rejects_unencodable_exact_result(session):
    assistant, result = sdk_messages(session, "private\ud800")
    with pytest.raises(claude.ClaudeEvidenceRefused, match="not valid UTF-8"):
        project_sdk_review(session, [assistant, result])
