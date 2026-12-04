from __future__ import annotations

import hashlib
import http.client
import json
import os
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from stagemesh import provider_claude_startup
from stagemesh import provider_operations as operations
from stagemesh import provider_review_operations as review_operations
from stagemesh.contracts import bind_contract
from stagemesh.domain import EvidenceKind, EvidenceStatus, ExecutionStatus
from stagemesh.execution import communicate_bounded
from stagemesh.persistence import Store
from stagemesh.provider_claude_startup import (
    PINNED_CLAUDE_AGENT_SDK,
    ClaudeIdentityUnavailable,
    ClaudeLaunchTelemetry,
    ClaudeReviewTurn,
    ClaudeStartup,
    ClaudeStartupIdentity,
    authenticate_launch,
    claude_candidate_diff,
    exact_review_result_digest,
    owned_claude_review_exchange,
)
from stagemesh.provider_identity_receipts import (
    COMMAND_READINESS,
    CanonicalProviderIdentity,
    claude_validation_snapshot,
    record_bound_claude_review_package,
    record_bound_claude_review_result,
    record_canonical_qualification,
    require_current_canonical_qualification,
)
from stagemesh.review_identity import command_snapshot, record_implementation_identity


def attributes(**fields: str) -> list[dict[str, object]]:
    return [{"key": key, "value": {"stringValue": value}} for key, value in fields.items()]


@pytest.mark.skipif(os.name != "nt", reason="the governed Claude review mode is native Windows")
def test_review_readiness_cannot_substitute_for_native_isolation(tmp_path, monkeypatch) -> None:
    home = tmp_path / "review-config"
    home.mkdir()
    settings = b'{"disableAllHooks":true}'
    (home / "settings.json").write_bytes(settings)
    monkeypatch.setattr(provider_claude_startup, "require_claude_agent_sdk", lambda: None)
    readiness = {
        "home": str(home.resolve()),
        "config_sha256": hashlib.sha256(settings).hexdigest(),
        "account_reference": "a" * 64,
        "model": "synthetic-model",
        "sdk_version": PINNED_CLAUDE_AGENT_SDK,
        "subscription": "claude.ai:firstParty",
    }
    with pytest.raises(ClaudeIdentityUnavailable, match="claude_startup_native_isolation_unverified"):
        ClaudeStartup.from_readiness(readiness, project=tmp_path / "checkout")

    whoami = Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"
    sid = subprocess.check_output([str(whoami), "/user", "/fo", "csv", "/nh"], timeout=4)
    readiness["worker_sid_sha256"] = hashlib.sha256(sid.strip().rsplit(b",", 1)[-1].strip(b'"')).hexdigest()
    readiness["isolation"] = "dedicated_windows_worker"
    with pytest.raises(ClaudeIdentityUnavailable, match="claude_startup_host_unqualified"):
        ClaudeStartup.from_readiness(readiness, project=tmp_path / "checkout")


def test_accepts_one_authenticated_header_and_rejects_ambiguous_headers() -> None:
    authenticate_launch(["Bearer synthetic-key"], "synthetic-key")
    for headers in ([], ["Bearer wrong"], ["Bearer synthetic-key", "Bearer synthetic-key"]):
        with pytest.raises(ClaudeIdentityUnavailable, match="unauthenticated_event"):
            authenticate_launch(headers, "synthetic-key")


