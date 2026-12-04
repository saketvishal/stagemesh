"""Actual fake-command launches must follow committed operation reservations."""
import json
import os

import pytest
from test_provider_acceptance import _dispatch_receipt
from test_provider_pool import TASK, Rig

from stagemesh import provider_operations, providers
from stagemesh.diagnosis import TOOL_RECOVERY_EVENT
from stagemesh.domain import ExecutionStatus
from stagemesh.provider_operations import OperationInputs


def bind_inputs(monkeypatch, rig, *, readiness=True):
    def current(store, project, task):
        bound = store.task_contract(task)
        return OperationInputs(task, 'org/repo', rig.base, bound['digest'], 'c'*64,
                               'IMPLEMENT', None, None, None, None)
    monkeypatch.setattr(provider_operations, 'current_implementation_inputs', current)
    if readiness:
        for adapter in rig.pool.adapters.values():
            _dispatch_receipt(rig.store, adapter)


@pytest.mark.parametrize('runtime', [False, True])
def test_protected_dispatch_without_readiness_cannot_launch(tmp_path, monkeypatch, runtime):
    from stagemesh.execution import SubprocessExecutor

    rig = Rig(tmp_path, {'first': 'ok'})
    bind_inputs(monkeypatch, rig, readiness=False)
    adapter = rig.pool.adapters['first']
    executor = adapter if runtime else SubprocessExecutor(adapter.command, name=adapter.name)
    popen = providers.subprocess.Popen

    def no_provider(argv, *args, **kwargs):
        if tuple(argv) == adapter.command:
            pytest.fail('protected provider started without readiness evidence')
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(providers.subprocess, 'Popen', no_provider)
    try:
        result = executor.run(rig.store, TASK, None, rig.project)
        assert result.failure_reason == 'provider_qualification_missing'
        assert list(rig.store.task_audit_events(provider_operations.EVENT, TASK)) == []
    finally:
        rig.store.close()


@pytest.mark.parametrize('runtime', [False, True])
def test_readiness_invalidation_after_reservation_is_proved_not_started(tmp_path, monkeypatch, runtime):
    from stagemesh.execution import SubprocessExecutor

    rig = Rig(tmp_path, {'first': 'ok'})
    bind_inputs(monkeypatch, rig)
    adapter = rig.pool.adapters['first']
    executor = adapter if runtime else SubprocessExecutor(adapter.command, name=adapter.name)
    reserve = provider_operations.reserve_attempt

    def invalidate(*args, **kwargs):
        intent = reserve(*args, **kwargs)
        _dispatch_receipt(rig.store, executor, checked_at=0)
        return intent

    monkeypatch.setattr(provider_operations, 'reserve_attempt', invalidate)
    try:
        result = executor.run(rig.store, TASK, None, rig.project)
        assert result.failure_reason == 'provider_qualification_stale'
        history = [json.loads(row['payload']) for row in rig.store.task_audit_events(provider_operations.EVENT, TASK)]
        assert [row['status'] for row in history if row['event'] == 'terminal'] == ['NOT_STARTED']
        assert not any(row['event'] == 'process' for row in history)
        assert list(rig.store.task_audit_events('provider.dispatch_qualification', TASK)) == []
    finally:
        rig.store.close()


@pytest.mark.parametrize("runtime", [False, True])
def test_executable_change_during_workspace_binding_is_proved_not_started(tmp_path, monkeypatch, runtime):
    import os
    from contextlib import closing

    from stagemesh.execution import SubprocessExecutor
    from stagemesh.persistence import Store
    from stagemesh.workspace_guard import WorkspaceLease

    rig = Rig(tmp_path, {"first": "ok"})
    bind_inputs(monkeypatch, rig, readiness=False)
    adapter = rig.pool.adapters["first"]
    executable = tmp_path / "synthetic-provider.exe"
    executable.write_bytes(b"original fixture")
    executable.chmod(0o755)
    before = executable.stat()
    command = (str(executable), *adapter.command[1:])
    executor = (
        providers.RuntimeCommandAdapter(adapter.name, command, adapter.capabilities)
        if runtime else SubprocessExecutor(command, name=adapter.name)
    )
    receipt = _dispatch_receipt(rig.store, executor)
    assert receipt["command_fingerprints"]["code"]
    bind = WorkspaceLease.bind_before_launch
    popen = providers.subprocess.Popen

    def replace_after_bind(lease, execution_id):
        bound = bind(lease, execution_id)
        assert execution_id is not None
        executable.write_bytes(b"modified fixture")
        os.utime(executable, ns=(before.st_atime_ns, before.st_mtime_ns))
        return bound

    def forbid_provider_launch(argv, *args, **kwargs):
        if argv[0] == str(executable):
            pytest.fail("changed executable reached the provider launch boundary")
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(WorkspaceLease, "bind_before_launch", replace_after_bind)
    monkeypatch.setattr(providers.subprocess, "Popen", forbid_provider_launch)
    try:
        result = executor.run(rig.store, TASK, None, rig.project)
        assert result.failure_reason == "provider_qualification_command_changed"
        with closing(Store(rig.store.db_path)) as reopened:
            intent, terminal = provider_operations._history(reopened)
            assert terminal["intent_digest"] == intent["digest"]
            assert terminal["status"] == "NOT_STARTED"
            assert reopened.execution_process_identity(intent["execution_id"]).pid is None
            assert not list(reopened.task_audit_events("provider.dispatch_qualification", TASK))
            assert provider_operations.recovery_problem(reopened, task_id=TASK) is None
    finally:
        rig.store.close()


@pytest.mark.parametrize('runtime', [False, True])
def test_workspace_binding_refusal_after_reservation_is_proved_not_started(tmp_path, monkeypatch, runtime):
    from contextlib import closing

    from stagemesh.execution import SubprocessExecutor
    from stagemesh.persistence import Store
    from stagemesh.workspace_guard import EXTERNAL_WORKSPACE_MUTATION, WorkspaceLease

    rig = Rig(tmp_path, {'first': 'ok'})
    bind_inputs(monkeypatch, rig)
    adapter = rig.pool.adapters['first']
    executor = adapter if runtime else SubprocessExecutor(adapter.command, name=adapter.name)
    popen = providers.subprocess.Popen

    def forbid_provider_launch(argv, *args, **kwargs):
        if tuple(argv)[1:] == tuple(adapter.command)[1:]:
            pytest.fail('provider launched after the workspace binding refused dispatch')
        return popen(argv, *args, **kwargs)

    def refuse_binding(lease, execution_id):
        assert execution_id is not None
        lease.execution_id = execution_id
        raise lease._fail('before_launch', 'workspace_ownership_lost', observed=None)

    monkeypatch.setattr(providers.subprocess, 'Popen', forbid_provider_launch)
    monkeypatch.setattr(WorkspaceLease, 'bind_before_launch', refuse_binding)
    try:
        result = executor.run(rig.store, TASK, None, rig.project)
        assert result.failure_reason == EXTERNAL_WORKSPACE_MUTATION
        with closing(Store(rig.store.db_path)) as reopened:
            intent, terminal = provider_operations._history(reopened)
            assert terminal['intent_digest'] == intent['digest']
            assert (terminal['status'], terminal['result']) == ('NOT_STARTED', EXTERNAL_WORKSPACE_MUTATION)
            assert reopened.execution_process_identity(intent['execution_id']).pid is None
            assert not list(reopened.task_audit_events('provider.dispatch_qualification', TASK))
            assert provider_operations.recovery_problem(reopened, task_id=TASK) is None
    finally:
        rig.store.close()


