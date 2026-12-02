"""Actual fake-command launches must follow committed operation reservations."""
import json

import pytest
from test_provider_pool import Rig, TASK

from stagemesh import provider_operations, providers
from stagemesh.domain import ExecutionStatus
from stagemesh.provider_operations import OperationInputs


def bind_inputs(monkeypatch, rig):
    def current(store, project, task):
        bound = store.task_contract(task)
        return OperationInputs(task, 'org/repo', rig.base, bound['digest'], 'c'*64,
                               'IMPLEMENT', None, None, None, None)
    monkeypatch.setattr(provider_operations, 'current_implementation_inputs', current)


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