def test_loopback_collector_authenticates_one_launch_and_revokes_after_turn() -> None:
    with ClaudeLaunchTelemetry() as launch:
        environment = launch.environment()
        origin = urlsplit(environment["OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"])
        authorization = unquote(environment["OTEL_EXPORTER_OTLP_HEADERS"].partition("=")[2])

        def post(endpoint: str, body: object, token: str) -> int:
            connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=3)
            try:
                connection.request("POST", endpoint, json.dumps(body),
                                   {"Content-Type": "application/json", "Authorization": token})
                response = connection.getresponse()
                response.read()
                return response.status
            finally:
                connection.close()

        def metric(session: str) -> dict[str, object]:
            return {"resourceMetrics": [{
                "resource": {"attributes": attributes(**{"session.id": session})},
                "scopeMetrics": [{"metrics": [{"name": "claude_code.session.count", "sum": {"dataPoints": [
                    {"attributes": attributes(**{"user.account_uuid": "synthetic-account"})},
                ]}}]}],
            }]}

        terminal = attributes(**{"session.id": launch.session_id, "event.name": "api_request", "request_id": "fake"})
        log = {"resourceLogs": [{"scopeLogs": [{"logRecords": [{"attributes": terminal}]}]}]}
        assert post("/v1/metrics", metric(launch.session_id), "Bearer wrong") == 403
        assert post("/v1/metrics", metric("different-session"), authorization) == 200
        with pytest.raises(ClaudeIdentityUnavailable, match="startup_unverified"):
            launch.take_startup(0)
        assert post("/v1/metrics", metric(launch.session_id), authorization) == 200
        assert post("/v1/metrics", metric(launch.session_id), authorization) == 200
        assert launch.take_startup(0).account_id == "synthetic-account"
        with pytest.raises(ClaudeIdentityUnavailable, match="startup_unverified"):
            launch.take_startup(0)
        assert post("/v1/logs", log, authorization) == 200
        launch.begin_turn()
        assert post("/v1/logs", log, authorization) == 200
        assert launch.finish_events(0) == (([], terminal),)
        assert post("/v1/logs", log, authorization) == 403


def make_synthetic_claude_reviewer(tmp_path: Path) -> Path:
    script = tmp_path / "reviewer.py"
    script.write_text(
        "import http.client, json, os, sys\nfrom urllib.parse import unquote, urlsplit\nfrom uuid import uuid4\n"
        "session = sys.argv[1]\n"
        "def attrs(fields):\n"
        "    return [{'key': k, 'value': {'stringValue': v}} for k, v in fields.items()]\n"
        "def post(signal, body):\n"
        "    url = urlsplit(os.environ['OTEL_EXPORTER_OTLP_' + signal.upper() + '_ENDPOINT'])\n"
        "    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=3)\n"
        "    token = unquote(os.environ['OTEL_EXPORTER_OTLP_HEADERS'].partition('=')[2])\n"
        "    conn.request('POST', url.path, json.dumps(body), {'Authorization': token, 'Content-Type': 'application/json'})\n"
        "    response = conn.getresponse(); response.read()\n"
        "    assert response.status == 200\n"
        "    conn.close()\n"
        "def frame(data):\n    print(json.dumps(data), flush=True)\n"
        "scope = attrs({'session.id': session, 'user.account_uuid': 'review-account'})\n"
        "request = json.loads(sys.stdin.readline())\n"
        "assert request['type'] == 'control_request' and request['request']['subtype'] == 'initialize'\n"
        "frame({'type': 'control_response', 'response': {'subtype': 'success', 'request_id': request['request_id'],\n"
        "                                                  'response': {'tools': []}}})\n"
        "post('metrics', {'resourceMetrics': [{'resource': {'attributes': scope}, 'scopeMetrics': [{'metrics': [\n"
        "    {'name': 'claude_code.session.count', 'sum': {'dataPoints': [{'attributes': []}]}}]}]}]})\n"
        "prompt = json.loads(sys.stdin.readline())\n"
        "expected = sys.argv[2] if len(sys.argv) > 2 else 'synthetic package'\n"
        "assert prompt['type'] == 'user' and expected in prompt['message']['content']\n"
        "assistant = str(uuid4()); model = 'synthetic-model'; text = '{\"decision\":\"PASS\"}'\n"
        "common = {'prompt.id': str(uuid4())}\n"
        "events = [\n"
        "    {**common, 'event.name': 'user_prompt', 'message.uuid': prompt['uuid'], 'event.sequence': '1'},\n"
        "    {**common, 'event.name': 'api_request', 'request_id': 'request-1', 'model': model, 'event.sequence': '2'},\n"
        "    {**common, 'event.name': 'assistant_response', 'request_id': 'request-1', 'model': model,\n"
        "     'message.uuid': assistant, 'event.sequence': '3'},\n"
        "]\n"
        "post('logs', {'resourceLogs': [{'resource': {'attributes': scope}, 'scopeLogs': [\n"
        "    {'logRecords': [{'attributes': attrs(event)} for event in events]}]}]})\n"
        "frame({'type': 'assistant', 'uuid': assistant, 'session_id': session, 'parent_tool_use_id': None,\n"
        "       'message': {'model': model, 'content': [{'type': 'text', 'text': text}]}})\n"
        "frame({'type': 'result', 'subtype': 'success', 'is_error': False, 'num_turns': 1,\n"
        "       'duration_ms': 1, 'duration_api_ms': 1, 'session_id': session, 'result': text})\n"
        "assert not sys.stdin.read()\n",
        encoding="utf-8",
    )
    return script