def test_missing_receipt_does_not_prevent_independently_qualified_fallback(tmp_path, monkeypatch):
    rig = Rig(tmp_path, {'unqualified': 'ok', 'qualified': 'ok'})
    bind_inputs(monkeypatch, rig, readiness=False)
    _dispatch_receipt(rig.store, rig.pool.adapters['qualified'])
    try:
        rig.tick(2)
        assert rig.store.latest_candidate(TASK)['produced_by'] == 'qualified'
        history = [json.loads(row['payload']) for row in rig.store.task_audit_events(provider_operations.EVENT, TASK)]
        intents = [row for row in history if row['event'] == 'intent']
        assert len(intents) == 1 and intents[0]['attempt'] == 1
        assert intents[0]['command']['provider'] == 'qualified'
        qualifications = [json.loads(row['payload']) for row in rig.store.task_audit_events('provider.dispatch_qualification', TASK)]
        assert [row['provider'] for row in qualifications] == ['qualified']
    finally:
        rig.store.close()


def test_fallback_pool_has_two_total_starts_with_committed_intents(tmp_path, monkeypatch):
    rig = Rig(tmp_path, {'first':'weekly-limit', 'second':'weekly-limit', 'third':'ok'})
    bind_inputs(monkeypatch, rig)
    launch = providers._launch_provider_process
    starts = []
    def observed(*args, **kwargs):
        events = [json.loads(row[0]) for row in rig.store.conn.execute("SELECT payload FROM audit_events WHERE event_type=?", (provider_operations.EVENT,))]
        intent = [r for r in events if r['event'] == 'intent'][-1]
        assert not rig.store.conn.in_transaction
        execution = rig.store.conn.execute('SELECT * FROM executions WHERE id=?', (intent['execution_id'],)).fetchone()
        assert execution['status'] == ExecutionStatus.RUNNING
        qualification = json.loads(list(rig.store.task_audit_events('provider.dispatch_qualification', TASK))[-1]['payload'])
        assert qualification['intent_digest'] == intent['digest']
        assert qualification['execution_id'] == intent['execution_id']
        assert qualification['provider'] == intent['command']['provider']
        starts.append(intent)
        return launch(*args, **kwargs)
    monkeypatch.setattr(providers, '_launch_provider_process', observed)
    try:
        rig.tick(2)
        assert len(starts) == 2
        assert [r['attempt'] for r in starts] == [1,2]
        assert len({r['operation_digest'] for r in starts}) == 1
        assert rig.store.latest_candidate(TASK) is None
        assert all(row['status'] == ExecutionStatus.FAILED for row in rig.store.conn.execute("SELECT * FROM executions WHERE kind='IMPLEMENTATION'"))
    finally:
        rig.store.close()


def test_cut_after_intent_before_launch_keeps_unknown_ownership(tmp_path, monkeypatch):
    rig = Rig(tmp_path, {'first':'ok'})
    bind_inputs(monkeypatch, rig)
    def cut(*args, **kwargs):
        assert rig.store.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type=?", (provider_operations.EVENT,)).fetchone()[0] == 1
        raise KeyboardInterrupt('cut after intent')
    monkeypatch.setattr(providers, '_launch_provider_process', cut)
    try:
        with pytest.raises(KeyboardInterrupt, match='cut after intent'):
            rig.tick(2)
        rows = list(rig.store.running_executions())
        assert len(rows) == 1
        assert rig.store.latest_candidate(TASK) is None
        assert rows[0]['pid'] is None
        assert rig.store.conn.execute('SELECT active FROM claims WHERE id=?', (rows[0]['claim_id'],)).fetchone()[0] == 1
    finally:
        rig.store.close()


@pytest.mark.parametrize("exit_code", [0, 7])
def test_cut_after_real_provider_exit_keeps_unresolved_ownership_on_reopen(tmp_path, monkeypatch, exit_code):
    from contextlib import closing

    from stagemesh.autonomy.decisions import Action
    from stagemesh.autonomy.supervisor import Supervisor
    from stagemesh.coordinator import Coordinator
    from stagemesh.persistence import Store
    from stagemesh.workspaces import task_workspace

    rig = Rig(tmp_path, {"first": "ok", "replacement": "ok"})
    script = tmp_path / "provider.py"
    script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "sys.stdin.read()\n"
        "with Path('docs/a.md').open('a', encoding='utf-8') as file:\n"
        "    file.write('provider ran\\n')\n"
        "print('provider output')\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    bind_inputs(monkeypatch, rig)
    launch = providers._launch_provider_process
    communicate = providers.communicate_bounded
    children = []

    def capture_launch(*args, **kwargs):
        proc, settings = launch(*args, **kwargs)
        children.append(proc)
        return proc, settings

    def cut_after_exit(proc, *args, **kwargs):
        stdout, _stderr, timed_out = communicate(proc, *args, **kwargs)
        assert not timed_out and stdout.strip() == "provider output"
        assert proc.poll() == exit_code
        raise KeyboardInterrupt("cut after provider exit")

    monkeypatch.setattr(providers, "_launch_provider_process", capture_launch)
    database = rig.store.db_path
    try:
        with closing(rig.store), monkeypatch.context() as interrupted:
            interrupted.setattr(providers, "communicate_bounded", cut_after_exit)
            with pytest.raises(KeyboardInterrupt, match="cut after provider exit"):
                rig.tick(2)
        with closing(Store(database)) as reopened:
            history = [json.loads(row["payload"]) for row in reopened.task_audit_events(provider_operations.EVENT, TASK)]
            intent, process = history
            assert [intent["event"], process["event"]] == ["intent", "process"]
            assert len(children) == 1 and process["pid"] == children[0].pid
            assert process["intent_digest"] == intent["digest"]
            execution_id, claim_id = intent["execution_id"], intent["claim_id"]
            assert provider_operations.recovery_problem(reopened, execution_id=execution_id) == "operation_unknown"

            with reopened.conn:
                reopened.conn.execute("UPDATE claims SET lease_expires_at=0 WHERE id=?", (claim_id,))
            supervisor = Supervisor(reopened, rig.project, integration_ref="integration")
            decision = supervisor.recover_execution(TASK, execution_id, age_seconds=100000)
            assert decision.action == Action.HOLD_FAIL_CLOSED
            assert decision.detail["reason"] == "operation_unknown"
            assert not reopened.recover_stale_execution_claim(execution_id, "DEAD_PROCESS_IDENTITY")
            assert not reopened.mark_orphan_running_execution_failed(execution_id, "DEAD_PROCESS_IDENTITY")
            assert reopened.acquire_claim(TASK, "replacement-worker") is None
            restarted = Coordinator(reopened, rig.project, executor=rig.coordinator.executor)
            restarted.tick()

            (owned,) = tuple(reopened.running_executions())
            assert owned["id"] == execution_id and owned["claim_id"] == claim_id
            assert reopened.conn.execute("SELECT active FROM claims WHERE id=?", (claim_id,)).fetchone()[0] == 1
            assert [json.loads(row["payload"]) for row in reopened.task_audit_events(provider_operations.EVENT, TASK)] == history
            assert len(children) == 1
            assert reopened.latest_candidate(TASK) is None
            assert (task_workspace(rig.project, TASK) / "docs/a.md").read_text(encoding="utf-8") == "a\nprovider ran\n"
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


