"""Governed Codex protocol tests using a disposable app-server process."""

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path

import pytest

from stagemesh.provider_codex_app_server import (
    CodexAppServer,
    CodexProtocolError,
    CodexStageRoute,
    codex_app_server_home_identity,
    is_codex_app_server_command,
    prepare_codex_app_server_launch,
)


_SCRIPT = """
import json, sys

case, log, cwd = sys.argv[1:]
account_reads = 0
config_reads = 0

def emit(payload):
    print(json.dumps(payload), flush=True)

def result(request, value):
    emit({'id': request['id'], 'result': value})

def notice(method, params):
    emit({'method': method, 'params': params})

def initialize(request):
    if case == 'duplicate_json':
        print('{"id":0,"id":0,"result":{}}', flush=True)
    elif case == 'wrong_reply':
        emit({'id': 100, 'result': {}})
    else:
        result(request, {'userAgent': 'synthetic-codex'})

def account(request):
    global account_reads
    account_reads += 1
    if request['params'] != {'refreshToken': False}:
        raise RuntimeError('account refresh requested')
    if case == 'early_thread':
        notice('thread/started', {'thread': {'id': 'foreign'}})
    if case == 'refresh_request':
        emit({'id': 'refresh', 'method': 'account/chatgptAuthTokens/refresh', 'params': {}})
    actor = 'other-actor' if case == 'wrong_actor' else 'actor-one'
    if case == 'actor_drift' and account_reads == 3:
        actor = 'other-actor'
    route = {
        'chatgptAccountId': 'other-account' if case == 'wrong_account' else 'account-one',
        'backendOrigin': 'https://other.example' if case == 'wrong_backend' else 'https://chatgpt.com',
        'accountRoutingOverride': 'NO_CONSTRAINT',
    }
    result(request, {
        'account': {'type': 'apiKey' if case == 'api_key' else 'chatgpt'},
        'requiresOpenaiAuth': True,
        'userId': None if case == 'missing_actor' else actor,
        'workspaceRouting': None if case == 'missing_route' else route,
    })

def config(request):
    global config_reads
    config_reads += 1
    config = {
        'model': 'wrong-model' if case == 'wrong_model' else 'qualified-model',
        'model_provider': 'alternate' if case == 'wrong_provider' else 'openai',
        'forced_login_method': 'chatgpt',
        'cli_auth_credentials_store': 'file',
        'web_search': 'disabled',
    }
    if case == 'unsafe_redirect':
        config['chatgpt_base_url'] = 'https://other.example/backend-api/'
    if case == 'model_drift' and config_reads == 2:
        config['model'] = 'other-model'
    result(request, {'config': config})

def thread(request):
    thread = {
        'id': 'thread-one', 'sessionId': 'thread-one', 'modelProvider': 'openai', 'ephemeral': True,
    }
    notice('thread/started', {'thread': thread})
    profile = 'wrong-profile' if case == 'wrong_profile' else 'verified-profile'
    result(request, {
        'thread': thread, 'modelProvider': 'openai', 'model': 'qualified-model',
        'cwd': cwd, 'approvalPolicy': 'never',
        'activePermissionProfile': {'id': profile},
        'sandbox': {'type': 'readOnly', 'networkAccess': case == 'network_allowed'},
    })

def turn(request):
    turn_id = 'turn-one'
    turn = {'id': turn_id, 'status': 'inProgress'}
    notice('turn/started', {'threadId': 'thread-one', 'turn': turn})
    if case == 'premature_result':
        notice('item/completed', {
            'threadId': 'thread-one', 'turnId': turn_id,
            'item': {'id': 'early', 'type': 'agentMessage', 'text': 'wrong result'},
        })
    result(request, {'turn': turn})
    if case == 'rerouted':
        notice('model/rerouted', {'threadId': 'thread-one', 'turnId': turn_id})
    if case == 'identity_update':
        notice('account/updated', {'authMode': 'chatgpt'})
    end = {
        'threadId': 'thread-one', 'turnId': 'other-turn' if case == 'wrong_turn' else turn_id,
        'item': {'id': 'item-one', 'type': 'agentMessage', 'phase': 'final_answer', 'text': 'PASS'},
    }
    if case != 'missing_result':
        notice('item/completed', end)
    if case == 'duplicate_item':
        notice('item/completed', end)
    notice('turn/completed', {
        'threadId': 'thread-one',
        'turn': {'id': turn_id, 'status': 'failed' if case == 'failed_turn' else 'completed'},
    })
    if case == 'duplicate_terminal':
        notice('turn/completed', {
            'threadId': 'thread-one', 'turn': {'id': turn_id, 'status': 'completed'},
        })

handlers = {
    'initialize': initialize, 'account/read': account, 'config/read': config,
    'thread/start': thread, 'turn/start': turn,
}
for line in sys.stdin:
    request = json.loads(line)
    with open(log, 'a', encoding='utf-8') as handle:
        handle.write(json.dumps(request) + '\\n')
    if case == 'blocked':
        continue
    method = request['method']
    if method != 'initialized':
        handlers[method](request)
"""