def test_sdk_exchanges_one_bound_review_with_owned_synthetic_child(tmp_path) -> None:
    pytest.importorskip("claude_agent_sdk")
    script = make_synthetic_claude_reviewer(tmp_path)
    calls = []
    with (
        ClaudeLaunchTelemetry() as launch,
        subprocess.Popen([sys.executable, '-I', str(script), launch.session_id],
                         env={**os.environ, **launch.environment()}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, encoding="utf-8") as child,
    ):
        exchange = owned_claude_review_exchange(
            launch, model="synthetic-model", intent_digest="a" * 64,
            package_digest=exact_review_result_digest("synthetic package"),
            authorize=lambda identity: calls.append(("authorize", identity.account_id)),
            check_turn=lambda: calls.append("check"), accept=lambda proof: calls.append(proof.result_digest),
        )
        output, error, timed_out = communicate_bounded(child, "synthetic package", 20, exchange=exchange)
        assert child.returncode == 0 and not error and not timed_out
    assert output == '{"decision":"PASS"}'
    assert calls == [("authorize", "review-account"), "check", "check", exact_review_result_digest(output)]


def test_startup_and_terminal_evidence_match_account_session_and_model() -> None:
    resource = attributes(**{"session.id": "session-1"})
    account = attributes(**{"user.account_uuid": "opaque-1"})
    identity = ClaudeStartupIdentity.from_metric("session-1", "claude_code.session.count", resource, account)
    request = attributes(**{"event.name": "api_request", "request_id": "request-1", "model": "model-1"})
    identity.verify_terminal_event("model-1", resource, account + request)
    assert "opaque-1" not in repr(identity)


@pytest.mark.parametrize(("session", "actor_fields", "reason"), [
    ("session-2", {"user.account_uuid": "opaque-1"}, "session_mismatch"),
    ("session-1", {}, "account_missing"),
    ("session-1", {"session.id": "session-2", "user.account_uuid": "opaque-1"}, "conflicting_attributes"),
])
def test_startup_refuses_wrong_session_or_missing_account(
    session: str, actor_fields: dict[str, str], reason: str,
) -> None:
    with pytest.raises(ClaudeIdentityUnavailable, match=reason):
        ClaudeStartupIdentity.from_metric(session, "claude_code.session.count",
                                          attributes(**{"session.id": "session-1"}), attributes(**actor_fields))


@pytest.mark.parametrize("ambiguous", [
    {"stringValue": "session-1"}, {"intValue": "42"}, {"stringValue": "session-1", "boolValue": True},
])
def test_startup_refuses_duplicate_or_nonstrict_protected_attributes(ambiguous: dict[str, object]) -> None:
    with pytest.raises(ClaudeIdentityUnavailable, match="claude_identity_(invalid|conflicting)_attributes"):
        ClaudeStartupIdentity.from_metric(
            "session-1", "claude_code.session.count", attributes(**{"session.id": "session-1"}),
            [{"key": "session.id", "value": ambiguous}, *attributes(**{"user.account_uuid": "opaque-1"})],
        )