def test_cut_during_provider_output_keeps_live_ownership_on_reopen(tmp_path, monkeypatch):
    import time
    from contextlib import closing

    from stagemesh.autonomy.decisions import Action
    from stagemesh.autonomy.supervisor import Supervisor
    from stagemesh.coordinator import Coordinator
    from stagemesh.persistence import Store

    rig = Rig(tmp_path, {"first": "ok", "replacement": "ok"})
    ready = tmp_path / "provider-output-ready"
    (tmp_path / "provider.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "print('partial provider output', flush=True)\n"
        f"Path({str(ready)!r}).touch()\n"
        "sys.stdin.read()\n"
        "print('provider finished', flush=True)\n",
        encoding="utf-8",
    )
    bind_inputs(monkeypatch, rig)
    launch = providers._launch_provider_process
    children = []

    def capture_launch(*args, **kwargs):
        proc, settings = launch(*args, **kwargs)
        children.append(proc)
        return proc, settings

    def cut_during_output(proc, *_args, **_kwargs):
        deadline = time.monotonic() + 10
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.is_file() and proc.poll() is None
        assert proc.stdout is not None and proc.stdout.readline().strip() == "partial provider output"
        raise KeyboardInterrupt("cut during provider output")

    monkeypatch.setattr(providers, "_launch_provider_process", capture_launch)
    database = rig.store.db_path
    try:
        with closing(rig.store), monkeypatch.context() as interrupted:
            interrupted.setattr(providers, "communicate_bounded", cut_during_output)
            with pytest.raises(KeyboardInterrupt, match="cut during provider output"):
                rig.tick(2)
        with closing(Store(database)) as reopened:
            history = [json.loads(row["payload"]) for row in reopened.task_audit_events(provider_operations.EVENT, TASK)]
            intent, process = history
            assert [intent["event"], process["event"]] == ["intent", "process"]
            (child,) = children
            assert child.poll() is None and process["pid"] == child.pid
            assert process["intent_digest"] == intent["digest"]
            execution_id, claim_id = intent["execution_id"], intent["claim_id"]
            with reopened.conn:
                reopened.conn.execute("UPDATE claims SET lease_expires_at=0 WHERE id=?", (claim_id,))
            supervisor = Supervisor(reopened, rig.project, integration_ref="integration")
            recovery = supervisor.recover_execution(TASK, execution_id, age_seconds=100000)
            assert recovery.action == Action.HOLD_FAIL_CLOSED
            assert recovery.detail["reason"] == "operation_unknown"
            assert reopened.acquire_claim(TASK, "replacement-worker") is None
            Coordinator(reopened, rig.project, executor=rig.coordinator.executor).tick()
            (owned,) = tuple(reopened.running_executions())
            assert (owned["id"], owned["claim_id"]) == (execution_id, claim_id)
            assert reopened.conn.execute("SELECT active FROM claims WHERE id=?", (claim_id,)).fetchone()[0] == 1
            assert [json.loads(row["payload"]) for row in reopened.task_audit_events(provider_operations.EVENT, TASK)] == history
            assert children == [child] and child.poll() is None
            assert reopened.latest_candidate(TASK) is None
        stdout, _stderr = child.communicate(input="", timeout=5)
        assert child.returncode == 0 and stdout.strip() == "provider finished"
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


@pytest.mark.parametrize('runtime', [False, True])
@pytest.mark.parametrize('disguised', [False, True])
def test_setup_interruption_at_launch_retains_execution_and_claim(tmp_path, monkeypatch, runtime, disguised):
    import shutil
    import sys
    from stagemesh.execution import SubprocessExecutor

    rig = Rig(tmp_path, {'first': 'ok'})
    bind_inputs(monkeypatch, rig)
    script = tmp_path / 'missing_dependency.py'
    script.write_text("import sys\nprint('No module named setup_fixture', file=sys.stderr)\nsys.exit(1)\n")
    from pathlib import Path

    setup = (sys.executable, '-c', 'pass') if disguised else (str(Path(shutil.which('git')).resolve()), '--version')
    command = (sys.executable, str(script))
    adapter = (
        providers.RuntimeCommandAdapter('first', command, recovery_setup_actions=(('missing_dependency', setup),))
        if runtime else SubprocessExecutor(command, name='first', recovery_setup_actions={'missing_dependency': list(setup)})
    )
    _dispatch_receipt(rig.store, adapter)
    popen = providers.subprocess.Popen

    def interrupted(argv, *args, **kwargs):
        if tuple(argv) == setup:
            row = rig.store.conn.execute(
                "SELECT id FROM executions WHERE actor='first:tool-recovery-setup' AND status='RUNNING'"
            ).fetchone()
            assert row is not None
            assert not rig.store.conn.in_transaction
            raise KeyboardInterrupt('setup launch was interrupted')
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(providers.subprocess, 'Popen', interrupted)
    try:
        rig.tick()
        claim = rig.store.acquire_claim(TASK, 'worker')
        if disguised:
            adapter.run(rig.store, TASK, claim, rig.project)
            assert rig.store.conn.execute(
                "SELECT COUNT(*) FROM executions WHERE actor='first:tool-recovery-setup'"
            ).fetchone()[0] == 0
            receipts = [json.loads(row['payload']) for row in rig.store.task_audit_events(TOOL_RECOVERY_EVENT, TASK)]
            assert receipts[-1]['status'] == 'REFUSED'
            assert receipts[-1]['failure'] == 'setup_executable_is_provider'
            return
        with pytest.raises(KeyboardInterrupt, match='setup launch was interrupted'):
            adapter.run(rig.store, TASK, claim, rig.project)
        with pytest.raises(provider_operations.OperationRefusal, match='legacy_operation_live'):
            provider_operations.reserve_attempt(
                rig.store, provider_operations.current_implementation_inputs(rig.store, rig.project, TASK),
                claim_id=claim, command=providers.command_snapshot('first', command),
            )
        assert rig.store.conn.execute('SELECT active FROM claims WHERE id=?', (claim,)).fetchone()[0] == 1
    finally:
        rig.store.close()


@pytest.mark.parametrize('runtime', [False, True])
def test_setup_disappearing_during_workspace_bind_never_reaches_launch(tmp_path, monkeypatch, runtime):
    import shutil
    import sys
    from contextlib import closing
    from pathlib import Path

    from stagemesh.execution import SubprocessExecutor
    from stagemesh.persistence import Store
    from stagemesh.workspace_guard import WorkspaceLease

    rig = Rig(tmp_path, {'first': 'ok'})
    bind_inputs(monkeypatch, rig)
    script = tmp_path / 'missing_dependency.py'
    script.write_text("import sys\nprint('No module named setup_fixture', file=sys.stderr)\nsys.exit(1)\n")
    setup = tmp_path / 'setup-tool.exe'
    shutil.copy2(str(Path(shutil.which('git')).resolve()), setup)
    setup.chmod(0o755)
    command = (sys.executable, str(script))
    action = (str(setup), '--version')
    adapter = (
        providers.RuntimeCommandAdapter('first', command, recovery_setup_actions=(('missing_dependency', action),))
        if runtime else SubprocessExecutor(command, name='first', recovery_setup_actions={'missing_dependency': list(action)})
    )
    _dispatch_receipt(rig.store, adapter)
    bind = WorkspaceLease.bind_execution
    popen = providers.subprocess.Popen
    removed = []

    def remove_after_bind(lease, execution_id):
        bound = bind(lease, execution_id)
        row = rig.store.conn.execute('SELECT actor FROM executions WHERE id=?', (execution_id,)).fetchone()
        if row is not None and row['actor'] == 'first:tool-recovery-setup':
            setup.unlink()
            removed.append(execution_id)
        return bound

    def forbid_setup_launch(argv, *args, **kwargs):
        if argv[0] == str(setup):
            pytest.fail('unavailable setup reached the launch boundary')
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(WorkspaceLease, 'bind_execution', remove_after_bind)
    monkeypatch.setattr(providers.subprocess, 'Popen', forbid_setup_launch)
    try:
        rig.tick()
        claim = rig.store.acquire_claim(TASK, 'worker')
        adapter.run(rig.store, TASK, claim, rig.project)
        assert len(removed) == 1
        with closing(Store(rig.store.db_path)) as reopened:
            row = reopened.conn.execute('SELECT status,result FROM executions WHERE id=?', (removed[0],)).fetchone()
            assert row is not None and row['status'] == ExecutionStatus.FAILED
            assert row['result'] == 'tool_recovery_setup_not_started'
            assert provider_operations.recovery_problem(reopened, task_id=TASK, execution_id=removed[0]) is None
        receipts = [json.loads(item['payload']) for item in rig.store.task_audit_events(TOOL_RECOVERY_EVENT, TASK)]
        assert receipts[-1]['status'] == 'REFUSED'
        assert receipts[-1]['failure'] == 'setup_executable_unavailable'
    finally:
        rig.store.close()


