from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import Future
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from stagemesh import provider_operations as operations
from stagemesh.domain import ExecutionStatus
from stagemesh.execution import ProviderOwnerBoundary, ProviderProtocolRefusal, communicate_bounded
from stagemesh.persistence import Store
from stagemesh.process_identity import popen_identity
from stagemesh.provider_codex_app_server import (
    CodexIdentityUnavailable,
    CodexSubscriptionIdentity,
    chatgpt_actor,
    owned_codex_exchange,
    read_startup_actor,
    run_governed_codex_turn,
    startup_reply,
)
from stagemesh.provider_identity_receipts import (
    COMMAND_READINESS,
    CanonicalProviderIdentity,
    pin_windows_provider_image,
    record_canonical_qualification,
    require_current_canonical_qualification,
    require_no_prior_dispatch_qualification,
)
from stagemesh.queue_control import OperatorStopRequested
from stagemesh.review_identity import command_snapshot


def test_startup_correlates_auth_reply_after_notification() -> None:
    lines = [
        '{"method":"account/updated","params":{"authMode":"chatgpt"}}',
        json.dumps({"id": 2, "result": {"account": {"type": "chatgpt"},
                                       "requiresOpenaiAuth": True, "userId": "synthetic-user"}}),
    ]
    assert chatgpt_actor(startup_reply(lines, 2)) == "synthetic-user"


@pytest.mark.parametrize(("line", "reason"), [
    ('{"id":1,"result":{}}', "codex_identity_uncorrelated_reply"),
    ('{"id":true,"result":{}}', "codex_identity_uncorrelated_reply"),
    ('{"id":2,"result":{},"id":3}', "codex_identity_invalid_reply"),
    ('{"id":2,"method":"item/commandExecution/requestApproval"}', "codex_identity_unexpected_request"),
    ('{"id":2,"error":{"code":-32603}}', "codex_identity_unavailable"),
])
def test_startup_refuses_ambiguous_or_interactive_reply(line: str, reason: str) -> None:
    with pytest.raises(CodexIdentityUnavailable, match=reason):
        startup_reply([line], 2)