def test_startup_requires_the_session_count_metric() -> None:
    with pytest.raises(ClaudeIdentityUnavailable, match="startup_metric_required"):
        ClaudeStartupIdentity.from_metric("session-1", "claude_code.token.usage",
                                          attributes(**{"session.id": "session-1", "user.account_uuid": "opaque-1"}), [])


@pytest.mark.parametrize(("overrides", "reason"), [
    ({"session.id": "session-2"}, "terminal_mismatch"),
    ({"user.account_uuid": "opaque-2"}, "terminal_mismatch"),
    ({"request_id": ""}, "terminal_missing"),
    ({"model": "model-2"}, "model_mismatch"),
])
def test_terminal_refuses_identity_or_model_drift(overrides: dict[str, str], reason: str) -> None:
    identity = ClaudeStartupIdentity("session-1", "user.account_uuid", "opaque-1")
    event = {"session.id": "session-1", "user.account_uuid": "opaque-1", "event.name": "api_request",
             "request_id": "request-1", "model": "model-1", **overrides}
    with pytest.raises(ClaudeIdentityUnavailable, match=reason):
        identity.verify_terminal_event("model-1", [], attributes(**event))


@pytest.fixture
def claude_review_proof():
    user_uuid = "abe00000-1111-4222-8333-000000000001"
    assistant_uuid = "abe00000-1111-4222-8333-000000000002"
    prompt_id = "abe00000-1111-4222-8333-000000000003"
    identity = ClaudeStartupIdentity("session-1", "user.account_uuid", "opaque-account")
    turn = ClaudeReviewTurn(identity, user_uuid, "model-1", "a" * 64, "b" * 64)
    response = '{"decision":"PASS"}'
    assistant = {"type": "assistant", "uuid": assistant_uuid, "session_id": "session-1", "parent_tool_use_id": None,
                 "message": {"model": "model-1", "content": [{"type": "text", "text": response}]}}
    result = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
              "session_id": "session-1", "result": response}
    common = {"session.id": "session-1", "user.account_uuid": "opaque-account", "prompt.id": prompt_id}
    events = {
        "user_prompt": {**common, "message.uuid": user_uuid, "event.sequence": "17"},
        "api_request": {**common, "request_id": "request-1", "model": "model-1", "event.sequence": "18"},
        "assistant_response": {**common, "request_id": "request-1", "model": "model-1",
                               "message.uuid": assistant_uuid, "event.sequence": "19"},
    }
    return turn, assistant, result, events


def _trace_rows(events):
    return [([], attributes(**{"event.name": name, **data})) for name, data in events.items()]


def test_review_turn_joins_exact_assistant_and_result_even_with_reordered_delivery(claude_review_proof) -> None:
    turn, assistant, result, events = claude_review_proof
    proof = turn.verify_result(reversed(_trace_rows(events)), assistant=assistant, result=result)
    assert len(proof.proof_digest) == 64 and "opaque-account" not in repr(proof)


@pytest.mark.parametrize(("event", "field", "changed", "reason"), [
    ("api_request", "event.sequence", "16", "event_before_input"),
    ("assistant_response", "event.sequence", "18", "event_before_input"),
    ("api_request", "request_id", "same-session-different-request", "ambiguous_or_missing_event"),
    ("assistant_response", "message.uuid", "same-request-different-message", "ambiguous_or_missing_event"),
    ("user_prompt", "message.uuid", "other-input-message", "ambiguous_or_missing_event"),
    ("assistant_response", "user.account_uuid", "other-account", "actor_mismatch"),
    ("assistant_response", "tool_use_id", "tool-1", "request_mismatch"),
])
def test_review_turn_rejects_unrelated_or_early_telemetry(claude_review_proof, event, field, changed, reason) -> None:
    turn, assistant, result, events = claude_review_proof
    events[event][field] = changed
    with pytest.raises(ClaudeIdentityUnavailable, match=reason):
        turn.verify_result(_trace_rows(events), assistant=assistant, result=result)