def test_setup_path_resolution_preserves_launch_directory_and_explicit_paths(tmp_path, monkeypatch):
    import os
    import shutil
    import sys
    from pathlib import Path

    executable = Path(shutil.which('git'))
    launch = tmp_path / 'worktree'
    launch.mkdir()
    fixture = launch / Path(sys.executable).name
    shutil.copy2(sys.executable, fixture)
    relative = f'./{fixture.name}'
    with pytest.raises(providers.ToolRecoveryRefused, match='setup_executable_is_provider'):
        providers.distinct_setup_command(tmp_path, launch, (str(fixture), '--version'), ((relative, 'run'),))
    with pytest.raises(providers.ToolRecoveryRefused, match='setup_executable_unavailable'):
        providers.distinct_setup_command(tmp_path, launch, (str(launch / executable.name), '--version'), ())
    monkeypatch.setenv('PATH', '.', prepend=os.pathsep)
    with pytest.raises(providers.ToolRecoveryRefused, match='setup_executable_is_provider'):
        providers.distinct_setup_command(tmp_path, launch, (str(fixture), '--version'), ((fixture.name, 'run'),))


@pytest.mark.parametrize(
    ("name", "contents"),
    [
        ("setup-tool", b"#!/bin/sh\nexit 0\n"),
        ("setup-tool.CMD", b"@exit /b 0\r\n"),
    ],
)
def test_governed_setup_refuses_script_entry_points(tmp_path, monkeypatch, name, contents):
    setup = tmp_path / name
    setup.write_bytes(contents)
    monkeypatch.setattr(providers, "_setup_executables", lambda token, *dirs: (setup,) if token == name else ())

    with pytest.raises(providers.ToolRecoveryRefused, match="setup_script_not_authorized"):
        providers.distinct_setup_command(tmp_path, tmp_path, (name,), ())


@pytest.mark.parametrize("mode", ["inline", "script", "module"])
def test_governed_setup_refuses_python_wrapping_a_distinct_provider(tmp_path, monkeypatch, mode):
    import shutil
    import sys
    from pathlib import Path

    monkeypatch.setattr("stagemesh.config.load_config", lambda project: None)
    monkeypatch.setattr(providers, "adapters_from_config", lambda config: ())
    provider = str(Path(shutil.which("git")).resolve())
    marker = tmp_path / "provider-started"
    body = (
        f"from pathlib import Path; Path({str(marker)!r}).write_text('started'); "
        f"import subprocess; subprocess.run({[provider, '--version']!r}, check=True)"
    )
    script = tmp_path / "setup_body.py"
    script.write_text(body, encoding="utf-8")
    arguments = {"inline": ("-c", body), "script": (str(script),), "module": ("-m", "setup_body")}

    with pytest.raises(providers.ToolRecoveryRefused, match="setup_interpreter_not_authorized"):
        providers.distinct_setup_command(
            tmp_path, tmp_path, (sys.executable, *arguments[mode]), ((provider, "--version"),),
        )
    assert not marker.exists()


@pytest.mark.parametrize("name", [
    "python3.13", "python3.13t", "PythonW.EXE", "pypy3", "py.exe", "node", "nodejs", "deno", "bun",
    "sh", "bash", "dash", "zsh", "cmd.EXE", "powershell.exe", "pwsh", "env", "busybox",
])
def test_governed_setup_refuses_named_interpreters_and_launchers(tmp_path, monkeypatch, name):
    interpreter = tmp_path / name
    interpreter.write_bytes(b"MZsynthetic-native-image")
    monkeypatch.setattr("stagemesh.config.load_config", lambda project: None)
    monkeypatch.setattr(providers, "adapters_from_config", lambda config: ())
    monkeypatch.setattr(providers, "_setup_executables", lambda token, *dirs: (interpreter,))

    with pytest.raises(providers.ToolRecoveryRefused, match="setup_interpreter_not_authorized"):
        providers.distinct_setup_command(tmp_path, tmp_path, (name, "unverified-body"), ())


def test_governed_setup_preserves_direct_native_command(tmp_path, monkeypatch):
    import shutil
    import sys
    from pathlib import Path

    monkeypatch.setattr("stagemesh.config.load_config", lambda project: None)
    monkeypatch.setattr(providers, "adapters_from_config", lambda config: ())
    executable = str(Path(shutil.which("git")).resolve())
    assert providers.distinct_setup_command(
        tmp_path, tmp_path, (executable, "--version"), ((sys.executable, "provider.py"),),
    ) == (executable, "--version")


@pytest.mark.parametrize("configured", [False, True])
def test_governed_setup_refuses_renamed_copy_of_known_provider(tmp_path, monkeypatch, configured):
    import shutil
    from pathlib import Path
    from types import SimpleNamespace

    monkeypatch.setattr("stagemesh.config.load_config", lambda project: None)
    monkeypatch.setattr(providers, "adapters_from_config", lambda config: ())
    provider = Path(shutil.which("git")).resolve()
    setup = tmp_path / ("setup-tool.exe" if provider.suffix == ".exe" else "setup-tool")
    shutil.copy2(provider, setup)
    assert not provider.samefile(setup)
    commands = ((str(provider),),)
    if configured:
        monkeypatch.setattr(providers, "adapters_from_config", lambda config: (
            SimpleNamespace(all_commands=lambda: commands),
        ))
    with pytest.raises(providers.ToolRecoveryRefused, match="setup_executable_is_provider"):
        providers.distinct_setup_command(tmp_path, tmp_path, (str(setup), "--version"), () if configured else commands)