_DEDICATED_CONFIG = """\
model = "qualified-model"
model_provider = "openai"
forced_login_method = "chatgpt"
cli_auth_credentials_store = "file"
web_search = "disabled"

[permissions.verified-profile.filesystem]
":workspace_roots" = "read"

[permissions.verified-profile.network]
enabled = false
"""


@pytest.fixture
def route() -> CodexStageRoute:
    return CodexStageRoute(
        actor_id="actor-one",
        account_id="account-one",
        backend_origin="https://chatgpt.com",
        account_routing_override="NO_CONSTRAINT",
        model="qualified-model",
        permission_profile="verified-profile",
        sandbox="readOnly",
    )


@pytest.fixture
def startup_paths(tmp_path: Path) -> tuple[list[str], Path, Path]:
    root = tmp_path.resolve()
    neutral = root / "neutral"
    home = root / "dedicated"
    neutral.mkdir()
    home.mkdir()
    (home / "config.toml").write_bytes(_DEDICATED_CONFIG.encode())
    return [str(root / "codex"), "app-server"], neutral, home


def test_dedicated_child_environment_never_inherits_personal_or_provider_overrides(
    startup_paths,
    route,
):
    command, neutral, home = startup_paths
    credential_path = home / "auth.json"
    credential_path.mkdir()  # The preflight must never open or inspect a credential file.
    digest = sha256(_DEDICATED_CONFIG.encode()).hexdigest()
    environ = {
        "CODEX_HOME": str(home.parent / ".personal-codex"),
        "HOME": "personal",
        "USERPROFILE": "personal",
        "OPENAI_API_KEY": "secret",
        "CODEX_API_KEY": "secret",
        "OPENAI_BASE_URL": "https://alternate.example",
        "HTTPS_PROXY": "https://alternate.example",
        "PYTHONPATH": "alternate",
        "PATH": "approved-tool-search-path",
    }
    child_env, identity = prepare_codex_app_server_launch(
        command,
        neutral_cwd=neutral,
        home=home,
        config_sha256=digest,
        route=route,
        environ=environ,
    )
    assert child_env["CODEX_HOME"] == str(home)
    assert child_env["HOME"] == child_env["USERPROFILE"] == str(neutral)
    assert child_env["PATH"] == environ["PATH"]
    assert not (
        {"OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "HTTPS_PROXY", "PYTHONPATH"}
        & child_env.keys()
    )
    assert environ["HOME"] == "personal"
    assert codex_app_server_home_identity(home, digest, route, environ) == identity


@pytest.mark.parametrize(
    "drift",
    [
        "unapproved_inline_config",
        "personal_home",
        "root_instructions",
        "home_instructions",
        "config_changed",
        "config_not_allowlisted",
        "missing_home",
        "invalid_profile",
    ],
)
def test_unqualified_startup_environment_is_rejected_before_launch(startup_paths, route, drift):
    command, neutral, home = startup_paths
    config = _DEDICATED_CONFIG
    digest = sha256(config.encode()).hexdigest()
    environ = {}
    if drift == "unapproved_inline_config":
        command += ["--config", "model=other-model"]
    elif drift == "personal_home":
        environ["CODEX_HOME"] = str(home)
    elif drift == "root_instructions":
        (neutral.parent / "AGENTS.md").write_text(
            "unexpected startup instructions", encoding="utf-8"
        )
    elif drift == "home_instructions":
        (home / "AGENTS.md").write_text("unexpected home startup instructions", encoding="utf-8")
    elif drift == "config_changed":
        (home / "config.toml").write_bytes(
            config.replace("qualified-model", "other-model").encode()
        )
    elif drift == "config_not_allowlisted":
        config = 'mcp_servers.explicit_override.command = "unapproved"\n' + config
        digest = sha256(config.encode()).hexdigest()
        (home / "config.toml").write_bytes(config.encode())
    elif drift == "missing_home":
        home = home.parent / "unprovisioned"
    elif drift == "invalid_profile":
        config = config.replace("enabled = false", "enabled = true")
        digest = sha256(config.encode()).hexdigest()
        (home / "config.toml").write_bytes(config.encode())
    with pytest.raises(CodexProtocolError):
        prepare_codex_app_server_launch(
            command,
            neutral_cwd=neutral,
            home=home,
            config_sha256=digest,
            route=route,
            environ=environ,
        )


def test_replaced_dedicated_home_has_different_identity(startup_paths, route):
    _, _, home = startup_paths
    digest = sha256(_DEDICATED_CONFIG.encode()).hexdigest()
    identity = codex_app_server_home_identity(home, digest, route, {})
    home.rename(home.parent / "preserved-home")
    home.mkdir()
    (home / "config.toml").write_bytes(_DEDICATED_CONFIG.encode())
    assert codex_app_server_home_identity(home, digest, route, {}) != identity


@pytest.fixture
def synthetic_server(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[tuple]:
    script = tmp_path / "fake_app_server.py"
    script.write_text(_SCRIPT, encoding="utf-8")
    transcript = tmp_path / "transcript.jsonl"
    case = getattr(request, "param", "success")
    with subprocess.Popen(
        [sys.executable, "-u", str(script), case, str(transcript), str(tmp_path)],
        cwd=tmp_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:
        server = CodexAppServer(child, timeout=0.5 if case == "blocked" else 10.0)
        try:
            yield server, transcript, tmp_path
        finally:
            server.close()
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)


def _transcript(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(frame) for frame in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize(
    "args",
    [
        ["codex", "app-server"],
        ["/verified/codex", "app-server", "--listen", "stdio://"],
        ["codex.exe", "app-server"],
    ],
)
def test_approved_invocation(args):
    assert is_codex_app_server_command(args)


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["codex.cmd", "app-server"],
        ["codex", "exec"],
        ["codex", "app-server", "--listen", "ws://localhost"],
        ["codex", "--config", "model=unapproved", "app-server"],
        ["codex", "app-server", "--ignore-user-config"],
        ["codex", "app-server", "-p", "unapproved-profile"],
    ],
)
def test_unapproved_invocation(args):
    assert not is_codex_app_server_command(args)


def test_owned_turn_revalidates_before_thread_before_input_and_before_acceptance(
    synthetic_server, route
):
    server, transcript, cwd = synthetic_server
    identity = server.qualify(route)
    startup = _transcript(transcript)
    assert [frame["method"] for frame in startup] == [
        "initialize",
        "initialized",
        "account/read",
        "config/read",
    ]
    assert str(cwd) not in str(startup)
    snapshots = []

    def check_identity(current):
        assert current == identity
        snapshots.append(tuple(frame["method"] for frame in _transcript(transcript)))
        return True

    schema = {"type": "object", "properties": {"verdict": {"type": "string"}}}
    result = server.run_turn("private candidate package", cwd, check_identity, output_schema=schema)
    assert result.text == "PASS"
    assert result.thread_id == "thread-one"
    assert result.turn_id == "turn-one"
    assert result.item_id == "item-one"
    frames = _transcript(transcript)
    assert all(
        frame["params"] == {"refreshToken": False}
        for frame in frames
        if frame["method"] == "account/read"
    )
    [thread] = [frame for frame in frames if frame["method"] == "thread/start"]
    [turn] = [frame for frame in frames if frame["method"] == "turn/start"]
    assert thread["params"]["permissions"] == "verified-profile"
    assert thread["params"]["ephemeral"] is True
    assert turn["params"]["outputSchema"] == schema
    assert turn["params"]["input"] == [{"type": "text", "text": "private candidate package"}]
    assert all("private candidate package" not in str(frame) for frame in frames if frame != turn)
    assert any("thread/start" not in snapshot for snapshot in snapshots)
    assert any(
        "thread/start" in snapshot and "turn/start" not in snapshot for snapshot in snapshots
    )
    assert any("turn/start" in snapshot for snapshot in snapshots)
    assert "actor-one" not in repr(identity)
    assert "account-one" not in repr(identity)
    assert "PASS" not in repr(result)
    with pytest.raises(CodexProtocolError):
        server.run_turn("second prompt", cwd, check_identity)
    assert _transcript(transcript) == frames


@pytest.mark.parametrize("outcome", [
    "qualified", "binding_failure", "authority_changed", "command_changed", "interrupted_launch", "operator_stop",
])
def test_owned_app_server_persists_proof_before_prompt_and_reaps_child(tmp_path, route, monkeypatch, outcome):
    from contextlib import closing

    from stagemesh import provider_identity_receipts as receipts
    from stagemesh import provider_operations as operations
    from stagemesh.domain import ExecutionStatus
    from stagemesh.execution import owned_identity_child
    from stagemesh.persistence import Store
    from stagemesh.queue_control import OperatorStopRequested
    from stagemesh.review_identity import command_snapshot

    script = tmp_path / "fake_app_server.py"
    script.write_text(_SCRIPT, encoding="utf-8")
    transcript = tmp_path / "transcript.jsonl"
    case = "blocked" if outcome == "operator_stop" else "success"
    command = (sys.executable, "-u", str(script), case, str(transcript), str(tmp_path))
    bindings = {"command_fingerprint": "1" * 64, "startup_digest": "2" * 64, "readiness_digest": "3" * 64}

    def canonical(actor, account, backend, model):
        fields = {"actor": actor, "account": account, "provider": "openai",
                  "backend": backend, "model": model, "publisher": "openai"}
        return receipts.CanonicalIdentity(**{
            kind: receipts.private_identity_reference(b"x" * 32, kind, value) for kind, value in fields.items()
        })

    with closing(Store(tmp_path / "app-server.db")) as store:
        store.migrate()
        store.upsert_task("synthetic", source="github", source_id="1")
        inputs = operations.OperationInputs(
            "1", "org/repo", "a" * 40, "b" * 64, None, "IMPLEMENT", None, None, None, None,
        )
        intent = operations.reserve_attempt(
            store, inputs, claim_id=None, command=command_snapshot("synthetic-codex", command),
        )
        prestart = receipts.record_command_readiness(store, intent, **bindings)

        def verify_startup() -> None:
            assert len(operations._history(store)) == 1
            assert prestart == receipts._receipt(store, receipts.READINESS_EVENT, intent.intent_digest)
            if outcome == "authority_changed":
                raise operations.OperationRefusal("synthetic startup authority changed")

        selected = (*command, "changed") if outcome == "command_changed" else command
        launch = owned_identity_child(
            store, intent, selected, cwd=tmp_path, environ=os.environ,
            expected_executable=str(Path(sys.executable).resolve()), revalidate_startup=verify_startup,
        )
        if outcome in {"authority_changed", "command_changed"}:
            reason = "startup authority changed" if outcome == "authority_changed" else "launch_unverified"
            with pytest.raises(operations.OperationRefusal, match=reason), launch:
                pytest.fail("no child may start after a pre-start refusal")
            assert _transcript(transcript) == []
            assert operations._history(store)[-1]["status"] == "NOT_STARTED"
            assert operations.recovery_problem(store, task_id="1") is None
            return
        if outcome == "interrupted_launch":
            receipts.claim_identity_launch(store, intent)
            with pytest.raises(operations.OperationRefusal, match="operation_unknown"), launch:
                pytest.fail("no child may start when a prior owner could already have launched")
            assert _transcript(transcript) == []
            assert operations._history(store)[-1]["event"] == "intent"
            assert operations.recovery_problem(store, task_id="1") == "operation_unknown"
            return
        if outcome == "binding_failure":
            def refuse_binding(*_args, **_kwargs):
                raise operations.OperationRefusal("synthetic durable process binding failure")

            monkeypatch.setattr(operations, "bind_process", refuse_binding)
            with pytest.raises(operations.OperationRefusal, match="binding failure"), launch:
                pytest.fail("no protocol exchange may start before durable child binding")
            assert _transcript(transcript) == []
            assert operations.recovery_problem(store, task_id="1") == "operation_unknown"
            return

        expected = canonical(route.actor_id, route.account_id, route.backend_origin, route.model)
        if outcome == "operator_stop":
            def monitor() -> None:
                if _transcript(transcript):
                    raise OperatorStopRequested("synthetic operator stop")

            with pytest.raises(OperatorStopRequested, match="synthetic operator stop"), launch as (child, _):
                app_server = CodexAppServer(child, timeout=10, monitor=monitor)
                try:
                    app_server.qualify(route)
                finally:
                    app_server.close()
            assert child.poll() is not None
            assert [item["method"] for item in _transcript(transcript)] == ["initialize"]
            assert receipts._receipt(store, receipts.QUALIFICATION_EVENT, intent.intent_digest) is None
            operations.finish_attempt(store, intent, ExecutionStatus.FAILED, result="operator_stop")
            assert operations.recovery_problem(store, task_id="1") is None
            return

        with launch as (child, process):
            assert store.execution_process_identity(intent.execution_id) == process
            app_server = CodexAppServer(child, timeout=10)
            try:
                identity = app_server.qualify(route)
                observed = canonical(identity.actor_id, identity.account_id, identity.backend_origin, identity.model)
                assert observed == expected
                proof = receipts.qualify_owned_child(store, intent, process, expected, observed, **bindings)

                def check(current):
                    observed = canonical(current.actor_id, current.account_id, current.backend_origin, current.model)
                    return receipts.require_qualified_child(
                        store, intent, process, expected, observed, **bindings,
                    ) == proof

                assert app_server.run_turn("synthetic exact input", tmp_path, check).text == "PASS"
            finally:
                app_server.close()
        assert child.poll() is not None
        assert len([item for item in _transcript(transcript) if item["method"] == "turn/start"]) == 1
        operations.finish_attempt(store, intent, ExecutionStatus.FAILED, result="fixture_did_not_publish_candidate")
        assert operations.recovery_problem(store, task_id="1") is None


def test_owned_app_server_cleanup_does_not_settle_a_blocked_pipe(monkeypatch):
    from concurrent.futures import Future
    from threading import Event

    from stagemesh import execution

    release = Event()

    class BlockedPipe:
        def close(self):
            release.wait(timeout=1.0)

    class Child:
        stdin = None
        stdout = BlockedPipe()

        def poll(self):
            return 0

        def wait(self, timeout):
            return 0

    child = Child()
    tree = Future()
    tree.set_result(True)
    monkeypatch.setitem(execution._PROVIDER_TERMINATIONS, child, tree)
    monkeypatch.setattr(execution, "STOP_CLEANUP_SECONDS", 0.03)
    try:
        assert execution._close_identity_child(child) is False
    finally:
        release.set()


@pytest.mark.parametrize(
    "synthetic_server",
    [
        "early_thread",
        "refresh_request",
        "missing_actor",
        "wrong_actor",
        "wrong_account",
        "wrong_backend",
        "missing_route",
        "api_key",
        "wrong_model",
        "wrong_provider",
        "unsafe_redirect",
        "duplicate_json",
        "wrong_reply",
        "blocked",
    ],
    indirect=True,
)
def test_refuses_untrusted_startup_without_workspace_or_task_input(synthetic_server, route):
    server, transcript, cwd = synthetic_server
    with pytest.raises(CodexProtocolError):
        server.qualify(route)
    with pytest.raises(CodexProtocolError):
        server.run_turn("must never be released", cwd, lambda _: True)
    assert all(
        frame["method"] not in {"thread/start", "turn/start"} for frame in _transcript(transcript)
    )


@pytest.mark.parametrize(
    "synthetic_server,opens_thread",
    [
        ("model_drift", False),
        ("actor_drift", True),
        ("wrong_profile", True),
        ("network_allowed", True),
    ],
    indirect=["synthetic_server"],
)
def test_refuses_drift_or_unqualified_permissions_before_input(
    synthetic_server, route, opens_thread
):
    server, transcript, cwd = synthetic_server
    server.qualify(route)
    with pytest.raises(CodexProtocolError):
        server.run_turn("must never be released", cwd, lambda _: True)
    methods = [frame["method"] for frame in _transcript(transcript)]
    assert ("thread/start" in methods) is opens_thread
    assert "turn/start" not in methods


@pytest.mark.parametrize(
    "synthetic_server",
    [
        "premature_result",
        "rerouted",
        "identity_update",
        "wrong_turn",
        "duplicate_item",
        "duplicate_terminal",
        "missing_result",
        "failed_turn",
    ],
    indirect=True,
)
def test_refuses_unauthorized_or_inexact_result(synthetic_server, route):
    server, transcript, cwd = synthetic_server
    server.qualify(route)
    with pytest.raises(CodexProtocolError):
        server.run_turn("private candidate package", cwd, lambda _: True)
    assert sum(frame["method"] == "turn/start" for frame in _transcript(transcript)) == 1


@pytest.mark.parametrize("boundary", ["thread", "input", "result"])
def test_refuses_revoked_authority_at_each_boundary(synthetic_server, route, boundary):
    server, transcript, cwd = synthetic_server
    server.qualify(route)

    def check_identity(_):
        methods = [frame["method"] for frame in _transcript(transcript)]
        if boundary == "thread":
            return False
        return ("thread/start" if boundary == "input" else "turn/start") not in methods

    with pytest.raises(CodexProtocolError):
        server.run_turn("private candidate package", cwd, check_identity)
    methods = [frame["method"] for frame in _transcript(transcript)]
    assert ("thread/start" in methods) is (boundary != "thread")
    assert ("turn/start" in methods) is (boundary == "result")