def test_review_turn_rejects_replayed_event_and_swapped_result(claude_review_proof) -> None:
    turn, assistant, result, events = claude_review_proof
    rows = _trace_rows(events)
    with pytest.raises(ClaudeIdentityUnavailable, match="ambiguous_or_missing_event"):
        turn.verify_result([*rows, rows[1]], assistant=assistant, result=result)
    with pytest.raises(ClaudeIdentityUnavailable, match="result_mismatch"):
        turn.verify_result(rows, assistant=assistant, result={**result, "result": '{"decision":"FAIL"}'})


def test_review_turn_uses_only_the_request_for_the_returned_assistant_message(claude_review_proof) -> None:
    turn, assistant, result, events = claude_review_proof
    other_id = "other-request-same-session"
    unrelated = _trace_rows({
        "assistant_response": {**events["assistant_response"], "request_id": other_id, "message.uuid": "other-uuid"},
        "api_request": {**events["api_request"], "request_id": other_id},
    })
    rows = _trace_rows(events)
    assert turn.verify_result([*unrelated, *rows], assistant=assistant, result=result) == turn.verify_result(
        rows, assistant=assistant, result=result,
    )


def _synthetic_owned_intent(store, tmp_path, *, name, publisher, role, candidate=None, contract_digest="b" * 64,
                           claim_id=None):
    image = tmp_path / f"{name}.exe"
    image.write_bytes(f"synthetic {name} image identity".encode())
    image_digest = hashlib.sha256(image.read_bytes()).hexdigest()
    inputs = operations.OperationInputs(task_id="1", repository="org/repo", baseline_sha="a" * 40,
        contract_digest=contract_digest, workload_digest="c" * 64, role=role, candidate_sha=candidate,
        plan_digest=None, challenge_digest=None, approval_digest=None)
    command = command_snapshot(name, [str(image), "--synthetic"])
    intent = operations.reserve_attempt(store, inputs, claim_id=claim_id, command=command)
    reserved = operations._intent(operations._history(store), intent)
    readiness = {"intent_digest": intent.intent_digest, "execution_id": intent.execution_id,
        "operation_digest": intent.operation_digest, "inputs": reserved["inputs"], "command": command,
        "status": "PASS", "checked_at": time.time() - 1, "qualified_at": time.time(), "ttl_seconds": 60,
        "executable": str(image), "executable_sha256": image_digest}
    readiness["receipt_digest"] = operations._digest(readiness)
    store.add_audit_event(COMMAND_READINESS, readiness)
    operations.bind_process(store, intent, pid=10001 if name == "codex" else 10002,
                            process_create_time=123.0, boot_id="synthetic-boot", executable=str(image))
    canonical = CanonicalProviderIdentity.from_verified_channel(
        publisher, f"{name}-actor", "opaque-account" if name == "claude" else f"{name}-account",
    )
    record_canonical_qualification(store, intent, canonical, image_sha256=image_digest)
    return intent, command


def test_canonical_turn_keeps_durable_repair_authorization(tmp_path):
    from test_provider_operations import inputs, repair_allowance, reserve

    with closing(Store(tmp_path / "state.db")) as store:
        store.migrate()
        store.upsert_task("work", source="github", source_id="1")
        candidate = "d" * 40
        first = reserve(store)
        store.add_candidate("1", candidate, "first", True)
        operations.finish_attempt(store, first, ExecutionStatus.SUCCEEDED, candidate_sha=candidate)
        claim = repair_allowance(store, candidate)
        repaired, _ = _synthetic_owned_intent(store, tmp_path, name="codex", publisher="openai", role="IMPLEMENT",
                                               candidate=candidate, claim_id=claim)
        frozen = operations._input(operations._intent(operations._history(store), repaired)["inputs"])
        assert frozen.authorization_digest is not None
        require_current_canonical_qualification(store, repaired, inputs(candidate_sha=candidate))
        with pytest.raises(operations.OperationRefusal, match="canonical_authority_changed"):
            require_current_canonical_qualification(store, repaired, inputs(candidate_sha="e" * 40))