@pytest.mark.parametrize("unreadable", ["setup", "provider"])
def test_governed_setup_unreadable_content_identity_refuses(tmp_path, monkeypatch, unreadable):
    from pathlib import Path

    paths = {name: tmp_path / f"{name}.exe" for name in ("setup", "provider")}
    for name, path in paths.items():
        path.write_bytes(b"MZ" + name.encode())
    monkeypatch.setattr("stagemesh.config.load_config", lambda project: None)
    monkeypatch.setattr(providers, "adapters_from_config", lambda config: ())
    monkeypatch.setattr(providers, "_setup_executables", lambda token, *dirs: (paths[token],))
    original = Path.open

    def guarded(path, *args, **kwargs):
        if path == paths[unreadable]:
            raise PermissionError("synthetic identity read denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    with pytest.raises(providers.ToolRecoveryRefused, match="setup_executable_identity_unverified"):
        providers.distinct_setup_command(tmp_path, tmp_path, ("setup",), (("provider",),))


def test_setup_content_digest_refuses_file_changed_during_read(tmp_path, monkeypatch):
    path = tmp_path / "setup.exe"
    path.write_bytes(b"MZoriginal")
    original = providers.os.fstat
    calls = 0

    def changing(descriptor):
        nonlocal calls
        observed = original(descriptor)
        calls += 1
        if calls == 1:
            path.write_bytes(b"MZchanged-size")
        return observed

    monkeypatch.setattr(providers.os, "fstat", changing)
    with pytest.raises(OSError, match="changed during identity verification"):
        providers._setup_executable_digest(path)


@pytest.mark.parametrize("supplied,resolved", [("setup-tool", "python3"), ("python3", "setup-tool")])
def test_governed_setup_checks_both_supplied_and_resolved_interpreter_names(tmp_path, monkeypatch, supplied, resolved):
    executable = tmp_path / resolved
    executable.write_bytes(b"MZsynthetic-native-image")
    monkeypatch.setattr("stagemesh.config.load_config", lambda project: None)
    monkeypatch.setattr(providers, "adapters_from_config", lambda config: ())
    monkeypatch.setattr(providers, "_setup_executables", lambda token, *dirs: (executable,))

    with pytest.raises(providers.ToolRecoveryRefused, match="setup_interpreter_not_authorized"):
        providers.distinct_setup_command(tmp_path, tmp_path, (supplied, "-c", "unverified-body"), ())


def test_successful_implementation_records_exact_candidate_in_terminal_receipt(tmp_path, monkeypatch):
    rig = Rig(tmp_path, {'first':'ok'})
    bind_inputs(monkeypatch, rig)
    try:
        rig.tick(2)
        candidate = rig.store.latest_candidate(TASK)
        assert candidate is not None
        terminal = [json.loads(row[0]) for row in rig.store.conn.execute("SELECT payload FROM audit_events WHERE event_type=?", (provider_operations.EVENT,))][-1]
        assert terminal['event'] == 'terminal' and terminal['status'] == 'SUCCEEDED'
        assert terminal['candidate_sha'] == candidate['sha']
    finally:
        rig.store.close()


def test_confirmed_protocol_refusal_consumes_started_attempt_without_candidate(tmp_path, monkeypatch):
    from stagemesh.execution import ProviderProtocolRefusal, communicate_bounded

    rig = Rig(tmp_path, {'first': 'noop'})
    bind_inputs(monkeypatch, rig)

    def decline(proc, _prompt, timeout):
        def exchange(child, _withheld_prompt, _owner):
            child.communicate(input="")
            raise ProviderProtocolRefusal("provider_canonical_authority_changed")

        return communicate_bounded(proc, "", timeout, exchange=exchange)

    monkeypatch.setattr(providers, "communicate_bounded", decline)
    try:
        rig.tick(2)
        assert rig.store.latest_candidate(TASK) is None
        terminals = [row for row in provider_operations._history(rig.store) if row['event'] == 'terminal']
        assert len(terminals) == 1 and terminals[0]['status'] == 'FAILED'
        assert terminals[0]['result'] == "provider_canonical_authority_changed"
    finally:
        rig.store.close()


def test_process_bind_failure_reaps_child_and_preserves_unknown_outcome(tmp_path, monkeypatch):
    rig = Rig(tmp_path, {"first": "ok"})
    bind_inputs(monkeypatch, rig)
    launch = providers._launch_provider_process
    children = []

    def track_launch(*args, **kwargs):
        process, settings = launch(*args, **kwargs)
        children.append(process)
        return process, settings

    def fail_binding(*_args, **_kwargs):
        raise OSError("synthetic ledger bind failure")

    monkeypatch.setattr(providers, "_launch_provider_process", track_launch)
    monkeypatch.setattr(provider_operations, "bind_process", fail_binding)
    try:
        rig.tick(2)
        assert len(children) == 1
        assert provider_operations.recovery_problem(rig.store, task_id=TASK) == "operation_unknown"
        assert children[0].poll() is not None
    finally:
        for process in children:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
        rig.store.close()


@pytest.mark.skipif(os.name != "nt", reason="the qualified app-server mode is native Windows")
@pytest.mark.parametrize("defect", [
    None, "no_startup", "config_override", "sandbox_missing", "sandbox_weaker",
    "account_mismatch", "composed_review", "review_isolation_unverified",
])
def test_runtime_codex_app_server_uses_bound_startup_before_task_dispatch(tmp_path, monkeypatch, defect):
    import hashlib
    import subprocess
    from pathlib import Path

    from test_provider_pool import IMPLEMENT, REVIEW, _provider_executables

    from stagemesh.provider_identity_receipts import COMMAND_READINESS, CanonicalProviderIdentity

    modes = {"codex": "noop"}
    with_review = defect in {"composed_review", "review_isolation_unverified"}
    if with_review:
        pytest.importorskip("claude_agent_sdk")
        modes["claude"] = "noop"
    pools = {IMPLEMENT: ("codex",), REVIEW: ("claude",)} if "claude" in modes else None
    rig = Rig(tmp_path, modes, pools=pools)
    binaries = _provider_executables(tmp_path / "synthetic", list(modes))
    binary = Path(binaries["codex"])
    binary = binary.rename(binary.with_name("codex.exe"))
    adapter = providers.RuntimeCommandAdapter("codex", (str(binary), "app-server", "--stdio"))
    rig.pool.adapters["codex"] = adapter
    bind_inputs(monkeypatch, rig)
    home = (tmp_path / "governed-home").resolve()
    home.mkdir()
    config = (
        'model = "synthetic-model"\nmodel_provider = "openai"\ndefault_permissions = "stage-profile"\n'
        '[windows]\nsandbox = "mxc"\n[analytics]\nenabled = false\n'
        '[permissions.stage-profile.filesystem]\n":minimal" = "read"\n'
        + json.dumps(str(home)) + ' = "deny"\n'
        '[permissions.stage-profile.filesystem.":workspace_roots"]\n"." = "write"\n'
        '[permissions.stage-profile.network]\nenabled = false\n'
    ).encode()
    if defect == "config_override":
        config = b'sandbox_mode = "danger-full-access"\n' + config
    elif defect == "sandbox_missing":
        config = config.replace(b'[windows]\nsandbox = "mxc"\n', b'')
    elif defect == "sandbox_weaker":
        config = config.replace(b'sandbox = "mxc"', b'sandbox = "unelevated"')
    (home / "config.toml").write_bytes(config)
    if defect != "no_startup":
        expected = CanonicalProviderIdentity.from_verified_channel("openai", "synthetic-actor", "synthetic-account")
        _dispatch_receipt(rig.store, adapter, codex_startup={
            "home": str(home), "config_sha256": hashlib.sha256(config).hexdigest(),
            "account_reference": expected.account_reference, "model": "synthetic-model", "profile": "stage-profile",
        })
    server = tmp_path / "server.py"
    server.write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "for line in sys.stdin:\n"
        "    frame = json.loads(line)\n"
        "    method = frame['method']\n"
        "    if method == 'initialized':\n        continue\n"
        "    if method == 'initialize':\n        result = {}\n"
        "    elif method == 'account/read':\n"
        "        assert frame['params'] == {'refreshToken': False}\n"
        "        result = {'account': {'type': 'chatgpt'}, 'requiresOpenaiAuth': True, 'userId': 'synthetic-actor',\n"
        "                  'workspaceRouting': {'chatgptAccountId': sys.argv[1], 'backendOrigin': 'https://chatgpt.com',\n"
        "                                       'accountRoutingOverride': 'NO_CONSTRAINT'}}\n"
        "    elif method == 'config/read':\n"
        "        result = {'config': {'model': 'synthetic-model', 'model_provider': 'openai'}}\n"
        "    elif method == 'thread/start':\n"
        "        assert sys.argv[1] == 'synthetic-account' and frame['params']['permissions'] == 'stage-profile'\n"
        "        workspace = Path(frame['params']['cwd'])\n"
        "        result = {'cwd': str(workspace), 'model': 'synthetic-model', 'modelProvider': 'openai',\n"
        "                  'approvalPolicy': 'never', 'thread': {'id': 'thread-1'},\n"
        "                  'sandbox': {'type': 'workspaceWrite', 'networkAccess': False},\n"
        "                  'activePermissionProfile': {'id': 'stage-profile'}}\n"
        "    elif method == 'turn/start':\n"
        "        (workspace / 'docs' / 'a.md').write_text('synthetic candidate\\n', encoding='utf-8')\n"
        "        result = {'turn': {'id': 'turn-1'}}\n"
        "    else:\n        raise AssertionError(method)\n"
        "    print(json.dumps({'id': frame['id'], 'result': result}), flush=True)\n"
        "    if method == 'turn/start':\n"
        "        print(json.dumps({'method': 'turn/completed', 'params': {'threadId': 'thread-1', 'turn': {\n"
        "                    'id': 'turn-1', 'status': 'completed',\n"
        "                    'items': [{'type': 'agentMessage', 'text': 'synthetic result'}]}}}), flush=True)\n",
        encoding="utf-8",
    )
    launch = providers._launch_provider_process
    starts = []

    if with_review:
        import shutil
        from test_provider_claude_startup import make_synthetic_claude_reviewer
        from test_review_operation_dispatch import bind_review_inputs

        from stagemesh import provider_claude_startup
        from stagemesh.provider_claude_startup import CLAUDE_OWNED_REVIEW_ARGS, PINNED_CLAUDE_AGENT_SDK
        from stagemesh.provider_identity_receipts import BOUND_REVIEW_RESULT

        claude_binary = Path(binaries["claude"])
        claude_binary = claude_binary.rename(claude_binary.with_name("claude.exe"))
        claude = providers.RuntimeCommandAdapter("claude", (str(claude_binary), *CLAUDE_OWNED_REVIEW_ARGS),
                                                frozenset({"review"}))
        rig.pool.adapters["claude"] = claude
        bind_review_inputs(monkeypatch, rig)
        from stagemesh import provider_review_operations

        monkeypatch.setattr(provider_operations, "current_review_inputs", provider_review_operations.current_review_inputs)
        claude_server = make_synthetic_claude_reviewer(tmp_path)
        claude_home = (tmp_path / "claude-home").resolve()
        claude_home.mkdir()
        settings = b'{"disableAllHooks":true}'
        (claude_home / "settings.json").write_bytes(settings)
        if defect == "composed_review":
            monkeypatch.setattr(provider_claude_startup, "_require_native_review_isolation", lambda: None)
        expected_review = CanonicalProviderIdentity.from_verified_channel("anthropic", "review-account", "review-account")
        _dispatch_receipt(rig.store, claude, claude_startup={
            "home": str(claude_home), "config_sha256": hashlib.sha256(settings).hexdigest(),
            "account_reference": expected_review.account_reference, "model": "synthetic-model",
            "sdk_version": PINNED_CLAUDE_AGENT_SDK, "subscription": "claude.ai:firstParty",
        })
        _dispatch_receipt(rig.store, adapter, codex_startup={
            "home": str(home), "config_sha256": hashlib.sha256(config).hexdigest(),
            "account_reference": expected.account_reference, "model": "synthetic-model", "profile": "stage-profile",
        })

        def clone_exact(source, review, candidate):
            review.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=review, check=True, capture_output=True)
            shutil.copytree(source / ".git" / "objects", review / ".git" / "objects", dirs_exist_ok=True)
            subprocess.run(["git", "checkout", "--detach", candidate], cwd=review, check=True, capture_output=True)

        monkeypatch.setattr(providers, "_prepare_review_checkout", clone_exact)
        mkdtemp = providers.tempfile.mkdtemp

        def short_review_dir(*args, **kwargs):
            if kwargs.get("prefix") == "stagemesh-review-":
                kwargs["dir"] = tmp_path
            return mkdtemp(*args, **kwargs)

        monkeypatch.setattr(providers.tempfile, "mkdtemp", short_review_dir)

    def launch_synthetic(argv, workspace, **kwargs):
        if defect == "composed_review" and argv[0] == str(claude_binary):
            assert kwargs["env"]["CLAUDE_CONFIG_DIR"] == str(claude_home)
            assert kwargs["cwd"] != workspace and not any(kwargs["cwd"].iterdir())
            assert [argv[argv.index("--tools") + 1], argv[argv.index("--setting-sources") + 1]] == ["", ""]
            assert len(list(rig.store.task_audit_events(COMMAND_READINESS, TASK))) == 2
            starts.append(argv)
            session = argv[argv.index("--session-id") + 1]
            return launch([str(claude_binary), "-I", str(claude_server), session, "+synthetic candidate"], workspace, **kwargs)
        assert argv == [str(binary), "app-server", "--stdio"]
        assert kwargs["env"]["CODEX_HOME"] == str(home)
        assert kwargs["cwd"] != workspace and not any(kwargs["cwd"].iterdir())
        assert list(rig.store.task_audit_events(COMMAND_READINESS, TASK))
        starts.append(argv)
        account = "different-account" if defect == "account_mismatch" else "synthetic-account"
        return launch([str(binary), "-I", str(server), account], workspace, **kwargs)

    monkeypatch.setattr(providers, "_launch_provider_process", launch_synthetic)
    try:
        rig.tick(4 if with_review else 2)
        terminals = [row for row in provider_operations._history(rig.store) if row["event"] == "terminal"]
        if defect == "review_isolation_unverified":
            assert len(starts) == 1, rig.text()
            assert [row["status"] for row in terminals][:2] == ["SUCCEEDED", "NOT_STARTED"]
            assert rig.store.latest_candidate(TASK)
            assert not list(rig.store.task_audit_events(BOUND_REVIEW_RESULT, TASK))
            return
        if defect == "composed_review":
            assert len(starts) == 2, rig.text()
            assert [row["status"] for row in terminals] == ["SUCCEEDED", "SUCCEEDED"]
            assert rig.review_payload()["review_verdict"] == "PASS"
            proofs = [json.loads(row[0]) for row in rig.store.conn.execute(
                "SELECT payload FROM audit_events WHERE event_type=?", (BOUND_REVIEW_RESULT,),
            )]
            assert len(proofs) == 1
            assert proofs[0]["intent_digest"] == terminals[1]["intent_digest"]
            assert proofs[0]["candidate_sha"] == rig.store.latest_candidate(TASK)["sha"]
            return
        refused_before_start = defect in {"no_startup", "config_override", "sandbox_missing", "sandbox_weaker"}
        assert len(starts) == (0 if refused_before_start else 1)
        assert len(terminals) == 1
        if defect is None:
            candidate = rig.store.latest_candidate(TASK)
            assert candidate and terminals[0]["candidate_sha"] == candidate["sha"]
        else:
            assert rig.store.latest_candidate(TASK) is None
            assert terminals[0]["status"] == ("NOT_STARTED" if refused_before_start else "FAILED")
    finally:
        rig.store.close()


