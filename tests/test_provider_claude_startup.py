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
        self.binding = claude.ClaudeReviewBinding(
            intent_id="test-intent",
            role="REVIEW_NORMAL",
            authority_digest="a" * 64,
            child_receipt_digest="b" * 64,
            candidate_sha="c" * 40,
            package_digest="d" * 64,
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
        self.evidence.release_turn(self.binding, self.input)
        self.clock.tick()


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
        session.evidence.release_turn(session.binding, session.input)
        session.clock.tick()
        conn.request("POST", "/v1/logs", raw(session.logs(*session.events())), headers)
        with conn.getresponse() as response:
            assert response.status == 200
            assert response.read() == b"{}"
        conn.close()
        proof = session.evidence.accept_result(session.binding, session.result)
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
        session.evidence.release_turn(session.binding, session.input)
    assert session.send("/v1/metrics", metric) == 400
    with pytest.raises(claude.ClaudeEvidenceRefused, match="closed"):
        session.evidence.release_turn(session.binding, session.input)


def test_replayed_startup_after_release_invalidates_turn(session):
    session.release()
    assert session.send("/v1/metrics", session.startup()) == 400
    assert session.send("/v1/logs", session.logs(*session.events())) == 403


def test_wrong_metric_type_cannot_qualify(session):
    metric = session.startup()
    metric["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["name"] = "wrong"
    assert session.send("/v1/metrics", metric) == 200
    with pytest.raises(claude.ClaudeEvidenceRefused, match="ineligible"):
        session.evidence.release_turn(session.binding, session.input)


def test_pre_turn_log_cannot_qualify_a_review(session):
    assert session.send("/v1/metrics", session.startup()) == 200
    assert session.send("/v1/logs", session.logs(*session.events())) == 400
    with pytest.raises(claude.ClaudeEvidenceRefused, match="closed"):
        session.evidence.release_turn(session.binding, session.input)


def test_expiry_keeps_terminal_evidence_ineligible(session):
    session.release()
    assert session.send("/v1/logs", session.logs(*session.events())) == 200
    session.clock.tick(30)
    with pytest.raises(claude.ClaudeEvidenceRefused, match="closed"):
        session.evidence.accept_result(session.binding, session.result)
    assert session.send("/v1/metrics", session.startup()) == 403


def test_valid_telemetry_order_comes_from_event_sequence_not_arrival(session):
    session.release()
    for event in reversed(session.events()):
        assert session.send("/v1/logs", session.logs(event)) == 200
    assert session.evidence.accept_result(session.binding, session.result).response_digest == (
        session.response_digest
    )
    assert session.send("/v1/logs", session.logs(*session.events())) == 403
    with pytest.raises(claude.ClaudeEvidenceRefused, match="closed"):
        session.evidence.release_turn(session.binding, str(uuid4()))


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
        session.evidence.accept_result(session.binding, session.result)


@pytest.mark.parametrize("count", [0, 1, 2])
def test_terminal_requires_a_complete_three_event_join(session, count):
    session.release()
    assert session.send("/v1/logs", session.logs(*session.events()[:count])) == 200
    with pytest.raises(claude.ClaudeEvidenceRefused, match="correlation is incomplete"):
        session.evidence.accept_result(session.binding, session.result)


def test_second_in_session_request_revokes_evidence(session):
    session.release()
    events = session.events()
    assert session.send("/v1/logs", session.logs(*events)) == 200
    assert session.send("/v1/logs", session.logs(events[1])) == 400
    with pytest.raises(claude.ClaudeEvidenceRefused, match="closed"):
        session.evidence.accept_result(session.binding, session.result)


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
        session.evidence.accept_result(replace(session.binding, **{field: value}), session.result)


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
        session.evidence.accept_result(session.binding, replace(session.result, **{field: value}))


@pytest.mark.parametrize("role", ["IMPLEMENT", "PLANNER", "CHALLENGER"])
def test_native_evidence_only_releases_tool_free_review_roles(session, role):
    assert session.send("/v1/metrics", session.startup()) == 200
    with pytest.raises(claude.ClaudeEvidenceRefused, match="incomplete Claude review binding"):
        session.evidence.release_turn(replace(session.binding, role=role), session.input)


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