@pytest.mark.parametrize("reply", [
    {"account": None, "requiresOpenaiAuth": True},
    {"account": {"type": "apiKey"}, "requiresOpenaiAuth": True, "userId": "synthetic-user"},
    {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": False, "userId": "synthetic-user"},
    {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": True, "userId": None},
    {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": True, "userId": " "},
])
def test_actor_refuses_missing_or_non_subscription_identity(reply: dict[str, object]) -> None:
    with pytest.raises(CodexIdentityUnavailable):
        chatgpt_actor(reply)


def test_startup_exchange_never_creates_a_thread() -> None:
    sent: list[dict[str, object]] = []
    actor = read_startup_actor(sent.append, [
        '{"id":1,"result":{"userAgent":"synthetic"}}',
        '{"id":2,"result":{"account":{"type":"chatgpt"},"requiresOpenaiAuth":true,"userId":"synthetic-user"}}',
    ])
    assert actor == "synthetic-user"
    assert [message["method"] for message in sent] == ["initialize", "initialized", "account/read"]
    assert sent[-1]["params"] == {"refreshToken": False}


def test_refused_initialize_stops_before_account_probe() -> None:
    sent: list[dict[str, object]] = []
    with pytest.raises(CodexIdentityUnavailable, match="codex_identity_unavailable"):
        read_startup_actor(sent.append, ['{"id":1,"error":{"code":-32603}}'])
    assert [message["method"] for message in sent] == ["initialize"]


@pytest.mark.parametrize("failure", [None, "authorization", "model", "identity", "turn_identity",
                                     "builtin_profile", "profile_mismatch", "missing_profile", "account_changed",
                                     "missing_routing", "alternate_backend", "routing_override", "terminal_account",
                                     "configured_redirect", "custom_provider"])
def test_governed_codex_exchange_refuses_unqualified_thread_or_turn(tmp_path, failure) -> None:
    routing = {"chatgptAccountId": "synthetic-account", "backendOrigin": "https://chatgpt.com",
               "accountRoutingOverride": "NO_CONSTRAINT"}
    actor = {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": True, "userId": "synthetic-actor",
             "workspaceRouting": routing}
    reply_rows = [
        {"id": 1, "result": {}}, {"id": 2, "result": actor},
        {"id": 3, "result": {"config": {"model_provider": "openai", "model": "synthetic-model"}}},
        {"id": 4, "result": {"cwd": str(tmp_path), "model": "different" if failure == "model" else "synthetic-model",
                             "modelProvider": "openai", "approvalPolicy": "never", "thread": {"id": "thread-1"},
                             "activePermissionProfile": None if failure == "missing_profile" else {
                                 "id": ":workspace" if failure == "profile_mismatch" else "synthetic-profile"},
                             "sandbox": {"type": "workspaceWrite", "networkAccess": False}}},
        {"id": 5, "result": {**actor, "userId": "different"} if failure == "identity" else actor},
        {"id": 6, "result": {"turn": {"id": "turn-1"}}},
        {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {
            "id": "turn-2" if failure == "turn_identity" else "turn-1", "status": "completed",
            "items": [{"type": "agentMessage", "text": "synthetic result"}],
        }}},
        {"id": 7, "result": actor},
    ]
    if failure == "account_changed":
        reply_rows.insert(3, {"method": "account/updated", "params": {"authMode": "chatgpt"}})
    routes = {"missing_routing": None, "alternate_backend": {**routing, "backendOrigin": "https://other.invalid"},
              "routing_override": {**routing, "accountRoutingOverride": "us"}}
    if failure in routes:
        reply_rows[1]["result"] = {**actor, "workspaceRouting": routes[failure]}
    if failure == "terminal_account":
        reply_rows[-1]["result"] = {**actor, "workspaceRouting": {**routing, "chatgptAccountId": "different"}}
    overrides = {"configured_redirect": {"chatgpt_base_url": "https://other.invalid/backend-api/"},
                 "custom_provider": {"model_providers": {"openai": {"base_url": "https://other.invalid"}}}}
    reply_rows[2]["result"]["config"].update(overrides.get(failure, {}))
    methods: list[object] = []

    def authorize(subject: CodexSubscriptionIdentity) -> None:
        assert subject == CodexSubscriptionIdentity("synthetic-actor", "synthetic-account")
        methods.append("authorized")
        if failure == "authorization":
            raise CodexIdentityUnavailable("synthetic refused")

    def send(frame: dict[str, object]) -> None:
        methods.append(frame["method"])
        if frame["method"] == "thread/start":
            params = frame["params"]
            assert isinstance(params, dict)
            assert params["permissions"] == "synthetic-profile"
            assert params["allowProviderModelFallback"] is False
            assert "sandbox" not in params

    def exchange() -> str:
        return run_governed_codex_turn(send, map(json.dumps, reply_rows),
                                        workspace=tmp_path, prompt="synthetic task", model="synthetic-model",
                                        permission_profile=":workspace" if failure == "builtin_profile" else "synthetic-profile",
                                        authorize=authorize, check_turn=lambda: methods.append("checked"))

    if failure:
        with pytest.raises(CodexIdentityUnavailable):
            exchange()
        assert ("turn/start" in methods) is (failure in {"turn_identity", "terminal_account"})
        if failure == "authorization":
            assert "thread/start" not in methods
        if failure == "builtin_profile":
            assert not methods
    else:
        assert exchange() == "synthetic result"
        assert methods.index("authorized") < methods.index("thread/start") < methods.index("turn/start")


@pytest.mark.parametrize("reason", ["timeout", "stop"])
def test_owner_callback_is_fenced_before_releasing_a_task_turn(monkeypatch, reason: str) -> None:
    now = [100.0]
    stopped = [False]
    monkeypatch.setattr("stagemesh.execution.time.monotonic", lambda: now[0])
    boundary = ProviderOwnerBoundary(101.0)
    ready: Future[object] = Future()

    def callback() -> str:
        if reason == "timeout":
            now[0] = 102.0
        else:
            stopped[0] = True
        return "must not be released"

    def verify() -> None:
        boundary.require_turn_writable()
        if stopped[0]:
            boundary.close()
            raise OperatorStopRequested("synthetic stop")

    boundary._pending.put((callback, ready))
    boundary.service(verify)
    with pytest.raises(OperatorStopRequested):
        ready.result()
    with pytest.raises(OperatorStopRequested):
        boundary.require_turn_writable()


@pytest.mark.parametrize("failure", [None, "unbound", "expired", "wrong_executable", "changed_command",
                                     "changed_bytes", "unproven_image", "raw_identity", "wrong_publisher"])
def test_startup_identity_requires_matching_durable_readiness_and_process(tmp_path, failure) -> None:
    with closing(Store(tmp_path / "provider.db")) as store:
        store.migrate()
        store.upsert_task("work", source="github", source_id="1")
        inputs = operations.OperationInputs(
            task_id="1", repository="org/repo", baseline_sha="a" * 40, contract_digest="b" * 64,
            workload_digest="c" * 64, role="IMPLEMENT", candidate_sha=None, plan_digest=None,
            challenge_digest=None, approval_digest=None,
        )
        command = command_snapshot("codex", [sys.executable, "synthetic-app-server"])
        disk_digest = hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest()
        image_digest = "b" * 64 if failure == "unproven_image" else disk_digest
        intent = operations.reserve_attempt(store, inputs, claim_id=None, command=command)
        reserved = operations._intent(operations._history(store), intent)
        checked_at = time.time() - (120 if failure == "expired" else 1)
        readiness = {
            "intent_digest": intent.intent_digest, "execution_id": intent.execution_id,
            "operation_digest": intent.operation_digest, "inputs": reserved["inputs"],
            "command": {} if failure == "changed_command" else command, "status": "PASS",
            "checked_at": checked_at, "qualified_at": time.time(), "ttl_seconds": 60,
            "executable": str(tmp_path / "different.exe") if failure == "wrong_executable" else sys.executable,
            "executable_sha256": "a" * 64 if failure == "changed_bytes" else disk_digest,
        }
        readiness["receipt_digest"] = operations._digest(readiness)
        store.add_audit_event(COMMAND_READINESS, readiness)
        if failure != "unbound":
            operations.bind_process(store, intent, pid=12345, process_create_time=123.0,
                                    boot_id="synthetic-boot", executable=sys.executable)
        publisher = "anthropic" if failure == "wrong_publisher" else "openai"
        identity = CanonicalProviderIdentity.from_verified_channel(publisher, "synthetic-actor", "synthetic-account")
        if failure == "raw_identity":
            identity = CanonicalProviderIdentity("synthetic-actor", "synthetic-account", "openai")
        if failure:
            with pytest.raises(operations.OperationRefusal, match="provider_canonical_"):
                record_canonical_qualification(store, intent, identity, image_sha256=image_digest)
            return
        receipt = record_canonical_qualification(store, intent, identity, image_sha256=image_digest)
        assert receipt["execution_id"] == intent.execution_id
        assert receipt["readiness_digest"] == readiness["receipt_digest"]
        assert "synthetic-actor" not in json.dumps(receipt)
        require_current_canonical_qualification(store, intent, inputs)
        with pytest.raises(operations.OperationRefusal, match="provider_canonical_authority_changed"):
            require_current_canonical_qualification(store, intent, replace(inputs, workload_digest="d" * 64))
        with pytest.raises(operations.OperationRefusal, match="provider_canonical_evidence_invalid"):
            record_canonical_qualification(store, intent, identity, image_sha256=image_digest)


@pytest.mark.parametrize("prior_event", [COMMAND_READINESS, "provider.dispatch_qualification"])
def test_an_intent_cannot_write_a_second_prelaunch_decision(tmp_path, prior_event: str) -> None:
    with closing(Store(tmp_path / "provider.db")) as store:
        store.migrate()
        require_no_prior_dispatch_qualification(store, "synthetic-intent")
        store.add_audit_event(prior_event, {"intent_digest": "synthetic-intent"})
        with pytest.raises(operations.OperationRefusal, match="provider_qualification_intent_invalid"):
            require_no_prior_dispatch_qualification(store, "synthetic-intent")


@pytest.mark.skipif(os.name != "nt", reason="requires Windows file sharing semantics")
def test_native_image_pin_refuses_mutation_and_replacement(tmp_path) -> None:
    exe = tmp_path / "synthetic.exe"
    exe.write_bytes(b"synthetic image never executed")
    checksum = hashlib.sha256(exe.read_bytes()).hexdigest()
    with pin_windows_provider_image(exe) as (resolved, pinned_checksum):
        assert resolved == exe.resolve() and pinned_checksum == checksum
        with pytest.raises(PermissionError):
            exe.write_bytes(b"replacement")
        with pytest.raises(PermissionError):
            exe.replace(tmp_path / "moved.exe")
    exe.write_bytes(b"release confirmed")


@pytest.mark.skipif(os.name != "nt", reason="requires Windows file sharing semantics")
@pytest.mark.parametrize("refusal", [None, "identity", "authority"])
def test_owned_synthetic_server_checks_identity_before_task_turn(tmp_path, refusal: str | None) -> None:
    script = tmp_path / "synthetic_app_server.py"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "for line in sys.stdin:\n"
        "    frame = json.loads(line)\n"
        "    method = frame['method']\n"
        "    if method == 'initialized':\n"
        "        continue\n"
        "    if method == 'initialize':\n"
        "        result = {}\n"
        "    elif method == 'account/read':\n"
        "        result = {'account': {'type': 'chatgpt'}, 'requiresOpenaiAuth': True, 'userId': 'synthetic-user',\n"
        "                  'workspaceRouting': {'chatgptAccountId': 'synthetic-account',\n"
        "                                       'backendOrigin': 'https://chatgpt.com',\n"
        "                                       'accountRoutingOverride': 'NO_CONSTRAINT'}}\n"
        "    elif method == 'config/read':\n"
        "        result = {'config': {'model': 'synthetic-model', 'model_provider': 'openai'}}\n"
        "    elif method == 'thread/start':\n"
        "        assert sys.argv[1] == 'accept' and frame['params']['permissions'] == 'synthetic-profile'\n"
        "        result = {'cwd': str(Path.cwd()), 'model': 'synthetic-model', 'modelProvider': 'openai',\n"
        "                  'approvalPolicy': 'never', 'thread': {'id': 'thread-1'},\n"
        "                  'sandbox': {'type': 'workspaceWrite', 'networkAccess': False},\n"
        "                  'activePermissionProfile': {'id': 'synthetic-profile'}}\n"
        "    elif method == 'turn/start':\n"
        "        assert frame['params']['input'][0]['text'] == 'synthetic task'\n"
        "        result = {'turn': {'id': 'turn-1'}}\n"
        "    else:\n"
        "        raise AssertionError(method)\n"
        "    print(json.dumps({'id': frame['id'], 'result': result}), flush=True)\n"
        "    if method == 'turn/start':\n"
        "        print(json.dumps({'method': 'turn/completed', 'params': {'threadId': 'thread-1', 'turn': {\n"
        "            'id': 'turn-1', 'status': 'completed',\n"
        "            'items': [{'type': 'agentMessage', 'text': 'synthetic result'}]}}}), flush=True)\n",
        encoding="utf-8",
    )
    with closing(Store(tmp_path / "state.db")) as store, pin_windows_provider_image(Path(sys.executable)) as pinned:
        store.migrate()
        store.upsert_task("work", source="github", source_id="1")
        native_path, pinned_digest = pinned
        argv = [str(native_path), "-I", str(script), "refuse" if refusal else "accept"]
        command = command_snapshot("codex", argv)
        inputs = operations.OperationInputs(
            task_id="1", repository="org/repo", baseline_sha="a" * 40, contract_digest="b" * 64,
            workload_digest="c" * 64, role="IMPLEMENT", candidate_sha=None, plan_digest=None,
            challenge_digest=None, approval_digest=None,
        )
        intent = operations.reserve_attempt(store, inputs, claim_id=None, command=command)
        reserved = operations._intent(operations._history(store), intent)
        readiness = {
            "intent_digest": intent.intent_digest, "execution_id": intent.execution_id,
            "operation_digest": intent.operation_digest, "inputs": reserved["inputs"], "command": command,
            "status": "PASS", "checked_at": time.time() - 1, "qualified_at": time.time(), "ttl_seconds": 60,
            "executable": str(native_path), "executable_sha256": pinned_digest,
        }
        readiness["receipt_digest"] = operations._digest(readiness)
        store.add_audit_event(COMMAND_READINESS, readiness)
        child = subprocess.Popen(argv, cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
        try:
            process = popen_identity(child)
            operations.bind_process(store, intent, pid=process.pid, process_create_time=process.create_time,
                                    boot_id=process.boot_id, executable=process.executable)
            def authorize(subject: CodexSubscriptionIdentity) -> None:
                publisher = "anthropic" if refusal == "identity" else "openai"
                identity = CanonicalProviderIdentity.from_verified_channel(publisher, subject.actor, subject.account)
                record_canonical_qualification(store, intent, identity, image_sha256=pinned_digest)

            checked = []

            def check_turn() -> None:
                current = replace(inputs, workload_digest="d" * 64) if refusal == "authority" else inputs
                require_current_canonical_qualification(store, intent, current)
                checked.append(True)

            exchange = owned_codex_exchange(workspace=tmp_path, model="synthetic-model",
                                            permission_profile="synthetic-profile", authorize=authorize,
                                            check_turn=check_turn)
            if refusal:
                code = "provider_canonical_authority_changed" if refusal == "authority" else "provider_canonical_identity_unavailable"
                with pytest.raises(ProviderProtocolRefusal, match=code):
                    communicate_bounded(child, "synthetic task", 10, exchange=exchange)
                assert child.returncode == 0 and not checked
                operations.finish_attempt(store, intent, ExecutionStatus.FAILED, result=code)
            else:
                output, error, timed_out = communicate_bounded(child, "synthetic task", 10, exchange=exchange)
                assert (output, error, timed_out, child.returncode) == ("synthetic result", "", False, 0)
                assert len(checked) == 3
                operations.finish_attempt(store, intent, ExecutionStatus.SUCCEEDED)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            if child.stdout is not None:
                child.stdout.close()