def test_bare_subprocess_executor_cannot_reset_budget_by_changing_command(tmp_path, monkeypatch):
    import sys
    from stagemesh.execution import SubprocessExecutor
    rig = Rig(tmp_path, {'first':'ok'})
    bind_inputs(monkeypatch, rig)
    try:
        rig.tick()
        claim = rig.store.acquire_claim(TASK, 'worker')
        results = []
        for provider in ('first', 'second', 'third'):
            executor = SubprocessExecutor((sys.executable, str(tmp_path / 'provider.py'), 'weekly-limit', provider))
            _dispatch_receipt(rig.store, executor)
            results.append(executor.run(rig.store, TASK, claim, rig.project))
        assert results[-1].failure_reason == 'operation_exhausted'
        intents = [json.loads(row[0]) for row in rig.store.conn.execute("SELECT payload FROM audit_events WHERE event_type=?", (provider_operations.EVENT,))]
        assert [row['attempt'] for row in intents if row['event'] == 'intent'] == [1, 2]
    finally:
        rig.store.close()


@pytest.mark.parametrize('outcome', ['intent_only', 'unknown_cleanup'])
@pytest.mark.parametrize('action', ['release_claim', 'expire_claim', 'recover_dead', 'orphan_dead', 'coordinator_dead', 'supervisor_dead', 'supervisor_fence'])
def test_unconfirmed_dispatch_preserves_ownership_at_every_recovery_boundary(tmp_path, monkeypatch, outcome, action):
    from stagemesh.autonomy.supervisor import Supervisor
    from stagemesh.autonomy.decisions import Action
    from stagemesh.review_identity import command_snapshot
    rig = Rig(tmp_path, {'first':'ok'})
    try:
        rig.tick()
        claim = rig.store.acquire_claim(TASK, 'worker')
        current = OperationInputs(TASK, 'org/repo', rig.base, 'b'*64, 'c'*64, 'IMPLEMENT', None, None, None, None)
        intent = provider_operations.reserve_attempt(rig.store, current, claim_id=claim, command=command_snapshot('first', ['synthetic']))
        if outcome == 'unknown_cleanup':
            provider_operations.finish_attempt(rig.store, intent, ExecutionStatus.UNKNOWN, result='cleanup unconfirmed')
        if action == 'release_claim':
            rig.store.release_claim(claim)
        elif action == 'expire_claim':
            rig.store.conn.execute('UPDATE claims SET lease_expires_at=0 WHERE id=?', (claim,))
            rig.store.conn.commit()
            assert rig.store.acquire_claim(TASK, 'replacement') is None
        elif action == 'recover_dead':
            assert not rig.store.recover_stale_execution_claim(intent.execution_id, 'DEAD_PROCESS_IDENTITY')
        elif action == 'orphan_dead':
            assert not rig.store.mark_orphan_running_execution_failed(intent.execution_id, 'DEAD_PROCESS_IDENTITY')
        elif action == 'coordinator_dead':
            monkeypatch.setattr('stagemesh.coordinator.classify_process', lambda *args: 'DEAD')
            assert rig.coordinator._implementation_may_still_run(TASK)
        else:
            supervisor = Supervisor(rig.store, rig.project, integration_ref='integration')
            monkeypatch.setattr('stagemesh.autonomy.supervisor.classify_process', lambda *args: 'DEAD')
            if action == 'supervisor_dead':
                assert supervisor.recover_execution(TASK, intent.execution_id).action == Action.HOLD_FAIL_CLOSED
            else:
                with pytest.raises(ValueError, match='operation_unknown'):
                    supervisor._fence(TASK, intent.execution_id)
        assert rig.store.conn.execute('SELECT active FROM claims WHERE id=?', (claim,)).fetchone()[0] == 1
        assert rig.store.conn.execute('SELECT status FROM executions WHERE id=?', (intent.execution_id,)).fetchone()[0] == 'RUNNING'
    finally:
        rig.store.close()