def test_normal_review_completion_requires_bound_package_and_result(tmp_path, monkeypatch, claude_review_proof) -> None:
    with closing(Store(tmp_path / "state.db")) as store:
        store.migrate()
        store.upsert_task("work", source="github", source_id="1")
        implement, command = _synthetic_owned_intent(store, tmp_path, name="codex", publisher="openai", role="IMPLEMENT")
        candidate = "d" * 40
        store.add_candidate("1", candidate, "codex", True)
        operations.finish_attempt(store, implement, ExecutionStatus.SUCCEEDED, candidate_sha=candidate)
        record_implementation_identity(store, "1", candidate, implement.execution_id, command)
        bound = bind_contract(tmp_path, "1", baseline_sha="a" * 40, candidate_sha=candidate)
        store.bind_contract("1", candidate, bound.baseline_sha, bound.version, bound.digest, bound.canonical_json)
        review, _ = _synthetic_owned_intent(store, tmp_path, name="claude", publisher="anthropic",
                                            role="REVIEW_NORMAL", candidate=candidate, contract_digest=bound.digest)
        token = review_operations.enter_review(store, tmp_path, "1", candidate, "normal")
        try:
            scope = review_operations._current.get()
            assert scope is not None
            scope.pending = review
            review_operations.require_claude_terminal_proof(review)
            review_operations.note_review_cleanup()
            output = []
            with pytest.raises(operations.OperationRefusal, match="terminal_unverified"):
                review_operations.finish_review(success=True, publish=lambda: output.append("PASS"))
            assert output == []
            with pytest.raises(operations.OperationRefusal, match="terminal_unverified"), store.conn.atomic():
                store.conn.execute("DELETE FROM audit_events WHERE event_type=? AND json_extract(payload, '$.intent_digest')=?",
                                   (COMMAND_READINESS, review.intent_digest))
                from stagemesh.provider_identity_receipts import require_bound_approval_result

                require_bound_approval_result(store, review, project=tmp_path, result_digest=None, handshake_required=True)
            turn, assistant, result, events = claude_review_proof
            failed = '{"decision":"FAIL_WITH_FINDINGS","findings":[{"severity":"high","message":"synthetic finding"}]}'
            assistant["message"]["content"] = [{"type": "text", "text": failed}]
            result["result"] = failed
            turn = ClaudeReviewTurn(turn.identity, turn.user_uuid, turn.approved_model, "e" * 64, review.intent_digest)
            evidence = {**bound.evidence_payload(), "validation_checks": {"executed": [], "missing": []}, "gates": []}
            store.add_evidence("1", candidate, EvidenceKind.VALIDATION, EvidenceStatus.PASSED, evidence)
            frozen = operations._input(operations._intent(operations._history(store), review)["inputs"])
            validation = claude_validation_snapshot(store, tmp_path, frozen)
            record_bound_claude_review_package(store, review, turn.package_digest, validation.digest)
            proof = turn.verify_result(_trace_rows(events), assistant=assistant, result=result)
            with pytest.raises(operations.OperationRefusal, match="package_unverified"):
                record_bound_claude_review_result(store, review, replace(proof, package_digest="f" * 64))
            with pytest.raises(operations.OperationRefusal, match="terminal_account_mismatch"):
                record_bound_claude_review_result(store, review, replace(proof, account_id="different-account"))
            record_bound_claude_review_result(store, review, proof)
            changed = replace(frozen, workload_digest="f" * 64)
            monkeypatch.setattr(operations, "current_review_inputs", lambda *_: changed)
            with pytest.raises(operations.OperationRefusal, match="terminal_authority_changed"):
                review_operations.finish_review(success=True, publish=lambda: output.append("findings"),
                                                 result_digest=proof.result_digest)
            assert output == []
            monkeypatch.setattr(operations, "current_review_inputs", lambda *_: frozen)
            failed_validation = store.add_evidence("1", candidate, EvidenceKind.VALIDATION, EvidenceStatus.FAILED, evidence)
            with pytest.raises(operations.OperationRefusal, match="claude_turn_evidence_changed"):
                review_operations.finish_review(success=True, publish=lambda: output.append("findings"),
                                                 result_digest=proof.result_digest)
            assert output == []
            store.conn.execute("DELETE FROM evidence WHERE id=?", (failed_validation,))
            store.conn.commit()
            new_evidence = {**evidence, "validation_checks": {"executed": ["current-check"], "missing": []}}
            replacement = store.add_evidence("1", candidate, EvidenceKind.VALIDATION, EvidenceStatus.PASSED, new_evidence)
            current = claude_validation_snapshot(store, tmp_path, frozen)
            assert current.executed_checks == ("current-check",) and current.digest != validation.digest
            with pytest.raises(operations.OperationRefusal, match="claude_turn_evidence_changed"):
                review_operations.finish_review(success=True, publish=lambda: output.append("findings"),
                                                 result_digest=proof.result_digest)
            assert output == []
            store.conn.execute("DELETE FROM evidence WHERE id=?", (replacement,))
            store.conn.commit()
            with pytest.raises(operations.OperationRefusal, match="terminal_unverified"):
                review_operations.finish_review(success=True, publish=lambda: output.append("PASS"),
                                                 result_digest=exact_review_result_digest('{"decision":"PASS"}'))
            assert output == []
            review_operations.finish_review(success=True, publish=lambda: output.append("findings"),
                                             result_digest=proof.result_digest)
            assert output == ["findings"] and scope.pending is None
        finally:
            review_operations.leave_review(token)