@pytest.mark.parametrize('change', ['none', 'contract', 'repository', 'plan'])
def test_real_input_collector_preserves_protected_authority_after_configuration_drift(tmp_path, monkeypatch, change):
    from stagemesh.contracts import bind_contract
    from stagemesh.persistence import Store
    from stagemesh.review_identity import command_snapshot
    monkeypatch.setattr('stagemesh.config.detect_github_repository', lambda _root: None)
    project = tmp_path / 'project'
    protected = project / '.stagemesh'
    protected.mkdir(parents=True)
    (protected / 'config.json').write_text(json.dumps({'github': {'owner':'org','repo':'repo'}}))
    contract_path = project / 'stagemesh.contract.json'
    contract_path.write_text(json.dumps({'objective':'write docs', 'allowed_files':['docs/**']}))
    store = Store(protected / 'state.db')
    store.migrate()
    store.upsert_task('task', source='github', source_id='1')
    bound = bind_contract(project, '1', baseline_sha='a'*40)
    store.set_task_baseline('1', 'a'*40)
    store.bind_task_contract('1', 'a'*40, bound.version, bound.digest, bound.canonical_json)
    first_inputs = OperationInputs('1','org/repo','a'*40,bound.digest,None,'IMPLEMENT',None,None,None,None)
    intent = provider_operations.reserve_attempt(store, first_inputs, claim_id=None, command=command_snapshot('first',['synthetic']))
    provider_operations.finish_attempt(store, intent, ExecutionStatus.FAILED, result='unavailable')
    try:
        if change == 'contract':
            contract_path.write_text(json.dumps({'objective':'different task'}))
            with pytest.raises(provider_operations.OperationRefusal, match='operation_contract_changed'):
                provider_operations.current_implementation_inputs(store, project, '1')
        elif change == 'repository':
            (protected / 'config.json').write_text(json.dumps({'github':{'owner':'different','repo':'repo'}}))
            current = provider_operations.current_implementation_inputs(store, project, '1')
            with pytest.raises(provider_operations.OperationRefusal, match='operation_input_authorization_required'):
                provider_operations.reserve_attempt(store, current, claim_id=None, command=command_snapshot('fallback',['other']))
        elif change == 'plan':
            planning = protected / 'planning'
            planning.mkdir()
            (planning / '1.spec.json').write_text('{"not":"a valid plan"}')
            with pytest.raises(ValueError):
                provider_operations.current_implementation_inputs(store, project, '1')
        else:
            current = provider_operations.current_implementation_inputs(store, project, '1')
            assert current == first_inputs
            second = provider_operations.reserve_attempt(store, current, claim_id=None, command=command_snapshot('fallback',['other']))
            assert second.attempt == 2 and second.operation_digest == intent.operation_digest
    finally:
        store.close()


@pytest.mark.parametrize('adapter_kind', ['runtime','subprocess'])
def test_provable_no_start_failures_do_not_exhaust_started_process_budget(tmp_path, monkeypatch, adapter_kind):
    import sys
    import subprocess
    from stagemesh.execution import SubprocessExecutor
    rig = Rig(tmp_path, {'first':'ok'})
    bind_inputs(monkeypatch, rig)
    rig.tick()
    claim = rig.store.acquire_claim(TASK, 'worker')
    command = (sys.executable, str(tmp_path / 'provider.py'), 'ok', 'first')
    adapter = providers.RuntimeCommandAdapter('first', command) if adapter_kind == 'runtime' else SubprocessExecutor(command)
    _dispatch_receipt(rig.store, adapter)
    original = subprocess.Popen
    refused = []
    def unavailable(argv, *args, **kwargs):
        if list(argv) == list(command):
            refused.append(argv)
            raise FileNotFoundError('synthetic executable disappeared before launch')
        return original(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, 'Popen', unavailable)
    try:
        for _ in range(3):
            assert adapter.run(rig.store, TASK, claim, rig.project).failure_reason == 'provider_unavailable'
        assert len(refused) == 3
        monkeypatch.setattr(subprocess, 'Popen', original)
        assert adapter.run(rig.store, TASK, claim, rig.project).status == ExecutionStatus.SUCCEEDED
        terminal = [json.loads(row[0]) for row in rig.store.conn.execute("SELECT payload FROM audit_events WHERE event_type=?", (provider_operations.EVENT,))]
        assert [r['status'] for r in terminal if r['event']=='terminal'] == ['NOT_STARTED']*3 + ['SUCCEEDED']
    finally:
        rig.store.close()