@pytest.mark.parametrize(("updated", "force_text"), [
    (b"new\r\n", False),
    (b"Subproject commit is valid text\r\n", False),
    (b"\x00not reviewable", False),
    (b"\x00not reviewable", True),
])
def test_claude_review_diff_preserves_text_and_refuses_binary(tmp_path, updated, force_text):
    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=StageMesh Fixture", "-c",
                                        "user.email=fixture@example.test", "-c", "core.autocrlf=false", *args], cwd=tmp_path)

    git("init", "-q")
    if force_text:
        (tmp_path / ".gitattributes").write_text("artifact diff\n", encoding="utf-8")
        git("add", ".gitattributes")
    artifact = tmp_path / "artifact"
    artifact.write_bytes(b"old\r\n")
    git("add", "artifact")
    git("commit", "-qm", "Baseline")
    base = git("rev-parse", "HEAD").decode().strip()
    artifact.write_bytes(updated)
    git("add", "artifact")
    git("commit", "-qm", "Candidate")
    candidate = git("rev-parse", "HEAD").decode().strip()
    if b"\x00" in updated:
        with pytest.raises(ClaudeIdentityUnavailable, match="patch_unavailable"):
            claude_candidate_diff(tmp_path, base, candidate)
    else:
        assert f"-old\r\n+{updated.decode()}" in claude_candidate_diff(tmp_path, base, candidate)


def test_claude_review_refuses_gitlink_even_when_git_is_configured_to_hide_it(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=StageMesh Fixture", "-c",
                                        "user.email=fixture@example.test", *args], cwd=tmp_path)

    git("init", "-q")
    git("config", "diff.ignoreSubmodules", "all")
    artifact = tmp_path / "artifact"
    artifact.write_text("old\n", encoding="utf-8")
    git("add", "artifact")
    git("commit", "-qm", "Baseline")
    base = git("rev-parse", "HEAD").decode().strip()

    artifact.write_text("new\n", encoding="utf-8")
    git("add", "artifact")
    git("update-index", "--add", "--cacheinfo", f"160000,{base},component")
    git("commit", "-qm", "Candidate with gitlink")
    candidate = git("rev-parse", "HEAD").decode().strip()

    with pytest.raises(ClaudeIdentityUnavailable, match="patch_unavailable"):
        claude_candidate_diff(tmp_path, base, candidate)