def test_workspace_owner_loss_cannot_overwrite_unknown_outcome_or_release_live_child_claim(tmp_path, monkeypatch):
    from stagemesh.workspace_guard import OWNER_FILE
    from stagemesh.workspaces import task_workspace
    rig = Rig(tmp_path, {'first':'sleep'})
    bind_inputs(monkeypatch, rig)
    children = []
    launch = providers._launch_provider_process
    def observe(*args, **kwargs):
        result = launch(*args, **kwargs)
        children.append(result[0])
        return result
    def interrupted(proc, *args, **kwargs):
        workspace = task_workspace(rig.project, TASK)
        from stagemesh.git import GitWorkspace
        from pathlib import Path
        gitdir = Path(GitWorkspace(workspace).run('rev-parse', '--absolute-git-dir').stdout.strip())
        (gitdir / OWNER_FILE).unlink()
        raise RuntimeError('cleanup outcome unconfirmed')
    monkeypatch.setattr(providers, '_launch_provider_process', observe)
    monkeypatch.setattr(providers, 'communicate_bounded', interrupted)
    try:
        rig.tick(2)
        assert len(children) == 1 and children[0].poll() is None
        running = list(rig.store.running_executions())
        assert len(running) == 1 and running[0]['result'] == 'cleanup_incomplete'
        assert rig.store.conn.execute('SELECT active FROM claims WHERE id=?', (running[0]['claim_id'],)).fetchone()[0] == 1
        assert provider_operations.recovery_problem(rig.store, task_id=TASK) == 'operation_unknown'
    finally:
        for child in children:
            child.kill()
            child.communicate(timeout=5)
        rig.store.close()


@pytest.mark.parametrize('authority', ['profile', 'snapshot', 'prior_operation'])
@pytest.mark.parametrize('owner', ['missing', 'dead', 'unknown_status', 'live'])
@pytest.mark.parametrize('boundary', ['fence', 'expire', 'advance', 'dead_recovery', 'supervisor', 'dispatch', 'workspace_cleanup'])
def test_governed_legacy_execution_without_terminal_proof_cannot_be_replaced(tmp_path, authority, owner, boundary):
    from stagemesh.autonomy.decisions import Action
    from stagemesh.autonomy.supervisor import Supervisor
    from stagemesh.domain import ExecutionKind, Stage
    from stagemesh.review_identity import command_snapshot
    from stagemesh.process_identity import owner_execution_fields
    from stagemesh.workload_preflight import DEFAULT_SNAPSHOT
    rig = Rig(tmp_path, {'first':'ok'})
    try:
        rig.tick()
        if authority == 'prior_operation':
            initial = provider_operations.reserve_attempt(rig.store,
                OperationInputs(TASK, 'org/repo', rig.base, 'b'*64, None, 'IMPLEMENT', None, None, None, None),
                claim_id=None, command=command_snapshot('first', ['synthetic']))
            provider_operations.finish_attempt(rig.store, initial, ExecutionStatus.FAILED, result='unavailable')
        claim = rig.store.acquire_claim(TASK, 'legacy-worker')
        fields = (dict(pid=99999999, process_create_time=42.0, boot_id='dead-boot', executable='/synthetic/provider')
                  if owner == 'dead' else {})
        if owner == 'live':
            fields = owner_execution_fields()
        execution = rig.store.start_execution(task_id=TASK, claim_id=claim, kind=ExecutionKind.IMPLEMENTATION, actor='legacy-worker', **fields)
        if owner == 'unknown_status':
            rig.store.conn.execute("UPDATE executions SET status='UNKNOWN' WHERE id=?", (execution,))
            rig.store.conn.commit()
        if authority == 'profile':
            config = {'governance_profile':'governed-sdd', 'providers':{'planner':'planner','challenger':'challenger'},
                      'authorization':{'unattended_providers':['planner','challenger']}, 'routing':{'require_independent_review':True},
                      'planning_gate':{'planner_provider':'planner','challenger_provider':'challenger',
                                       'approval_authority':{'version':1,'authority_id':'project-owner:fixture','approver_id':'owner:fixture'}},
                      'merging':{'mode':'pr_only'}}
            (rig.project / '.stagemesh' / 'config.json').write_text(json.dumps(config))
        elif authority == 'snapshot':
            (rig.project / DEFAULT_SNAPSHOT).write_text('{}')
        expected = 'legacy_operation_live' if owner == 'live' else 'legacy_operation_unknown'
        assert provider_operations.recovery_problem(rig.store, execution_id=execution) == expected
        if boundary == 'fence':
            assert not rig.store.fence_unknown_execution(execution, 'synthetic replacement')
        elif boundary == 'expire':
            rig.store.conn.execute('UPDATE claims SET lease_expires_at=0 WHERE id=?', (claim,))
            rig.store.conn.commit()
            assert rig.store.acquire_claim(TASK, 'replacement') is None
        elif boundary == 'advance':
            with pytest.raises(provider_operations.OperationRefusal, match=expected):
                rig.store.advance_task(TASK, Stage.VALIDATE)
            with pytest.raises(provider_operations.OperationRefusal, match=expected):
                rig.store.advance_task_baseline(TASK, 'f'*40, {})
        elif boundary == 'dead_recovery':
            assert not rig.store.recover_stale_execution_claim(execution, 'DEAD_PROCESS_IDENTITY')
            assert not rig.store.mark_orphan_running_execution_failed(execution, 'DEAD_PROCESS_IDENTITY')
            assert rig.coordinator._implementation_may_still_run(TASK)
        elif boundary == 'dispatch':
            with pytest.raises(provider_operations.OperationRefusal, match=expected):
                provider_operations.reserve_attempt(rig.store,
                    OperationInputs(TASK, 'org/repo', rig.base, 'b'*64, None, 'IMPLEMENT', None, None, None, None),
                    claim_id=claim, command=command_snapshot('replacement', ['synthetic']))
        elif boundary == 'workspace_cleanup':
            from types import SimpleNamespace
            from stagemesh.workspace_guard import _fail_execution
            _fail_execution(SimpleNamespace(store=rig.store, execution_id=execution))
        else:
            supervisor = Supervisor(rig.store, rig.project, integration_ref='integration')
            assert supervisor.recover_execution(TASK, execution, age_seconds=100000).action == (Action.WAIT if owner == 'live' else Action.HOLD_FAIL_CLOSED)
        rig.store.release_claim(claim)
        assert rig.store.conn.execute('SELECT active FROM claims WHERE id=?', (claim,)).fetchone()[0] == 1
        assert rig.store.conn.execute('SELECT status FROM executions WHERE id=?', (execution,)).fetchone()[0] == ('UNKNOWN' if owner == 'unknown_status' else 'RUNNING')
    finally:
        rig.store.close()


def test_legacy_ungoverned_unknown_fencing_policy_is_preserved(tmp_path):
    from stagemesh.domain import ExecutionKind
    rig = Rig(tmp_path, {'first':'ok'})
    try:
        rig.tick()
        claim = rig.store.acquire_claim(TASK, 'legacy-worker')
        execution = rig.store.start_execution(task_id=TASK, claim_id=claim, kind=ExecutionKind.IMPLEMENTATION, actor='legacy-worker')
        assert provider_operations.recovery_problem(rig.store, execution_id=execution) is None
        assert rig.store.fence_unknown_execution(execution, 'existing legacy policy')
        assert rig.store.conn.execute('SELECT active FROM claims WHERE id=?', (claim,)).fetchone()[0] == 0
    finally:
        rig.store.close()
